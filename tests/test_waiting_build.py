"""The one status file, and the build waiting in it: when it is kept, when it is discarded, how Switch checks it."""
import os, shutil, tempfile, unittest
from pathlib import Path

from support import Base, BUILD, SYSTEM, UPDATE, config, engine, lock, status


class StatusFile(Base):
    def test_a_finished_job_leaves_its_state_log_pointer_and_build_in_one_file(self):
        self.cfg.custom = {"build": "echo hello; " + BUILD}
        self.run_job("rebuild")
        d = status.read()
        self.assertEqual((d["job"], d["finished"], d["running"], d["error"], d["offer"]),
                         ("rebuild", True, None, None, True))
        self.assertEqual(d["log"], str(status.LOG_FILE))
        self.assertIn("hello", status.LOG_FILE.read_text())
        self.assertEqual(d["build"]["system"], os.path.realpath(self.dir / "result"))
        self.assertEqual(d["build"]["generation"], self.eng.s.new_generation)
        self.assertEqual([p.name for p in config.STATE_DIR.glob("*.json")], ["status.json"])   # nothing else

    def test_starting_a_job_clears_the_old_error_log_and_messages_at_once(self):
        self.cfg.custom = {"build": "echo old output; exit 2"}
        self.run_job("rebuild")
        self.assertIn("exit status 2", status.read()["error"])
        probe = ("python3 -c \"import json; d = json.load(open('%s')); "
                 "assert d['error'] is None, d\" && " % status.STATUS_FILE)
        self.cfg.custom = {"build": probe + "! grep -q 'old outpu[t]' %s && " % status.LOG_FILE + BUILD}
        self.run_job("rebuild")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)
        self.assertNotIn("old output", status.LOG_FILE.read_text())

    def test_an_old_error_does_not_hide_a_newer_successful_build(self):
        self.cfg.custom = {"build": "exit 2"}
        self.run_job("rebuild")
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_job("check")
        d = status.read()
        self.assertIsNone(d["error"])
        self.assertIsNotNone(d["build"])
        self.assertEqual(engine.Engine(self.cfg, lambda: None, self._offer).s.phase(), "ready")


class KeepAndDiscard(Base):
    def test_a_waiting_build_survives_a_new_engine(self):
        self.update_and_build()
        again = engine.Engine(self.cfg, lambda: None, self._offer)   # e.g. the next job, in another process
        self.assertEqual(again.s.phase(), "ready")
        self.assertEqual(again.s.new_generation, self.eng.s.new_generation)

    def test_a_check_that_finds_nothing_new_keeps_the_build_and_offers_it_again(self):
        self.update_and_build()
        self.cfg.custom.update({"update": "true", "build": "false"})   # a rebuild would fail
        self.run_job("check")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)
        self.assertEqual((self.eng.s.phase(), self.offered), ("ready", 2))
        self.assertIsNotNone(status.read()["build"])

    def test_a_check_that_changes_flake_lock_discards_the_build(self):
        self.update_and_build()
        self.new_lock("ddd")
        self.cfg.auto_build = False
        self.run_job("check")
        self.assertFalse(self.eng.s.built)
        self.assertIsNone(status.read()["build"])
        self.assertEqual(self.eng.s.phase(), "updates")

    def test_a_new_build_discards_the_old_one_when_it_starts(self):
        self.build()
        probe = "python3 -c \"import json; assert json.load(open('%s'))['build'] is None\" && " % status.STATUS_FILE
        self.cfg.custom = {"build": probe + BUILD}
        self.run_job("rebuild")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)
        self.assertTrue(self.eng.s.built)

    def test_a_failed_new_build_leaves_no_old_build_to_switch_to(self):
        self.build()
        self.cfg.custom = {"build": "exit 1"}
        self.run_job("rebuild")
        self.assertIsNone(status.read()["build"])

    def test_a_successful_switch_discards_the_build(self):
        self.build()
        self.run_job("switch")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)
        self.assertIsNone(status.read()["build"])

    def test_rolling_back_the_flake_discards_the_build(self):
        self.update_and_build()
        self.run_job("rollback")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)
        self.assertIsNone(status.read()["build"])

    def test_a_dismissed_password_prompt_and_a_failed_switch_keep_it(self):
        self.build()
        for rc in ("126", "1"):
            self.pkexec_rc.write_text(rc)
            self.run_job("switch")
            self.assertIsNotNone(status.read()["build"], rc)
            self.assertTrue(self.eng.s.built, rc)

    def test_a_build_made_for_another_directory_is_not_shown_here(self):
        self.build()
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        (other / "flake.lock").write_text(lock({"nixpkgs": "zzz"}))
        eng = engine.Engine(config.Config(directory=str(other)), lambda: None, self._offer)
        self.assertFalse(eng.s.built)


class SwitchChecksTheFolder(Base):
    def test_switch_hashes_the_folder_and_refuses_when_it_changed(self):
        self.build()
        (self.dir / "late.nix").write_text("edited after the build")
        self.run_job("switch")
        self.assertIn("Rebuild first", self.eng.s.error)
        self.assertEqual(self.pkexec_calls(), [])
        self.assertIsNone(status.read()["build"])   # discarded
        self.assertFalse(self.eng.s.built)

    def test_switch_activates_exactly_the_reviewed_path(self):
        self.build()
        os.makedirs(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-other")
        (self.dir / "result").unlink()
        (self.dir / "result").symlink_to(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-other")   # ./result swapped after review
        self.run_job("switch")
        self.assertIn("Rebuild first", self.eng.s.error)
        self.assertEqual(self.pkexec_calls(), [])

    def test_switch_without_a_waiting_build_says_to_rebuild(self):
        self.run_job("switch")
        self.assertIn("Rebuild first", self.eng.s.error)
        self.assertEqual(self.pkexec_calls(), [])


class Fingerprint(Base):
    def test_it_sees_directory_symlinks_and_nested_result_files(self):
        (self.dir / "laptop").mkdir(); (self.dir / "desktop").mkdir()
        (self.dir / "current").symlink_to("laptop")
        (self.dir / "modules").mkdir()
        (self.dir / "modules" / "result-handler.nix").write_text("a")
        before = engine.source_hash(self.dir)
        (self.dir / "current").unlink(); (self.dir / "current").symlink_to("desktop")
        after_link = engine.source_hash(self.dir)
        self.assertNotEqual(before, after_link)
        (self.dir / "modules" / "result-handler.nix").write_text("b")
        self.assertNotEqual(after_link, engine.source_hash(self.dir))

    def test_it_ignores_top_level_build_links_and_swap_files(self):
        before = engine.source_hash(self.dir)
        (self.dir / SYSTEM).mkdir()
        (self.dir / "result").symlink_to(SYSTEM)
        (self.dir / "result-doc").symlink_to(SYSTEM)
        (self.dir / ".flake.nix.swp").write_text("vim")
        (self.dir / "flake.nix~").write_text("backup")
        self.assertEqual(before, engine.source_hash(self.dir))


if __name__ == "__main__":
    unittest.main()
