"""What the window sees: it only reads status.json, starts runners, and cancels them."""
import os, signal, subprocess, sys, time, unittest
from unittest import mock

from support import Base, BUILD, ROOT, UPDATE, engine, runner, status, wait_for
from nixos_updater import remote, viewmodel
from nixos_updater.remote import Remote


class RemoteBase(Base):
    def setUp(self):
        super().setUp()
        self._pythonpath = os.environ.get("PYTHONPATH")
        os.environ["PYTHONPATH"] = ROOT   # for the runner subprocesses started by Remote
        self.addCleanup(self.restore_pythonpath)
        self.sigterm = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, self.sigterm)
        self.procs = []   # every runner a Remote started: reaped at the end of the test
        real_popen = remote.detached_popen
        self.patch(remote, "detached_popen", lambda *a, **kw: self.procs.append(real_popen(*a, **kw)) or self.procs[-1])
        self.addCleanup(lambda: [(p.kill(), p.wait()) for p in self.procs])

    def restore_pythonpath(self):
        if self._pythonpath is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = self._pythonpath

    def window(self):
        """A window opening now: it reads the file and checks the waiting build's folder once."""
        self.cfg.save()   # runner processes read the config from disk
        r = Remote(self.cfg)
        self.settled(r)
        return r

    def settled(self, r):
        self.assertTrue(wait_for(lambda: r.folder != "checking"), "folder check never finished")
        r.poll()

    def finish(self, r):
        job_id = r._launched[1]
        done = lambda: (status.read() or {}).get("job_id") == job_id and status.read().get("finished")  # noqa: E731
        self.assertTrue(wait_for(lambda: (r.poll() or True) and done()), "runner did not finish")
        r.poll()

    def run_runner(self, job, scheduled=False):
        return runner.main(self.cfg, job, "t1", scheduled=scheduled)


class FreshWindow(RemoteBase):
    def test_an_old_error_does_not_hide_a_newer_successful_build(self):
        self.cfg.custom = {"build": "exit 2"}
        self.run_runner("rebuild")                       # a window-started job fails
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_runner("check", scheduled=True)         # a later scheduled run builds fine
        r = self.window()
        self.assertIsNone(r.s.error)
        self.assertEqual(r.s.phase(), "ready")

    def test_a_background_failure_reaches_the_window(self):
        self.cfg.custom = {"update": "echo nope; exit 1"}
        self.run_runner("check", scheduled=True)
        r = self.window()
        self.assertIn("exit status 1", r.s.error)
        self.assertIn("nope", r.s.log)

    def test_the_summary_is_the_build_that_switch_will_activate(self):
        gens = iter(range(7, 100))
        with mock.patch.object(engine, "next_generation", lambda: next(gens)):
            self.cfg.custom = {"build": BUILD}
            self.run_runner("rebuild")                   # build A: generation 7
            self.new_lock("ddd")
            self.cfg.custom = {"update": UPDATE, "build": BUILD}
            self.run_runner("check", scheduled=True)     # build B: generation 8
        r = self.window()
        self.assertEqual(r.s.new_generation, 8)
        self.assertEqual(status.read()["build"]["generation"], 8)

    def test_the_folder_is_hashed_once_when_the_window_first_sees_the_build_and_never_on_polls(self):
        self.cfg.custom = {"build": BUILD}
        self.run_runner("rebuild")
        calls = []
        real = engine.source_hash
        with mock.patch.object(engine, "source_hash", lambda d: calls.append(d) or real(d)):
            r = self.window()
            for _ in range(100):                         # 25 seconds of 250 ms polls
                r.poll()
                time.sleep(0.002)
            self.assertEqual(len(calls), 1)
        self.assertEqual(r.folder, "ok")
        self.assertEqual(viewmodel.phase(r.s, r.folder), "ready")

    def test_a_build_whose_folder_changed_is_stale_from_the_first_look(self):
        self.cfg.custom = {"build": BUILD}
        self.run_runner("rebuild")
        (self.dir / "extra.nix").write_text("edited")
        r = self.window()
        self.assertEqual(r.folder, "changed")
        self.assertEqual(viewmodel.phase(r.s, r.folder), "stale")

    def test_a_new_build_is_checked_again_but_the_same_one_is_not(self):
        self.cfg.custom = {"build": BUILD}
        self.run_runner("rebuild")
        r = self.window()
        (self.dir / "extra.nix").write_text("edited")    # the folder changes while the window watches...
        r.poll()
        self.assertEqual(r.folder, "ok")                 # ...which it only learns when it checks again (Switch)
        self.cfg.custom = {"build": BUILD}
        self.run_runner("rebuild")                       # a new build
        r.poll()
        self.settled(r)
        self.assertEqual(r.folder, "ok")                 # the new build was made from the edited folder

    def test_a_build_made_for_another_directory_is_not_shown(self):
        self.cfg.custom = {"build": BUILD}
        self.run_runner("rebuild")
        other = os.path.join(os.path.dirname(str(self.dir)), "elsewhere")
        os.makedirs(other, exist_ok=True)
        self.addCleanup(os.rmdir, other)
        self.cfg.directory = other
        r = Remote(self.cfg)
        self.assertFalse(r.s.built)
        self.assertIsNone(r.folder)


