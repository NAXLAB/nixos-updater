"""The window's side: it starts jobs, cancels them, and shows what status.json says. It keeps no state about
jobs of its own beyond which build it has already checked the folder for."""
import os
import signal
import subprocess
import threading
import time

from . import engine, status
from .background import detached_popen
from .config import STATE_DIR
from .engine import Observer, State


class Remote:
    def __init__(self, cfg):
        self.cfg = cfg
        self.s = State(log_flushed=None)
        self.observer = Observer(cfg)
        # Has the waiting build's folder changed since it was built? None: no build, "checking", "ok" or
        # "changed". Answered once per build, in a thread: hashing the folder is slow.
        self.folder = None
        self._folder_key = None
        self._launched = None            # (process, job id) of the runner this window just started
        self._job_id, self._log_offset = None, 0
        self._watching = self._offered = None   # job ids: last one seen running / last one offered
        self._offer = False
        self.poll()

    # -- starting / cancelling ----------------------------------------------
    def start(self, job):
        if self.s.running:
            return
        if self._launched:
            self._launched[0].poll()   # reap the previous runner
        job_id = str(time.time())
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "runner.err", "ab") as err:
            proc = detached_popen(   # its own session and scope: it survives this window closing
                ["-m", "nixos_updater", "--run", job, "--job-id", job_id],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
        self._launched = (proc, job_id)
        self.poll()

    def cancel(self):
        pid = (status.read() or {}).get("pid")
        if self.s.running and pid and status.runner_alive(pid):   # not a recycled pid
            try:
                os.kill(pid, signal.SIGTERM)   # the runner turns this into Engine.cancel()
            except OSError:
                pass

    def refresh(self):
        self.observer.refresh(self.s, force=True)

    def take_offer(self):
        """True once for each job this window watched that finished with a build to confirm."""
        offer, self._offer = self._offer, False
        return offer

    # -- watching -----------------------------------------------------------
    def _signature(self):
        s = self.s
        return (s.running, tuple(sorted(s.steps.items())), s.error, s.built, s.progress, len(s.log) + s.log_dropped,
                tuple((i.name, i.old, i.new) for i in s.inputs), s.rollback_available, s.generation,
                s.kernel, s.restart, s.new_generation, s.new_kernel, s.packages, self.folder)

    def poll(self):
        """Pull the runner's state from disk. Returns True if anything the window shows changed."""
        before = self._signature()
        self.cfg.sync_times()   # "Checked HH:MM" follows checks made by other processes
        self._apply(status.read() or {})
        self.observer.refresh(self.s)
        return self._signature() != before

    def _apply(self, data):
        s = self.s
        job_id = data.get("job_id")
        running, error = data.get("running"), data.get("error")
        if running and not data.get("finished") and not status.runner_alive(data.get("pid")):
            running, error = None, error or "The run stopped unexpectedly (see runner.err in the state directory)."
        if job_id != self._job_id:   # a different job: start its log from the top
            self._job_id, self._log_offset, s.log, s.log_dropped = job_id, 0, [], 0
        proc, launched_id = self._launched or (None, None)
        launching = proc is not None and proc.poll() is None   # polled every time, which also reaps it
        if not running and launching and job_id != launched_id:
            running = "starting"   # our runner is up but has not published its job yet
        s.running, s.steps, s.error = running, data.get("steps") or {}, error
        s.progress = tuple(data["progress"]) if data.get("progress") else None
        self._show_build(data.get("build"))
        self._read_log(data.get("log"))
        if running:
            self._watching = job_id
        elif data.get("finished") and data.get("offer") and job_id in (self._watching, launched_id) \
                and job_id != self._offered:
            self._offered = job_id   # we watched this job run: the confirm dialog is ours to show
            self._offer = True

    def _show_build(self, build):
        if build and build.get("directory") != os.path.realpath(self.cfg.directory):
            build = None   # made for another directory
        self.s.set_build(build)
        key = (build["system"], build["fingerprint"]) if build else None
        if key == self._folder_key:
            return
        self._folder_key, self.folder = key, "checking" if key else None
        if key:
            threading.Thread(target=self._check_folder, args=(key, build), daemon=True).start()

    def _check_folder(self, key, build):
        """Once per build (never on the UI thread): is the folder still what the build was made from?"""
        directory = build["directory"]
        ok = (os.path.realpath(os.path.join(directory, "result")) == build["system"]
              and engine.source_hash(directory) == build["fingerprint"])
        if key == self._folder_key:
            self.folder = "ok" if ok else "changed"

    def _read_log(self, path):
        try:
            if os.path.getsize(path) < self._log_offset:   # the runner restarted the file
                self._log_offset, self.s.log, self.s.log_dropped = 0, [], 0
            with open(path, "rb") as f:
                f.seek(self._log_offset)
                chunk = f.read()
        except (OSError, TypeError):
            return
        chunk = chunk[:chunk.rfind(b"\n") + 1]   # only whole lines
        if chunk:
            self._log_offset += len(chunk)
            self.s.log.extend(chunk.decode("utf-8", "replace").splitlines())
            self.s.trim_log()
