import shutil
import unittest
from unittest import mock

try:
    from sweep import tray

    Gtk = tray.Gtk  # версию GTK выбирает tray, поэтому gi здесь не импортируем
    HAVE_DISPLAY = Gtk.init_check()[0]
except (ImportError, ValueError):
    HAVE_DISPLAY = False

from sweep import cleaner, health, history, model, schedule

from .test_model import FakeSystem


def forbidden(*args, **kwargs):
    raise AssertionError("pkexec не должен запускаться")


def now(job, done):
    """Вместо потока: всё в том же вызове, чтобы тест видел результат."""
    try:
        outcome = (job(), None)
    except Exception as exc:  # noqa: BLE001
        outcome = (None, exc)
    done(*outcome)


@unittest.skipUnless(HAVE_DISPLAY, "нужен экран и GTK")
class Window(FakeSystem):
    app = None

    @classmethod
    def setUpClass(cls):
        # На шине одно приложение на процесс, поэтому общее для всех тестов.
        with mock.patch.object(tray, "work", now):
            cls.app = tray.App(tray.Paths(home=tray.Path("/nonexistent")),
                               scan_job=lambda paths: model.Snapshot([]),
                               elevated=forbidden, app_id="local.system-sweep-tests",
                               health_job=lambda: health.Health())
            cls.app.register(None)  # запускает startup: окно, значок, первая проверка
        cls.window = cls.app.window

    @classmethod
    def tearDownClass(cls):
        cls.window.destroy()

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(tray, "work", now)
        patch.start()
        self.addCleanup(patch.stop)
        self.notes = []
        self.app.paths, self.app.notify = self.paths, self.notes.append
        self.app.scan_job = lambda paths: model.take(paths, self.runner, list)
        self.health_notes = []
        self.app.health_job = lambda: health.Health(pacman=3)
        self.app.notify_health = self.health_notes.append
        self.app.check()

    def dialog(self, answer):
        patch = mock.patch.object(Gtk.Dialog, "run", return_value=answer)
        patch.start()
        self.addCleanup(patch.stop)

    def test_updates_shown_in_window_and_menu(self):
        self.assertIn("Ждут обновления: 3", self.window.health_label.get_text())
        self.assertEqual(self.app.health_item.get_label(), "Обновлений: 3")

    def test_update_opens_terminal_only_on_click(self):
        with mock.patch.object(tray.Gio.Subprocess, "new") as spawn, \
                mock.patch.object(tray.health, "terminal_command", return_value=["ghostty", "-e", "x"]):
            self.app.check()
            spawn.assert_not_called()
            self.window.update_button.clicked()
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args[0][0], ["ghostty", "-e", "x"])

    def test_reboot_notification_once_a_day(self):
        self.app.health_ready(health.Health(reboot=True), None, True)
        self.app.health_ready(health.Health(reboot=True), None, True)
        self.assertEqual(len(self.health_notes), 1)
        self.assertIn("warning", self.window.health_label.get_style_context().list_classes())

    def test_flatpak_auto_only_when_enabled_and_once_a_day(self):
        updated = []
        self.app.flatpak_job = lambda: updated.append(1) or 1
        with mock.patch.object(self.app, "metered", return_value=False), \
                mock.patch.object(self.app, "send_note"):
            self.app.health_ready(health.Health(flatpak=1), None, True)
            self.assertEqual(updated, [])  # галочки нет
            schedule.set_flatpak_auto(self.paths, True)
            self.app.health_ready(health.Health(flatpak=1), None, True)
            self.app.health_ready(health.Health(flatpak=1), None, True)
        self.assertEqual(updated, [1])

    def test_flatpak_auto_waits_on_metered_network(self):
        updated = []
        self.app.flatpak_job = lambda: updated.append(1) or 1
        schedule.set_flatpak_auto(self.paths, True)
        with mock.patch.object(self.app, "metered", return_value=True):
            self.app.health_ready(health.Health(flatpak=2), None, True)
        self.assertEqual(updated, [])

    def test_trend_and_hint_follow_history(self):
        self.assertFalse(self.window.trend.get_visible())  # истории ещё нет
        self.assertFalse(self.window.hint.get_visible())
        self.window.show_snapshot(self.app.snapshot, "за 3 дн.: тест", "подсказка")
        self.assertTrue(self.window.trend.get_visible())
        self.assertEqual(self.window.hint.get_text(), "подсказка")

    def test_twice_unchecked_item_comes_unchecked(self):
        key = next(iter(self.app.snapshot.default_checked()))
        for _ in range(history.DECLINED_AFTER):
            history.record_decision(self.paths, {key}, set())
        self.window.show_snapshot(self.app.snapshot)
        self.assertNotIn(key, self.window.checked)

    def test_startup_fills_window_and_menu(self):
        self.assertIn("Можно освободить", self.window.total.get_text())
        self.assertIn("Можно освободить", self.app.total_item.get_label())
        self.assertEqual(self.window.checked, self.app.snapshot.default_checked())

    def test_menu_clean_item_follows_marked_items(self):
        self.assertTrue(self.app.clean_item.get_sensitive())
        self.assertIn("Очистить отмеченное (", self.app.clean_item.get_label())
        self.window.checked.clear()
        self.window.refresh_controls()
        self.assertFalse(self.app.clean_item.get_sensitive())
        self.assertEqual(self.app.clean_item.get_label(), "Очистить отмеченное…")

    def test_menu_clean_asks_through_window_dialog(self):
        self.dialog(Gtk.ResponseType.CANCEL)  # список показан, пользователь отказался
        with mock.patch.object(self.window, "ask_clean", wraps=self.window.ask_clean) as ask:
            self.app.clean_item.emit("activate")
        ask.assert_called_once()
        self.assertFalse(self.window.busy)

    def test_dark_theme_follows_gnome_setting(self):
        gnome = getattr(self.app, "gnome_settings", None)
        if gnome is None:
            self.skipTest("нет настроек GNOME")
        dark = Gtk.Settings.get_default().get_property("gtk-application-prefer-dark-theme")
        self.assertEqual(dark, gnome.get_string("color-scheme") == "prefer-dark")

    def test_notification_only_over_threshold(self):
        self.assertEqual(self.notes, [])  # в выдуманных данных меньше 2 ГБ
        self.app.snapshot.items[0].size = model.NOTIFY_OVER + 1
        self.app.checked(self.app.snapshot, None, True)
        self.assertEqual(len(self.notes), 1)
        self.app.checked(self.app.snapshot, None, False)
        self.assertEqual(len(self.notes), 1)

    def test_unticking_changes_total_and_button(self):
        before = self.window.marked.get_text()
        self.window.checked.clear()
        self.window.refresh_controls()
        self.assertEqual(self.window.marked.get_text(), "Отмечено: 0 Б")
        self.assertNotEqual(before, self.window.marked.get_text())
        self.assertFalse(self.window.clean.get_sensitive())

    def test_view_only_items_have_no_checkbox_and_are_never_cleaned(self):
        self.window.checked = {"gradle", "android", "huggingface"}
        self.dialog(Gtk.ResponseType.ACCEPT)
        self.window.ask_clean()
        self.assertTrue((self.paths.home / ".gradle/big").exists())

    def test_cancel_deletes_nothing(self):
        self.dialog(Gtk.ResponseType.CANCEL)
        self.window.ask_clean()
        self.assertTrue((self.paths.home / ".cache/yay/pkg/file").exists())
        self.assertFalse(self.paths.log.exists())

    def test_accept_deletes_what_was_listed_and_logs(self):
        self.window.checked = {"yay", "trash"}
        self.dialog(Gtk.ResponseType.ACCEPT)
        self.window.ask_clean()
        self.assertFalse((self.paths.home / ".cache/yay/pkg").exists())
        self.assertTrue((self.paths.home / ".cache/yay/vcs.json").exists())
        self.assertFalse((self.paths.home / ".local/share/Trash/files/old.txt").exists())
        self.assertTrue((self.paths.home / ".gradle/big").exists())
        self.assertIn('"event": "start"', self.paths.log.read_text(encoding="utf-8"))
        self.assertFalse(self.window.busy)

    def test_confirm_dialog_shows_every_path(self):
        steps, skipped = cleaner.build_plan(["pacman"], self.paths, self.runner, list)
        shown = []
        with mock.patch.object(Gtk.TextBuffer, "set_text", lambda _b, text: shown.append(text)):
            self.dialog(Gtk.ResponseType.CANCEL)
            self.window.confirm(steps, skipped)
        self.assertTrue(all(str(path) in shown[0] for path in self.old))

    def test_log_failure_is_shown_not_raised(self):
        shutil.rmtree(self.paths.log.parent, ignore_errors=True)  # там уже лежит state.json
        self.paths.log.parent.parent.mkdir(parents=True, exist_ok=True)
        self.paths.log.parent.write_text("файл вместо папки", encoding="utf-8")
        self.window.checked = {"yay"}
        shown = []
        patch = mock.patch.object(self.window, "message",
                                  lambda title, text, kind: shown.append((title, str(text))))
        patch.start()
        self.addCleanup(patch.stop)
        self.dialog(Gtk.ResponseType.ACCEPT)
        self.window.ask_clean()
        self.assertTrue((self.paths.home / ".cache/yay/pkg/file").exists())
        self.assertIn("ничего не удалено", shown[0][1])
        self.assertFalse(self.window.busy)

    def test_quit_is_blocked_while_busy(self):
        self.window.set_busy("Чищу…")
        self.assertFalse(self.app.quit_item.get_sensitive())
        self.window.set_busy()
        self.assertTrue(self.app.quit_item.get_sensitive())

    def test_reminder_not_repeated_on_next_check(self):
        self.app.snapshot.items[0].size = model.NOTIFY_OVER + 1
        self.app.checked(self.app.snapshot, None, True)
        self.app.checked(self.app.snapshot, None, True)
        self.assertEqual(len(self.notes), 1)

    def test_user_limit_decides_notification(self):
        self.app.snapshot.items[0].size = 3 * 1024**3
        schedule.set_limit_gb(self.paths, 5)
        self.app.checked(self.app.snapshot, None, True)
        self.assertEqual(self.notes, [])
        schedule.set_limit_gb(self.paths, 1)
        self.app.checked(self.app.snapshot, None, True)
        self.assertEqual(len(self.notes), 1)

    def test_total_shown_on_icon_and_tooltip(self):
        self.app.snapshot.items[0].size = 3 * 1024**3
        self.app.checked(self.app.snapshot, None, False)
        self.assertEqual(self.app.indicator.get_label(), tray.human(self.app.snapshot.total))
        self.assertIn("Можно освободить", self.app.indicator.get_title())
        self.assertIn("Проверено в", self.app.indicator.get_title())

    def test_settings_dialog_saves_limit(self):
        self.dialog(Gtk.ResponseType.OK)
        self.app.show_settings()
        self.assertEqual(schedule.limit_gb(self.paths), 2.0)
        self.dialog(Gtk.ResponseType.CANCEL)
        self.app.show_settings()
        self.assertEqual(schedule.limit_gb(self.paths), 2.0)

    def test_settings_dialog_keeps_quiet_off_by_default(self):
        self.dialog(Gtk.ResponseType.OK)
        self.app.show_settings()
        self.assertFalse(schedule.quiet_enabled(self.paths))

    def quiet_snapshot(self, size):
        from sweep import cleaner
        cleaner_step = cleaner.Step("yay", "Кэш сборки yay", size, False, targets=["/x"])
        return model.Snapshot([], {"yay": cleaner_step})

    def test_quiet_clean_runs_once_when_enabled_scheduled_and_over_limit(self):
        schedule.set_quiet(self.paths, True, 0.5)
        with mock.patch.object(self.app, "clean_quietly") as quiet:
            self.app.checked(self.quiet_snapshot(3 * 1024**3), None, True)
        quiet.assert_called_once()

    def test_quiet_clean_not_below_limit_not_off_not_manual(self):
        with mock.patch.object(self.app, "clean_quietly") as quiet:
            self.app.checked(self.quiet_snapshot(3 * 1024**3), None, True)  # галочка выключена
            schedule.set_quiet(self.paths, True, 5)
            self.app.checked(self.quiet_snapshot(3 * 1024**3), None, True)  # ниже порога
            schedule.set_quiet(self.paths, True, 0.5)
            self.app.checked(self.quiet_snapshot(3 * 1024**3), None, False)  # проверка вручную
        quiet.assert_not_called()

    def test_busy_builder_postpones_with_note_and_no_recheck(self):
        notes = []
        self.app.send_note = notes.append
        with mock.patch.object(self.app, "check") as check:
            self.app.quietly_cleaned(None, tray.Busy("идёт сборка"))
        self.assertIn("не выполнена", notes[0])
        check.assert_not_called()

    def test_quiet_note_mentions_kept(self):
        notes = []
        self.app.send_note = notes.append
        result = mock.Mock(freed=0, errors=[], skipped=["a изменился"])
        self.app.quietly_cleaned([result], None)
        self.assertIn("оставлено: 1", notes[0])

    def test_quiet_result_is_announced(self):
        notes = []
        self.app.send_note = notes.append
        result = mock.Mock(freed=3 * 1024**2, errors=[], skipped=[])
        self.app.quietly_cleaned([result], None)
        self.assertIn("Тихо освобождено", notes[0])
        self.app.quietly_cleaned(None, RuntimeError("сбой"))
        self.assertIn("не выполнена", notes[1])

    def test_tick_checks_only_when_a_day_has_passed(self):
        calls = []
        self.app.scan_job = lambda paths: calls.append(1) or model.Snapshot([])
        self.app.tick()
        self.assertEqual(calls, [])  # проверка была в setUp
        schedule.save(self.paths, checked=0)
        self.assertTrue(self.app.tick())
        self.assertEqual(calls, [1])

    def test_folders_dialog_is_view_only(self):
        (self.paths.home / "Big").mkdir(parents=True)
        (self.paths.home / "Big/a").write_bytes(b"x" * 8192)
        seen = []
        with mock.patch.object(tray, "work", now), \
                mock.patch.object(tray.Gtk.Dialog, "run",
                                  lambda d: seen.append(d.get_title()) or Gtk.ResponseType.CLOSE):
            self.window.show_folders()
        self.assertEqual(seen, ["Крупные папки"])
        self.assertTrue((self.paths.home / "Big/a").exists())
        self.assertFalse(self.window.busy)

    def test_folders_button_waits_while_busy(self):
        self.window.set_busy("Чищу…")
        self.assertFalse(self.window.folders.get_sensitive())
        self.window.set_busy()
        self.assertTrue(self.window.folders.get_sensitive())

    def test_hidden_start_skips_only_first_window(self):
        with mock.patch.object(self.window, "present") as present:
            self.app.hidden = True
            self.app.do_activate()
            present.assert_not_called()
            self.app.do_activate()
            present.assert_called_once()


if __name__ == "__main__":
    unittest.main()
