"""The window's wording, without GTK: python -m unittest discover tests"""
import os, shutil, sys, tempfile, time, unittest
from pathlib import Path


sys.path.insert(0, os.path.dirname(__file__))
import test_engine  # noqa: E402  (sets the XDG_* env vars before nixos_updater is imported)

assert test_engine.TMP
from nixos_updater import config, engine, runstate, viewmodel  # noqa: E402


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
        s.running = "gc"
        self.assertEqual(viewmodel.subtitle(s, "running", cfg), "Collecting garbage")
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


class RunnerAliveTests(unittest.TestCase):
    def test_only_a_real_runner_counts(self):
        import subprocess
        self.assertTrue(runstate.runner_alive(os.getpid()))      # the window's own placeholder
        self.assertFalse(runstate.runner_alive(None))
        self.assertFalse(runstate.runner_alive(2 ** 22 + 12345))  # no such process
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        self.assertFalse(runstate.runner_alive(other.pid))       # a recycled pid: alive, but not ours
        look_alike = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "nixos_updater", "--run"])
        self.addCleanup(lambda: (look_alike.kill(), look_alike.wait()))
        time.sleep(0.2)
        self.assertTrue(runstate.runner_alive(look_alike.pid))


if __name__ == "__main__":
    unittest.main()
