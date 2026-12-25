"""Everything that isn't GTK: reading system/flake state and running the pipeline.

The runner (runner.py) owns an Engine and starts one job on it; scheduled and window-started jobs are the same
code. The engine publishes its state live to status.py's files, and the window (remote.py) only reads them.
Jobs run on a worker thread. The engine itself never handles a password: activating the system goes through the
polkit helper.

Jobs:  check            update -> (build if anything changed) -> offer switch
       rebuild          build
       rebuild_switch   build -> offer switch
       switch / switch_boot / rollback
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import status
from .config import backup_path, snapshot_path

CURRENT = Path("/run/current-system")
BOOTED = Path("/run/booted-system")
SYSTEM_PROFILE = Path("/nix/var/nix/profiles/system")

# The update, build and rollback commands run as you, through bash, and need no root. Anything that does
# (activating the system) goes through the polkit helper instead (see _privileged).
# The `sudo` function below only turns a confusing "no terminal" failure into a clear message; it is not a
# security boundary (these commands run as you anyway).
JOBS = ("check", "rebuild", "rebuild_switch", "switch", "switch_boot", "rollback")
LOG_LIMIT = 5000            # lines kept in memory (and shown); older ones stay in the log file
EXIT_UNITS_FAILED = 4       # switch-to-configuration: activated, but some units failed
# pipefail: `build |& nom` must fail when the build does, not report nom's exit status.
USER_PRELUDE = 'set -o pipefail\nsudo() { echo "sudo is not available here: switching uses polkit." >&2; return 1; }\n'
HELPER_ENV = "NIXOS_UPDATER_HELPER"   # set by the package's wrapper: the installed helper, named in the polkit policy
PKEXEC_DISMISSED, PKEXEC_DENIED = 126, 127


def is_system_path(path):
    """A NixOS system in the Nix store (NIX_STORE_DIR is Nix's own override for the store location)."""
    store = os.environ.get("NIX_STORE_DIR", "/nix/store")
    return re.fullmatch(re.escape(store) + r"/[0123456789abcdfghijklmnpqrsvwxyz]{32}-nixos-system-[A-Za-z0-9._+-]+", path) is not None
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BUILD_PROGRESS = re.compile(r"\[(\d+)/(\d+) built")
WILL_BUILD = re.compile(r"(?:these (\d+) derivations|this derivation) will be built")   # plain Nix output
BUILDING = re.compile(r"^building '")
UNCANCELLABLE = ("switch",)   # killing these half-way can leave the system half-activated

STEP_LABELS = {
    "update": "Updating flake inputs", "build": "Building", "switch": "Switching",
    "rollback": "Rolling back",
}


class Cancelled(Exception):
    pass


class StepFailed(Exception):
    pass


# --- reading system state ---------------------------------------------------

def _stat_key(path):
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def read_lock(path):
    """flake.lock -> {input name: locked rev}. Only direct inputs of the root."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    nodes = data.get("nodes", {})
    out = {}
    for name, key in nodes.get(data.get("root", "root"), {}).get("inputs", {}).items():
        if isinstance(key, str):  # lists are `follows` references
            locked = nodes.get(key, {}).get("locked", {})
            out[name] = locked.get("rev") or locked.get("narHash") or "?"
    return out


def read_lock_all(path):
    """flake.lock -> {node name: locked rev}, including inputs of inputs."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    for name, node in data.get("nodes", {}).items():
        locked = node.get("locked") if isinstance(node, dict) else None
        if locked:
            out[name] = locked.get("rev") or locked.get("narHash") or "?"
    return out


def kernel_version(system):
    m = re.search(r"linux-([\d.]+)", os.path.realpath(Path(system) / "kernel"))
    return m.group(1) if m else "?"


def boot_files(system):
    """What a reboot would change: kernel, initrd and kernel modules (same test nixos-rebuild-style tools use)."""
    files = (Path(system) / name for name in ("kernel", "initrd", "kernel-modules"))
    return tuple(os.path.realpath(f) if f.exists() else None for f in files)


def next_generation():
    """The number the next `nix-env --set` on the system profile will get: highest existing + 1 (not
    current + 1: after a boot-menu rollback they differ)."""
    name = SYSTEM_PROFILE.name
    numbers = [int(m.group(1)) for p in SYSTEM_PROFILE.parent.glob(f"{name}-*-link")
               if (m := re.fullmatch(rf"{re.escape(name)}-(\d+)-link", p.name))]
    return max(numbers) + 1 if numbers else None


def current_generation():
    try:
        return int(re.search(r"system-(\d+)-link", os.readlink(SYSTEM_PROFILE)).group(1))
    except (OSError, AttributeError):
        return None


def diff_closures(old, new, on_proc=lambda proc: None):
    """(changed, added, removed) package counts from `nix store diff-closures`, or None. on_proc gets the
    process as soon as it starts, so the caller can kill it (Cancel)."""
    try:
        with subprocess.Popen(
                ["nix", "--extra-experimental-features", "nix-command flakes",
                 "store", "diff-closures", str(old), str(new)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                start_new_session=True) as proc:
            on_proc(proc)
            try:
                out, _ = proc.communicate(timeout=300)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                return None
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    changed = added = removed = 0
    for line in out.splitlines():
        if ": " not in line or "→" not in line:
            continue
        left, right = line.split(": ", 1)[1].split("→", 1)
        if left.strip() == "∅":
            added += 1
        elif right.strip().startswith("∅"):
            removed += 1
        else:
            changed += 1
    return changed, added, removed


def lock_digest(directory):
    """Hash of flake.lock alone (None if there is none): what a waiting build was made from."""
    try:
        return hashlib.sha256((Path(directory) / "flake.lock").read_bytes()).hexdigest()
    except OSError:
        return None


def source_hash(directory):
    """Fingerprint of the whole flake directory (not just flake.lock): a build is only 'the one you
    reviewed' while none of the configuration files changed. Skips .git, the top-level ./result links and
    editor swap/backup files; hashes symlinks (files and directories) by their target. Walks the whole
    tree, so never call it on the UI thread."""
    h = hashlib.sha256()
    root = Path(directory)

    def skip(dirpath, name):
        return (dirpath == str(root) and (name == "result" or name.startswith("result-"))) \
            or name.endswith(("~", ".swp", ".swo", ".tmp")) or name.startswith(".#") \
            or (name.startswith("#") and name.endswith("#"))

    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in (".git", ".direnv", "__pycache__"))
        entries = [(n, True) for n in dirs if os.path.islink(os.path.join(dirpath, n))] + [(n, False) for n in files]
        for name, _is_dir_link in sorted(entries):
            if skip(dirpath, name):
                continue
            path = Path(dirpath) / name
            try:
                h.update(str(path.relative_to(root)).encode() + b"\0")
                if path.is_symlink():
                    h.update(b"link:" + os.readlink(path).encode())
                elif path.is_file():
                    with open(path, "rb") as f:
                        for chunk in iter(lambda: f.read(1 << 20), b""):
                            h.update(chunk)
            except OSError:
                continue
    return h.hexdigest()


# --- state shown by the UI --------------------------------------------------

@dataclass
class FlakeInput:
    name: str
    old: str   # rev at last switch ("" = new input)
    new: str   # rev now

    @property
    def changed(self):
        return self.old != self.new


@dataclass
class State:
    running: str | None = None            # step key currently running
    steps: dict = field(default_factory=dict)   # key -> idle|running|done|failed
    error: str | None = None
    built: bool = False                   # a build is waiting to be switched to
    inputs: list = field(default_factory=list)
    deps_changed: bool = False            # something changed in flake.lock, maybe only an input of an input
    rollback_available: bool = False
    generation: int | None = None
    kernel: str = "?"
    restart: bool = False                 # a reboot would change the kernel, initrd or modules
    new_generation: int | None = None     # the waiting build (set_build)
    new_kernel: str = "?"
    packages: tuple | None = None         # (changed, added, removed)
    build_seconds: float = 0
    progress: tuple | None = None         # (done, total) derivations
    log: list = field(default_factory=list)
    log_dropped: int = 0                  # lines trimmed off the front of `log` (see trim_log)
    log_flushed: int | None = None        # lines already written to the log file (None: nothing writes one)

    def set_build(self, build):
        """Show the waiting build (the `build` record in status.json), or none."""
        b = build or {}
        self.built = bool(build)
        self.new_generation, self.new_kernel = b.get("generation"), b.get("kernel") or "?"
        self.packages = tuple(b["packages"]) if b.get("packages") else None
        self.build_seconds = b.get("seconds") or 0

    def trim_log(self):
        """Keep the last LOG_LIMIT lines in memory; the full text is in the log file. Lines not written
        there yet are never dropped."""
        if len(self.log) > LOG_LIMIT + LOG_LIMIT // 4:
            drop = len(self.log) - LOG_LIMIT
            if self.log_flushed is not None:
                drop = min(drop, self.log_flushed - self.log_dropped)
            if drop > 0:
                del self.log[:drop]
                self.log_dropped += drop

    def phase(self):
        if self.running:
            return "running"
        if self.error:
            return "error"
        if self.built:
            return "ready"
        if any(i.changed for i in self.inputs) or self.deps_changed:
            return "updates"
        if self.restart:
            return "restart"
        return "uptodate"


class Observer:
    """Reads what flake.lock and the running system look like into a State. Used by the runner and the window."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._lock_key = self._lock_cache = None     # flake.lock parsed only when the files change
        self._sys_at = 0.0                           # system state re-read at most every few seconds

    def refresh(self, s, force=False):
        lock = Path(self.cfg.directory) / "flake.lock"
        snap = snapshot_path(self.cfg.directory)
        if lock.exists() and not snap.exists():   # first run for this directory: assume lock == running system
            try:
                snap.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(lock, snap)
            except OSError:
                pass
        backup = backup_path(self.cfg.directory)
        key = (str(lock), _stat_key(lock), _stat_key(snap), _stat_key(backup))
        if key != self._lock_key:   # parsing is cheap but the window calls this every 250 ms
            old, new = read_lock(snap), read_lock(lock)
            try:
                rollback = lock.read_bytes() != backup.read_bytes()   # something to go back to
            except OSError:   # no lock, or no backup yet
                rollback = False
            self._lock_cache = (
                [(n, old.get(n, ""), new[n]) for n in sorted(new)],
                read_lock_all(snap) != read_lock_all(lock) and bool(read_lock_all(lock)), rollback)
            self._lock_key = key
        inputs, s.deps_changed, s.rollback_available = self._lock_cache
        s.inputs = [FlakeInput(*i) for i in inputs]
        if force or time.monotonic() - self._sys_at > 3:
            self._sys_at = time.monotonic()
            s.generation = current_generation()
            s.kernel = kernel_version(CURRENT)
            s.restart = s.kernel != "?" and boot_files(CURRENT) != boot_files(BOOTED)


# --- the pipeline -----------------------------------------------------------

NEEDS_REBUILD = ("The configuration changed since it was built (or no build is waiting). "
                 "Rebuild first, so what you switch to is what you reviewed.")
PUBLISH_EVERY = 0.25   # seconds between status writes while output is streaming


class Engine:
    def __init__(self, cfg, on_change, offer_switch):
        """on_change(): state changed (any thread). offer_switch(): a build is ready, ask the user (any thread)."""
        self.cfg, self._on_change, self.offer_switch = cfg, on_change, offer_switch
        self.s = State(log_flushed=0)
        self.observer = Observer(cfg)
        self.thread = None
        self.job = self.job_id = None
        self.busy = False            # last start() was refused: another run holds the run lock
        self.build = None            # the waiting build (what status.json holds under "build")
        self.offer = False           # the job just finished with a build the user should be asked about
        self._owns = False           # we hold the run lock, so we may write status.json
        self._log = None
        self._written = 0            # log lines written to the log file so far
        self._pub_at = 0.0
        self._pub_lock = threading.Lock()
        self._pub_timer = None       # a write postponed by the throttle, so quiet spells never leave old state on disk
        self._started = self._expected = 0   # plain-Nix build progress: derivations started / announced
        self._proc = None
        self._cancel = False
        self.refresh(force=True)
        self._load_build()

    # -- state ------------------------------------------------------------
    def refresh(self, force=False):
        self.observer.refresh(self.s, force)

    def notify(self):
        self._publish()
        self._on_change()

    def _load_build(self):
        """Pick up the waiting build from status.json (made by an earlier job, say the scheduled one)."""
        b = (status.read() or {}).get("build")
        if isinstance(b, dict) and b.get("directory") == os.path.realpath(self.cfg.directory):
            self.build = b
        self.s.set_build(self.build)

    def _publish(self, finished=False, force=False):
        """Write status.json and the new log lines, at most every PUBLISH_EVERY seconds (always when
        finished or forced). Only the process holding the run lock writes, so a refused job never touches either file."""
        if not self._owns:
            return
        with self._pub_lock:
            now = time.monotonic()
            if not (finished or force) and now - self._pub_at < PUBLISH_EVERY:
                if self._pub_timer is None:
                    self._pub_timer = threading.Timer(PUBLISH_EVERY, self._publish_late)
                    self._pub_timer.daemon = True
                    self._pub_timer.start()
                return
            if self._pub_timer:
                self._pub_timer.cancel()
                self._pub_timer = None
            self._pub_at = now
            s = self.s
            try:
                total = len(s.log) + s.log_dropped
                lines = s.log[max(self._written - s.log_dropped, 0):]
                if lines:
                    self._log.write("\n".join(lines) + "\n")
                    self._log.flush()
                    self._written = s.log_flushed = total
                status.write({
                    "job": self.job, "job_id": self.job_id, "pid": os.getpid(), "finished": finished,
                    "running": None if finished else s.running, "steps": dict(s.steps), "error": s.error,
                    "progress": s.progress, "log": str(status.LOG_FILE), "offer": finished and self.offer,
                    "updated": time.time(), "build": self.build})
            except (OSError, RuntimeError) as e:   # a full disk must not kill a job (maybe a switch) half-way
                print(f"nixos-updater: cannot write its status ({e})", file=sys.stderr)

    def _publish_late(self):
        self._pub_timer = None
        self._publish(force=True)

    # -- control ----------------------------------------------------------
    def start(self, job, job_id=None):
        if self.s.running:
            return
        self.s.running = "starting"   # set here so a double click can't start two jobs
        self.job, self.job_id = job, job_id or f"{os.getpid()}-{time.time()}"
        self.notify()
        self.thread = threading.Thread(target=self._job, args=(job,), daemon=True)
        self.thread.start()

    def cancel(self):
        if self.s.running in UNCANCELLABLE:
            self.s.log.append("Can't cancel while the system is being activated.")
            self.notify()
            return
        self._cancel = True
        self.s.log.append("Cancelling…")
        self.notify()
        proc = self._proc
        if proc and proc.poll() is None:
            threading.Thread(target=self._kill, args=(proc,), daemon=True).start()

    def _kill(self, proc):
        """Stop the command's whole session (it runs as you, so our own signals reach everything).
        TERM first, KILL if it lingers."""
        sid = proc.pid   # start_new_session=True made bash the leader of its own session
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(sid, sig)
            except OSError:
                pass
            for _ in range(30):   # wait up to 3 s before escalating
                if proc.poll() is not None:
                    return
                time.sleep(0.1)

    # -- jobs -------------------------------------------------------------
    def _begin(self):
        """We hold the run lock: from here this job owns status.json. The previous job's error, log and
        messages go at once."""
        s = self.s
        s.error, s.steps, s.log, s.log_dropped, s.progress = None, {}, [], 0, None
        s.log_flushed = self._written = 0
        self._cancel = False
        self._started = self._expected = 0
        self.offer = False
        status.STATE_DIR.mkdir(parents=True, exist_ok=True)
        self._log = open(status.LOG_FILE, "w", encoding="utf-8")   # truncates the previous job's log
        self._owns = True
        self._pub_at = 0.0
        self._publish()

    def _job(self, job):
        s = self.s
        self.busy = False
        self.offer = False
        run_lock = None
        t0 = time.time()
        try:
            run_lock = status.take_run_lock()
            if run_lock is None:    # the window and a scheduled run must never work at the same time
                self.busy = True
                raise StepFailed("Another NixOS Updater run is in progress.")
            self._begin()
            if job not in JOBS:
                raise StepFailed(f"Unknown job {job!r}.")
            if not self.cfg.directory.strip() or not Path(self.cfg.directory).is_dir():
                raise StepFailed(f"The directory {self.cfg.directory!r} doesn't exist. Set it under Update Pipeline.")
            if job == "rollback":
                self._rollback()
            elif job.startswith("switch"):
                if not self.build:
                    raise StepFailed(NEEDS_REBUILD)
                boot = job == "switch_boot"
                self._privileged("switch", ["activate", "boot" if boot else "switch", self.build["system"]])
                s.log.append("Staged for the next boot." if boot else "Switch complete.")
                self._after_switch()
            else:
                if job == "check":
                    self._update_step()
                    self.cfg.last_check = time.time()
                    self.cfg.save()
                    self.refresh(force=True)
                    if self.build and self.build.get("lock") != lock_digest(self.cfg.directory):
                        self._clear_build()      # flake.lock moved on: the waiting build is stale
                changed = any(i.changed for i in s.inputs) or s.deps_changed
                if job == "check" and self.build:
                    self.offer = True            # nothing new, but a finished build is still waiting
                elif job != "check" or (changed and self.cfg.auto_build):
                    fingerprint = source_hash(self.cfg.directory)   # what the build starts from
                    lock = lock_digest(self.cfg.directory)
                    self._clear_build()
                    self._remove_result()        # a build that "succeeds" without making a system must fail below
                    self._step("build")
                    if source_hash(self.cfg.directory) != fingerprint:
                        raise StepFailed("Files in the flake directory changed during the build, so it can't be "
                                         "trusted for switching. Run it again.")
                    system = self._built_system()
                    if os.path.realpath(CURRENT) == system:
                        s.log.append("Build finished. It is the system that is already running: nothing to switch to.")
                    else:
                        s.log.append("Build finished. Nothing has been activated yet.")
                        s.build_seconds = time.time() - t0
                        self._summarize_build()
                        self._save_build(fingerprint, lock, system)
                        self.offer = True
                elif job == "check":   # say why, so a missing build can be explained from the log
                    s.log.append("No flake input changed: nothing to build." if not changed else
                                 "Inputs changed, but \"Build After Updating\" is off: not building.")
        except Cancelled:
            s.log.append("Cancelled.")
        except StepFailed as e:
            s.error = str(e)
            s.log.append(f"Error: {e}")
        except Exception as e:   # a bug or an odd system state must show up as an error, never as a silent "up to date"
            s.error = f"Unexpected error: {type(e).__name__}: {e}"
            s.log.append(f"Error: {s.error}")
        finally:
            for key, state in list(s.steps.items()):
                if state == "running":
                    s.steps[key] = "failed"
            self.offer = self.offer and not s.error
            self._publish(finished=True)   # while the lock is still ours
            self._owns = False
            if self._log:
                self._log.close()
                self._log = None
            if run_lock:
                run_lock.close()   # before clearing `running`, so a run started right after never finds it still held
            s.running = None
            try:
                self.refresh(force=True)
            except Exception:
                pass
            self._on_change()
        if self.offer:
            self.offer_switch()

    def _remove_result(self):
        result = Path(self.cfg.directory) / "result"
        if result.is_symlink():
            result.unlink()

    def _rollback(self):
        """Put flake.lock back to the copy taken before the last update changed it. Done here, not by a user
        command: it is one file copy, and the new file is owned by you even if the old one was root's."""
        s = self.s
        lock = Path(self.cfg.directory) / "flake.lock"
        backup = backup_path(self.cfg.directory)
        if not backup.exists():
            raise StepFailed("There is no backup of flake.lock to go back to: one is saved each time an "
                             "update changes it.")
        s.running, s.steps["rollback"] = "rollback", "running"
        s.log.append(f"$ restore {lock} from the copy saved before the last update")
        self.notify()
        tmp = lock.with_name(lock.name + ".nixos-updater.tmp")
        shutil.copyfile(backup, tmp)
        os.replace(tmp, lock)
        s.steps["rollback"] = "done"
        self._clear_build()
        s.log.append("flake.lock restored.")

    def _update_step(self):
        """Run the update command, keeping the flake.lock it started from. The copy is only kept if the
        command really changed the lock, so an update that finds nothing doesn't overwrite an earlier backup."""
        lock = Path(self.cfg.directory) / "flake.lock"
        try:
            before = lock.read_bytes()
        except OSError:
            before = None
        try:
            self._step("update")
        finally:
            try:
                if before is not None and lock.read_bytes() != before:
                    backup = backup_path(self.cfg.directory)
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    tmp = backup.with_name(f"{backup.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                    tmp.write_bytes(before)
                    os.replace(tmp, backup)
                    self.s.log.append("Saved the previous flake.lock (Roll back flake restores it).")
            except OSError as e:
                self.s.log.append(f"Could not back up flake.lock ({e}).")

    # -- the waiting build (kept in status.json, so it survives closing the window) --
    def _built_system(self):
        """The store path ./result points at. Switching activates exactly this path, so it must be a system."""
        system = os.path.realpath(Path(self.cfg.directory) / "result")
        if not is_system_path(system) or not os.path.isdir(system):
            raise StepFailed("The build command must leave ./result pointing at the built NixOS system "
                             "(`nixos-rebuild build` does). It points at " + system)
        return system

    def _save_build(self, fingerprint, lock, system):
        s = self.s
        self.build = {
            "system": system, "directory": os.path.realpath(self.cfg.directory), "fingerprint": fingerprint,
            "lock": lock, "generation": s.new_generation, "kernel": s.new_kernel, "packages": s.packages,
            "seconds": s.build_seconds}
        s.set_build(self.build)
        self._publish(force=True)

    def _clear_build(self):
        self.build = None
        self.s.set_build(None)
        self._publish(force=True)

    def _verify_build(self):
        """Right before activating: is the waiting build still exactly what was reviewed? The one place the
        folder is hashed for a switch. If not, the build is discarded."""
        b, root = self.build, Path(self.cfg.directory)
        if not (b and b["directory"] == os.path.realpath(root) and os.path.realpath(root / "result") == b["system"]
                and source_hash(root) == b["fingerprint"]):
            self._clear_build()
            raise StepFailed(NEEDS_REBUILD)

    def _after_switch(self):
        s = self.s
        self._clear_build()   # first: whatever goes wrong next, this build must not be switchable twice
        try:
            snap = snapshot_path(self.cfg.directory)
            snap.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(Path(self.cfg.directory) / "flake.lock", snap)
        except OSError as e:
            s.log.append(f"Could not record the new baseline ({e}).")

    def _summarize_build(self):
        s = self.s
        result = Path(self.cfg.directory) / "result"
        s.new_generation = next_generation() or (s.generation or 0) + 1
        s.new_kernel = kernel_version(result)
        s.packages = diff_closures(CURRENT, result, on_proc=lambda proc: setattr(self, "_proc", proc))
        if self._cancel:
            raise Cancelled   # the build exists, but was never offered for switching

    # -- running one command ---------------------------------------------
    def _step(self, key):
        """Run the user's command for one step (update or build)."""
        s = self.s
        if self._cancel:   # cancelled between steps
            raise Cancelled
        cmd = self.cfg.command(key)
        if not cmd.strip():
            s.steps[key] = "failed"
            raise StepFailed(f"No {key} command set. Enter one under Update Pipeline")
        s.running, s.steps[key] = key, "running"
        s.log.append(f"$ {cmd}")
        self.notify()
        self._finish_step(key, lambda: self._stream(["bash", "-c", USER_PRELUDE + cmd], cwd=self.cfg.directory))

    def _privileged(self, key, args):
        """Run the polkit helper (the only thing that runs as root) to activate the system: args is
        ["activate", "switch"|"boot", system_path]. polkit asks you to authenticate in your desktop's own
        dialog; this app never sees a password."""
        s = self.s
        if self._cancel:
            raise Cancelled
        helper = os.environ.get(HELPER_ENV)
        pkexec = shutil.which("pkexec", path=f"/run/wrappers/bin:{os.environ.get('PATH', '')}")
        if not helper or not pkexec:
            s.steps[key] = "failed"
            raise StepFailed("This step needs the installed NixOS Updater package (its polkit helper) and pkexec. "
                             "Install it with the NixOS module.")
        self._verify_build()   # right before asking
        argv = [pkexec, helper, *args]
        s.running, s.steps[key] = key, "running"
        s.log.append("$ " + shlex.join(["pkexec", os.path.basename(helper), *args]))
        self.notify()

        def run():
            rc = self._stream(argv, cwd="/")
            if rc == PKEXEC_DISMISSED:
                s.log.append("Authentication was dismissed.")
                raise Cancelled
            if rc == PKEXEC_DENIED:
                raise StepFailed("Not authorized. Is a polkit authentication agent running in your session?")
            if rc == EXIT_UNITS_FAILED:   # the system IS activated
                s.log.append("Activated, but some units failed to start. Check `systemctl --failed`.")
                return 0
            return rc
        self._finish_step(key, run)

    def _finish_step(self, key, run):
        s = self.s
        try:
            rc = run()
        except Cancelled:
            s.steps[key] = "idle"
            raise
        except (StepFailed, OSError) as e:
            s.steps[key] = "failed"
            raise e if isinstance(e, StepFailed) else StepFailed(f"Could not run the {key} step: {e}")
        if rc != 0 and self._cancel:   # a step that finished successfully stays finished even if Cancel arrived late
            s.steps[key] = "idle"
            raise Cancelled
        if rc != 0:
            s.steps[key] = "failed"
            raise StepFailed(f"{STEP_LABELS[key]} failed (exit status {rc})")
        s.steps[key] = "done"

    def _stream(self, argv, cwd):
        """Run argv with no terminal and no input, adding its output (stdout and stderr) to the log."""
        s = self.s
        self._started = self._expected = 0
        with subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", start_new_session=True) as proc:  # own session, so Cancel can kill it all
            self._proc = proc
            for line in proc.stdout:
                line = ANSI.sub("", line).rstrip()
                if not line:
                    continue
                self._track_progress(line)
                s.log.append(line)
                if len(s.log) > LOG_LIMIT + LOG_LIMIT // 4:
                    self._publish(force=True)   # write what is about to be trimmed
                s.trim_log()
                self.notify()
            return proc.wait()

    def _track_progress(self, line):
        s = self.s
        if m := BUILD_PROGRESS.search(line):          # nom / nix-output-monitor style
            s.progress = (int(m.group(1)), int(m.group(2)))
        elif m := WILL_BUILD.search(line):            # plain nix announces how many it will build
            self._expected = int(m.group(1) or 1)
            s.progress = (0, self._expected)
        elif BUILDING.match(line):                    # ...and prints one line as each build starts
            self._started += 1
            s.progress = (min(self._started, self._expected) if self._expected else self._started, self._expected)
