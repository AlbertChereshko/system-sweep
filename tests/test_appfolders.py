import io
import json
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path

from sweep import __main__ as cli
from sweep import appfolders, schedule
from sweep.scanner import Paths


def fake_gsettings(children, folders):
    """Подставной gsettings: {папка: {ключ: список}}."""
    def run(*args):
        if args[2] == "folder-children":
            return repr(children)
        key = args[1].split("/folders/")[1].rstrip("/")
        return repr(folders[key].get(args[2], []))
    return run


class AppFolders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.apps = self.home / "applications"
        self.apps.mkdir()

    def desktop(self, name, title=None, extra="", folder=None):
        (folder or self.apps).joinpath(name).write_text(
            f"[Desktop Entry]\nType=Application\nName={title or name}\n{extra}\n[Desktop Action x]\nName=Other\n")

    def test_lists_only_visible_apps_outside_folders(self):
        self.desktop("in.desktop", "In")
        self.desktop("out.desktop", "Out")
        self.desktop("hidden.desktop", "Hidden", "NoDisplay=true")
        self.desktop("kde.desktop", "Kde", "OnlyShowIn=KDE;")
        run = fake_gsettings(["a"], {"a": {"apps": ["in.desktop"]}})
        self.assertEqual(appfolders.unfiled(self.home, run, [self.apps]), [("out.desktop", "Out")])

    def test_folder_takes_app_by_category_unless_excluded(self):
        self.desktop("tool.desktop", "Tool", "Categories=System;Monitor;")
        self.desktop("skip.desktop", "Skip", "Categories=System;")
        run = fake_gsettings(["s"], {"s": {"categories": ["System"], "excluded-apps": ["skip.desktop"]}})
        self.assertEqual(appfolders.unfiled(self.home, run, [self.apps]), [("skip.desktop", "Skip")])

    def test_user_file_overrides_system_one(self):
        user, system = self.home / "user", self.home / "system"
        user.mkdir(), system.mkdir()
        self.desktop("x.desktop", "Hidden by user", "NoDisplay=true", user)
        self.desktop("x.desktop", "System", folder=system)
        run = fake_gsettings(["a"], {"a": {}})
        self.assertEqual(appfolders.unfiled(self.home, run, [user, system]), [])

    def test_gnome_not_answering_gives_nothing(self):
        def broken(*args):
            raise OSError("нет gsettings")
        self.desktop("out.desktop")
        self.assertEqual(appfolders.unfiled(self.home, broken, [self.apps]), [])

    def test_new_ones_skips_seen(self):
        items = [("a.desktop", "A"), ("b.desktop", "B")]
        self.assertEqual(appfolders.new_ones(items, {"a.desktop"}), [("b.desktop", "B")])


class AppsState(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = Paths(home=Path(tmp.name))

    def test_first_run_has_no_baseline(self):
        self.assertIsNone(schedule.apps_seen(self.paths))
        self.assertTrue(schedule.apps_due(self.paths, 1000))

    def test_saved_and_checked_once_a_day(self):
        schedule.set_apps_seen(self.paths, ["b", "a", "a"])
        self.assertEqual(schedule.apps_seen(self.paths), {"a", "b"})
        self.assertFalse(schedule.apps_due(self.paths))

    def test_garbage_state_is_baseline(self):
        schedule.save(self.paths, apps_seen="много")
        self.assertIsNone(schedule.apps_seen(self.paths))

    def test_cli_marks_seen_and_flags_new(self):
        items = [("a.desktop", "A"), ("b.desktop", "B")]
        args = Namespace(as_json=True, seen=False)
        schedule.set_apps_seen(self.paths, ["a.desktop"])
        out = io.StringIO()
        with redirect_stdout(out):
            cli.apps(args, self.paths, items)
        self.assertEqual([x["new"] for x in json.loads(out.getvalue())], [False, True])
        with redirect_stdout(io.StringIO()):
            cli.apps(Namespace(as_json=True, seen=True), self.paths, items)
        self.assertEqual(schedule.apps_seen(self.paths), {"a.desktop", "b.desktop"})


if __name__ == "__main__":
    unittest.main()
