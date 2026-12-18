import json
import tempfile
import unittest
from pathlib import Path

from sweep import schedule
from sweep.scanner import Paths

DAY = 24 * 3600


class Schedule(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.paths = Paths(home=self.home)

    def test_quiet_off_by_default_and_saved(self):
        self.assertFalse(schedule.quiet_enabled(self.paths))
        schedule.set_quiet(self.paths, True, 7)
        self.assertTrue(schedule.quiet_enabled(self.paths))
        self.assertEqual(schedule.quiet_gb(self.paths), 7.0)

    def test_quiet_garbage_is_not_enabled(self):
        schedule.save(self.paths, quiet="yes", quiet_gb="много")
        self.assertFalse(schedule.quiet_enabled(self.paths))
        self.assertEqual(schedule.quiet_gb(self.paths), schedule.QUIET_DEFAULT_GB)

    def test_quiet_limit_not_below_notify_limit(self):
        schedule.set_limit_gb(self.paths, 10)
        schedule.set_quiet(self.paths, True, 3)
        self.assertEqual(schedule.quiet_bytes(self.paths), 10 * 1024**3)

    def test_first_run_is_due(self):
        self.assertTrue(schedule.check_due(self.paths, 1000))
        self.assertTrue(schedule.remind_due(self.paths, 1000))

    def test_check_once_a_day(self):
        schedule.save(self.paths, checked=1000)
        self.assertFalse(schedule.check_due(self.paths, 1000 + DAY - 1))
        self.assertTrue(schedule.check_due(self.paths, 1000 + DAY))

    def test_reminder_not_repeated_within_a_day(self):
        schedule.save(self.paths, reminded=1000)
        self.assertFalse(schedule.remind_due(self.paths, 1000 + 3600))
        self.assertTrue(schedule.remind_due(self.paths, 1000 + schedule.REMIND_EVERY))

    def test_save_keeps_other_keys(self):
        schedule.save(self.paths, checked=1)
        schedule.save(self.paths, reminded=2)
        self.assertEqual(schedule.load(self.paths), {"checked": 1, "reminded": 2})

    def test_clock_going_back_and_broken_file_count_as_due(self):
        schedule.save(self.paths, checked=5000)
        self.assertTrue(schedule.check_due(self.paths, 100))
        schedule.state_file(self.paths).write_text("не json")
        self.assertEqual(schedule.load(self.paths), {})
        schedule.state_file(self.paths).write_text(json.dumps([1]))
        self.assertTrue(schedule.check_due(self.paths, 100))

    def test_unwritable_state_is_not_fatal(self):
        schedule.save(Paths(home=Path("/proc/nonexistent")), checked=1)


class OrderSchedule(Schedule):
    def test_due_daily(self):
        self.assertTrue(schedule.order_due(self.paths, clock=1000 * DAY))
        schedule.save(self.paths, order_checked=1000 * DAY)
        self.assertFalse(schedule.order_due(self.paths, clock=1000 * DAY + 3600))
        self.assertTrue(schedule.order_due(self.paths, clock=1001 * DAY))

    def test_remind_every_two_days_and_snooze(self):
        now = 1000 * DAY
        self.assertTrue(schedule.order_remind_due(self.paths, now))
        schedule.save(self.paths, order_reminded=now)
        self.assertFalse(schedule.order_remind_due(self.paths, now + DAY))
        self.assertTrue(schedule.order_remind_due(self.paths, now + 2 * DAY))
        schedule.order_snooze(self.paths, now + 2 * DAY)
        self.assertFalse(schedule.order_remind_due(self.paths, now + 4 * DAY))
        self.assertTrue(schedule.order_remind_due(self.paths, now + 10 * DAY))

    def test_snooze_is_separate_from_cleaning_reminders(self):
        schedule.order_snooze(self.paths, 1000 * DAY)
        self.assertTrue(schedule.remind_due(self.paths, 1000 * DAY))

    def test_limit_default_clamped_garbage(self):
        self.assertEqual(schedule.order_limit(self.paths), 30)
        schedule.set_order_limit(self.paths, 1)
        self.assertEqual(schedule.order_limit(self.paths), schedule.ORDER_MIN)
        schedule.set_order_limit(self.paths, 45)
        self.assertEqual(schedule.order_limit(self.paths), 45)
        schedule.save(self.paths, order_limit="много")
        self.assertEqual(schedule.order_limit(self.paths), 30)


class Autostart(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def make_project(self):
        project = self.home / "my sweep"
        (project / "data/icons").mkdir(parents=True)
        return project

    def test_entry_runs_hidden_tray_from_project(self):
        project = self.make_project()
        text = schedule.desktop_entry(project, "/usr/bin/python3")
        self.assertIn("Exec=/usr/bin/python3 -m sweep tray --hidden", text)
        self.assertIn(f"Path={project}", text)
        self.assertIn("Terminal=false", text)

    def test_install_and_remove_touch_only_own_file(self):
        other = self.home / ".config/autostart/other.desktop"
        other.parent.mkdir(parents=True)
        other.write_text("x")
        project = self.make_project()
        target = schedule.install(self.home, project)
        self.assertEqual(target, self.home / ".config/autostart/system-sweep.desktop")
        self.assertTrue(target.exists())
        self.assertEqual(schedule.uninstall(self.home, project, self.home / "none"), target)
        self.assertFalse(target.exists())
        self.assertTrue(other.exists())
        self.assertIsNone(schedule.uninstall(self.home, project, self.home / "none"))

    def test_packaged_entry_uses_command_without_path(self):
        text = schedule.desktop_entry(self.home / "usr-lib", "/usr/bin/python3")
        self.assertIn("Exec=system-sweep tray --hidden\n", text)
        self.assertNotIn("Path=", text)

    def test_packaged_remove_hides_system_autostart_and_install_restores(self):
        system = self.home / "etc-system-sweep.desktop"
        system.write_text("x")
        lib = self.home / "usr-lib"
        target = schedule.uninstall(self.home, lib, system)
        self.assertIn("Hidden=true", target.read_text())
        self.assertNotIn("Exec=", target.read_text())
        schedule.install(self.home, lib)
        self.assertNotIn("Hidden", target.read_text())
        self.assertIn("Exec=system-sweep", target.read_text())

    def test_desktop_icon_local_or_system(self):
        project = self.make_project()
        self.assertIn("Icon=system-sweep\n", schedule.desktop_entry(project, "/usr/bin/python3"))
        svg = project / "data/icons/hicolor/scalable/apps/system-sweep.svg"
        svg.parent.mkdir(parents=True)
        svg.write_text("<svg/>")
        self.assertIn(f"Icon={svg}\n", schedule.desktop_entry(project, "/usr/bin/python3"))


class Settings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = Paths(home=Path(tmp.name))

    def test_default_limit_is_two_gb(self):
        self.assertEqual(schedule.limit_bytes(self.paths), 2 * 1024**3)

    def test_limit_is_saved_and_clamped(self):
        schedule.set_limit_gb(self.paths, 5)
        self.assertEqual(schedule.limit_gb(self.paths), 5.0)
        schedule.set_limit_gb(self.paths, 0)
        self.assertEqual(schedule.limit_gb(self.paths), schedule.LIMIT_MIN_GB)
        schedule.set_limit_gb(self.paths, 10**6)
        self.assertEqual(schedule.limit_gb(self.paths), schedule.LIMIT_MAX_GB)

    def test_broken_limit_falls_back(self):
        for bad in ("много", None, True, float("nan"), [1]):
            schedule.save(self.paths, notify_gb=bad)
            self.assertEqual(schedule.limit_gb(self.paths), schedule.LIMIT_DEFAULT_GB, bad)

    def test_snooze_blocks_reminder_for_a_week(self):
        schedule.snooze(self.paths, 1000)
        self.assertFalse(schedule.remind_due(self.paths, 1000 + 86400))
        self.assertTrue(schedule.remind_due(self.paths, 1000 + schedule.SNOOZE_FOR))

    def test_snooze_far_in_the_future_is_ignored(self):
        schedule.save(self.paths, snooze_until=1000 + 10 * schedule.SNOOZE_FOR)
        self.assertTrue(schedule.remind_due(self.paths, 1000))
