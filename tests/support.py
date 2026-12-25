"""Shared test fixtures. Importing this first points every XDG directory at a temporary one, so
nothing touches the real config or state."""
import json, os, shutil, stat, sys, tempfile, time, unittest
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["XDG_STATE_HOME"] = TMP + "/state"
os.environ["XDG_CONFIG_HOME"] = TMP + "/config"
os.environ["NIXOS_UPDATER_MANAGED"] = TMP + "/managed.json"
ROOT = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, ROOT)

from nixos_updater import background, config, engine, runner, status  # noqa: E402

SYSTEM = "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x"
BUILD = f"mkdir -p {SYSTEM} && ln -sfn $PWD/{SYSTEM} result"   # a build that leaves a "system" in ./result
UPDATE = "cp new.lock flake.lock"                                # an update that changes flake.lock


def lock(revs):
    nodes = {"root": {"inputs": {n: n for n in revs}}}
    nodes.update({n: {"locked": {"rev": r}} for n, r in revs.items()})
    return json.dumps({"nodes": nodes, "root": "root", "version": 7})


def wait_for(cond, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


class Base(unittest.TestCase):
    """A flake directory with a lock, an Engine on it, and fakes for pkexec and notify-send."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "flake.lock").write_text(lock({"nixpkgs": "aaa", "home": "bbb"}))
        shutil.rmtree(config.STATE_DIR / "snapshots", ignore_errors=True)
        shutil.rmtree(config.STATE_DIR / "backups", ignore_errors=True)
        for f in (status.STATUS_FILE, status.LOG_FILE, config.STATE_DIR / "notify-waiter.pid", config.MANAGED_FILE):
            f.unlink(missing_ok=True)
        # fake pkexec: records its arguments; exits with the status in pkexec.rc (default 0)
        bin_dir = Path(tempfile.mkdtemp())
        self.pkexec_rec, self.pkexec_rc = bin_dir / "pkexec.txt", bin_dir / "pkexec.rc"
        fake = bin_dir / "pkexec"
        fake.write_text(f'#!/bin/sh\necho "$@" >> {self.pkexec_rec}\n[ -f {self.pkexec_rc}.$2 ] && exit $(cat {self.pkexec_rc}.$2)\n[ -f {self.pkexec_rc} ] && exit $(cat {self.pkexec_rc})\nexit 0\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        os.environ["NIXOS_UPDATER_HELPER"] = "/fake/nixos-updater-helper"
        self.addCleanup(os.environ.pop, "NIXOS_UPDATER_HELPER", None)
        os.environ["NIX_STORE_DIR"] = os.path.realpath(self.dir)   # tests can't write to /nix/store: the flake dir is the "store"
        self.addCleanup(os.environ.pop, "NIX_STORE_DIR", None)
        # fake notify-send: records its arguments, then behaves as if the notification was clicked
        self.notify_rec = bin_dir / "notify.txt"
        notify = bin_dir / "notify-send"
        notify.write_text(f'#!/bin/sh\necho "$@" > {self.notify_rec}\necho default\n')
        notify.chmod(notify.stat().st_mode | stat.S_IEXEC)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}:{old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)
        self.addCleanup(shutil.rmtree, bin_dir, True)
        self.addCleanup(shutil.rmtree, self.dir, True)
        # The real announce() starts a detached waiter process and open_ui() a window. Here the (fake) click
        # is handled in-process and opening the window is recorded.
        self.opened = []
        self.patch(background, "open_ui", lambda: self.opened.append(1))
        self.patch(runner, "open_ui", lambda: self.opened.append(1))
        self.patch(runner, "announce", background.wait_for_click)
        self.window_lock = None
        self.addCleanup(lambda: self.window_lock and self.window_lock.close())
        self.cfg = config.Config(directory=str(self.dir))
        self.offered = 0
        self.eng = engine.Engine(self.cfg, lambda: None, self._offer)

    def patch(self, obj, name, value):
        self.addCleanup(setattr, obj, name, getattr(obj, name))
        setattr(obj, name, value)

    def _offer(self):
        self.offered += 1

    def snap(self):
        return config.snapshot_path(self.dir)

    def new_lock(self, nixpkgs="ccc"):
        (self.dir / "new.lock").write_text(lock({"nixpkgs": nixpkgs, "home": "bbb"}))

    def open_window(self):
        self.window_lock = status.hold_window_lock()

    def wait_for_step(self, key):
        for _ in range(100):
            if self.eng.s.steps.get(key) == "running":
                return
            time.sleep(0.05)
        self.fail(f"{key} never started")

    def run_job(self, job):
        self.eng.start(job)
        for _ in range(200):
            if not self.eng.s.running:
                return
            time.sleep(0.05)
        self.fail("job did not finish")

    def build(self):
        self.cfg.custom = {"build": BUILD}
        self.run_job("rebuild")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)

    def update_and_build(self, nixpkgs="ccc"):
        self.new_lock(nixpkgs)
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_job("check")
        self.assertIsNone(self.eng.s.error, self.eng.s.log)

    def pkexec_calls(self):
        return self.pkexec_rec.read_text().splitlines() if self.pkexec_rec.exists() else []
