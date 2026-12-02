"""The words the window shows, as plain functions of state: no GTK, so they can be tested."""
import time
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
    gen = f"Generation {s.generation or '?'}"
    if phase == "running":
        return {"update": f"Running {cfg.command('update')}",
                "build": build_progress(s.progress),
                "switch": f"Activating generation {s.new_generation or ''}",
                "gc": "Collecting garbage",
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
