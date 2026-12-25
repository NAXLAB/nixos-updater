"""Running jobs: update -> build -> offer, errors, cancelling, progress, the run lock."""
import os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

from support import Base, BUILD, ROOT, SYSTEM, UPDATE, config, engine, lock, status


class CheckAndBuild(Base):
    def test_first_run_takes_the_baseline_snapshot(self):
        self.assertTrue(self.snap().exists())
        self.assertEqual(self.eng.s.phase(), "uptodate")
        self.assertFalse(self.eng.s.rollback_available)

    def test_no_changes_skips_the_build_and_says_why(self):
        self.cfg.custom = {"update": "true", "build": "false"}
        self.run_job("check")
        self.assertEqual(self.eng.s.phase(), "uptodate")
        self.assertEqual(self.offered, 0)
        self.assertIn("No flake input changed: nothing to build.", self.eng.s.log)

    def test_check_builds_and_offers_the_switch(self):
        self.update_and_build()
        self.assertEqual((self.eng.s.phase(), self.offered), ("ready", 1))
        self.assertIn("Build finished. Nothing has been activated yet.", self.eng.s.log)

    def test_with_auto_build_off_a_check_stops_after_the_update(self):
        self.new_lock()
        self.cfg.auto_build = False
        self.cfg.custom = {"update": UPDATE, "build": "false"}
        self.run_job("check")
        s = self.eng.s
        self.assertIsNone(s.error, s.log)
        self.assertEqual(s.phase(), "updates")
        self.assertNotIn("build", s.steps)
        self.assertEqual(self.offered, 0)

    def test_rebuild_also_offers_the_switch(self):
        self.build()
        self.assertEqual(self.offered, 1)

    def test_a_build_identical_to_the_running_system_is_not_offered(self):
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.patch(engine, "CURRENT", self.dir / SYSTEM)   # what BUILD produces
        engine.CURRENT.mkdir()
        self.run_job("check")
        s = self.eng.s
        self.assertIsNone(s.error, s.log)
        self.assertFalse(s.built)
        self.assertEqual(self.offered, 0)
        self.assertIn("nothing to switch to", s.log[-1])

    def test_a_dependency_only_change_is_an_update(self):
        import json
        data = json.loads((self.dir / "flake.lock").read_text())
        data["nodes"]["deep"] = {"locked": {"rev": "1"}}
        (self.dir / "flake.lock").write_text(json.dumps(data))
        self.eng.refresh()   # the snapshot was taken earlier without "deep"
        self.assertEqual(self.eng.s.phase(), "updates")


