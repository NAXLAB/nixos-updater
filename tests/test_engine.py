"""GTK-free tests: python -m unittest discover tests"""
import json, os, shutil, stat, subprocess, sys, tempfile, time, unittest
from datetime import datetime, timedelta
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["XDG_STATE_HOME"] = TMP + "/state"
os.environ["XDG_CONFIG_HOME"] = TMP + "/config"
os.environ["NIXOS_UPDATER_MANAGED"] = TMP + "/managed.json"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nixos_updater import background, config, engine  # noqa: E402


def lock(revs):
    nodes = {"root": {"inputs": {n: n for n in revs}}}
    nodes.update({n: {"locked": {"rev": r}} for n, r in revs.items()})
    return json.dumps({"nodes": nodes, "root": "root", "version": 7})


BUILD = "mkdir -p 0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x && ln -sfn $PWD/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x result"


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "flake.lock").write_text(lock({"nixpkgs": "aaa", "home": "bbb"}))
        shutil.rmtree(config.STATE_DIR / 'snapshots', ignore_errors=True)
        config.PENDING_FILE.unlink(missing_ok=True)
        config.MANAGED_FILE.unlink(missing_ok=True)
        # fake pkexec: records its arguments; exits with the status in pkexec.rc (default 0)
        bin_dir = Path(tempfile.mkdtemp())
        self.pkexec_rec, self.pkexec_rc = bin_dir / "pkexec.txt", bin_dir / "pkexec.rc"
        fake = bin_dir / "pkexec"
        fake.write_text(f'#!/bin/sh\necho "$@" >> {self.pkexec_rec}\n[ -f {self.pkexec_rc}.$2 ] && exit $(cat {self.pkexec_rc}.$2)\n[ -f {self.pkexec_rc} ] && exit $(cat {self.pkexec_rc})\nexit 0\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        os.environ["NIXOS_UPDATER_HELPER"] = "/fake/nixos-updater-helper"
        self.addCleanup(os.environ.pop, "NIXOS_UPDATER_HELPER", None)
        os.environ["NIX_STORE_DIR"] = os.path.realpath(self.dir)   # tests can't write to /nix/store: the flake dir is the "store"
        self.addCleanup(os.environ.pop, "NIX_STORE_DIR", None)
        # fake notify-send: records its arguments, then behaves as if the notification was clicked
        self.notify_rec = bin_dir / "notify.txt"
        notify = bin_dir / "notify-send"
        notify.write_text(f'#!/bin/sh\necho "$@" > {self.notify_rec}\necho default\n')
        notify.chmod(notify.stat().st_mode | stat.S_IEXEC)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}:{old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)
        self.addCleanup(shutil.rmtree, bin_dir, True)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = config.Config(directory=str(self.dir))
        self.offered = 0
        self.eng = engine.Engine(self.cfg, lambda: None, self._offer)

    def snap(self):
        return config.snapshot_path(self.dir)

    def _offer(self):
        self.offered += 1

    def new_lock(self, nixpkgs="ccc"):
        (self.dir / "new.lock").write_text(lock({"nixpkgs": nixpkgs, "home": "bbb"}))

    def wait_for_step(self, key):
        for _ in range(100):
            if self.eng.s.steps.get(key) == "running":
                return
            time.sleep(0.05)
        self.fail(f"{key} never started")

    def run_job(self, job):
        self.eng.start(job)
        for _ in range(200):
            if not self.eng.s.running:
                return
            time.sleep(0.05)
        self.fail("job did not finish")


