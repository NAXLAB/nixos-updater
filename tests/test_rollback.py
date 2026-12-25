"""Roll back flake: the app restores the flake.lock saved before the last update."""
import unittest

from support import Base, UPDATE, config


class RollBackFlake(Base):
    def test_an_update_backs_up_flake_lock_and_rolling_back_restores_it(self):
        original = (self.dir / "flake.lock").read_text()
        self.assertFalse(self.eng.s.rollback_available)   # nothing to go back to yet
        self.update_and_build()
        self.assertEqual(config.backup_path(self.dir).read_text(), original)
        self.assertTrue(self.eng.s.rollback_available)
        self.run_job("rollback")
        s = self.eng.s
        self.assertIsNone(s.error)
        self.assertEqual((self.dir / "flake.lock").read_text(), original)
        self.assertEqual(s.steps["rollback"], "done")
        self.assertIn("flake.lock restored.", s.log)
        self.assertFalse(s.rollback_available)   # lock == backup again
        self.assertEqual(s.phase(), "uptodate")

    def test_it_still_works_after_switching_to_the_update(self):
        original = (self.dir / "flake.lock").read_text()
        self.update_and_build()
        self.run_job("switch")
        self.assertIsNone(self.eng.s.error)
        self.assertTrue(self.eng.s.rollback_available)   # the switch didn't touch the backup
        self.run_job("rollback")
        self.assertEqual((self.dir / "flake.lock").read_text(), original)

    def test_an_update_that_changes_nothing_keeps_the_earlier_backup(self):
        original = (self.dir / "flake.lock").read_text()
        self.update_and_build()
        self.cfg.custom["update"] = "true"
        self.run_job("check")
        self.assertEqual(config.backup_path(self.dir).read_text(), original)
        self.assertTrue(self.eng.s.rollback_available)

    def test_a_failed_update_that_changed_the_lock_is_still_backed_up(self):
        original = (self.dir / "flake.lock").read_text()
        self.new_lock("half")
        self.cfg.custom = {"update": UPDATE + "; exit 1"}
        self.run_job("check")
        self.assertEqual(config.backup_path(self.dir).read_text(), original)
        self.assertTrue(self.eng.s.rollback_available)

    def test_without_a_backup_it_says_so(self):
        self.run_job("rollback")
        self.assertIn("no backup", self.eng.s.error)


if __name__ == "__main__":
    unittest.main()
