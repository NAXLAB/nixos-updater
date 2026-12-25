"""What the window shows and decides, without GTK: python -m unittest discover tests"""
import os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

import support  # sets the XDG_* directories before nixos_updater is imported
from nixos_updater import config, engine, status, viewmodel  # noqa: E402

assert support.TMP


class ViewModelTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / "flake.lock").write_text("{}")
        self.cfg = config.Config(directory=str(self.dir), custom={"update": "nix flake update"})
        self.s = engine.State(generation=12, kernel="6.12.1")

    def test_log_colours(self):
        self.assertEqual(viewmodel.log_colour("Build finished. Nothing has been activated yet."), "green")
        self.assertEqual(viewmodel.log_colour("Switch complete."), "green")
        self.assertEqual(viewmodel.log_colour("error: build of X failed"), "red")
        self.assertEqual(viewmodel.log_colour("Error: nope"), "red")
        self.assertIsNone(viewmodel.log_colour("building '/nix/store/x.drv'..."))

    def test_clock_shows_time_today_and_date_otherwise(self):
        now = time.time()
        self.assertRegex(viewmodel.clock(now), r"^\d\d:\d\d$")
        self.assertRegex(viewmodel.clock(now - 3 * 86400), r"^[A-Z][a-z]{2} \d\d$")

    def test_updated_at_follows_flake_lock(self):
        stamp = time.mktime((2026, 11, 8, 6, 5, 0, 0, 0, -1))
        os.utime(self.dir / "flake.lock", (stamp, stamp))
        self.assertEqual(viewmodel.updated_at(self.dir), " · Updated Nov 8, 06:05")
        self.assertEqual(viewmodel.updated_at(self.dir / "missing"), "")

    def test_build_progress_wording(self):
        self.assertEqual(viewmodel.build_progress(None), "Starting build…")
        self.assertEqual(viewmodel.build_progress((4, 0)), "Building · 4 derivations started")
        self.assertEqual(viewmodel.build_progress((4, 9)), "Building · 4 of 9 derivations")

    def test_subtitles(self):
        s, cfg = self.s, self.cfg
        s.running, s.progress = "build", (2, 5)
        self.assertEqual(viewmodel.subtitle(s, "running", cfg), "Building · 2 of 5 derivations")
        s.running = "update"
        self.assertEqual(viewmodel.subtitle(s, "running", cfg), "Running nix flake update")
        s.running, s.error = None, "boom"
        self.assertEqual(viewmodel.subtitle(s, "error", cfg), "boom")
        s.inputs = [engine.FlakeInput("a", "1", "2"), engine.FlakeInput("b", "1", "1")]
        self.assertTrue(viewmodel.subtitle(s, "updates", cfg).startswith("1 input updated · Generation 12 · Linux 6.12.1"))
        s.inputs, s.deps_changed = [], True
        self.assertTrue(viewmodel.subtitle(s, "updates", cfg).startswith("Dependencies updated"))
        s.new_generation, s.new_kernel = 13, "6.12.2"
        self.assertEqual(viewmodel.subtitle(s, "ready", cfg), "Generation 13 is built and waiting · Linux 6.12.2")
        s.new_kernel = "?"
        self.assertEqual(viewmodel.subtitle(s, "ready", cfg), "Generation 13 is built and waiting")
        self.assertIn("Restart to apply", viewmodel.subtitle(s, "restart", cfg))
        cfg.last_check = time.time()
        self.assertRegex(viewmodel.subtitle(s, "uptodate", cfg), r"Generation 12 · Linux 6\.12\.1 · Updated .* · Checked \d\d:\d\d")


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config.Config(directory=tempfile.mkdtemp(), custom={"update": "nix flake update"})
        self.addCleanup(shutil.rmtree, self.cfg.directory, True)
        self.s = engine.State(generation=12, kernel="6.12.1")

    def waiting(self):
        self.s.set_build({"generation": 13, "kernel": "6.12.2", "packages": [4, 1, 0], "seconds": 60})

    def test_up_to_date_allows_everything_but_review_and_cancel(self):
        v = viewmodel.view(self.s, None, self.cfg)
        self.assertEqual((v.phase, v.title, v.tone), ("uptodate", "Up to Date", "green"))
        self.assertEqual((v.can_start, v.can_review, v.can_cancel, v.can_roll_back), (True, False, False, False))

    def test_roll_back_needs_something_to_go_back_to(self):
        self.s.rollback_available = True
        self.assertTrue(viewmodel.view(self.s, None, self.cfg).can_roll_back)

    def test_running_locks_the_buttons_and_cancel_depends_on_the_step(self):
        self.s.rollback_available = True
        for step, cancel, progress in (("update", True, False), ("build", True, True), ("switch", False, False),
                                       ("rollback", False, False), ("starting", True, False)):
            self.s.running = step
            v = viewmodel.view(self.s, None, self.cfg)
            self.assertEqual((v.phase, v.can_start, v.can_roll_back, v.can_cancel, v.show_progress),
                             ("running", False, False, cancel, progress), step)

    def test_a_waiting_build_can_be_reviewed(self):
        self.waiting()
        v = viewmodel.view(self.s, "ok", self.cfg)
        self.assertEqual((v.phase, v.title, v.can_review), ("ready", "Ready to Switch", True))
        self.assertEqual(viewmodel.view(self.s, "checking", self.cfg).phase, "ready")

    def test_a_build_whose_folder_changed_needs_a_rebuild_and_cannot_be_reviewed(self):
        self.waiting()
        v = viewmodel.view(self.s, "changed", self.cfg)
        self.assertEqual((v.phase, v.title, v.can_review, v.can_start), ("stale", "Rebuild Needed", False, True))
        self.assertIn("Rebuild before switching", v.subtitle)

    def test_an_error_wins_over_a_waiting_build_only_while_it_is_the_latest_job(self):
        self.waiting()
        self.s.error = "boom"
        self.assertEqual(viewmodel.view(self.s, "ok", self.cfg).phase, "error")
        self.s.error = None
        self.assertEqual(viewmodel.view(self.s, "ok", self.cfg).phase, "ready")


