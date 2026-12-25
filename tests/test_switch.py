"""Switching goes through the polkit helper, and only with a build that is still what was reviewed."""
import os, time, unittest

from support import Base, BUILD, UPDATE


class Switch(Base):
    def test_a_check_builds_offers_then_switch_goes_through_the_helper(self):
        self.new_lock()
        self.cfg.custom = {"update": UPDATE, "build": BUILD}
        self.run_job("check")
        s = self.eng.s
        self.assertEqual((s.phase(), self.offered), ("ready", 1))
        self.assertEqual(self.pkexec_calls(), [])   # nothing privileged yet
        self.run_job("switch")
        self.assertIsNone(s.error, s.log)
        system = os.path.realpath(self.dir / "result")
        self.assertEqual(self.pkexec_calls(), [f"/fake/nixos-updater-helper activate switch {system}"])
        self.assertEqual(s.phase(), "uptodate")

    def test_on_next_boot_uses_the_boot_mode(self):
        self.build()
        self.run_job("switch_boot")
        self.assertRegex(self.pkexec_calls()[0], r"activate boot .*0123456789abcdfghijklmnpqrsvwxyz-nixos-system-x$")
        self.assertIn("Staged for the next boot.", self.eng.s.log)

    def test_the_baseline_moves_to_the_new_lock_after_a_switch(self):
        self.update_and_build()
        self.run_job("switch")
        self.assertEqual(self.snap().read_text(), (self.dir / "flake.lock").read_text())

    def test_dismissed_authentication_is_a_cancel_not_an_error(self):
        self.build()
        self.pkexec_rc.write_text("126")
        self.run_job("switch")
        s = self.eng.s
        self.assertIsNone(s.error)
        self.assertIn("Cancelled.", s.log)
        self.assertTrue(s.built)   # still waiting: you can try again
        self.assertEqual(s.steps["switch"], "idle")

    def test_denied_authentication_explains_the_agent(self):
        self.build()
        self.pkexec_rc.write_text("127")
        self.run_job("switch")
        self.assertIn("authentication agent", self.eng.s.error)
        self.assertTrue(self.eng.s.built)

    def test_a_failed_switch_keeps_the_build(self):
        self.build()
        self.pkexec_rc.write_text("1")
        self.run_job("switch")
        self.assertIn("exit status 1", self.eng.s.error)
        self.assertTrue(self.eng.s.built)

    def test_failed_units_still_count_as_a_switch(self):
        self.build()
        self.pkexec_rc.with_name("pkexec.rc.activate").write_text("4")
        self.run_job("switch")
        s = self.eng.s
        self.assertIsNone(s.error)
        self.assertTrue(any("some units failed" in line for line in s.log))
        self.assertFalse(s.built)

    def test_a_missing_helper_is_explained(self):
        self.build()
        del os.environ["NIXOS_UPDATER_HELPER"]
        self.run_job("switch")
        self.assertIn("polkit helper", self.eng.s.error)

    def test_cancel_is_ignored_while_switching(self):
        self.build()
        slow = self.pkexec_rec.parent / "pkexec"
        slow.write_text("#!/bin/sh\nsleep 1\ntouch " + str(self.dir / "switched") + "\n")
        self.eng.start("switch")
        self.wait_for_step("switch")
        self.eng.cancel()
        for _ in range(100):
            if not self.eng.s.running:
                break
            time.sleep(0.05)
        self.assertTrue((self.dir / "switched").exists())
        self.assertNotIn("Cancelled.", self.eng.s.log)


if __name__ == "__main__":
    unittest.main()
