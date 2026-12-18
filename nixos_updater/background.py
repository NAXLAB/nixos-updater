"""Unattended run, used by `nixos-updater --scheduled`: no window, no GTK.

Updates the flake (and builds, if auto-build is on), then sends a desktop notification. Clicking it opens
the app with --prompt, which lands on the confirm-build or confirm-switch dialog. Nothing is ever switched
without that confirmation, and nothing here needs root.
"""
import os
import shutil
import subprocess
import sys
import time

from .engine import Engine

NOTIFY_WAIT = 12 * 3600   # how long to wait for a click before giving up


def notify(title, body, clickable=True):
    """Show a notification. Returns True if the user clicked it (needs libnotify >= 0.8 for --action)."""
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
        r = subprocess.run(base + ["--action=default=Open", "--wait", title, body],
                           capture_output=True, text=True, timeout=NOTIFY_WAIT)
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


def open_ui():
    """Open the window on the pending confirm dialog, and carry on (the window outlives us)."""
    detached_popen(["-m", "nixos_updater", "--prompt"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


launch_ui = open_ui   # the service ends right away; the window lives in its own scope


def run(cfg, launch=launch_ui):
    if not cfg.command("update").strip():   # nothing configured yet: stay quiet instead of failing every period
        return 0
    eng = Engine(cfg, on_change=lambda: None, offer_switch=lambda: None, headless=True)
    eng.start("check")
    eng.thread.join()
    s = eng.s
    print("\n".join(s.log[-40:]), flush=True)   # into the journal: `journalctl --user -u nixos-updater`
    if eng.busy:                    # the window is already doing something: try again at the next tick
        return 0
    cfg.last_check = time.time()    # also on failure, so a broken setup notifies once per period, not hourly
    cfg.save()
    changed = sum(i.changed for i in s.inputs)
    if s.error:
        title, body = "Update failed", s.error
    elif s.built:
        title, body = "Ready to switch", f"Generation {s.new_generation} is built. Click to review and switch."
    elif s.phase() == "updates":
        what = f"{changed} flake input{'s' if changed != 1 else ''}" if changed else "Dependencies"
        title, body = "Flake updated", f"{what} updated. Click to rebuild & switch."
    else:
        return 0                    # up to date: stay quiet
    if notify(title, body):
        launch()
    return 0