class Tests(Base):
    def test_first_run_snapshot_no_changes(self):
        self.assertTrue(self.snap().exists())
        self.assertEqual(self.eng.s.phase(), "uptodate")
        self.assertFalse(self.eng.s.rollback_available)

    def test_no_changes_skips_build(self):
        self.cfg.custom = {"update": "true", "build": "false"}
        self.run_job("check")
        self.assertEqual(self.eng.s.phase(), "uptodate")
        self.assertEqual(self.offered, 0)

    def test_build_failure_then_rollback(self):
        (self.dir / "new.lock").write_text(lock({"nixpkgs": "zzz", "home": "bbb"}))
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": "echo boom; exit 3"}
        self.run_job("check")
        s = self.eng.s
        self.assertEqual(s.phase(), "error")
        self.assertIn("exit status 3", s.error)
        self.assertEqual(s.steps["build"], "failed")
        self.assertTrue(s.rollback_available)
        self.run_job("rollback")
        self.assertEqual(s.phase(), "uptodate")

    def test_cancel_running(self):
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

    def test_a_build_identical_to_the_running_system_is_not_offered(self):
        self.new_lock()
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": BUILD}
        real = engine.CURRENT
        engine.CURRENT = self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x"   # what BUILD produces
        self.addCleanup(setattr, engine, "CURRENT", real)
        engine.CURRENT.mkdir()
        self.run_job("check")
        s = self.eng.s
        self.assertIsNone(s.error, s.log)
        self.assertFalse(s.built)
        self.assertEqual(self.offered, 0)
        self.assertIn("nothing to switch to", s.log[-1])

    def test_the_log_says_why_nothing_was_built(self):
        self.cfg.custom = {"update": "true", "build": "false"}
        self.run_job("check")
        self.assertIn("No flake input changed: nothing to build.", self.eng.s.log)

    def test_auto_build_off_stops_after_update(self):
        self.new_lock()
        self.cfg.auto_build = False
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": "false"}
        self.run_job("check")
        s = self.eng.s
        self.assertIsNone(s.error, s.log)
        self.assertEqual(s.phase(), "updates")
        self.assertNotIn("build", s.steps)
        self.assertEqual(self.offered, 0)

    def test_pending_build_survives_a_new_engine(self):
        self.new_lock()
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": "mkdir -p 0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x && ln -sfn $PWD/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x result"}
        self.run_job("check")
        self.assertEqual(self.eng.s.phase(), "ready")
        again = engine.Engine(self.cfg, lambda: None, self._offer)   # e.g. the window opened later
        self.assertEqual(again.s.phase(), "ready")
        self.assertEqual(again.s.new_generation, self.eng.s.new_generation)
        (self.dir / "flake.lock").write_text(lock({"nixpkgs": "other", "home": "bbb"}))   # lock moved on
        self.assertEqual(engine.Engine(self.cfg, lambda: None, self._offer).s.phase(), "updates")

    def test_check_does_not_rebuild_a_finished_build(self):
        self.new_lock()
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": "mkdir -p 0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x && ln -sfn $PWD/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x result"}
        self.run_job("check")
        self.cfg.custom["update"] = "true"
        self.cfg.custom["build"] = "false"      # would fail if it ran again
        self.run_job("check")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)
        self.assertEqual(self.eng.s.phase(), "ready")
        self.assertEqual(self.offered, 2)

    def test_second_run_is_refused_while_one_is_running(self):
        self.cfg.custom = {"build": "sleep 2"}
        self.eng.start("rebuild")
        time.sleep(0.4)
        other = engine.Engine(self.cfg, lambda: None, self._offer, headless=True)
        other.start("check")
        other.thread.join()
        self.assertTrue(other.busy)
        self.eng.cancel()
        self.eng.thread.join(5)

    def test_background_notifies_and_click_opens_ui(self):
        self.new_lock()
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": "mkdir -p 0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x && ln -sfn $PWD/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x result"}
        launched = []
        background.run(self.cfg, launch=lambda: launched.append(1))
        self.assertIn("Ready to switch", self.notify_rec.read_text())
        self.assertEqual(launched, [1])
        self.assertGreater(self.cfg.last_check, 0)

    def test_background_without_auto_build_asks_for_a_build(self):
        self.new_lock()
        self.cfg.auto_build = False
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": "false"}
        background.run(self.cfg, launch=lambda: None)
        self.assertIn("Flake updated", self.notify_rec.read_text())

    def test_background_up_to_date_is_silent(self):
        self.cfg.custom = {"update": "true"}
        background.run(self.cfg, launch=lambda: self.fail("should not open"))
        self.assertFalse(self.notify_rec.exists())

    def test_background_failure_is_reported(self):
        self.new_lock()
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": "exit 1"}
        background.run(self.cfg, launch=lambda: None)
        self.assertIn("Update failed", self.notify_rec.read_text())

    def test_module_settings_win_and_are_not_saved(self):
        config.MANAGED_FILE.write_text(json.dumps({"auto_build": False, "check_frequency": "daily", "bogus": 1}))
        config.CONFIG_FILE.unlink(missing_ok=True)
        c = config.Config.load()
        self.assertFalse(c.auto_build)
        self.assertEqual(c.check_frequency, "daily")
        self.assertEqual(c.managed_keys, {"auto_build", "check_frequency"})
        self.assertTrue(c.is_managed("auto_build"))
        self.assertFalse(c.is_managed("directory"))
        c.auto_build = True
        c.save()
        self.assertNotIn("auto_build", json.loads(config.CONFIG_FILE.read_text()))

    def test_switch_refused_when_files_changed_after_build(self):
        marker = self.dir / "ran"
        self.cfg.custom = {"build": "mkdir -p 0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x && ln -sfn $PWD/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x result"}
        self.run_job("rebuild")
        self.assertTrue(self.eng.s.built)
        (self.dir / "configuration.nix").write_text("changed after review")
        self.run_job("switch")
        self.assertIn("Rebuild first", self.eng.s.error)
        self.assertFalse(marker.exists())

    def test_config_save_merges_changes_from_other_processes(self):
        c1 = config.Config.load(); c1.save()
        c2 = config.Config.load()
        c2.last_check = 123.0; c2.save()          # e.g. the background check
        c1.auto_build = False; c1.save()                 # the window, which loaded earlier
        c3 = config.Config.load()
        self.assertEqual((c3.last_check, c3.auto_build), (123.0, False))
        c1.sync_times()
        self.assertEqual(c1.last_check, 123.0)

    def test_snapshots_are_per_directory(self):
        other = Path(tempfile.mkdtemp())
        (other / "flake.lock").write_text(lock({"nixpkgs": "zzz"}))
        eng2 = engine.Engine(config.Config(directory=str(other)), lambda: None, self._offer)
        self.assertNotEqual(config.snapshot_path(self.dir), config.snapshot_path(other))
        self.assertFalse(eng2.s.rollback_available)
        self.assertEqual(engine.read_lock(config.snapshot_path(other))["nixpkgs"], "zzz")
        self.assertEqual(engine.read_lock(self.snap())["nixpkgs"], "aaa")

    def test_config_roundtrip_and_defaults(self):
        self.cfg.custom = {"update": "x"}
        self.cfg.save()
        c = config.Config.load()
        self.assertEqual(c.command("update"), "x")
        self.assertEqual(c.command("build"), "")   # no built-in commands
        noon = datetime(2026, 11, 24, 12, 0)
        self.assertTrue(config.Config(check_frequency="monthly").check_due(noon))
        self.assertFalse(config.Config(check_frequency="monthly", auto_update=False).check_due(noon))
        self.assertFalse(config.Config(check_frequency="weekly", last_check=time.time()).check_due())

    def test_check_due_respects_time_of_day(self):
        day = datetime(2026, 11, 24)
        yesterday = (day - timedelta(days=1)).replace(hour=3).timestamp()
        cfg = config.Config(check_frequency="daily", check_time="13:00", last_check=yesterday)
        self.assertFalse(cfg.check_due(day.replace(hour=12, minute=59)))
        self.assertTrue(cfg.check_due(day.replace(hour=13)))
        self.assertTrue(cfg.check_due(day.replace(hour=22)))     # late is fine (laptop was off)
        cfg.last_check = day.replace(hour=13, minute=5).timestamp()
        self.assertFalse(cfg.check_due(day.replace(hour=22)))    # already ran today
        weekly = config.Config(check_frequency="weekly", check_time="03:00",
                               last_check=(day - timedelta(days=5)).timestamp())
        self.assertFalse(weekly.check_due(day.replace(hour=12)))
        weekly.last_check = (day - timedelta(days=7)).timestamp()
        self.assertTrue(weekly.check_due(day.replace(hour=12)))

    def test_bad_time_in_config_falls_back(self):
        config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_FILE.write_text(json.dumps({"check_time": "25:99"}))
        self.assertEqual(config.Config.load().check_time, "03:00")

    def test_blank_command_is_a_clear_error(self):
        self.run_job("rebuild")   # no commands configured
        s = self.eng.s
        self.assertEqual(s.phase(), "error")
        self.assertIn("No build command set", s.error)
        self.assertEqual(s.steps["build"], "failed")


