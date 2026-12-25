"""Desktop notifications and detached processes, no GTK. Used by the runner (runner.py).

A notification that can be clicked is shown by a small detached process (`--notify-wait`) so the job that
sent it can exit at once. It stays on screen until it is clicked or dismissed, however long that takes, and a
click opens the app with --prompt, which lands on the confirm-build or confirm-switch dialog.
"""
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from . import config


def notify(title, body, clickable=True):
    """Show a notification. Returns True if the user clicked it (needs libnotify >= 0.8 for --action).
    A clickable one waits for the click with no time limit, so only a process that may wait calls this
    (see announce)."""
    exe = shutil.which("notify-send")
    if not exe:
        return False
    base = [exe, "--app-name=NixOS Updater", "--icon=dev.local.NixosUpdater"]
    if not clickable:
        try:
            subprocess.run(base + [title, body], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        return False
    try:
        # --expire-time=0: stays until clicked or dismissed. The hint lets daemons that support it replace
        # yesterday's notification instead of stacking another one.
        r = subprocess.run(base + ["--action=default=Open", "--wait", "--expire-time=0",
                                   "--hint=string:x-canonical-private-synchronous:nixos-updater", title, body],
                           capture_output=True, text=True, timeout=None)
        if r.returncode != 0:   # older notify-send without --action: plain, non-clickable notification
            subprocess.run(base + [title, body], capture_output=True, timeout=30)
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    return r.stdout.strip() == "default"


_scope_ok = None


def detached_popen(argv, **kw):
    """Start a process that must outlive us, even if our systemd unit is restarted. `switch-to-configuration`
    restarts changed units, which would kill anything still in this service's cgroup (a window, a runner in the
    middle of a switch). Where systemd is available it starts in its own transient scope instead.
    -P: never import code from the current directory (the flake directory, for the runner)."""
    global _scope_ok
    if _scope_ok is None:
        try:
            _scope_ok = bool(os.environ.get("XDG_RUNTIME_DIR")) and shutil.which("systemd-run") is not None and \
                subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "true"],
                               capture_output=True, timeout=15).returncode == 0
        except (OSError, subprocess.SubprocessError):
            _scope_ok = False
    cmd = [sys.executable, "-P", *argv]
    if _scope_ok:
        cmd = ["systemd-run", "--user", "--scope", "--quiet", *cmd]
    return subprocess.Popen(cmd, start_new_session=True, **kw)


def announce(title, body):
    """Send a clickable notification from a process that must not wait for the click (the job runner): a detached process shows it, waits, and opens the window on a click."""
    detached_popen(["-m", "nixos_updater", "--notify-wait", f"--title={title}", f"--body={body}"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _is_waiter(pid):
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return b"--notify-wait" in args and any(b"nixos_updater" in a for a in args)


def _replace_previous_waiter():
    """Only one waiter at a time: a newer notification supersedes the one still waiting from earlier."""
    pidfile = config.STATE_DIR / "notify-waiter.pid"
    try:
        old = int(pidfile.read_text())
    except (OSError, ValueError):
        old = 0
    if old and old != os.getpid() and _is_waiter(old):
        try:
            if os.getpgid(old) == old:   # started in its own session: take notify-send down with it
                os.killpg(old, signal.SIGTERM)
            else:
                os.kill(old, signal.SIGTERM)
        except OSError:
            pass
    try:
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        pidfile.write_text(str(os.getpid()))
    except OSError:
        pass


def wait_for_click(title, body):
    """The detached waiter (`--notify-wait`): show the notification, wait as long as it takes, and open the
    window on the confirm dialog if it is clicked."""
    _replace_previous_waiter()
    if notify(title, body):
        open_ui()
    return 0


def open_ui():
    """Open the window on the pending confirm dialog, and carry on (the window outlives us)."""
    detached_popen(["-m", "nixos_updater", "--prompt"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
