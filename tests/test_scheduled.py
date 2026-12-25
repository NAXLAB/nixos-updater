"""Jobs that finish with nobody watching: the scheduled run, the runner's follow-up, and notifications."""
import os, subprocess, sys, unittest
from types import SimpleNamespace

from support import Base, BUILD, ROOT, UPDATE, background, config, runner, status


class ScheduledRun(Base):
    def run_scheduled(self):
        return runner.main(self.cfg, "check", "s1", scheduled=True)

    def test_it_notifies_and_only_a_click_opens_the_window(self):
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_scheduled()
        self.assertIn("Ready to switch", self.notify_rec.read_text())
        self.assertEqual(self.opened, [1])   # the fake notify-send "clicks" at once
        self.assertGreater(self.cfg.last_check, 0)

    def test_without_a_click_the_window_never_opens(self):
        self.notify_rec.with_name("notify-send").write_text("#!/bin/sh\nexit 0\n")   # shown, never clicked
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_scheduled()
        self.assertEqual(self.opened, [])

    def test_it_does_not_open_the_window_even_if_it_is_closed_and_a_build_is_ready(self):
        self.patch(runner, "announce", lambda title, body: None)   # no notification at all
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_scheduled()
        self.assertEqual(self.opened, [])

    def test_without_auto_build_it_asks_for_a_build(self):
        self.new_lock()
        self.cfg.auto_build = False
        self.cfg.custom = {"update": UPDATE, "build": "false"}
        self.run_scheduled()
        self.assertIn("Flake updated", self.notify_rec.read_text())

    def test_up_to_date_is_silent(self):
        self.cfg.custom = {"update": "true"}
        self.run_scheduled()
        self.assertFalse(self.notify_rec.exists())
        self.assertEqual(self.opened, [])

    def test_a_failure_is_reported_and_uses_up_the_period(self):
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": "exit 1"}
        self.run_scheduled()
        self.assertIn("Update failed", self.notify_rec.read_text())
        self.assertGreater(self.cfg.last_check, 0)

    def test_it_writes_the_same_status_file_as_any_job(self):
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_scheduled()
        d = status.read()
        self.assertEqual((d["job"], d["finished"], d["error"]), ("check", True, None))
        self.assertIsNotNone(d["build"])

    def test_a_busy_run_lock_means_try_again_later_quietly(self):
        lock = status.take_run_lock()
        self.addCleanup(lock.close)
        self.cfg.custom = {"update": "true"}
        self.assertEqual(self.run_scheduled(), 0)
        self.assertEqual(self.cfg.last_check, 0)
        self.assertFalse(self.notify_rec.exists())
        self.assertIsNone(status.read())   # a refused job never touches the file

    def test_nothing_runs_until_an_update_command_is_set(self):
        self.cfg.check_time = "00:00"
        self.cfg.save()
        r = subprocess.run([sys.executable, "-P", "-m", "nixos_updater", "--scheduled"], capture_output=True,
                           env={**os.environ, "PYTHONPATH": ROOT})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(status.read())
        self.assertFalse(self.notify_rec.exists())


class WindowStartedJobWithNobodyWatching(Base):
    def run_runner(self, job):
        return runner.main(self.cfg, job, "t1")

    def test_a_finished_build_opens_the_window_on_the_confirm_dialog(self):
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_runner("check")
        d = status.read()
        self.assertTrue(d["finished"] and d["build"] and d["offer"])
        self.assertIn("Build finished. Nothing has been activated yet.", status.LOG_FILE.read_text())
        self.assertEqual(self.opened, [1])

    def test_an_open_window_shows_the_dialog_itself(self):
        self.open_window()
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_runner("check")
        self.assertEqual(self.opened, [])

    def test_an_update_without_a_build_opens_the_window_on_the_rebuild_dialog(self):
        self.new_lock()
        self.cfg.auto_build = False
        self.cfg.custom = {"update": UPDATE, "build": "false"}
        self.run_runner("check")
        self.assertEqual(self.opened, [1])

    def test_a_finished_switch_is_only_a_notification(self):
        self.cfg.custom = {"build": BUILD}
        self.run_runner("rebuild")
        self.opened.clear()
        self.run_runner("switch")
        self.assertIn("Switch complete", self.notify_rec.read_text())
        self.assertEqual(self.opened, [])

    def test_a_failure_notifies_and_the_click_opens_the_window(self):
        self.cfg.custom = {"build": "exit 2"}
        self.run_runner("rebuild")
        self.assertIn("Update failed", self.notify_rec.read_text())
        self.assertEqual(self.opened, [1])

    def test_nothing_new_is_quiet(self):
        self.cfg.custom = {"update": "true"}
        self.run_runner("check")
        self.assertEqual(self.opened, [])
        self.assertFalse(self.notify_rec.exists())


class Notifications(Base):
    def test_announce_hands_the_wait_to_a_detached_waiter_and_returns(self):
        calls = []
        self.patch(background, "detached_popen", lambda argv, **kw: calls.append(argv))
        background.announce("Ready to switch", "-dash and spaces")
        self.assertEqual(calls, [["-m", "nixos_updater", "--notify-wait", "--title=Ready to switch",
                                  "--body=-dash and spaces"]])
        self.assertFalse(self.notify_rec.exists())   # nothing was shown or waited for here

    def test_a_clickable_notification_waits_without_a_time_limit_and_stays(self):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"], seen["timeout"] = argv, kw.get("timeout", "missing")
            return SimpleNamespace(returncode=0, stdout="default\n")
        self.patch(background.subprocess, "run", fake_run)
        self.assertTrue(background.notify("Ready to switch", "body"))
        self.assertIsNone(seen["timeout"])
        self.assertIn("--wait", seen["argv"])
        self.assertIn("--expire-time=0", seen["argv"])

    def test_a_newer_waiter_replaces_the_one_still_waiting(self):
        old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "nixos_updater", "--notify-wait"],
                               start_new_session=True)
        self.addCleanup(lambda: (old.kill(), old.wait()))
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        (config.STATE_DIR / "notify-waiter.pid").write_text(str(old.pid))
        background.wait_for_click("t", "b")
        self.assertIsNotNone(old.wait(5))   # terminated
        self.assertEqual((config.STATE_DIR / "notify-waiter.pid").read_text(), str(os.getpid()))

    def test_something_else_with_a_recorded_pid_is_left_alone(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(lambda: (other.kill(), other.wait()))
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        (config.STATE_DIR / "notify-waiter.pid").write_text(str(other.pid))
        background.wait_for_click("t", "b")
        self.assertIsNone(other.poll())


if __name__ == "__main__":
    unittest.main()
