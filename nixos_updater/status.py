"""The files the runner and the window share, in the state directory.

  status.json  the latest job (what is running, its steps, progress, error, where its log is) and the build
               waiting to be switched to, if any. Written by whichever process holds the run lock.
  run.log      the latest job's command output
  run.lock     held (flock) by the process running a job: only one job at a time, whoever started it
  window.lock  held by the window for as long as it is open, so a runner can tell if anyone is watching
"""
import fcntl
import json
import os
import threading
from pathlib import Path

from .config import STATE_DIR

STATUS_FILE = STATE_DIR / "status.json"
LOG_FILE = STATE_DIR / "run.log"
RUN_LOCK = STATE_DIR / "run.lock"
WINDOW_LOCK = STATE_DIR / "window.lock"


def write(data):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_FILE.with_name(f"status.json.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, STATUS_FILE)   # atomic: a reader never sees half a file


def read():
    try:
        data = json.loads(STATUS_FILE.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def runner_alive(pid):
    """Is `pid` still a nixos-updater job process? (A recycled pid belongs to something else.)"""
    try:
        cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError, TypeError):
        return False
    return b"nixos_updater" in cmdline and (b"--run" in cmdline or b"--scheduled" in cmdline)


def take_run_lock():
    """The run lock, or None if another job holds it. Keep the file open for as long as the job runs."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(RUN_LOCK, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None
    except OSError:
        f.close()
        raise


def hold_window_lock():
    """Called by the window. Keep the returned file object alive; the lock goes away when the process does."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(WINDOW_LOCK, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    return f


def window_is_open():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(WINDOW_LOCK, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False
