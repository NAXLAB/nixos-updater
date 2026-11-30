"""Everything that isn't GTK: reading system/flake state and running the pipeline.

The window owns an Engine, calls engine.start("check"), and re-reads engine.s
(a State) whenever `on_change` fires. Jobs run on a worker thread.

Jobs:  check            update -> (build if anything changed) -> offer switch
       rebuild          build
       rebuild_switch   build -> offer switch
       switch / switch_boot / rollback
"""
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import PENDING_FILE, STATE_DIR, snapshot_path

CURRENT = Path("/run/current-system")
BOOTED = Path("/run/booted-system")
SYSTEM_PROFILE = Path("/nix/var/nix/profiles/system")

# Commands run through bash with `sudo` replaced by a function that uses `sudo -A`: sudo calls the helper
# named in SUDO_ASKPASS (see Engine._askpass_start) when it needs the password. The command's own stdin is
# /dev/null, so the password never reaches anything but sudo.
def sudo_shim(ticket, askpass):
    """`sudo` as a bash function. Each call arms a one-shot ticket (the helper hands out the password once per
    ticket, so sudo's own retries get nothing), and SUDO_ASKPASS is set for that one sudo only, not exported."""
    return f'sudo() {{ : > {shlex.quote(ticket)}; SUDO_ASKPASS={shlex.quote(askpass)} command sudo -A "$@"; }}\n'


SUDO_WORD = re.compile(r"(?<![\w./-])sudo(?![\w-])")   # not pseudo, sudoedit, ./sudo-foo


def needs_sudo(cmd):
    return bool(SUDO_WORD.search(cmd))
# Unattended runs have nobody to ask for a password, so `sudo` just runs the command as the current user.
# (Update and build don't need root; only the switch does, and that always happens in the window.)
# Options are dropped; ones that change who runs the command are refused rather than silently ignored.
HEADLESS_SHIM = (
    'sudo() { while [ $# -gt 0 ]; do case "$1" in '
    '-u|-g|-h|-p|-C|-D|-R|-T|-U|-r|-t) echo "sudo $1 is not supported in unattended runs" >&2; return 1;; '
    '--) shift; break;; -*) shift;; *) break;; esac; done; "$@"; }\n')
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BUILD_PROGRESS = re.compile(r"\[(\d+)/(\d+) built")
WILL_BUILD = re.compile(r"(?:these (\d+) derivations|this derivation) will be built")   # plain Nix output
BUILDING = re.compile(r"^building '")
UNCANCELLABLE = ("switch", "gc")   # killing these half-way can leave the system half-activated

STEP_LABELS = {
    "update": "Updating flake inputs", "build": "Building", "switch": "Switching",
    "rollback": "Rolling back", "gc": "Collecting garbage",
}


class Cancelled(Exception):
    pass


class StepFailed(Exception):
    pass


# --- reading system state ---------------------------------------------------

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


def current_generation():
    try:
        return int(re.search(r"system-(\d+)-link", os.readlink(SYSTEM_PROFILE)).group(1))
    except (OSError, AttributeError):
        return None


