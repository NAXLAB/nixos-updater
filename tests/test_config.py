"""Settings: the file, the NixOS module's overrides, directories and the schedule."""
import json, os, unittest
from datetime import datetime, timedelta

from support import Base, config
import time


class Settings(Base):
    def test_roundtrip_and_defaults(self):
        self.cfg.custom = {"update": "x"}
        self.cfg.save()
        c = config.Config.load()
        self.assertEqual(c.command("update"), "x")
        self.assertEqual(c.command("build"), "")   # no built-in commands

    def test_module_settings_win_and_are_not_saved(self):
        config.MANAGED_FILE.write_text(json.dumps({"auto_build": False, "check_frequency": "daily", "bogus": 1}))
        config.CONFIG_FILE.unlink(missing_ok=True)
        c = config.Config.load()
        self.assertFalse(c.auto_build)
        self.assertEqual(c.check_frequency, "daily")
        self.assertEqual(c.managed_keys, {"auto_build", "check_frequency"})
        self.assertTrue(c.is_managed("auto_build"))
        self.assertFalse(c.is_managed("directory"))
        c.auto_build = True
        c.save()
        self.assertNotIn("auto_build", json.loads(config.CONFIG_FILE.read_text()))

    def test_saving_merges_changes_from_other_processes(self):
        c1 = config.Config.load(); c1.save()
        c2 = config.Config.load()
        c2.last_check = 123.0; c2.save()          # e.g. the scheduled run
        c1.auto_build = False; c1.save()          # the window, which loaded earlier
        c3 = config.Config.load()
        self.assertEqual((c3.last_check, c3.auto_build), (123.0, False))
        c1.sync_times()
        self.assertEqual(c1.last_check, 123.0)

    def test_values_of_the_wrong_type_fall_back(self):
        config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_FILE.write_text(json.dumps({"check_frequency": "hourly", "check_time": "x", "auto_build": "yes",
                                                  "custom": {"update": 5}, "directory": 3}))
        c = config.Config.load()
        self.assertEqual((c.check_frequency, c.check_time, c.auto_build, c.custom), ("weekly", "03:00", True, {}))
        self.assertIsInstance(c.directory, str)

    def test_settings_of_older_versions_are_dropped_from_the_saved_file(self):
        config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_FILE.write_text(json.dumps({"gc_days": 7, "auto_build": False,
                                                  "custom": {"update": "u", "switch": "sudo nixos-rebuild switch"}}))
        c = config.Config.load()
        self.assertEqual(c.custom, {"update": "u"})
        c.save()
        saved = json.loads(config.CONFIG_FILE.read_text())
        self.assertNotIn("gc_days", saved)
        self.assertEqual(saved["custom"], {"update": "u"})
        self.assertIs(saved["auto_build"], False)


class Directory(Base):
    def test_it_must_be_absolute_and_nonempty(self):
        self.assertIsNone(config.normalise_directory(""))
        self.assertIsNone(config.normalise_directory("  "))
        self.assertIsNone(config.normalise_directory("relative/dir"))
        self.assertEqual(config.normalise_directory("~/nixos-config"), os.path.expanduser("~/nixos-config"))
        self.assertEqual(config.normalise_directory("/etc/nixos/../nixos/"), "/etc/nixos")

    def test_an_empty_directory_in_the_file_falls_back_to_the_default(self):
        config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_FILE.write_text(json.dumps({"directory": ""}))
        self.assertEqual(config.Config.load().directory, config.Config().directory)


class CheckTime(Base):
    def load(self, value):
        config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.CONFIG_FILE.write_text(json.dumps({"check_time": value}))
        return config.Config.load().check_time

    def test_whole_hours_are_accepted(self):
        self.assertEqual(self.load("13:00"), "13:00")
        self.assertEqual(self.load("00:00"), "00:00")

    def test_anything_else_falls_back(self):
        for bad in ("03:30", "25:00", "3:00", "03:00:00", "noon", 3):
            self.assertEqual(self.load(bad), "03:00", bad)

    def test_the_window_offers_only_whole_hours(self):
        self.assertEqual(len(config.CHECK_TIMES), 24)
        self.assertTrue(all(t.endswith(":00") for t in config.CHECK_TIMES))


class Schedule(unittest.TestCase):
    def due(self, last, now, freq="daily", at="06:00"):
        c = config.Config(check_frequency=freq, check_time=at, last_check=last.timestamp() if last else 0)
        return c.check_due(now)

    def test_defaults(self):
        noon = datetime(2026, 11, 24, 12, 0)
        self.assertTrue(config.Config(check_frequency="monthly").check_due(noon))
        self.assertFalse(config.Config(check_frequency="monthly", auto_update=False).check_due(noon))
        self.assertFalse(config.Config(check_frequency="weekly", last_check=time.time()).check_due())

    def test_it_waits_for_the_hour_but_late_is_fine(self):
        day = datetime(2026, 11, 24)
        yesterday = (day - timedelta(days=1)).replace(hour=3).timestamp()
        cfg = config.Config(check_frequency="daily", check_time="13:00", last_check=yesterday)
        self.assertFalse(cfg.check_due(day.replace(hour=12, minute=59)))
        self.assertTrue(cfg.check_due(day.replace(hour=13)))
        self.assertTrue(cfg.check_due(day.replace(hour=22)))     # late is fine (laptop was off)
        cfg.last_check = day.replace(hour=13, minute=5).timestamp()
        self.assertFalse(cfg.check_due(day.replace(hour=22)))    # already ran today

    def test_a_manual_check_before_the_hour_does_not_use_up_todays_scheduled_one(self):
        now = datetime(2026, 12, 2, 6, 0, 30)
        self.assertTrue(self.due(datetime(2026, 12, 2, 0, 3), now))
        self.assertFalse(self.due(datetime(2026, 12, 2, 6, 0, 10), now))   # already ran at 06:00
        self.assertFalse(self.due(datetime(2026, 12, 2, 8, 0), datetime(2026, 12, 2, 9, 0)))
        self.assertTrue(self.due(datetime(2026, 12, 1, 8, 0), now))        # yesterday's check
        self.assertFalse(self.due(None, datetime(2026, 12, 2, 5, 59)))     # not yet

    def test_weekly_and_monthly_wait_their_period(self):
        mon = datetime(2026, 11, 30, 6, 5)
        self.assertFalse(self.due(mon, datetime(2026, 12, 6, 12, 0), "weekly"))
        self.assertTrue(self.due(mon, datetime(2026, 12, 7, 6, 30), "weekly"))
        self.assertFalse(self.due(mon, datetime(2026, 12, 20, 7, 0), "monthly"))
        self.assertTrue(self.due(mon, datetime(2026, 12, 30, 7, 0), "monthly"))


if __name__ == "__main__":
    unittest.main()
