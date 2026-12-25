"""The job runner: one job (check / rebuild / switch / ...) from start to finish, no GTK.

The window starts it as `nixos-updater --run JOB`; the systemd timer starts it as `nixos-updater --scheduled`
(a check). Either way it runs in its own session, so closing the window does not stop it, and the engine
publishes its state live to status.json for any window to show.

When it is done and nothing is watching, it brings the next step to you. A window-started job opens the
window on the confirm dialog (or sends a notification: switch done, something failed). A scheduled job never
opens the window by itself: it sends a notification, and the window opens when you click it.

Switching goes through the polkit helper: polkit shows the authentication dialog, so this process never handles
a password.
"""
import signal
import time

from . import status
from .background import announce, notify, open_ui
from .engine import Engine


def scheduled_notice(s):
    """(title, body) for a scheduled check, or None to stay quiet."""
    if s.error:
        return "Update failed", s.error
    if s.built:
        return "Ready to switch", f"Generation {s.new_generation} is built. Click to review and switch."
    if s.phase() == "updates":
        n = sum(i.changed for i in s.inputs)
        what = f"{n} flake input{'s' if n != 1 else ''}" if n else "Dependencies"
        return "Flake updated", f"{what} updated. Click to rebuild & switch."
    return None


def aftermath(eng, job):
    """A window-started job is done. If nobody is watching, hand the next step to the user."""
    s = eng.s
    cancelled = bool(s.log) and s.log[-1] == "Cancelled."
    if eng.busy or cancelled or status.window_is_open():   # an open window shows the result itself
        return
    if s.error:
        announce("Update failed" if job in ("check", "rebuild", "rebuild_switch") else "Failed", s.error)
    elif job == "switch_boot":
        notify("Staged for next boot", f"Generation {s.generation} will be activated when you restart.", clickable=False)
    elif job.startswith("switch"):
        body = f"Generation {s.generation} is active."
        if s.restart:
            body += f" Restart to run Linux {s.kernel}."
        notify("Switch complete", body, clickable=False)
    elif job != "rollback" and s.phase() in ("ready", "updates"):
        open_ui()   # the window opens on the confirm-switch / confirm-rebuild dialog


def main(cfg, job, job_id, scheduled=False):
    eng = Engine(cfg, on_change=lambda: None, offer_switch=lambda: None)
    signal.signal(signal.SIGTERM, lambda *_: eng.cancel())   # the window's Cancel button
    eng.start(job, job_id)
    eng.thread.join()
    if not scheduled:
        aftermath(eng, job)
        return 0
    s = eng.s
    print("\n".join(s.log[-40:]), flush=True)   # into the journal: `journalctl --user -u nixos-updater`
    if eng.busy:                    # the window is already doing something: try again at the next tick
        return 0
    cfg.last_check = time.time()   # also on failure, so a broken setup notifies once per period
    cfg.save()
    cancelled = bool(s.log) and s.log[-1] == "Cancelled."
    if (notice := scheduled_notice(s)) and not cancelled:
        announce(*notice)
    return 0
