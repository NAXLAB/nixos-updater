"""What the window shows and decides, as plain functions of state: no GTK, so it can be tested.

`view()` says what the status card and buttons look like, `confirmation()` which dialog to offer (if any).
The window only draws what these return.
"""
import time
from dataclasses import dataclass
from pathlib import Path


def log_colour(line):
    """Which colour a terminal line gets (None = default)."""
    if line.startswith(("Build finished", "Switch complete", "flake.lock restored")):
        return "green"
    if line.startswith(("Error", "error:")):
        return "red"
    return None


def clock(ts):
    """'14:05' for today, 'Nov 28' for another day."""
    return time.strftime("%H:%M" if time.localtime(ts).tm_yday == time.localtime().tm_yday else "%b %d",
                         time.localtime(ts))


def updated_at(directory):
    """' · Updated Nov 28, 14:05' from when flake.lock was last written (by this app or by hand)."""
    try:
        ts = (Path(directory) / "flake.lock").stat().st_mtime
    except OSError:
        return ""
    return " · Updated " + time.strftime("%b %d, %H:%M", time.localtime(ts)).replace(" 0", " ", 1)


def build_progress(progress):
    if progress and progress[1]:
        return f"Building · {progress[0]} of {progress[1]} derivations"
    if progress:
        return f"Building · {progress[0]} derivations started"
    return "Starting build…"


def subtitle(s, phase, cfg):
    """The line under the big status title."""
    if phase == "stale":
        return "Files in the flake directory changed since the build. Rebuild before switching."
    gen = f"Generation {s.generation or '?'}"
    if phase == "running":
        return {"update": f"Running {cfg.command('update')}",
                "build": build_progress(s.progress),
                "switch": f"Activating generation {s.new_generation or ''}",
                "rollback": "Restoring flake.lock"}.get(s.running, "")
    if phase == "error":
        return s.error
    updated = updated_at(cfg.directory)
    if phase == "updates":
        n = sum(i.changed for i in s.inputs)
        what = f"{n} input{'' if n == 1 else 's'} updated" if n else "Dependencies updated"
        return f"{what} · {gen} · Linux {s.kernel}{updated}"
    if phase == "ready":
        kernel = f" · Linux {s.new_kernel}" if s.new_kernel not in ("?", s.kernel) else ""
        return f"Generation {s.new_generation} is built and waiting{kernel}"
    if phase == "restart":
        return f"{gen} · Restart to apply a new kernel or boot files{updated}"
    checked = f" · Checked {clock(cfg.last_check)}" if cfg.last_check else ""
    return f"{gen} · Linux {s.kernel}{updated}{checked}"


# (icon, title, tone) per phase. While running, the icon and title depend on which step is running.
PHASES = {
    "error":    ("window-close-symbolic", "Error", "red"),
    "ready":    ("3d-box-symbolic", "Ready to Switch", "blue"),
    "stale":    ("3d-box-symbolic", "Rebuild Needed", "blue"),
    "updates":  ("document-save-symbolic", "Updates Available", "blue"),
    "restart":  ("system-shutdown-symbolic", "Restart to Finish", "green"),
    "uptodate": ("object-select-symbolic", "Up to Date", "green"),
}
RUNNING = {
    "update":   ("arrows-circle-symbolic", "Updating Flake Inputs"),
    "build":    ("3d-box-symbolic", "Building…"),
    "switch":   ("arrows-circle-symbolic", "Switching…"),
    "rollback": ("edit-undo-symbolic", "Rolling Back…"),
}


def phase(s, folder):
    """The state's phase, except that a waiting build whose folder changed needs a rebuild ("stale")."""
    p = s.phase()
    return "stale" if p == "ready" and folder == "changed" else p


@dataclass
class View:
    phase: str
    icon: str
    title: str
    tone: str
    subtitle: str
    can_cancel: bool       # never while switching or rolling back: killing an activation half-way is unsafe
    can_review: bool       # the "Review & Switch" button
    show_progress: bool
    can_start: bool        # check / rebuild / rebuild & switch
    can_roll_back: bool


def view(s, folder, cfg):
    p = phase(s, folder)
    if p == "running":
        icon, title = RUNNING.get(s.running, ("arrows-circle-symbolic", "Starting…"))
        tone = "dark"
    else:
        icon, title, tone = PHASES[p]
    running = p == "running"
    return View(p, icon, title, tone, subtitle(s, p, cfg),
                can_cancel=running and s.running not in ("rollback", "switch"),
                can_review=p == "ready",
                show_progress=running and s.running == "build",
                can_start=not running,
                can_roll_back=s.rollback_available and not running)


@dataclass
class Dialog:
    kind: str                # "switch" or "build"
    title: str
    body: str
    responses: tuple         # (id, label) in button order
    jobs: dict               # response id -> job to start
    suggested: str           # the highlighted response
    default: str = "later"   # Enter: never the action that changes the system


def confirmation(s, folder, open_dialog=None):
    """The confirm dialog the current state calls for, or None. Never a second one while one is open."""
    if open_dialog is not None:
        return None
    p = phase(s, folder)
    if p == "ready":
        lines = [f"Generation {s.generation} → {s.new_generation}"]
        if s.new_kernel != "?":
            lines.append(f"Kernel {s.kernel} → {s.new_kernel}")
        if s.packages:
            c, a, r = s.packages
            lines.append(f"Packages: {c} changed · {a} added · {r} removed")
        if s.new_kernel not in ("?", s.kernel):
            lines.append("\nThe kernel changed: reboot after switching to run it.")
        return Dialog("switch", f"Switch to generation {s.new_generation}?", "\n".join(lines),
                      (("later", "Not now"), ("boot", "On next boot"), ("now", "Switch now")),
                      {"now": "switch", "boot": "switch_boot"}, suggested="now")
    if p == "stale":
        body = ("Files in the flake directory changed since the last build, so it can't be switched to. "
                "This builds again, then asks you to confirm before switching.")
    elif p == "updates":
        n = sum(i.changed for i in s.inputs)
        body = (f"{n} flake input{'s' if n != 1 else ''} changed since the last switch. "
                "This builds the new system, then asks you to confirm before switching.")
    else:
        return None
    return Dialog("build", "Rebuild & Switch?", body, (("later", "Not now"), ("build", "Rebuild & Switch")),
                  {"build": "rebuild_switch"}, suggested="build")
