import os
import shutil
import unittest
from unittest import mock

try:
    from sweep import tray

    Gtk = tray.Gtk  # версию GTK выбирает tray, поэтому gi здесь не импортируем
    HAVE_DISPLAY = Gtk.init_check()[0]
except (ImportError, ValueError):
    HAVE_DISPLAY = False

from sweep import (
    act,
    autoinstall,
    cleaner,
    health,
    history,
    look,
    model,
    nightly,
    phone,
    schedule,
)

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
        self.app.news_tool = False  # на ноутбуке с пакетом она есть: тесты не зависят от этого
        self.app.read_news = forbidden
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

    def test_look_checked_only_when_enabled_and_announced(self):
        calls, notes = [], []
        found = look.Result(restored=["style-dialogs"])
        self.app.look_job = lambda ext, saved: calls.append(saved) or (found, {"mark": ["81"]})
        with mock.patch.object(look, "folder", return_value="ext"), \
                mock.patch.object(self.app, "send_note", notes.append):
            self.app.check_look()
            self.assertEqual(calls, [])  # галочки нет
            schedule.set_look(self.paths, True)
            self.app.check_look()
        self.assertEqual((calls, len(notes)), ([None], 1))
        self.assertEqual(schedule.load(self.paths)["look"], {"mark": ["81"]})

    def test_look_error_keeps_snapshot(self):
        schedule.save(self.paths, look_keep=True, look={"mark": ["80"]})
        self.app.look_checked(None, look.LookError("нет"))
        self.assertEqual(schedule.load(self.paths)["look"], {"mark": ["80"]})

    def nightly_notes(self, result):
        shown = []
        self.app.nightly_load = lambda: result
        with mock.patch.object(tray.Notify.Notification, "show", lambda note: shown.append(note)):
            self.app.checked(model.Snapshot([]), None, True)
            self.app.checked(model.Snapshot([]), None, True)
        return shown

    def test_nightly_result_is_announced_once(self):
        shown = self.nightly_notes(nightly.Night(time=100, downloaded=9, freed=10**9))
        self.assertEqual(len(shown), 1)
        self.assertIn("скачано обновлений: 9", shown[0].get_property("body"))

    def test_empty_or_skipped_night_is_quiet(self):
        self.assertEqual(self.nightly_notes(nightly.Night(time=100)), [])
        self.assertEqual(self.nightly_notes(nightly.Night(time=200, skipped="лимитный трафик")), [])
        self.assertEqual(self.nightly_notes(None), [])

    def one_click(self, summary, aur=0):
        shown, ran = [], []
        self.app.one_click = True
        self.addCleanup(setattr, self.app, "one_click", False)
        self.app.update_root = lambda progress: ran.append("root") or progress({"text": "шаг"}) or summary
        self.app.update_user = lambda: ("", aur)
        with mock.patch.object(tray.Notify.Notification, "show", lambda note: shown.append(note)), \
                mock.patch.object(tray.Gio.Subprocess, "new") as spawn:
            self.window.update_button.clicked()
            spawn.assert_not_called()  # терминала нет: всё в фоне
        self.assertFalse(self.window.busy)
        return ran, shown

    def test_one_click_update_runs_and_reports(self):
        ran, shown = self.one_click({"installed": ["linux"], "reboot": ["linux"], "errors": {}}, aur=2)
        self.assertEqual(ran, ["root"])
        body = shown[0].get_property("body")
        self.assertTrue(body.startswith("Система обновлена: пакетов 1"))
        self.assertIn("AUR: обновлений 2", body)

    def test_one_click_stop_is_reported(self):
        _, shown = self.one_click({"skipped": "нужно ваше решение: конфликт", "installed": []})
        self.assertIn("Обновление остановлено", shown[0].get_property("body"))
        self.assertIn("Обновление остановлено", self.window.status.get_text())

    def test_auto_install_result_is_announced(self):
        shown = self.nightly_notes(nightly.Night(time=100, downloaded=3, installed=["a", "b", "c"],
                                                 reboot=["linux"]))
        self.assertEqual(len(shown), 1)
        self.assertIn("поставлено обновлений: 3", shown[0].get_property("body"))
        self.assertIn("Перезагрузитесь", shown[0].get_property("body"))

    def test_auto_install_postponed_by_news_is_announced(self):
        shown = self.nightly_notes(nightly.Night(time=100, downloaded=3,
                                                 install_skipped="на archlinux.org новость: X",
                                                 news=[["X", "https://archlinux.org/news/x/"]]))
        self.assertEqual(len(shown), 1)
        self.assertIn("--news-read", shown[0].get_property("body"))

    def news_night(self):
        self.app.news_tool = True
        with mock.patch.object(tray.Notify, "get_server_caps", return_value=["actions"]), \
                mock.patch.object(tray.Notify.Notification, "add_action",
                                  lambda note, key, title, callback: self.actions.update({key: callback})):
            return self.nightly_notes(nightly.Night(time=100, downloaded=3, installed=[],
                                                    install_skipped="на archlinux.org новость: X",
                                                    news=[["X", "https://archlinux.org/news/x/"]]))

    def press(self, key):
        shown = []
        with mock.patch.object(tray.Notify, "get_server_caps", return_value=["actions"]), \
                mock.patch.object(tray.Notify.Notification, "add_action",
                                  lambda note, name, title, callback: self.actions.update({name: callback})), \
                mock.patch.object(tray.Notify.Notification, "show", lambda note: shown.append(note)), \
                mock.patch.object(tray.Gio.AppInfo, "launch_default_for_uri"):
            self.actions.pop(key)()
        return [note.get_property("body") for note in shown]

    def test_news_button_marks_and_offers_update(self):
        self.actions = {}
        shown = self.news_night()
        self.assertIn("«Прочитано»", shown[0].get_property("body"))
        self.assertNotIn("sudo", shown[0].get_property("body"))
        self.app.one_click = True
        self.addCleanup(setattr, self.app, "one_click", False)
        self.app.read_news = lambda: {"marked": [["X", "u"]], "error": ""}
        self.assertIn("Отмечено прочитанным: X", self.press("read")[0])
        self.assertIn("update", self.actions)

    def test_news_page_brings_the_button_back(self):
        self.actions = {}
        self.news_night()
        self.actions.pop("read")
        self.assertIn("Прочитали новость?", self.press("news")[0])
        self.assertIn("read", self.actions)

    def test_news_button_error_can_be_retried(self):
        self.actions = {}
        self.news_night()
        self.app.read_news = lambda: {"marked": [], "error": "запрос пароля отменён"}
        self.assertIn("не отмечены: запрос пароля отменён", self.press("read")[0])
        self.assertIn("read", self.actions)

    def test_settings_show_auto_install_state(self):
        self.dialog(Gtk.ResponseType.CANCEL)
        self.app.auto_setting = lambda: autoinstall.Setting(enabled=True)
        with mock.patch.object(tray, "nightly_timer_state", return_value="включено"):
            self.app.show_settings()  # только показ, ничего не включает

    def test_settings_show_nightly_state(self):
        self.dialog(Gtk.ResponseType.CANCEL)
        with mock.patch.object(tray, "nightly_timer_state", return_value="выключено"):
            self.app.show_settings()  # не падает и ничего не включает сам

    def test_timer_state(self):
        self.assertEqual(tray.nightly_timer_state(lambda *a, **k: (0, "enabled\n", "")), "включено")
        self.assertEqual(tray.nightly_timer_state(lambda *a, **k: (1, "disabled\n", "")), "выключено")
        self.assertEqual(tray.nightly_timer_state(lambda *a, **k: (1, "", "No such file")), "не установлено")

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


    NAME = "Снимок экрана от 2026-11-08 23-01-52.png"

    def order_fixture(self):
        self.page = self.window.order
        self.shot = self.paths.home / "Изображения/Снимки экрана" / self.NAME
        self.shot.parent.mkdir(parents=True)
        self.shot.write_bytes(b"png")
        # «Свежесть» в тестах отключена: у только что созданных файлов она настоящая.
        patch = mock.patch.object(tray.organizer, "FRESH", -10**9)
        patch.start()
        self.addCleanup(patch.stop)
        self.page.scan()

    def test_scan_lists_rule_and_preselects_it(self):
        self.order_fixture()
        self.assertEqual(self.page.checked, {"screens"})
        self.assertIn("Можно разложить: 1 шт.", self.page.summary.get_text())
        self.assertTrue(self.page.move_button.get_sensitive())
        self.assertFalse(self.page.undo_button.get_sensitive())

    def test_move_asks_first_and_cancel_moves_nothing(self):
        self.order_fixture()
        self.dialog(Gtk.ResponseType.CANCEL)
        self.page.ask_move()
        self.assertTrue(self.shot.exists())
        self.assertFalse(self.window.busy)

    def test_move_then_undo(self):
        self.order_fixture()
        self.dialog(Gtk.ResponseType.ACCEPT)
        with mock.patch.object(self.window, "message") as message:
            self.page.ask_move()
            self.assertFalse(self.shot.exists())
            self.assertEqual(message.call_args.args[0], "Готово")
            self.assertTrue(self.page.undo_button.get_sensitive())
            self.assertIn("Последний перенос", self.page.last.get_text())
            self.page.ask_undo()
        self.assertTrue(self.shot.exists())
        self.assertFalse(self.page.undo_button.get_sensitive())

    def test_undo_cancel_keeps_files_moved(self):
        self.order_fixture()
        self.dialog(Gtk.ResponseType.ACCEPT)
        with mock.patch.object(self.window, "message"):
            self.page.ask_move()
        self.dialog(Gtk.ResponseType.CANCEL)
        self.page.ask_undo()
        self.assertFalse(self.shot.exists())

    def test_buttons_wait_while_busy(self):
        self.order_fixture()
        self.window.set_busy("Чищу…")
        self.assertFalse(self.page.move_button.get_sensitive())
        self.assertFalse(self.page.recheck.get_sensitive())
        self.window.set_busy()
        self.assertTrue(self.page.move_button.get_sensitive())

    def test_unchecking_disables_move(self):
        self.order_fixture()
        self.page.checked.clear()
        self.page.refresh_controls()
        self.assertFalse(self.page.move_button.get_sensitive())

    def test_order_notice_only_over_limit_and_not_too_often(self):
        self.order_fixture()
        seen = []
        with mock.patch.object(self.app, "notify_order", seen.append):
            self.app.order_checked(5, None)             # меньше порога 30
            self.assertEqual(seen, [])
            self.app.order_checked(31, None)
            self.app.order_checked(40, None)            # слишком скоро после прошлого
        self.assertEqual(seen, [31])

    def test_order_notice_respects_snooze_and_limit_setting(self):
        self.order_fixture()
        seen = []
        schedule.set_order_limit(self.paths, 10)
        schedule.order_snooze(self.paths)
        with mock.patch.object(self.app, "notify_order", seen.append):
            self.app.order_checked(50, None)
        self.assertEqual(seen, [])
        schedule.save(self.paths, order_snooze_until=0)
        with mock.patch.object(self.app, "notify_order", seen.append):
            self.app.order_checked(12, None)
        self.assertEqual(seen, [12])

    def test_order_check_error_is_quiet_and_counts_as_checked(self):
        self.order_fixture()
        with mock.patch.object(self.app, "notify_order") as notify:
            self.app.order_checked(None, OSError("нет прав"))
        notify.assert_not_called()
        self.assertFalse(schedule.order_due(self.paths))

    def test_startup_check_runs_order_check_once_a_day(self):
        self.order_fixture()
        schedule.save(self.paths, order_checked=0)
        with mock.patch.object(self.app, "check_order") as check:
            self.app.checked(self.app.snapshot, None, True)
            check.assert_called_once()
        schedule.save(self.paths, order_checked=tray.time.time())
        with mock.patch.object(self.app, "check_order") as check:
            self.app.checked(self.app.snapshot, None, True)
            check.assert_not_called()

    def test_show_order_switches_tab(self):
        self.order_fixture()
        self.window.notebook.set_current_page(0)
        with mock.patch.object(self.window, "present"):
            self.window.show_order()
        self.assertEqual(self.window.notebook.get_current_page(), 1)

    def test_trash_rows_unchecked_and_button_waits_for_check(self):
        self.order_fixture()
        old = tray.time.time() - 10 * 86400
        junk = self.paths.home / "old.bak"
        junk.write_bytes(b"x")
        os.utime(junk, (old, old))
        self.page.scan()
        self.assertEqual(self.page.trash_checked, set())
        self.assertFalse(self.page.trash_button.get_sensitive())
        self.page.trash_toggled(Gtk.CheckButton(active=True), "junk")
        self.assertTrue(self.page.trash_button.get_sensitive())

    def test_trash_asks_first_then_undo(self):
        self.order_fixture()
        old = tray.time.time() - 10 * 86400
        junk = self.paths.home / "old.bak"
        junk.write_bytes(b"x")
        os.utime(junk, (old, old))
        self.page.scan()
        self.page.trash_checked = {"junk"}
        self.dialog(Gtk.ResponseType.CANCEL)
        self.page.ask_trash()
        self.assertTrue(junk.exists())
        self.dialog(Gtk.ResponseType.ACCEPT)
        with mock.patch.object(self.window, "message") as message:
            self.page.ask_trash()
            self.assertFalse(junk.exists())
            self.assertIn("Положено в корзину: 1", message.call_args.args[1])
            self.assertTrue(self.page.undo_button.get_sensitive())
            self.page.ask_undo()
        self.assertTrue(junk.exists())

    def test_trash_nothing_checked_in_new_scan(self):
        self.order_fixture()
        self.page.trash_checked = {"junk"}
        self.page.scan()
        self.assertEqual(self.page.trash_checked, set())

    def test_first_look_scans_once(self):
        self.order_fixture()
        self.page.looked = False
        with mock.patch.object(self.page, "scan") as scan:
            self.page.first_look()
            self.page.looked = True
            self.page.first_look()
        scan.assert_called_once()

    # --- разбор файлов --------------------------------------------------------

    def review_fixture(self):
        self.rpage = self.window.review
        home = self.paths.home
        self.installer = home / "Загрузки/setup.AppImage"
        self.clip = home / "Загрузки/clip.mp4"
        for path in (self.installer, self.clip):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * 10)
        (home / "Видео").mkdir()
        old = 0  # 1970 год: установщик «старый», ctime тоже не мешает
        for path in (self.installer, self.clip):
            os.utime(path, (old, old))
        patch = mock.patch.object(tray.review, "FRESH", -10**12)
        patch.start()
        self.addCleanup(patch.stop)

    def test_review_lists_tips_by_group_and_moves_nothing(self):
        self.review_fixture()
        self.rpage.scan()
        rows = [child.tip for child in self.rpage.rows.get_children() if hasattr(child, "tip")]
        self.assertEqual({(t.path.name, t.action) for t in rows},
                         {("setup.AppImage", "delete"), ("clip.mp4", "move")})
        self.assertIn("Можно освободить", self.rpage.summary.get_text())
        self.assertIn("Загрузки", self.rpage.folders.get_text())
        self.assertTrue(self.installer.exists() and self.clip.exists())

    def test_review_show_button_only_opens_files(self):
        self.review_fixture()
        self.rpage.scan()
        row = next(c for c in self.rpage.rows.get_children() if hasattr(c, "tip"))
        button = next(w for w in row.get_children()[0].get_children()
                      if isinstance(w, Gtk.Button) and not isinstance(w, Gtk.CheckButton))
        with mock.patch.object(tray, "show_in_files") as show:
            button.clicked()
        show.assert_called_once_with(row.tip.path)
        self.assertTrue(row.tip.path.exists())

    def tip_row(self, name):
        return next(c for c in self.rpage.rows.get_children()
                    if hasattr(c, "tip") and c.tip.path.name == name)

    def test_review_checked_tips_move_trash_and_undo(self):
        self.review_fixture()
        self.rpage.scan()
        self.assertFalse(self.rpage.tips_trash.get_sensitive())
        self.assertFalse(self.rpage.tips_move.get_sensitive())
        self.tip_row("setup.AppImage").check.set_active(True)
        self.assertEqual(self.rpage.tips_trash.get_label(), "В корзину (1)…")
        self.assertFalse(self.rpage.tips_move.get_sensitive())
        self.dialog(Gtk.ResponseType.CANCEL)
        self.rpage.ask_tips(act.TRASH)
        self.assertTrue(self.installer.exists())
        self.dialog(Gtk.ResponseType.ACCEPT)
        with mock.patch.object(self.window, "message") as message, \
                mock.patch.object(tray.organizer, "FRESH", -10**12):
            self.rpage.ask_tips(act.TRASH)
            self.assertFalse(self.installer.exists())
            self.assertIn("В корзине: 1 файл", message.call_args.args[1])
            self.assertEqual(self.rpage.chosen, {})  # после проверки ничего не отмечено
            self.tip_row("clip.mp4").check.set_active(True)
            self.rpage.ask_tips(act.MOVE)
            self.assertTrue((self.paths.home / "Видео/clip.mp4").exists())
            self.assertTrue(self.rpage.tips_undo.get_sensitive())
            self.rpage.ask_undo_tips()
            self.assertTrue(self.clip.exists())
            self.rpage.ask_undo_tips()
            self.assertTrue(self.installer.exists())

    def test_review_project_file_cannot_be_checked(self):
        self.review_fixture()
        (self.paths.home / "Загрузки/.git").mkdir()
        self.rpage.scan()
        check = self.tip_row("setup.AppImage").check
        self.assertFalse(check.get_sensitive())
        self.assertIn("файл проекта", check.get_tooltip_text())

    def test_phone_asks_and_answers_only_when_enabled(self):
        calls, notes = [], []
        self.app.phone_daily = lambda paths: calls.append("daily")
        self.app.phone_collect = lambda paths: calls.append("collect") or ["В корзине: 1 файл."]
        self.app.ask_phone()
        self.app.phone_tick()
        self.assertEqual(calls, [])
        phone.turn_on(self.paths, "t")
        phone.save(self.paths, asks=[{"kind": "trash", "reply": "r", "sent": tray.time.time()}])
        with mock.patch.object(self.app, "send_note", lambda text, title="": notes.append(text)):
            self.app.ask_phone()
            self.assertTrue(self.app.phone_tick())
        self.assertEqual((calls, notes), (["daily", "collect"], ["В корзине: 1 файл."]))

    def test_review_screens_section_and_list(self):
        self.review_fixture()
        home = self.paths.home
        (home / "Документы/Pictures/.stfolder").mkdir(parents=True)
        shot = b"s" * 3000
        keep = home / "Документы/Pictures/Screenshots/Screenshot_20261201-100000.jpg"
        copy = home / "Изображения/Снимки экрана/копия.jpg"
        for path in (keep, copy):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(shot)
        os.utime(keep, (0, 0))
        self.rpage.scan()
        texts = [c.get_text() for c in self.rpage.rows.get_children()
                 if isinstance(c, Gtk.Label)]
        self.assertTrue(any(t.startswith("⇄ телефон: ~/Документы/Pictures/Screenshots")
                            for t in texts))
        self.assertIn("Одинаковых копий: 1 (3 КБ), советы по ним в «Дублях» выше.", texts)
        rows = [c.tip for c in self.rpage.rows.get_children() if hasattr(c, "tip")]
        self.assertIn(("копия.jpg", "dup", keep), [(t.path.name, t.action, t.target)
                                                   for t in rows])
        listing = self.rpage.shots.get_child().get_children()
        self.assertEqual([r.shot.path for r in listing], [copy, keep])  # копия свежее
        button = next(w for w in listing[0].get_children()
                      if isinstance(w, Gtk.Button) and not isinstance(w, Gtk.CheckButton))
        with mock.patch.object(tray, "show_in_files") as show:
            button.clicked()
        show.assert_called_once_with(copy)
        self.assertTrue(keep.exists() and copy.exists())

    def test_review_journal_statuses_and_add_new(self):
        self.review_fixture()
        home = self.paths.home
        done = home / "Скриншоты/готов.png"
        fresh = home / "Скриншоты/новый.png"
        for path, data in ((done, b"a" * 50), (fresh, b"b" * 60)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        os.utime(done, (0, 0))
        journal = home / "Документы/screenshots-todo.md"
        journal.parent.mkdir()
        journal.write_text("- [x] `готов.png` — кнопка в трее\n", encoding="utf-8")
        self.rpage.scan()
        line = self.rpage.journal_add.get_parent().get_children()[0]
        self.assertEqual(line.get_text(), "Журнал задач: готово 1, нет в журнале 1")
        self.assertIn("~/Документы/screenshots-todo.md", line.get_tooltip_text())
        self.assertEqual(self.rpage.journal_add.get_label(), "Дописать новые (1)")
        self.assertTrue(self.rpage.journal_open.get_sensitive())
        listing = self.rpage.shots.get_child().get_children()
        statuses = {r.shot.path.name: r.get_children()[3].get_text() for r in listing}
        self.assertEqual(statuses, {"новый.png": "—", "готов.png": "✓ готово"})
        self.assertEqual(listing[1].get_children()[3].get_tooltip_text(),
                         "Готово: кнопка в трее")
        self.rpage.journal_add.clicked()
        self.assertTrue(journal.read_text(encoding="utf-8").startswith(
            "- [x] `готов.png` — кнопка в трее\n\n## Новые скриншоты, "))
        self.assertIn("- [ ] `новый.png` — \n", journal.read_text(encoding="utf-8"))
        self.assertEqual(self.rpage.journal_add.get_label(), "Дописать новые")
        self.assertFalse(self.rpage.journal_add.get_sensitive())
        self.assertTrue(done.exists() and fresh.exists())
        with mock.patch.object(tray.Gio.AppInfo, "launch_default_for_uri") as launch:
            self.rpage.journal_open.clicked()
        launch.assert_called_once()
        self.assertTrue(launch.call_args[0][0].endswith("screenshots-todo.md"))

    def done_fixture(self):
        self.review_fixture()
        home = self.paths.home
        shot = home / "Скриншоты/готов.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        shot.write_bytes(b"a" * 50)
        journal = home / "Документы/screenshots-todo.md"
        journal.parent.mkdir(exist_ok=True)
        journal.write_text("- [x] `готов.png` — кнопка в трее\n", encoding="utf-8")
        return shot, home / "Скриншоты/Можно удалить/готов.png"

    def test_review_done_move_asks_then_moves_and_undo_returns(self):
        shot, target = self.done_fixture()
        self.rpage.scan()
        line = self.rpage.done_move.get_parent().get_children()[0]
        self.assertEqual(line.get_text(), "«Можно удалить»: готово к переносу: 1")
        self.assertEqual(self.rpage.done_move.get_label(), "Перенести готовые (1)…")
        self.assertFalse(self.rpage.done_undo.get_sensitive())
        self.dialog(Gtk.ResponseType.ACCEPT)
        with mock.patch.object(self.window, "message") as message, \
                mock.patch.object(self.app, "send_note") as note:
            self.rpage.done_move.clicked()
        self.assertFalse(shot.exists())
        self.assertEqual(target.read_bytes(), b"a" * 50)
        note.assert_called_once()
        self.assertIn("Выполнено: кнопка в трее.", note.call_args[0][0])
        self.assertIn("Выполнено: кнопка в трее.", message.call_args[0][1])
        listing = self.rpage.shots.get_child().get_children()
        self.assertEqual(listing[0].get_children()[3].get_text(), tray.SHOT_PARKED)
        self.assertTrue(self.rpage.done_undo.get_sensitive())
        self.assertFalse(self.rpage.done_move.get_sensitive())
        with mock.patch.object(self.window, "message"):
            self.rpage.done_undo.clicked()
        self.assertTrue(shot.exists())
        self.assertFalse(target.exists())

    def test_review_done_move_cancel_moves_nothing(self):
        shot, target = self.done_fixture()
        self.rpage.scan()
        self.dialog(Gtk.ResponseType.CANCEL)
        with mock.patch.object(self.app, "send_note") as note:
            self.rpage.done_move.clicked()
        self.assertTrue(shot.exists())
        self.assertFalse(target.exists())
        note.assert_not_called()
        self.assertTrue(self.rpage.done_move.get_sensitive())

    def test_done_notification_once_per_task(self):
        from sweep import review as rv
        shot = rv.Shot(tray.Path("/x/готов.png"), 1, 0, False, status="done", task="кнопка")
        notes = []
        with mock.patch.object(self.app, "notify_done", notes.append), \
                mock.patch.object(self.app, "screens_job", lambda home: rv.Screens(shots=[shot])):
            self.app.check_done()
            self.app.check_done()
            shot.task = "другая задача"
            self.app.check_done()
        self.assertEqual([[s.path.name for s in n] for n in notes], [["готов.png"], ["готов.png"]])
        self.assertTrue(tray.done.notify_text(notes[1]).startswith(
            "Готово по 1 скриншоту: другая задача."))

    def trash_fixture(self):
        self.review_fixture()
        doomed = self.paths.home / "Скриншоты/Можно удалить/старый.png"
        doomed.parent.mkdir(parents=True, exist_ok=True)
        doomed.write_bytes(b"d" * 40)
        return doomed

    def test_review_trash_asks_then_trashes_and_undo_returns(self):
        doomed = self.trash_fixture()
        self.rpage.scan()
        line = self.rpage.trash_button.get_parent().get_children()[0]
        self.assertEqual(line.get_text(), "В «Можно удалить»: 1 шт., 40 Б")
        self.assertEqual(self.rpage.trash_button.get_label(), "В корзину (1)…")
        self.assertFalse(self.rpage.trash_undo.get_sensitive())
        self.dialog(Gtk.ResponseType.ACCEPT)
        with mock.patch.object(self.window.order, "confirm", wraps=self.window.order.confirm) as ask, \
                mock.patch.object(self.window, "message") as message, \
                mock.patch.object(self.app, "send_note") as note:
            self.rpage.trash_button.clicked()
        title, text, details, button = ask.call_args[0]
        self.assertEqual((title, button), ("Убрать в корзину?", "В корзину (1)"))
        self.assertIn("На телефоне ничего не удалится.", text)
        self.assertIn("старый.png", details)
        self.assertFalse(doomed.exists())
        trashed = self.paths.home / ".local/share/Trash/files/старый.png"
        self.assertEqual(trashed.read_bytes(), b"d" * 40)
        note.assert_called_once()
        self.assertIn("В корзину убран 1 файл", message.call_args[0][1])
        self.assertTrue(self.rpage.trash_undo.get_sensitive())
        self.assertFalse(self.rpage.trash_button.get_sensitive())
        with mock.patch.object(self.window, "message"):
            self.rpage.trash_undo.clicked()
        self.assertEqual(doomed.read_bytes(), b"d" * 40)
        self.assertFalse(trashed.exists())

    def test_review_trash_cancel_keeps_files(self):
        doomed = self.trash_fixture()
        self.rpage.scan()
        self.dialog(Gtk.ResponseType.CANCEL)
        with mock.patch.object(self.app, "send_note") as note:
            self.rpage.trash_button.clicked()
        self.assertTrue(doomed.exists())
        note.assert_not_called()
        self.assertTrue(self.rpage.trash_button.get_sensitive())

    def test_review_trash_title_warns_about_phone(self):
        doomed = self.trash_fixture()
        (self.paths.home / "Скриншоты/.stfolder").mkdir()
        self.rpage.scan()
        line = self.rpage.trash_button.get_parent().get_children()[0]
        self.assertIn("на телефоне тоже удалятся: 1", line.get_text())
        self.dialog(Gtk.ResponseType.CANCEL)
        with mock.patch.object(self.window.order, "confirm", return_value=False) as ask:
            self.rpage.trash_button.clicked()
        self.assertEqual(ask.call_args[0][0], "В корзину? 1 удалится и на телефоне")
        self.assertIn("Syncthing удалит и на телефоне", ask.call_args[0][1])
        self.assertTrue(doomed.exists())

    def test_trash_reminder_once_a_week_and_never_deletes(self):
        doomed = self.trash_fixture()
        notes = []
        with mock.patch.object(self.app, "notify_trash", notes.append), \
                mock.patch.object(self.app, "notify_done"):
            self.app.check_done()
            self.app.check_done()
        self.assertEqual([len(n.items) for n in notes], [1])
        self.assertTrue(doomed.exists())
        tray.schedule.save(self.paths, trash_reminded=0)
        with mock.patch.object(self.app, "notify_trash", notes.append), \
                mock.patch.object(self.app, "notify_done"):
            self.app.check_done()
        self.assertEqual(len(notes), 2)

    def test_review_tab_and_menu_item(self):
        self.window.notebook.set_current_page(0)
        with mock.patch.object(self.window, "present"), \
                mock.patch.object(self.window.review, "scan") as scan:
            self.window.review.looked = False
            self.app.review_item.activate()
            self.assertEqual(self.window.notebook.get_current_page(), 2)
        scan.assert_called_once()

    def test_review_error_is_shown(self):
        with mock.patch.object(tray.review, "build", side_effect=OSError("нет доступа")):
            self.window.review.scan()
        self.assertIn("нет доступа", self.window.review.summary.get_text())
        self.assertTrue(self.window.review.recheck.get_sensitive())


if __name__ == "__main__":
    unittest.main()
