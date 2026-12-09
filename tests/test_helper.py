"""Tests for the root helper's checks (no root, no Nix needed): python -m unittest discover tests"""
import importlib.machinery, importlib.util, os, shutil, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace

PATH = Path(__file__).resolve().parent.parent / "helper" / "nixos-updater-helper"
loader = importlib.machinery.SourceFileLoader("helper", str(PATH))
helper = importlib.util.module_from_spec(importlib.util.spec_from_loader("helper", loader))
loader.exec_module(helper)

NAME = "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-host-26.05"   # a valid base32 hash, no e/o/t/u


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.store = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.store, True)
        for name, value in (("STORE", self.store), ("ROOT_UID", os.getuid()), ("BIN", self.store + "/bin")):
            old = getattr(helper, name)
            setattr(helper, name, value)
            self.addCleanup(setattr, helper, name, old)
        self.system = self.make(NAME)
        self.calls = []

    def make(self, name, executable=True):
        d = Path(self.store, name, "bin")
        d.mkdir(parents=True)
        s = d / "switch-to-configuration"
        s.write_text("#!/bin/sh\n")
        s.chmod(0o755 if executable else 0o644)
        return str(d.parent)

    def fake_run(self, argv, **kw):
        self.calls.append((argv, kw))
        return SimpleNamespace(returncode=0)

    def test_accepts_a_real_looking_system(self):
        self.assertTrue(helper.check_system_path(self.system).endswith("switch-to-configuration"))

    def test_refuses_everything_else(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        link = os.path.join(self.store, "0123456789abcdfghijklmnpqrsvwxyz-nixos-system-link")
        os.symlink(self.system, link)
        for bad in (outside, link, self.system + "/", self.system + "/bin", self.store + "/../etc",
                    os.path.join(self.store, "short-nixos-system-x"),
                    self.make("0123456789abcdfghijklmnpqrsvwxyz-firefox", True),
                    self.make("0123456789abcdfghijklmnpqrsvwxyz-nixos-system-noexec", False),
                    "relative/path", "", None):
            with self.assertRaises(helper.Refused, msg=bad):
                helper.check_system_path(bad)

    def test_refuses_a_world_writable_system(self):
        os.chmod(self.system, 0o777)
        with self.assertRaises(helper.Refused):
            helper.check_system_path(self.system)

    def test_refuses_a_system_not_owned_by_root(self):
        helper.ROOT_UID = os.getuid() + 1
        with self.assertRaises(helper.Refused):
            helper.check_system_path(self.system)

    def test_activate_sets_the_profile_then_switches(self):
        self.assertEqual(helper.activate("boot", self.system, self.fake_run), 0)
        (set_cmd, _), (switch_cmd, kw) = self.calls
        self.assertEqual(set_cmd[1:], ["-p", helper.PROFILE, "--set", self.system])
        self.assertEqual(switch_cmd[-2:], [self.system + "/bin/switch-to-configuration", "boot"])
        self.assertEqual(set(kw["env"]) - {"LOCALE_ARCHIVE"}, {"PATH", "HOME"})   # nothing from the caller
        self.assertEqual(set(self.calls[0][1]["env"]), {"PATH", "HOME"})        # nix-env too

    def test_failed_profile_update_stops_before_switching(self):
        self.fake_run = lambda argv, **kw: SimpleNamespace(returncode=1)
        self.assertEqual(helper.activate("switch", self.system, self.fake_run), 1)

    def test_a_failing_child_never_looks_like_a_pkexec_answer(self):
        for child_rc, expected in ((126, 1), (127, 1), (4, 4), (1, 1), (0, 0)):
            self.calls.clear()
            run = lambda argv, **kw: SimpleNamespace(returncode=child_rc)
            self.assertEqual(helper.activate("switch", self.system, run), expected, child_rc)   # nix-env's code
        outcomes = iter((0, 127))
        run = lambda argv, **kw: SimpleNamespace(returncode=next(outcomes))
        self.assertEqual(helper.activate("switch", self.system, run), 1)   # switch-to-configuration's code

    def test_main_takes_only_one_shape_and_only_as_root(self):
        real = os.geteuid
        self.addCleanup(setattr, os, "geteuid", real)
        os.geteuid = lambda: 1000
        self.assertEqual(helper.main(["h", "activate", "switch", self.system], self.fake_run), 2)
        os.geteuid = lambda: 0
        for argv in (["h"], ["h", "gc", "30"], ["h", "activate", "switch"], ["h", "activate", "dry", self.system],
                     ["h", "run", "ls"], ["h", "activate", "switch", "/bin/sh"]):
            self.assertEqual(helper.main(argv, self.fake_run), 2, argv)
        self.assertEqual(self.calls, [])
        self.assertEqual(helper.main(["h", "activate", "switch", self.system], self.fake_run), 0)


if __name__ == "__main__":
    unittest.main()