def diff_closures(old, new):
    """(changed, added, removed) package counts from `nix store diff-closures`, or None."""
    try:
        r = subprocess.run(
            ["nix", "--extra-experimental-features", "nix-command flakes",
             "store", "diff-closures", str(old), str(new)],
            capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    changed = added = removed = 0
    for line in r.stdout.splitlines():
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
    restart: bool = False                 # running kernel != booted kernel
    new_generation: int | None = None
    new_kernel: str = "?"
    packages: tuple | None = None         # (changed, added, removed)
    build_seconds: float = 0
    progress: tuple | None = None         # (done, total) derivations
    log: list = field(default_factory=list)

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


# --- the pipeline -----------------------------------------------------------

class Engine:
    def __init__(self, cfg, on_change, ask_password, offer_switch, headless=False):
        """on_change(): state changed (any thread). ask_password(): blocking, returns str or
        None. offer_switch(): a build is ready, ask the user (any thread).
        headless: no window and no password; see HEADLESS_SHIM."""
        self.cfg, self.notify, self.headless = cfg, on_change, headless
        self._ask_password, self.offer_switch = ask_password, offer_switch
        self.s = State()
        self.thread = None
        self.busy = False            # last start() was refused: another run holds the run lock
        self.password_rejected = False   # sudo said the password was wrong (the window forgets its copy)
        self._built_lock = None      # hash of the flake.lock the waiting build was made from
        self._password = None
        self._validated = False      # the password has been accepted by sudo (see _check_password)
        self._started = self._expected = 0   # plain-Nix build progress: derivations started / announced
        self._askpass = None         # (dir, script, stop event, feeder thread) while a command runs
        self._proc = None
        self._cancel = False
        self.refresh()
        self._load_pending()

    # -- state ------------------------------------------------------------
    def refresh(self):
        s = self.s
        lock = Path(self.cfg.directory) / "flake.lock"
        snap = snapshot_path(self.cfg.directory)
        if lock.exists() and not snap.exists():   # first run for this directory: assume lock == running system
            snap.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(lock, snap)
        old, new = read_lock(snap), read_lock(lock)
        s.inputs = [FlakeInput(n, old.get(n, ""), new[n]) for n in sorted(new)]
        s.deps_changed = read_lock_all(snap) != read_lock_all(lock) and bool(read_lock_all(lock))
        try:
            s.rollback_available = lock.read_bytes() != snap.read_bytes()
        except OSError:   # no lock or no snapshot
            s.rollback_available = False
        s.generation = current_generation()
        s.kernel = kernel_version(CURRENT)
        s.restart = s.kernel != "?" and s.kernel != kernel_version(BOOTED)

    # -- control ----------------------------------------------------------
    def start(self, job):
        if self.s.running:
            return
        self.s.running = "starting"   # set here so a double click can't start two jobs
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
        """Stop the command's whole session. Commands started through sudo run as root, which our own
        signals can't reach, so each round also asks sudo to `pkill` the session. TERM first, KILL if it lingers."""
        sid = proc.pid   # start_new_session=True made bash the leader of its own session
        for sig in ("TERM", "KILL"):
            try:
                os.killpg(sid, getattr(signal, "SIG" + sig))
            except OSError:
                pass
            ask = self._askpass
            if ask:
                try:
                    Path(ask[5]).touch()   # arm the one-shot ticket for this sudo
                    subprocess.run(["sudo", "-A", "pkill", f"-{sig}", "-s", str(sid)],
                                   env={**os.environ, "SUDO_ASKPASS": ask[1]}, stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=15)
                except (OSError, subprocess.SubprocessError):
                    pass
            for _ in range(30):   # wait up to 3 s before escalating
                if proc.poll() is not None:
                    return
                time.sleep(0.1)

    # -- jobs -------------------------------------------------------------
    def _job(self, job):
        s = self.s
        s.error, s.steps, s.log, s.progress = None, {}, [], None
        self._cancel = False
        self.busy = False
        self.password_rejected = False
        self._started = self._expected = 0
        offer = False
        t0 = time.time()
        run_lock = self._acquire_run_lock()
        if run_lock is None:    # the window and the background run must never work at the same time
            self.busy = True
            s.error = "Another NixOS Updater run is in progress."
            s.running = None
            self.notify()
            return
        try:
            if not Path(self.cfg.directory).is_dir():
                raise StepFailed(f"The directory {self.cfg.directory} doesn't exist. Set it under Update Pipeline.")
            if job == "rollback":
                self._step("rollback")
                self._clear_pending()
                s.log.append("flake.lock restored.")
            elif job.startswith("switch"):
                if not self._built_for_current_lock():
                    raise StepFailed("The configuration changed since it was built (or no build is waiting). "
                                     "Rebuild first, so what you switch to is what you reviewed.")
                self._step("switch", boot=(job == "switch_boot"))
                s.log.append("Staged for the next boot." if job == "switch_boot" else "Switch complete.")
                self._after_switch()
            else:
                if job == "check":
                    self._step("update")
                    self.cfg.last_check = time.time()
                    self.cfg.save()
                    self.refresh()
                    if not self._built_for_current_lock():
                        s.built = False          # the lock moved on: an older build is stale
                changed = any(i.changed for i in s.inputs) or s.deps_changed
                if job == "check" and self._built_for_current_lock():
                    offer = True                 # nothing new, but a finished build is still waiting
                elif job != "check" or (changed and self.cfg.auto_build):
                    fingerprint = self._source_hash()   # what the build starts from
                    self._step("build")
                    if self._source_hash() != fingerprint:
                        raise StepFailed("Files in the flake directory changed during the build, so it can't be "
                                         "trusted for switching. Run it again.")
                    s.built = True
                    s.log.append("Build finished. Nothing has been activated yet.")
                    s.build_seconds = time.time() - t0
                    self._summarize_build()
                    self._save_pending(fingerprint)
                    offer = job in ("check", "rebuild_switch")
        except Cancelled:
            s.log.append("Cancelled.")
        except StepFailed as e:
            s.error = str(e)
            s.log.append(f"Error: {e}")
        except Exception as e:   # a bug or an odd system state must show up as an error, never as a silent "up to date"
            s.error = f"Unexpected error: {type(e).__name__}: {e}"
            s.log.append(f"Error: {s.error}")
            for key, state in list(s.steps.items()):
                if state == "running":
                    s.steps[key] = "failed"
        finally:
            run_lock.close()   # before clearing `running`, so a run started right after never finds it still held
            s.running = None
            try:
                self.refresh()
            except Exception:
                pass
            self.notify()
        if offer:
            self.offer_switch()

    def _acquire_run_lock(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        f = open(STATE_DIR / "run.lock", "w")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            f.close()
            return None

    # -- a finished build waiting for its switch (survives closing the window) --
    def _source_hash(self):
        """Fingerprint of the whole flake directory (not just flake.lock): a build is only 'the one you
        reviewed' while none of the configuration files changed. Skips .git and the ./result links."""
        h = hashlib.sha256()
        root = Path(self.cfg.directory)
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in (".git", ".direnv", "__pycache__"))
            for name in sorted(files):
                if name == "result" or name.startswith("result-") or name.endswith(("~", ".swp", ".swo", ".tmp")) \
                        or name.startswith(".#") or (name.startswith("#") and name.endswith("#")):
                    continue   # build output links, editor swap/backup files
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

    def _built_for_current_lock(self):
        return self.s.built and self._built_lock == self._source_hash()

    def _save_pending(self, fingerprint):
        s = self.s
        self._built_lock = fingerprint
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = PENDING_FILE.with_name("pending.json.tmp")
        tmp.write_text(json.dumps({
            "lock": self._built_lock, "directory": os.path.realpath(self.cfg.directory),
            "generation": s.new_generation, "kernel": s.new_kernel,
            "packages": s.packages, "seconds": s.build_seconds}))
        os.replace(tmp, PENDING_FILE)

    def _clear_pending(self):
        self._built_lock = None
        self.s.built = False
        PENDING_FILE.unlink(missing_ok=True)

    def _pending(self):
        """The saved build, if it is still the one for this directory's current files and ./result exists."""
        try:
            d = json.loads(PENDING_FILE.read_text())
        except (OSError, ValueError):
            return None
        if (d.get("directory") != os.path.realpath(self.cfg.directory) or d.get("lock") != self._source_hash()
                or not (Path(self.cfg.directory) / "result").exists()):
            return None
        return d

    def _load_pending(self):
        """Pick up a build from an earlier run (e.g. the background check)."""
        d = self._pending()
        if not d:
            return
        s = self.s
        s.built, self._built_lock = True, d["lock"]
        s.new_generation, s.new_kernel = d.get("generation"), d.get("kernel", "?")
        s.packages = tuple(d["packages"]) if d.get("packages") else None
        s.build_seconds = d.get("seconds", 0)

    def _after_switch(self):
        s = self.s
        self._clear_pending()   # first: whatever goes wrong next, this build must not be switchable twice
        try:
            snap = snapshot_path(self.cfg.directory)
            snap.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(Path(self.cfg.directory) / "flake.lock", snap)
        except OSError as e:
            s.log.append(f"Could not record the new baseline ({e}).")
        if self.cfg.gc_due():
            try:
                self._step("gc")
                self.cfg.last_gc = time.time()
                self.cfg.save()
            except StepFailed:
                s.log.append("Garbage collection failed (the switch itself succeeded).")

    def _summarize_build(self):
        s = self.s
        result = Path(self.cfg.directory) / "result"
        s.new_generation = (s.generation or 0) + 1
        s.new_kernel = kernel_version(result)
        s.packages = diff_closures(CURRENT, result)

    # -- running one command ---------------------------------------------
    def _step(self, key, boot=False):
        s = self.s
        if self._cancel:   # cancelled between steps (or while the password dialog was open)
            raise Cancelled
        cmd = self.cfg.gc_command() if key == "gc" else self.cfg.command(key)
        if boot:
            if "nixos-rebuild switch" not in cmd:   # can't tell how to say "next boot": never switch instead
                s.steps[key] = "failed"
                raise StepFailed("\"On next boot\" needs a switch command containing `nixos-rebuild switch`, "
                                 "which it changes to `nixos-rebuild boot`. Use Switch now, or edit the command.")
            cmd = cmd.replace("nixos-rebuild switch", "nixos-rebuild boot")
        if not cmd.strip():
            s.steps[key] = "failed"
            raise StepFailed(f"No {key} command set. Enter one under Update Pipeline")
        s.running, s.steps[key] = key, "running"
        s.log.append(f"$ {cmd}")
        self.notify()
        try:
            rc = self._run(cmd)
        except Cancelled:   # password dialog dismissed
            s.steps[key] = "idle"
            raise
        except (StepFailed, OSError) as e:
            s.steps[key] = "failed"
            raise e if isinstance(e, StepFailed) else StepFailed(f"Could not run the {key} command: {e}")
        if rc != 0 and self._cancel:   # a step that finished successfully stays finished even if Cancel arrived late
            s.steps[key] = "idle"
            raise Cancelled
        if rc != 0:
            s.steps[key] = "failed"
            raise StepFailed(f"{STEP_LABELS[key]} failed (exit status {rc})")
        s.steps[key] = "done"

    def _askpass_start(self):
        """Hand the password to `sudo -A` through a private FIFO (see sudo_shim). The helper script gives it out
        only against a one-shot ticket that the shim creates right before each sudo call; a thread writes it to
        whoever opens the FIFO. Nothing goes to the command's stdin, its environment or the disk."""
        d = tempfile.mkdtemp(prefix="nixos-updater-")   # mode 0700
        fifo, script, ticket = (os.path.join(d, n) for n in ("pw", "askpass", "ticket"))
        os.mkfifo(fifo, 0o600)
        q = shlex.quote
        with open(script, "w") as f:
            f.write(f"#!/bin/sh\nmv {q(ticket)} {q(ticket + '.used')} 2>/dev/null || exit 1\nexec head -n1 {q(fifo)}\n")
        os.chmod(script, 0o700)
        stop = threading.Event()
        password = self._password

        def feed():
            while not stop.is_set():
                try:
                    fd = os.open(fifo, os.O_WRONLY)   # waits for a reader
                    with os.fdopen(fd, "w") as f:
                        f.write(password + "\n")
                except OSError:   # reader went away early
                    pass
        t = threading.Thread(target=feed, daemon=True)
        t.start()
        self._askpass = (d, script, stop, t, fifo, ticket)

    def _askpass_stop(self):
        ask, self._askpass = self._askpass, None
        if not ask:
            return
        d, _, stop, t, fifo, _ticket = ask
        stop.set()
        try:   # wake the feeder if it is waiting for a reader
            os.close(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK))
        except OSError:
            pass
        t.join(2)
        shutil.rmtree(d, ignore_errors=True)

    def _check_password(self):
        """One `sudo -v` with the password, so a wrong one is caught by sudo's own exit status (not by
        reading output) and costs exactly one authentication attempt."""
        _d, script, _stop, _t, _fifo, ticket = self._askpass
        Path(ticket).touch()
        try:
            r = subprocess.run(["sudo", "-A", "-v"], env={**os.environ, "SUDO_ASKPASS": script},
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return False
        return r.returncode == 0

    def _run(self, cmd):
        s = self.s
        wants_sudo = needs_sudo(cmd) and not self.headless
        if wants_sudo and self._password is None:
            self._password, self._validated = self._ask_password(), False
            if self._password is None or self._cancel:
                raise Cancelled
        self._started = self._expected = 0
        try:
            if wants_sudo:
                self._askpass_start()
                if not self._validated:
                    if not self._check_password():
                        self._password = None   # ask again next time
                        self.password_rejected = True
                        raise StepFailed("sudo did not accept the password.")
                    self._validated = True
                shim = sudo_shim(self._askpass[5], self._askpass[1])
            else:
                shim = HEADLESS_SHIM if self.headless else "sudo() { echo 'sudo needs a password here' >&2; return 1; }\n"
            proc = self._proc = subprocess.Popen(
                ["bash", "-c", shim + cmd], cwd=self.cfg.directory,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", start_new_session=True)  # own process group, so Cancel can kill it all
            for line in proc.stdout:
                line = ANSI.sub("", line).rstrip()
                if not line:
                    continue
                self._track_progress(line)
                s.log.append(line)
                self.notify()
            return proc.wait()
        finally:
            self._askpass_stop()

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
