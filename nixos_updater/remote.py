"""The window's view of the engine. Same surface as Engine (.s, .start, .cancel, .refresh), but jobs run in a
detached runner process (runner.py); this class only starts it, cancels it, and reads its state from disk."""
import os
import signal
import subprocess
import threading
import time

from . import runstate
from .config import STATE_DIR
from .background import detached_popen
from .engine import Engine

STALE_AFTER = 30   # seconds without a heartbeat from a runner that claims to be running


class Remote(Engine):
    def __init__(self, cfg, on_offer):
        """on_offer(): a job this window watched finished and wants the switch confirmed."""
        super().__init__(cfg, on_change=lambda: None, offer_switch=lambda: None)
        self._on_offer = on_offer
        self._job_id, self._log_offset = None, 0
        self._seen_running, self._offered = set(), set()
        self._pend_at, self._pend_ok, self._pend_busy = 0.0, False, False   # the "build still valid?" answer, re-checked every few seconds
        self.poll()

    # -- starting / cancelling ----------------------------------------------
    def start(self, job):
        if not self.s.running:
            self._launch(job)

    def _launch(self, job):
        if self.s.running:
            return
        job_id = str(time.time())
        # Placeholder state so the window shows "Starting…" at once (and nothing else can start). The runner
        # replaces it within a moment. pid is ours for now: cancel() ignores that.
        runstate.write({"job_id": job_id, "job": job, "pid": os.getpid(), "finished": False,
                        "running": "starting", "steps": {}, "error": None, "built": self.s.built,
                        "progress": None, "updated": time.time()})
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            with open(STATE_DIR / "runner.err", "ab") as err:
                proc = detached_popen(   # its own session and scope: it survives this window closing
                    ["-m", "nixos_updater", "--run", job, "--job-id", job_id],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
            threading.Thread(target=proc.wait, daemon=True).start()   # reap it when it ends
        except OSError as e:
            runstate.write({"job_id": job_id, "job": job, "pid": os.getpid(), "finished": True, "running": None,
                            "steps": {}, "error": f"Could not start the runner: {e}", "built": self.s.built,
                            "progress": None, "updated": time.time()})
        self.poll()

    def cancel(self):
        data = runstate.read() or {}
        pid = data.get("pid")
        if self.s.running and pid and pid != os.getpid() and runstate.runner_alive(pid):   # not a recycled pid
            try:
                os.kill(pid, signal.SIGTERM)   # the runner turns this into Engine.cancel()
            except OSError:
                pass

    # -- watching -----------------------------------------------------------
    def _signature(self):
        s = self.s
        return (s.running, tuple(sorted(s.steps.items())), s.error, s.built, s.progress, len(s.log) + s.log_dropped,
                tuple((i.name, i.old, i.new) for i in s.inputs), s.rollback_available, s.generation,
                s.kernel, s.restart, s.new_generation, s.new_kernel, s.packages)

    def poll(self):
        """Pull the runner's state from disk. Returns True if anything the window shows changed."""
        before = self._signature()
        self.cfg.sync_times()   # "Checked HH:MM" follows checks made by other processes
        data = runstate.read()
        if data:
            self._apply(data)
        self.refresh()
        if not self.s.built:
            self._load_pending()   # a build made by the background check, say
        return self._signature() != before

    def _apply(self, data):
        s = self.s
        if data.get("running") and not data.get("finished"):
            if time.time() - data.get("updated", 0) > STALE_AFTER or not runstate.runner_alive(data.get("pid")):
                data = {**data, "running": None, "finished": True,
                        "error": data.get("error") or "The run stopped unexpectedly (see runner.err in the state directory)."}
        job_id = data.get("job_id")
        if job_id != self._job_id:   # a different job: start its log from the top
            self._job_id, self._log_offset, s.log, s.log_dropped = job_id, 0, [], 0
        s.running, s.steps, s.error = data.get("running"), data.get("steps") or {}, data.get("error")
        if data.get("finished") and data.get("built") and job_id in self._seen_running and job_id not in self._offered:
            self._pend_ok, self._pend_at = True, time.time()   # the runner has just verified this build
        s.built = bool(data.get("built")) and self._build_still_valid()   # not an old build
        s.progress = tuple(data["progress"]) if data.get("progress") else None
        s.new_generation, s.new_kernel = data.get("new_generation"), data.get("new_kernel") or "?"
        s.packages = tuple(data["packages"]) if data.get("packages") else None
        s.build_seconds = data.get("build_seconds") or 0
        if data.get("pid") != os.getpid():   # our own placeholder: the log on disk is still the previous job's
            self._read_log()
        if not data.get("finished"):
            self._seen_running.add(job_id)
        elif data.get("offer") and job_id in self._seen_running and job_id not in self._offered:
            # We watched this job run, so the confirm dialog is ours to show (the runner saw an open window).
            self._offered.add(job_id)
            if s.phase() == "ready":
                self._on_offer()

    def _build_still_valid(self):
        """Hashing the flake directory isn't free: it happens in a thread, at most every 5 seconds, and the
        window keeps the last answer meanwhile (never blocking the GTK main loop)."""
        if time.time() - self._pend_at > 5 and not self._pend_busy:
            self._pend_busy = True
            threading.Thread(target=self._check_pending, daemon=True).start()
        return self._pend_ok

    def _check_pending(self):
        try:
            self._pend_ok = self._pending() is not None
        finally:
            self._pend_at, self._pend_busy = time.time(), False

    def _read_log(self):
        try:
            if os.path.getsize(runstate.RUN_LOG) < self._log_offset:   # the runner restarted the file
                self._log_offset, self.s.log, self.s.log_dropped = 0, [], 0
            with open(runstate.RUN_LOG, "rb") as f:
                f.seek(self._log_offset)
                chunk = f.read()
        except OSError:
            return
        chunk = chunk[:chunk.rfind(b"\n") + 1]   # only whole lines
        if chunk:
            self._log_offset += len(chunk)
            self.s.log.extend(chunk.decode("utf-8", "replace").splitlines())
            self.s.trim_log()