class WatchingAJob(RemoteBase):
    def test_a_job_runs_in_a_detached_process_and_the_window_offers_the_dialog(self):
        self.open_window()
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": "echo '[1/2 built] x'; " + BUILD}
        r = self.window()
        r.start("check")
        self.assertEqual(r.s.running, "starting")   # immediately, before the runner is even up
        self.finish(r)
        self.assertEqual(r.s.phase(), "ready")
        self.assertIn("Build finished. Nothing has been activated yet.", r.s.log)
        self.assertTrue(r.take_offer())
        self.assertFalse(r.take_offer())            # only once
        self.assertEqual(self.opened, [])

    def test_a_build_only_job_offers_the_dialog_too(self):
        self.open_window()
        self.cfg.custom = {"build": BUILD}
        r = self.window()
        r.start("rebuild")
        self.finish(r)
        self.assertTrue(r.take_offer())

    def test_a_failed_job_offers_nothing(self):
        self.open_window()
        self.cfg.custom = {"build": "exit 2"}
        r = self.window()
        r.start("rebuild")
        self.finish(r)
        self.assertFalse(r.take_offer())
        self.assertIn("exit status 2", r.s.error)

    def test_a_job_that_finished_before_the_window_opened_is_not_offered_again(self):
        self.cfg.custom = {"build": BUILD}
        self.run_runner("rebuild")
        r = self.window()
        self.assertFalse(r.take_offer())

    def test_a_job_survives_the_window_and_a_new_window_picks_it_up(self):
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": "sleep 1; " + BUILD}
        first = self.window()
        first.start("check")
        del first   # "close the window" while the job runs: nothing of it is left but its files
        self.assertTrue(wait_for(lambda: (status.read() or {}).get("finished")), "runner did not finish on its own")
        second = self.window()
        self.assertEqual(second.s.phase(), "ready")
        self.assertIn("Build finished. Nothing has been activated yet.", second.s.log)

    def test_cancel(self):
        self.open_window()
        self.cfg.custom = {"build": "sleep 30"}
        r = self.window()
        r.start("rebuild")
        self.assertTrue(wait_for(lambda: (r.poll() or True) and r.s.steps.get("build") == "running"))
        r.cancel()
        self.finish(r)
        self.assertIsNone(r.s.running)
        self.assertIsNone(r.s.error)
        self.assertIn("Cancelled.", r.s.log)

    def test_an_open_window_shows_a_scheduled_run_live_and_cancel_works_on_it(self):
        self.open_window()
        self.cfg.check_time = "00:00"
        self.cfg.custom = {"update": "echo checking; sleep 30"}
        self.cfg.save()
        r = Remote(self.cfg)
        proc = subprocess.Popen([sys.executable, "-P", "-m", "nixos_updater", "--scheduled"],
                                env={**os.environ, "PYTHONPATH": ROOT}, stdout=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        self.assertTrue(wait_for(lambda: (r.poll() or True) and r.s.steps.get("update") == "running"))
        self.assertEqual(r.s.phase(), "running")
        self.assertTrue(wait_for(lambda: (r.poll() or True) and "checking" in r.s.log))
        r.cancel()
        self.assertEqual(proc.wait(20), 0)
        r.poll()
        self.assertIsNone(r.s.running)
        self.assertIsNone(r.s.error)
        self.assertIn("Cancelled.", r.s.log)
        self.assertFalse(self.notify_rec.exists())   # a cancelled run says nothing

    def test_a_dead_runner_is_noticed(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        status.write({"job_id": "x", "job": "check", "pid": dead.pid, "finished": False, "running": "build",
                      "steps": {"build": "running"}, "error": None, "progress": None, "log": str(status.LOG_FILE),
                      "build": None})
        r = Remote(self.cfg)
        self.assertIsNone(r.s.running)
        self.assertIn("stopped unexpectedly", r.s.error)

    def test_a_refused_start_just_shows_the_job_that_is_running(self):
        self.cfg.custom = {"build": "sleep 30"}
        self.cfg.save()
        self.eng.start("rebuild")
        self.wait_for_step("build")
        self.addCleanup(lambda: (self.eng.cancel(), self.eng.thread.join(5)))
        r = Remote(self.cfg)
        r.start("check")           # refused by the run lock inside the runner
        self.assertTrue(wait_for(lambda: (r.poll() or True) and r._launched[0].poll() is not None))
        r.poll()
        self.assertEqual(status.read()["job"], "rebuild")
        self.assertNotEqual(r.s.running, "starting")


class LongOutput(RemoteBase):
    def test_it_is_capped_in_the_window_but_complete_on_disk(self):
        self.open_window()
        self.cfg.custom = {"build": "seq 1 12000; " + BUILD}
        r = self.window()
        r.start("rebuild")
        self.finish(r)
        self.assertLessEqual(len(r.s.log), engine.LOG_LIMIT * 1.25 + 10)
        self.assertGreater(r.s.log_dropped, 5000)
        self.assertGreaterEqual(len(status.LOG_FILE.read_text().splitlines()), 12000)
        self.assertIn("12000", r.s.log)

    def test_a_new_jobs_output_shows_even_when_the_previous_log_was_longer(self):
        self.open_window()
        self.cfg.custom = {"update": "seq 1 300"}
        r = self.window()
        r.start("check")
        self.finish(r)
        self.assertGreaterEqual(len(r.s.log), 301)   # the window has now read a long log
        self.cfg.custom = {"update": "echo fresh output"}
        self.cfg.save()
        r.start("check")
        self.finish(r)
        self.assertIn("fresh output", r.s.log)
        self.assertNotIn("300", r.s.log)


if __name__ == "__main__":
    unittest.main()
