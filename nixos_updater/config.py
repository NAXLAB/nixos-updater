"""Settings, stored as JSON in ~/.config/nixos-updater/config.json.

Settings you change are saved (merged into the file, atomically); settings the NixOS module manages
(`/etc/nixos-updater/managed.json`) override the file and are never written back.
"""
import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

CONFIG_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "nixos-updater" / "config.json"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "nixos-updater"
# Two copies of flake.lock per flake directory, in the state directory:
#   snapshots/  taken at the last successful switch: the baseline for "which inputs changed".
#   backups/    taken just before an update command changed flake.lock: what Roll Back restores. It survives
#               switching, so an update can still be undone after you have switched to it.
def normalise_directory(text):
    """'~/nixos-config' -> absolute path; '' or a relative path -> None (never the current directory)."""
    text = (text or "").strip()
    if not text:
        return None
    path = os.path.expanduser(text)
    return os.path.normpath(path) if os.path.isabs(path) else None


def snapshot_path(directory):
    key = hashlib.sha256(os.path.realpath(directory).encode()).hexdigest()[:16]
    return STATE_DIR / "snapshots" / f"{key}.flake.lock"


def backup_path(directory):
    key = hashlib.sha256(os.path.realpath(directory).encode()).hexdigest()[:16]
    return STATE_DIR / "backups" / f"{key}.flake.lock"


# A finished build that hasn't been switched to yet (so a later window can offer the switch).
PENDING_FILE = STATE_DIR / "pending.json"
# Settings fixed by the NixOS module (programs.nixos-updater.*). Same names as the Config fields below.
MANAGED_FILE = Path(os.environ.get("NIXOS_UPDATER_MANAGED", "/etc/nixos-updater/managed.json"))

PERIOD_DAYS = {"daily": 1, "weekly": 7, "monthly": 30}   # the one table behind every "how often" setting
CHECK_FREQUENCIES = list(PERIOD_DAYS)


# The pipeline steps. They have no built-in commands: you enter your own under "Update Pipeline".
COMMAND_KEYS = ("update", "build")
CHECK_TIMES = [f"{h:02d}:00" for h in range(24)]   # on the hour: the timer wakes up hourly

@dataclass
class Config:
    directory: str = str(Path.home() / "nixos-config")
    custom: dict = field(default_factory=dict)   # step -> command ("update", "build")
    auto_update: bool = True                     # run the background check on the schedule below
    check_frequency: str = "weekly"
    check_time: str = "03:00"                    # time of day the background check may start (HH:MM)
    auto_build: bool = True                      # build as soon as an update finds changes
    last_check: float = 0

    # -- settings fixed by the NixOS module ---------------------------------
    managed_keys = frozenset()   # not a dataclass field: filled in by load()

    def is_managed(self, key):
        return key in self.managed_keys

    # -- commands ---------------------------------------------------------
    def command(self, key):
        return self.custom.get(key, "")

    # -- schedules --------------------------------------------------------
    def check_due(self, now=None):
        """Due once per period, on or after check_time. Later is fine (laptop was off at 03:00): the next
        timer tick after the time has passed still runs it. A check you ran by hand *before* today's check
        time (00:03, say) doesn't use up today's scheduled one."""
        days = PERIOD_DAYS.get(self.check_frequency)
        if not self.auto_update or not days:
            return False
        now = now or datetime.now()
        hour, minute = map(int, self.check_time.split(":"))
        if now < now.replace(hour=hour, minute=minute, second=0, microsecond=0):
            return False
        # the start of the current period is `days - 1` days ago, at check_time
        period_start = (now - timedelta(days=days - 1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        return not self.last_check or self.last_check < period_start.timestamp()

    # -- persistence ------------------------------------------------------
    @classmethod
    def load(cls):
        try:
            data = json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            data = {}   # no file yet: still apply the module's settings below
        known = {f.name for f in fields(cls)}
        cfg = cls(**{k: v for k, v in data.items() if k in known})
        loaded = dict(asdict(cfg))   # what the file said: save() writes only what changes from here
        try:
            managed = json.loads(MANAGED_FILE.read_text())
        except (OSError, ValueError):
            managed = {}
        for key, value in managed.items():   # the module wins over the user's own file
            if key in known:
                setattr(cfg, key, value)
        cfg.managed_keys = frozenset(k for k in managed if k in known)
        cfg._loaded = {k: v for k, v in loaded.items() if k not in cfg.managed_keys}
        defaults = cls()
        for f in fields(cls):   # a hand-edited file or module value of the wrong type falls back to the default
            value, default = getattr(cfg, f.name), getattr(defaults, f.name)
            if isinstance(default, bool):
                ok = isinstance(value, bool)
            elif isinstance(default, (int, float)):
                ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            elif isinstance(default, str):
                ok = isinstance(value, str)
            else:
                ok = isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
            if not ok:
                setattr(cfg, f.name, default)
        cfg.directory = normalise_directory(cfg.directory) or defaults.directory
        cfg.custom = {k: v for k, v in cfg.custom.items() if k in COMMAND_KEYS}   # drop commands of older versions
        if cfg.check_frequency not in CHECK_FREQUENCIES:   # e.g. "manual" from an older version
            cfg.check_frequency = "weekly"
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(cfg.check_time)):
            cfg.check_time = "03:00"
        return cfg

    def save(self):
        """Write only the settings this process changed, merged into whatever the file holds now, so two
        processes (window, background check) don't overwrite each other's edits. Managed settings are never
        written: they come from the module on every load."""
        mine = {k: v for k, v in asdict(self).items() if k not in self.managed_keys}
        base = getattr(self, "_loaded", None)
        changed = mine if base is None else {k: v for k, v in mine.items() if base.get(k) != v}
        try:
            data = json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            data = {}
        data.update(changed)
        known = {f.name for f in fields(self)}
        data = {k: v for k, v in data.items() if k in known}   # forget settings of older versions (gc_*, ...)
        if isinstance(data.get("custom"), dict):
            data["custom"] = {k: v for k, v in data["custom"].items() if k in COMMAND_KEYS}
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, CONFIG_FILE)   # atomic: a reader never sees half a file
        self._loaded = mine

    def sync_times(self):
        """Pick up last_check written by another process (the runner or background check)."""
        try:
            data = json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            return
        for key in ("last_check",):
            if isinstance(data.get(key), (int, float)):
                setattr(self, key, data[key])
                if getattr(self, "_loaded", None) is not None:
                    self._loaded[key] = data[key]
