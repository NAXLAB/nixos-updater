"""How the detached runner and the window talk, through plain files in the state directory.

  run.json     the runner's current state (step, progress, error, ...), rewritten ~2x per second
  run.log      the command output, appended line by line
  window.lock  held (flock) by the window for as long as it is open, so the runner can tell if anyone is watching
"""
import fcntl
import json
import threading
import os
from pathlib import Path

from .config import STATE_DIR

RUN_JSON = STATE_DIR / "run.json"
RUN_LOG = STATE_DIR / "run.log"
WINDOW_LOCK = STATE_DIR / "window.lock"


def write(data):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = RUN_JSON.with_name(f"run.json.{os.getpid()}.{threading.get_ident()}.tmp")   # one file per writer
    tmp.write_text(json.dumps(data))
    os.replace(tmp, RUN_JSON)   # atomic: a reader never sees half a file


def read():
    try:
        return json.loads(RUN_JSON.read_text())
    except (OSError, ValueError):
        return None


def runner_alive(pid):
    """Is `pid` still a nixos-updater runner? (A recycled pid belongs to something else.)"""
    if pid == os.getpid():   # the window's own placeholder, written just before the runner starts
        return True
    try:
        cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError, TypeError):
        return False
    return b"nixos_updater" in cmdline and b"--run" in cmdline


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, TypeError, OverflowError):
        return True
    return True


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