class PolkitTests(Base):
    def pkexec_calls(self):
        return self.pkexec_rec.read_text().splitlines() if self.pkexec_rec.exists() else []

    def build(self):
        self.cfg.custom = {"build": BUILD}
        self.run_job("rebuild")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)

    def test_check_builds_offers_then_switch_goes_through_the_helper(self):
        (self.dir / "new.lock").write_text(lock({"nixpkgs": "ccc", "home": "bbb"}))
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": "echo '[3/10 built]'; " + BUILD}
        self.run_job("check")
        s = self.eng.s
        self.assertIsNone(s.error, s.log)
        self.assertEqual((s.phase(), self.offered, s.progress), ("ready", 1, (3, 10)))
        self.assertEqual(self.pkexec_calls(), [])   # nothing privileged yet
        self.run_job("switch")
        self.assertIsNone(s.error, s.log)
        system = os.path.realpath(self.dir / "result")
        self.assertEqual(self.pkexec_calls(), [f"/fake/nixos-updater-helper activate switch {system}"])
        self.assertEqual(s.phase(), "uptodate")

    def test_on_next_boot_uses_the_boot_mode(self):
        self.build()
        self.run_job("switch_boot")
        self.assertRegex(self.pkexec_calls()[0], r"activate boot .*0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x$")
        self.assertIn("Staged for the next boot.", self.eng.s.log)

    def test_switch_activates_exactly_the_reviewed_path(self):
        self.build()
        reviewed = os.path.realpath(self.dir / "result")
        os.makedirs(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-other")
        (self.dir / "result").unlink()
        (self.dir / "result").symlink_to(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-other")   # ./result swapped after review
        self.run_job("switch")
        self.assertIn("Rebuild first", self.eng.s.error)
        self.assertEqual(self.pkexec_calls(), [])
        self.assertNotEqual(reviewed, os.path.realpath(self.dir / "result"))

    def test_build_must_leave_a_system_in_result(self):
        self.cfg.custom = {"build": "mkdir -p result"}   # a plain directory, not a system link
        self.run_job("rebuild")
        self.assertIn("./result pointing at the built NixOS system", self.eng.s.error)
        self.assertFalse(self.eng.s.built)

    def test_dismissed_authentication_is_a_cancel_not_an_error(self):
        self.build()
        self.pkexec_rc.write_text("126")
        self.run_job("switch")
        s = self.eng.s
        self.assertIsNone(s.error)
        self.assertIn("Cancelled.", s.log)
        self.assertTrue(s.built)   # still waiting: you can try again
        self.assertEqual(s.steps["switch"], "idle")

    def test_denied_authentication_explains_the_agent(self):
        self.build()
        self.pkexec_rc.write_text("127")
        self.run_job("switch")
        self.assertIn("authentication agent", self.eng.s.error)
        self.assertTrue(self.eng.s.built)

    def test_failed_switch_keeps_the_build_and_the_baseline(self):
        self.build()
        self.pkexec_rc.write_text("1")
        self.run_job("switch")
        self.assertIn("exit status 1", self.eng.s.error)
        self.assertTrue(self.eng.s.built)

    def test_headless_never_asks_for_authentication(self):
        eng = engine.Engine(self.cfg, lambda: None, self._offer, headless=True)
        self.build()
        eng.refresh(); eng._load_pending()
        eng.start("switch")
        eng.thread.join()
        self.assertIn("polkit helper", eng.s.error)
        self.assertEqual(self.pkexec_calls(), [])

    def test_missing_helper_is_explained(self):
        self.build()
        del os.environ["NIXOS_UPDATER_HELPER"]
        self.run_job("switch")
        self.assertIn("polkit helper", self.eng.s.error)

    def test_user_commands_have_no_sudo(self):
        self.cfg.custom = {"update": "sudo true; echo after"}
        self.run_job("check")
        self.assertIn("sudo is not available", "\n".join(self.eng.s.log))

    def test_cancel_is_ignored_while_switching(self):
        self.build()
        slow = self.pkexec_rec.parent / "pkexec"
        slow.write_text("#!/bin/sh\nsleep 1\ntouch " + str(self.dir / "switched") + "\n")
        self.eng.start("switch")
        self.wait_for_step("switch")
        self.eng.cancel()
        for _ in range(100):
            if not self.eng.s.running:
                break
            time.sleep(0.05)
        self.assertTrue((self.dir / "switched").exists())
        self.assertNotIn("Cancelled.", self.eng.s.log)


class ReviewTwoTests(Base):
    def test_missing_directory_is_an_error_not_silence(self):
        self.cfg.directory = str(self.dir / "nope")
        self.cfg.custom = {"update": "true"}
        self.run_job("check")
        self.assertIn("doesn't exist", self.eng.s.error)
        self.assertEqual(self.eng.s.phase(), "error")

    def test_unexpected_exception_becomes_an_error(self):
        self.cfg.custom = {"update": "true"}
        self.eng._step = lambda *a, **k: 1 / 0
        self.run_job("check")
        self.assertIn("Unexpected error", self.eng.s.error)
        self.assertIsNone(self.eng.s.running)

    def test_files_changed_during_build_are_rejected(self):
        self.cfg.custom = {"build": "echo x > added.nix; mkdir -p 0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x && ln -sfn $PWD/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x result"}
        self.run_job("rebuild")
        self.assertIn("changed during the build", self.eng.s.error)
        self.assertFalse(self.eng.s.built)

    def test_after_switch_failure_still_clears_the_pending_build(self):
        self.cfg.custom = {"build": "mkdir -p 0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x && ln -sfn $PWD/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x result"}
        self.run_job("rebuild")
        self.run_job("switch")
        self.assertFalse(config.PENDING_FILE.exists())

    def test_config_values_of_the_wrong_type_fall_back(self):
        config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_FILE.write_text(json.dumps({"check_frequency": "hourly", "check_time": "x", "auto_build": "yes",
                                                  "custom": {"update": 5}, "directory": 3}))
        c = config.Config.load()
        self.assertEqual((c.check_frequency, c.check_time, c.auto_build, c.custom), ("weekly", "03:00", True, {}))
        self.assertIsInstance(c.directory, str)

    def test_dependency_only_change_is_an_update(self):
        data = json.loads((self.dir / "flake.lock").read_text())
        data["nodes"]["deep"] = {"locked": {"rev": "1"}}
        (self.dir / "flake.lock").write_text(json.dumps(data))
        self.eng.refresh()   # snapshot was taken earlier without "deep"
        self.assertEqual(self.eng.s.phase(), "updates")

    def test_plain_nix_progress_lines(self):
        self.cfg.custom = {"build": "echo 'these 3 derivations will be built:'; echo \"building '/nix/store/a.drv'...\"; "
                                    "echo \"building '/nix/store/b.drv'...\"; mkdir -p 0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x && ln -sfn $PWD/0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x result"}
        self.run_job("rebuild")
        self.assertEqual(self.eng.s.progress, (2, 3))

    def test_background_without_update_command_does_nothing(self):
        self.cfg.last_check = 0
        background.run(self.cfg, launch=lambda: self.fail("should not launch"))
        self.assertEqual(self.cfg.last_check, 0)
        self.assertFalse(self.notify_rec.exists())


class ScheduleTests(unittest.TestCase):
    def due(self, last, now, freq="daily"):
        c = config.Config(check_frequency=freq, check_time="06:00", last_check=last.timestamp() if last else 0)
        return c.check_due(now)

    def test_a_manual_check_before_check_time_does_not_use_up_todays_scheduled_one(self):
        now = datetime(2026, 12, 2, 6, 0, 30)
        self.assertTrue(self.due(datetime(2026, 12, 2, 0, 3), now))        # the case from the field
        self.assertFalse(self.due(datetime(2026, 12, 2, 6, 0, 10), now))   # already ran at 06:00
        self.assertFalse(self.due(datetime(2026, 12, 2, 8, 0), datetime(2026, 12, 2, 9, 0)))
        self.assertTrue(self.due(datetime(2026, 12, 1, 8, 0), now))        # yesterday's check
        self.assertFalse(self.due(None, datetime(2026, 12, 2, 5, 59)))     # not yet
        self.assertTrue(self.due(None, datetime(2026, 12, 2, 5, 59) + timedelta(minutes=2)))

    def test_weekly_and_monthly_still_wait_their_period(self):
        mon = datetime(2026, 11, 30, 6, 5)
        self.assertFalse(self.due(mon, datetime(2026, 12, 6, 12, 0), "weekly"))
        self.assertTrue(self.due(mon, datetime(2026, 12, 7, 6, 30), "weekly"))
        self.assertFalse(self.due(mon, datetime(2026, 12, 20, 7, 0), "monthly"))
        self.assertTrue(self.due(mon, datetime(2026, 12, 30, 7, 0), "monthly"))


class ReviewThreeTests(Base):
    def pkexec_calls(self):
        return self.pkexec_rec.read_text().splitlines() if self.pkexec_rec.exists() else []

    def build(self):
        self.cfg.custom = {"build": BUILD}
        self.run_job("rebuild")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)

    # -- 1. a failed build is a failed build
    def test_pipeline_failure_fails_the_build_even_with_an_old_result(self):
        os.makedirs(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-old")
        (self.dir / "result").symlink_to(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-old")
        self.cfg.custom = {"build": "echo 'error: build failed'; false | cat"}   # like `nixos-rebuild build |& nom`
        self.run_job("rebuild")
        self.assertIn("exit status 1", self.eng.s.error)
        self.assertFalse(self.eng.s.built)

    def test_build_that_makes_nothing_fails_instead_of_reusing_the_old_result(self):
        os.makedirs(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-old")
        (self.dir / "result").symlink_to(self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-old")
        self.cfg.custom = {"build": "true"}
        self.run_job("rebuild")
        self.assertIn("./result pointing at the built NixOS system", self.eng.s.error)
        self.assertFalse((self.dir / "result").is_symlink())

    def test_engine_and_helper_agree_on_what_a_system_path_is(self):
        import importlib.machinery, importlib.util
        path = Path(__file__).resolve().parent.parent / "helper" / "nixos-updater-helper"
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

    def test_switch_is_refused_if_the_flake_changed_after_the_check(self):
        self.build()
        (self.dir / "late.nix").write_text("edited after the build")
        self.run_job("switch")
        self.assertIn("configuration changed", self.eng.s.error)
        self.assertEqual(self.pkexec_calls(), [])

    def test_settings_of_older_versions_are_dropped_from_the_saved_file(self):
        config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_FILE.write_text(json.dumps({"gc_days": 7, "auto_build": False,
                                                  "custom": {"update": "u", "switch": "sudo nixos-rebuild switch"}}))
        c = config.Config.load()
        self.assertEqual(c.custom, {"update": "u"})
        c.save()
        saved = json.loads(config.CONFIG_FILE.read_text())
        self.assertNotIn("gc_days", saved)
        self.assertEqual(saved["custom"], {"update": "u"})
        self.assertIs(saved["auto_build"], False)

    # -- 3. no wedge on a filesystem error
    def test_run_lock_failure_is_an_error_and_the_engine_recovers(self):
        real = self.eng._acquire_run_lock
        self.eng._acquire_run_lock = lambda: (_ for _ in ()).throw(OSError(37, "No locks available"))
        self.run_job("rebuild")
        self.assertIsNone(self.eng.s.running)
        self.assertIn("Unexpected error", self.eng.s.error)
        self.eng._acquire_run_lock = real
        self.cfg.custom = {"build": BUILD}
        self.run_job("rebuild")
        self.assertIsNone(self.eng.s.error)

    # -- 4. a stale saved build is dropped once, not re-hashed forever
    def test_stale_pending_build_is_deleted_once(self):
        self.build()
        (self.dir / "edited.nix").write_text("changed after the build")
        calls = []
        real = engine.Engine._source_hash
        engine.Engine._source_hash = lambda self_: calls.append(1) or real(self_)
        self.addCleanup(setattr, engine.Engine, "_source_hash", real)
        window = engine.Engine(self.cfg, lambda: None, self._offer)
        self.assertFalse(config.PENDING_FILE.exists())
        calls.clear()
        for _ in range(20):
            window._load_pending()
        self.assertEqual(calls, [])   # no hashing at all once it is gone

    def test_stale_build_of_another_directory_is_left_alone(self):
        self.build()
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        (other / "flake.lock").write_text(lock({"nixpkgs": "zzz"}))
        engine.Engine(config.Config(directory=str(other)), lambda: None, self._offer)
        self.assertTrue(config.PENDING_FILE.exists())

    # -- 5. fingerprint
    def test_fingerprint_sees_directory_symlinks_and_nested_result_files(self):
        (self.dir / "laptop").mkdir(); (self.dir / "desktop").mkdir()
        (self.dir / "current").symlink_to("laptop")
        (self.dir / "modules").mkdir()
        (self.dir / "modules" / "result-handler.nix").write_text("a")
        before = self.eng._source_hash()
        (self.dir / "current").unlink(); (self.dir / "current").symlink_to("desktop")
        after_link = self.eng._source_hash()
        self.assertNotEqual(before, after_link)
        (self.dir / "modules" / "result-handler.nix").write_text("b")
        self.assertNotEqual(after_link, self.eng._source_hash())

    def test_fingerprint_ignores_top_level_build_links_and_swap_files(self):
        before = self.eng._source_hash()
        (self.dir / "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x").mkdir()
        (self.dir / "result").symlink_to("0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x")
        (self.dir / "result-doc").symlink_to("0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x")
        (self.dir / ".flake.nix.swp").write_text("vim")
        (self.dir / "flake.nix~").write_text("backup")
        self.assertEqual(before, self.eng._source_hash())

    # -- 6. directory validation
    def test_directory_must_be_absolute_and_nonempty(self):
        self.assertIsNone(config.normalise_directory(""))
        self.assertIsNone(config.normalise_directory("  "))
        self.assertIsNone(config.normalise_directory("relative/dir"))
        self.assertEqual(config.normalise_directory("~/nixos-config"), os.path.expanduser("~/nixos-config"))
        self.assertEqual(config.normalise_directory("/etc/nixos/../nixos/"), "/etc/nixos")

    def test_empty_directory_in_the_config_file_falls_back_to_the_default(self):
        config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_FILE.write_text(json.dumps({"directory": ""}))
        self.assertEqual(config.Config.load().directory, config.Config().directory)

    def test_job_in_an_empty_directory_does_nothing(self):
        self.cfg.directory = ""
        self.cfg.custom = {"update": "touch should-not-exist"}
        self.run_job("check")
        self.assertIn("doesn't exist", self.eng.s.error)
        self.assertFalse(Path("should-not-exist").exists())

    # -- 8. smaller items
    def test_next_generation_is_highest_plus_one(self):
        profiles = self.dir / "profiles"
        profiles.mkdir()
        for n in (5, 41):
            (profiles / f"system-{n}-link").symlink_to("/nowhere")
        (profiles / "system").symlink_to("system-5-link")   # booted into an old one
        old = engine.SYSTEM_PROFILE
        engine.SYSTEM_PROFILE = profiles / "system"
        self.addCleanup(setattr, engine, "SYSTEM_PROFILE", old)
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
        old = engine.CURRENT, engine.BOOTED
        self.addCleanup(lambda: setattr(engine, "CURRENT", old[0]) or setattr(engine, "BOOTED", old[1]))
        engine.BOOTED, engine.CURRENT = system("booted", "initrd-a"), system("current", "initrd-a")
        self.eng.refresh(force=True)
        self.assertFalse(self.eng.s.restart)
        engine.CURRENT = system("current2", "initrd-b")
        self.eng.refresh(force=True)
        self.assertTrue(self.eng.s.restart)

    def test_units_failed_exit_code_still_counts_as_a_switch(self):
        self.build()
        Path(str(self.pkexec_rc) + ".activate").write_text("4")
        self.run_job("switch")
        s = self.eng.s
        self.assertIsNone(s.error)
        self.assertTrue(any("some units failed" in line for line in s.log))
        self.assertFalse(s.built)

    def test_unknown_job_is_refused(self):
        self.run_job("nonsense")
        self.assertIn("Unknown job", self.eng.s.error)
        r = subprocess.run([sys.executable, "-P", "-m", "nixos_updater", "--run", "nonsense"], capture_output=True,
                           env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})
        self.assertEqual(r.returncode, 2)

    def test_refresh_survives_an_unwritable_snapshot_directory(self):
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        (other / "flake.lock").write_text(lock({"nixpkgs": "zzz"}))
        real = engine.shutil.copy
        engine.shutil.copy = lambda *a, **k: (_ for _ in ()).throw(PermissionError("read-only"))
        self.addCleanup(setattr, engine.shutil, "copy", real)
        eng = engine.Engine(config.Config(directory=str(other)), lambda: None, self._offer)
        self.assertEqual([i.name for i in eng.s.inputs], ["nixpkgs"])

    # -- rollback is done by the app
    def update_then(self, *jobs):
        self.new_lock("new")
        self.cfg.custom = {"update": "cp new.lock flake.lock", "build": BUILD}
        for job in jobs:
            self.run_job(job)

    def test_an_update_backs_up_flake_lock_and_rollback_restores_it(self):
        original = (self.dir / "flake.lock").read_text()
        self.assertFalse(self.eng.s.rollback_available)   # nothing to go back to yet
        self.update_then("check")
        self.assertEqual(config.backup_path(self.dir).read_text(), original)
        self.assertTrue(self.eng.s.rollback_available)
        self.run_job("rollback")
        s = self.eng.s
        self.assertIsNone(s.error)
        self.assertEqual((self.dir / "flake.lock").read_text(), original)
        self.assertEqual(s.steps["rollback"], "done")
        self.assertIn("flake.lock restored.", s.log)
        self.assertFalse(s.rollback_available)   # lock == backup again

    def test_rollback_still_works_after_switching_to_the_update(self):
        original = (self.dir / "flake.lock").read_text()
        self.update_then("check")
        self.run_job("switch")
        self.assertIsNone(self.eng.s.error)
        self.assertTrue(self.eng.s.rollback_available)   # the switch didn't touch the backup
        self.run_job("rollback")
        self.assertEqual((self.dir / "flake.lock").read_text(), original)

    def test_an_update_that_changes_nothing_keeps_the_earlier_backup(self):
        original = (self.dir / "flake.lock").read_text()
        self.update_then("check")
        self.cfg.custom["update"] = "true"
        self.run_job("check")
        self.assertEqual(config.backup_path(self.dir).read_text(), original)
        self.assertTrue(self.eng.s.rollback_available)

    def test_a_failed_update_that_changed_the_lock_is_still_backed_up(self):
        original = (self.dir / "flake.lock").read_text()
        self.new_lock("half")
        self.cfg.custom = {"update": "cp new.lock flake.lock; exit 1"}
        self.run_job("check")
        self.assertEqual(config.backup_path(self.dir).read_text(), original)
        self.assertTrue(self.eng.s.rollback_available)

    def test_rollback_without_a_backup_says_so(self):
        self.run_job("rollback")
        self.assertIn("no backup", self.eng.s.error)

    # -- log cap
    def test_log_is_capped_in_memory(self):
        self.cfg.custom = {"build": "seq 1 12000; " + BUILD}
        self.run_job("rebuild")
        s = self.eng.s
        self.assertLessEqual(len(s.log), engine.LOG_LIMIT * 1.25 + 10)
        self.assertGreater(s.log_dropped, 5000)
        self.assertIn("12000", s.log)
        self.assertGreaterEqual(len(s.log) + s.log_dropped, 12000)


if __name__ == "__main__":
    unittest.main()