class DialogTests(unittest.TestCase):
    def setUp(self):
        self.s = engine.State(generation=12, kernel="6.12.1")

    def waiting(self, kernel="6.12.2"):
        self.s.set_build({"generation": 13, "kernel": kernel, "packages": [4, 1, 0], "seconds": 60})

    def test_a_ready_build_gets_the_switch_dialog_with_not_now_as_the_default(self):
        self.waiting()
        d = viewmodel.confirmation(self.s, "ok")
        self.assertEqual((d.kind, d.title, d.default), ("switch", "Switch to generation 13?", "later"))
        self.assertEqual([r for r, _ in d.responses], ["later", "boot", "now"])
        self.assertEqual(d.jobs, {"now": "switch", "boot": "switch_boot"})
        self.assertIn("Generation 12 → 13", d.body)
        self.assertIn("Kernel 6.12.1 → 6.12.2", d.body)
        self.assertIn("Packages: 4 changed · 1 added · 0 removed", d.body)
        self.assertIn("reboot after switching", d.body)

    def test_no_reboot_note_when_the_kernel_is_the_same(self):
        self.waiting(kernel="6.12.1")
        self.assertNotIn("reboot", viewmodel.confirmation(self.s, "ok").body)

    def test_updates_without_a_build_get_the_rebuild_dialog_with_not_now_as_the_default(self):
        self.s.inputs = [engine.FlakeInput("a", "1", "2"), engine.FlakeInput("b", "1", "2")]
        d = viewmodel.confirmation(self.s, None)
        self.assertEqual((d.kind, d.title, d.default), ("build", "Rebuild & Switch?", "later"))
        self.assertIn("2 flake inputs changed", d.body)
        self.assertEqual(d.jobs, {"build": "rebuild_switch"})

    def test_a_stale_build_gets_the_rebuild_dialog(self):
        self.waiting()
        d = viewmodel.confirmation(self.s, "changed")
        self.assertEqual(d.kind, "build")
        self.assertIn("changed since the last build", d.body)

    def test_nothing_to_confirm_means_no_dialog(self):
        self.assertIsNone(viewmodel.confirmation(self.s, None))
        self.s.running = "build"
        self.assertIsNone(viewmodel.confirmation(self.s, None))

    def test_never_a_second_dialog_while_one_is_open(self):
        self.waiting()
        self.assertIsNone(viewmodel.confirmation(self.s, "ok", open_dialog=object()))


class RunnerAliveTests(unittest.TestCase):
    def test_only_a_real_job_process_counts(self):
        self.assertFalse(status.runner_alive(None))
        self.assertFalse(status.runner_alive(2 ** 22 + 12345))  # no such process
        self.assertFalse(status.runner_alive(os.getpid()))      # alive, but not a job process
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        self.assertFalse(status.runner_alive(other.pid))        # a recycled pid: alive, but not ours
        for flag in ("--run", "--scheduled"):
            look_alike = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "nixos_updater", flag])
            self.addCleanup(lambda p=look_alike: (p.kill(), p.wait()))
            time.sleep(0.2)
            self.assertTrue(status.runner_alive(look_alike.pid), flag)


if __name__ == "__main__":
    unittest.main()
