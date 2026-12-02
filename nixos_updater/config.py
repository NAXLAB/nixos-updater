"""Settings, stored as JSON in ~/.config/nixos-updater/config.json.

Settings you change are saved (merged into the file, atomically); settings the NixOS module manages
(`/etc/nixos-updater/managed.json`) override the file and are never written back.
"""
import hashlib
import json
import os
import re
from datetime import datetime
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

CONFIG_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "nixos-updater" / "config.json"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "nixos-updater"
# Copy of flake.lock taken at the last successful switch, one per flake directory. It is the baseline
# for "which inputs changed" and the source for Roll Back.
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


# A finished build that hasn't been switched to yet (so a later window can offer the switch).
PENDING_FILE = STATE_DIR / "pending.json"
# Settings fixed by the NixOS module (programs.nixos-updater.*). Same names as the Config fields below.
MANAGED_FILE = Path(os.environ.get("NIXOS_UPDATER_MANAGED", "/etc/nixos-updater/managed.json"))

PERIOD_DAYS = {"daily": 1, "weekly": 7, "monthly": 30}   # the one table behind every "how often" setting
CHECK_FREQUENCIES = GC_FREQUENCIES = list(PERIOD_DAYS)
GC_DAYS = [7, 14, 30, 60, 90]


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
    gc_enabled: bool = False
    gc_frequency: str = "weekly"
    gc_days: int = 30
    last_check: float = 0
    last_gc: float = 0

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
        timer tick after the time has passed still runs it."""
        days = PERIOD_DAYS.get(self.check_frequency)
        if not self.auto_update or not days:
            return False
        now = now or datetime.now()
        if self.last_check and (now.date() - datetime.fromtimestamp(self.last_check).date()).days < days:
            return False
        return now.strftime("%H:%M") >= self.check_time

    def gc_due(self):
        return self.gc_enabled and time.time() - self.last_gc >= PERIOD_DAYS[self.gc_frequency] * 86400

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
        if cfg.gc_frequency not in GC_FREQUENCIES:
            cfg.gc_frequency = "weekly"
        if cfg.gc_days not in GC_DAYS:
            cfg.gc_days = 30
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
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, CONFIG_FILE)   # atomic: a reader never sees half a file
        self._loaded = mine

    def sync_times(self):
        """Pick up last_check / last_gc written by another process (the runner or background check)."""
        try:
            data = json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            return
        for key in ("last_check", "last_gc"):
            if isinstance(data.get(key), (int, float)):
                setattr(self, key, data[key])
                if getattr(self, "_loaded", None) is not None:
                    self._loaded[key] = data[key]
