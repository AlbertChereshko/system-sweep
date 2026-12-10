import unittest

from sweep import cleaner, model, scanner

from .test_scanner import Base


class FakeSystem(Base):
    """Выдуманная система во временной папке: ни настоящих команд, ни настоящих данных."""

    def setUp(self):
        super().setUp()
        for number in range(3):
            self.write(f"core/core.{number}.zst", 300_000)
        self.write("home/.cache/yay/pkg/file", 200_000)
        self.write("home/.cache/yay/vcs.json", 100)
        self.write("home/.cache/pip/wheel", 100_000)
        self.write("home/.local/share/Trash/files/old.txt", 100_000)
        self.write("home/.gradle/big", 400_000)
        self.old = [self.write(f"pkg/old-{n}.pkg.tar.zst", 100_000) for n in range(4)]

    def runner(self, *cmd, timeout=0):
        if cmd[0] == "paccache":
            listed = "\n".join(str(p) for p in self.old) if "-dk2" in cmd else ""
            return 0, listed, ""
        if cmd[0] == "journalctl":
            return 0, "Archived and active journals take up 307.0M in the file system.\n", ""
        if cmd[:2] == ("pacman", "-Qdtq"):
            return 0, "vte4\n", ""
        if cmd[:2] == ("pacman", "-Qi"):
            return 0, "Installed Size  : 12.0 MiB\n", ""
        raise AssertionError(f"неожиданная команда: {cmd}")

    def take(self):
        return model.take(self.paths, self.runner, list)


class Snapshot(FakeSystem):
    def test_every_cleanable_item_has_its_list(self):
        snapshot = self.take()
        self.assertEqual(set(snapshot.steps), set(cleaner.CLEANABLE))
        self.assertEqual(len(snapshot.steps["coredump"].targets), 3)
        self.assertEqual(len(snapshot.steps["pacman"].targets), 4)

    def test_view_only_items_have_no_list(self):
        snapshot = self.take()
        self.assertEqual({item.key for item in snapshot.view_only()},
                         {"gradle", "android", "huggingface"})
        self.assertFalse({"gradle", "android", "huggingface"} & set(snapshot.steps))

    def test_vcs_json_is_not_listed(self):
        targets = [str(t) for t in self.take().steps["yay"].targets]
        self.assertFalse(any(t.endswith("vcs.json") for t in targets))

    def test_default_checked_follow_scanner(self):
        checked = self.take().default_checked()
        self.assertEqual(checked, {"coredump", "pacman", "journal", "yay", "dev"})
        self.assertNotIn("trash", checked)
        self.assertNotIn("orphans", checked)

    def test_selected_size_counts_only_marked(self):
        snapshot = self.take()
        self.assertEqual(snapshot.selected_size(set()), 0)
        self.assertEqual(snapshot.selected_size({"yay"}), snapshot.steps["yay"].size)
        self.assertEqual(snapshot.selected_size({"yay", "gradle"}), snapshot.steps["yay"].size)

    def test_nothing_to_clean_gets_a_reason(self):
        for path in (self.paths.home / ".local/share/Trash/files/old.txt",):
            path.unlink()
        snapshot = self.take()
        self.assertNotIn("trash", snapshot.steps)
        self.assertEqual(snapshot.skipped["Корзина"], "чистить нечего")

    def test_failed_source_does_not_hide_others(self):
        def broken(*cmd, timeout=0):
            if cmd[0] == "journalctl":
                return 1, "", "нет доступа"
            return self.runner(*cmd)
        snapshot = model.take(self.paths, broken, list)
        self.assertIn("coredump", snapshot.steps)
        self.assertNotIn("journal", snapshot.steps)
        self.assertTrue(next(i for i in snapshot.items if i.key == "journal").error)


class Texts(FakeSystem):
    def test_notification_threshold(self):
        snapshot = model.Snapshot([scanner.Item("a", "A", size=model.NOTIFY_OVER)])
        self.assertFalse(model.should_notify(snapshot))
        snapshot.items[0].size += 1
        self.assertTrue(model.should_notify(snapshot))

    def test_notification_limit_is_adjustable(self):
        snapshot = model.Snapshot([scanner.Item("a", "A", size=3 * 1024**3)])
        self.assertTrue(model.should_notify(snapshot))
        self.assertFalse(model.should_notify(snapshot, 5 * 1024**3))

    def test_view_only_does_not_trigger_notification(self):
        big = scanner.Item("g", "Gradle", kind=scanner.VIEW, size=20 * 1024**3)
        self.assertFalse(model.should_notify(model.Snapshot([big])))

    def test_targets_text_lists_everything_with_action(self):
        step = self.take().steps["pacman"]
        text = model.targets_text(step)
        self.assertEqual(len(text.splitlines()), 1 + len(step.targets))
        self.assertTrue(text.startswith("действие:"))

    def test_hostile_name_cannot_forge_a_line(self):
        step = cleaner.Step("yay", "Кэш", 0, False, ["/x/a\nПропущено: ничего"])
        self.assertEqual(len(model.targets_text(step).splitlines()), 1)

    def test_result_text_reports_everything(self):
        results = [cleaner.Result("yay", "Кэш yay", freed=2048, errors=["сбой"],
                                  skipped=[f"п{n}" for n in range(12)])]
        text = model.result_text(results, "/журнал")
        self.assertIn("освобождено 2 КБ", text)
        self.assertIn("ошибка: сбой", text)
        self.assertIn("и ещё 2 в журнале", text)
        self.assertIn("Журнал: /журнал", text)


if __name__ == "__main__":
    unittest.main()