class Failures(Base):
    def test_a_failing_build_is_an_error_and_can_be_rolled_back(self):
        self.new_lock("zzz")
        self.cfg.custom = {"update": UPDATE, "build": "echo boom; exit 3"}
        self.run_job("check")
        s = self.eng.s
        self.assertEqual(s.phase(), "error")
        self.assertIn("exit status 3", s.error)
        self.assertEqual(s.steps["build"], "failed")
        self.assertTrue(s.rollback_available)

    def test_a_blank_command_is_a_clear_error(self):
        self.run_job("rebuild")   # no commands configured
        s = self.eng.s
        self.assertEqual(s.phase(), "error")
        self.assertIn("No build command set", s.error)
        self.assertEqual(s.steps["build"], "failed")

    def test_a_missing_directory_is_an_error_not_silence(self):
        self.cfg.directory = str(self.dir / "nope")
        self.cfg.custom = {"update": "true"}
        self.run_job("check")
        self.assertIn("doesn't exist", self.eng.s.error)

    def test_an_empty_directory_runs_nothing(self):
        self.cfg.directory = ""
        self.cfg.custom = {"update": "touch should-not-exist"}
        self.run_job("check")
        self.assertIn("doesn't exist", self.eng.s.error)
        self.assertFalse(Path("should-not-exist").exists())

    def test_an_unexpected_exception_becomes_an_error(self):
        self.cfg.custom = {"update": "true"}
        self.eng._step = lambda *a, **k: 1 / 0
        self.run_job("check")
        self.assertIn("Unexpected error", self.eng.s.error)
        self.assertIsNone(self.eng.s.running)

    def test_a_pipeline_failure_fails_the_build_even_with_an_old_result(self):
        os.makedirs(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-old")
        (self.dir / "result").symlink_to(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-old")
        self.cfg.custom = {"build": "echo 'error: build failed'; false | cat"}   # like `nixos-rebuild build |& nom`
        self.run_job("rebuild")
        self.assertIn("exit status 1", self.eng.s.error)
        self.assertFalse(self.eng.s.built)

    def test_a_build_that_makes_nothing_fails_instead_of_reusing_the_old_result(self):
        os.makedirs(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-old")
        (self.dir / "result").symlink_to(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-old")
        self.cfg.custom = {"build": "true"}
        self.run_job("rebuild")
        self.assertIn("./result pointing at the built NixOS system", self.eng.s.error)
        self.assertFalse((self.dir / "result").is_symlink())

    def test_the_build_must_leave_a_system_in_result(self):
        self.cfg.custom = {"build": "mkdir -p result"}   # a plain directory, not a system link
        self.run_job("rebuild")
        self.assertIn("./result pointing at the built NixOS system", self.eng.s.error)
        self.assertFalse(self.eng.s.built)

    def test_files_changed_during_the_build_are_rejected(self):
        self.cfg.custom = {"build": "echo x > added.nix; " + BUILD}
        self.run_job("rebuild")
        self.assertIn("changed during the build", self.eng.s.error)
        self.assertFalse(self.eng.s.built)

    def test_an_unknown_job_is_refused(self):
        self.run_job("nonsense")
        self.assertIn("Unknown job", self.eng.s.error)
        r = subprocess.run([sys.executable, "-P", "-m", "nixos_updater", "--run", "nonsense"], capture_output=True,
                           env={**os.environ, "PYTHONPATH": ROOT})
        self.assertEqual(r.returncode, 2)

    def test_user_commands_have_no_sudo(self):
        self.cfg.custom = {"update": "sudo true; echo after"}
        self.run_job("check")
        self.assertIn("sudo is not available", "\n".join(self.eng.s.log))


class Cancelling(Base):
    def test_cancel_stops_a_running_step_quietly(self):
        self.cfg.custom = {"build": "sleep 30"}
        self.eng.start("rebuild")
        self.wait_for_step("build")
        self.eng.cancel()
        for _ in range(60):
            if not self.eng.s.running:
                break
            time.sleep(0.1)
        self.assertIsNone(self.eng.s.running)
        self.assertIsNone(self.eng.s.error)
        self.assertIn("Cancelled.", self.eng.s.log)


class RunLock(Base):
    def test_a_second_job_is_refused_and_leaves_the_running_ones_files_alone(self):
        self.cfg.custom = {"build": "echo working; sleep 2"}
        self.eng.start("rebuild")
        self.wait_for_step("build")
        time.sleep(0.4)
        before = (status.read(), status.LOG_FILE.read_text())
        other = engine.Engine(self.cfg, lambda: None, self._offer)
        other.start("check")
        other.thread.join()
        self.assertTrue(other.busy)
        self.assertIn("Another NixOS Updater run", other.s.error)
        after = status.read()
        self.assertEqual((after["job_id"], after["job"], after["running"], after["error"]),
                         (before[0]["job_id"], "rebuild", "build", None))
        self.assertTrue(status.LOG_FILE.read_text().startswith(before[1]))   # not truncated
        self.eng.cancel()
        self.eng.thread.join(5)

    def test_a_lock_error_is_an_error_and_the_engine_recovers(self):
        with mock.patch.object(status, "take_run_lock", side_effect=OSError(37, "No locks available")):
            self.run_job("rebuild")
        self.assertIsNone(self.eng.s.running)
        self.assertIn("Unexpected error", self.eng.s.error)
        self.build()


class Progress(Base):
    def test_plain_nix_progress_lines(self):
        self.cfg.custom = {"build": "echo 'these 3 derivations will be built:'; echo \"building '/nix/store/a.drv'...\"; "
                                    "echo \"building '/nix/store/b.drv'...\"; " + BUILD}
        self.run_job("rebuild")
        self.assertEqual(self.eng.s.progress, (2, 3))

    def test_nom_progress_lines(self):
        self.cfg.custom = {"build": "echo '[3/10 built]'; " + BUILD}
        self.run_job("rebuild")
        self.assertEqual(self.eng.s.progress, (3, 10))

    def test_the_log_is_capped_in_memory_but_complete_on_disk(self):
        self.cfg.custom = {"build": "seq 1 12000; " + BUILD}
        self.run_job("rebuild")
        s = self.eng.s
        self.assertLessEqual(len(s.log), engine.LOG_LIMIT * 1.25 + 10)
        self.assertGreater(s.log_dropped, 5000)
        self.assertIn("12000", s.log)
        self.assertGreaterEqual(len(status.LOG_FILE.read_text().splitlines()), 12000)

    def test_a_status_file_that_cannot_be_written_does_not_stop_the_job(self):
        with mock.patch.object(status, "write", side_effect=OSError(28, "No space left on device")):
            self.build()
        self.assertTrue(self.eng.s.built)


class SystemState(Base):
    def test_next_generation_is_highest_plus_one(self):
        profiles = self.dir / "profiles"
        profiles.mkdir()
        for n in (5, 41):
            (profiles / f"system-{n}-link").symlink_to("/nowhere")
        (profiles / "system").symlink_to("system-5-link")   # booted into an old one
        self.patch(engine, "SYSTEM_PROFILE", profiles / "system")
        self.assertEqual(engine.next_generation(), 42)
        self.build()
        self.assertEqual((self.eng.s.generation, self.eng.s.new_generation), (5, 42))

    def test_restart_is_needed_when_the_initrd_changes_even_with_the_same_kernel(self):
        def system(name, initrd):
            d = self.dir / name
            d.mkdir()
            (d / "kernel").symlink_to(self.dir / "linux-6.12.1")
            (d / "initrd").symlink_to(self.dir / initrd)
            return d
        (self.dir / "linux-6.12.1").write_text("")
        for n in ("initrd-a", "initrd-b"):
            (self.dir / n).write_text(n)
        self.patch(engine, "BOOTED", system("booted", "initrd-a"))
        self.patch(engine, "CURRENT", system("current", "initrd-a"))
        self.eng.refresh(force=True)
        self.assertFalse(self.eng.s.restart)
        engine.CURRENT = system("current2", "initrd-b")
        self.eng.refresh(force=True)
        self.assertTrue(self.eng.s.restart)

    def test_snapshots_are_per_directory(self):
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        (other / "flake.lock").write_text(lock({"nixpkgs": "zzz"}))
        eng2 = engine.Engine(config.Config(directory=str(other)), lambda: None, self._offer)
        self.assertNotEqual(config.snapshot_path(self.dir), config.snapshot_path(other))
        self.assertFalse(eng2.s.rollback_available)
        self.assertEqual(engine.read_lock(config.snapshot_path(other))["nixpkgs"], "zzz")
        self.assertEqual(engine.read_lock(self.snap())["nixpkgs"], "aaa")

    def test_refresh_survives_an_unwritable_snapshot_directory(self):
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        (other / "flake.lock").write_text(lock({"nixpkgs": "zzz"}))
        with mock.patch.object(engine.shutil, "copy", side_effect=PermissionError("read-only")):
            eng = engine.Engine(config.Config(directory=str(other)), lambda: None, self._offer)
        self.assertEqual([i.name for i in eng.s.inputs], ["nixpkgs"])

    def test_the_engine_and_the_helper_agree_on_what_a_system_path_is(self):
        import importlib.machinery, importlib.util
        path = Path(ROOT) / "helper" / "nixos-updater-helper"
        loader = importlib.machinery.SourceFileLoader("helper_agree", str(path))
        helper = importlib.util.module_from_spec(importlib.util.spec_from_loader("helper_agree", loader))
        loader.exec_module(helper)
        store, good = helper.STORE, "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-host-26.05"
        os.environ["NIX_STORE_DIR"] = store
        cases = [f"{store}/{good}", f"{store}/x-nixos-system-host", f"{store}/{good[:-5]}/../x",
                 f"{store}/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-", f"{store}/{good}/bin",
                 f"{store}/eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee-nixos-system-x", f"/tmp/{good}", f"{store}/{good} x",
                 f"{store}/{good[:31]}-nixos-system-x"]
        for case in cases:
            self.assertEqual(engine.is_system_path(case), bool(
                os.path.dirname(case) == store and helper.SYSTEM_NAME.fullmatch(os.path.basename(case))), case)


if __name__ == "__main__":
    unittest.main()
