"""Значок в трее, окно со списком и уведомление. Единственный модуль с GTK.

Окно ничего не удаляет само: очистка идёт через cleaner.execute после диалога,
в котором виден весь список. Долгие дела (проверка, очистка) идут в потоке.
"""

import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AppIndicator3", "0.1")
gi.require_version("Notify", "0.7")
gi.require_version("Pango", "1.0")
from gi.repository import AppIndicator3, Gio, GLib, GObject, Gtk, Notify, Pango

from . import (
    act,
    autoinstall,
    done,
    health,
    history,
    look,
    nightly,
    organizer,
    phone,
    review,
    schedule,
    todo,
    update,
)
from .cleaner import (
    ROOT_ACTIONS,
    Busy,
    build_plan,
    elevate,
    execute,
    execute_quiet,
    quiet_steps,
)
from .model import (
    notification_text,
    result_text,
    should_notify,
    take,
    targets_text,
)
from .scanner import Paths, big_folders
from .text import SHOWN, describe, human, plural, printable

APP_ID = "org.albert.SystemSweep"
ICON = "system-sweep-symbolic"  # в трее
APP_ICON = "system-sweep"       # в окне и уведомлении
# Рядом с кодом иконки лежат, пока приложение не установлено пакетом.
ICON_DIR = Path(__file__).resolve().parent.parent / "data" / "icons"
TICK = 3600  # как часто смотреть, не пора ли проверять
PHONE_RETRY = 600
PHONE_TICK = 20  # ждём ответа с телефона: в сеть ходим, только пока есть вопрос
NIGHTLY_WORTH = 100 * 1024**2  # меньше освобождено ночью: не повод для уведомления
NIGHTLY_TIMER = "system-sweep-nightly.timer"


def nightly_timer_state(runner=None):
    """Включён ли таймер ночного обслуживания. Только чтение, без пароля."""
    from .scanner import run

    try:
        code, out, _ = (runner or run)("systemctl", "is-enabled", NIGHTLY_TIMER, timeout=10)
    except Exception:  # noqa: BLE001  (нет systemctl, тайм-аут): просто не знаем
        return "не удалось узнать"
    if out.strip() == "enabled":
        return "включено"
    return "выключено" if code in (0, 1) and out.strip() else "не установлено"


def work(job, done):
    """job() в потоке, затем done(результат, ошибка) в главном потоке."""
    def target():
        try:
            outcome = (job(), None)
        except Exception as exc:  # noqa: BLE001  поток не должен оставить окно занятым
            outcome = (None, exc)
        GLib.idle_add(done, *outcome)
    threading.Thread(target=target, daemon=True).start()


def label(text="", **props):
    widget = Gtk.Label(label=text, xalign=0, **props)
    widget.set_line_wrap(True)
    return widget


def short(path, home):
    """Путь для списка: «~/Архив/…» вместо полного."""
    try:
        return "~/" + str(Path(path).relative_to(home))
    except ValueError:
        return printable(path)


class OrderPage(Gtk.Box):
    """Вкладка «Порядок в папках». Двигает файлы только после диалога со списком."""

    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.win = window
        self.plan = None
        self.trash_items = []
        self.trash_checked = set()
        self.checked = set()
        self.looked = False
        self.summary = label("Откройте вкладку, чтобы посмотреть папки.", hexpand=True)
        self.pack_start(self.summary, False, False, 0)
        self.rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.add(self.rows)
        self.pack_start(scroll, True, True, 0)
        self.last = label()
        self.last.get_style_context().add_class("dim-label")
        self.pack_start(self.last, False, False, 0)
        bottom = Gtk.Box(spacing=8)
        self.recheck = Gtk.Button(label="Проверить")
        self.recheck.connect("clicked", lambda *_: self.scan())
        self.undo_button = Gtk.Button(label="Откатить последний")
        self.undo_button.connect("clicked", lambda *_: self.ask_undo())
        self.move_button = Gtk.Button(label="Переместить…")
        self.move_button.get_style_context().add_class("suggested-action")
        self.move_button.connect("clicked", lambda *_: self.ask_move())
        self.trash_button = Gtk.Button(label="В корзину…")
        self.trash_button.set_tooltip_text("Не навсегда: файлы можно достать из корзины или откатить")
        self.trash_button.connect("clicked", lambda *_: self.ask_trash())
        bottom.pack_start(self.recheck, False, False, 0)
        bottom.pack_end(self.move_button, False, False, 0)
        bottom.pack_end(self.trash_button, False, False, 0)
        bottom.pack_end(self.undo_button, False, False, 0)
        self.pack_start(bottom, False, False, 0)

    def first_look(self):
        if not self.looked:
            self.scan()

    def refresh_controls(self):
        idle = not self.win.busy
        self.recheck.set_sensitive(idle)
        self.move_button.set_sensitive(idle and bool(self.checked))
        self.trash_button.set_sensitive(idle and bool(self.trash_checked))
        self.undo_button.set_sensitive(idle and self.last_info() is not None)

    def last_info(self):
        try:
            return organizer.last_info(self.win.app.paths)
        except OSError:
            return None

    def scan(self):
        self.looked = True
        self.win.set_busy("Смотрю папки…")
        paths = self.win.app.paths

        def job():
            plan = organizer.build_plan(paths, everything=True)
            kinds = list(organizer.TRASH_KINDS)
            return plan, organizer.build_trash_plan(paths, kinds, plan=plan)

        work(job, self.scanned)

    def scanned(self, found, error):
        self.win.set_busy()
        if error:
            self.summary.set_text(f"Не удалось посмотреть папки: {printable(error)}")
            return
        plan, self.trash_items = found
        self.trash_checked = set()  # удаление отмечает только пользователь
        self.plan = plan
        groups = plan.by_rule()
        self.checked = {rule.key for rule in organizer.RULES
                        if rule.preselect and rule.key in groups}
        total = len(plan.moves)
        self.summary.set_text(f"Можно разложить: {total} шт. Ничего не удаляется."
                              if total else "Раскладывать нечего. Ничего не удаляется.")
        for child in self.rows.get_children():
            self.rows.remove(child)
        for rule in organizer.RULES:
            moves = groups.get(rule.key, [])
            fresh = plan.fresh.get(rule.key, 0)
            if moves or fresh:
                self.rows.pack_start(self.row(rule, moves, fresh), False, False, 0)
        self.show_trash()
        self.show_only(plan)
        info = self.last_info()
        self.last.set_text(f"Последний перенос: {organizer.batch_time(info[0])}, {info[1]} шт."
                           if info else "")
        self.rows.show_all()
        self.refresh_controls()

    def row(self, rule, moves, fresh):
        check = Gtk.CheckButton(active=rule.key in self.checked, sensitive=bool(moves))
        check.connect("toggled", self.toggled, rule.key)
        arrow = Gtk.Label(label="▸")
        title = Gtk.Box(spacing=8)
        title.pack_start(arrow, False, False, 0)
        title.pack_start(label(rule.title, hexpand=True), True, True, 0)
        if rule.synced:
            title.pack_start(Gtk.Label(
                label="⇄ телефон",
                tooltip_text="Папка синхронизируется с телефоном: перенос повторится и там"),
                False, False, 0)
        if fresh:
            title.pack_start(Gtk.Label(
                label=f"⏳ {fresh}",
                tooltip_text="Файлы моложе двух суток остаются на месте"), False, False, 0)
        title.pack_start(Gtk.Label(label=f"{len(moves)} шт."), False, False, 0)
        click = Gtk.EventBox()
        click.add(title)
        head = Gtk.Box(spacing=8)
        head.pack_start(check, False, False, 0)
        head.pack_start(click, True, True, 0)
        revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.NONE)

        def toggle():
            show = not revealer.get_reveal_child()
            if show and revealer.get_child() is None:
                home = self.win.app.paths.home.resolve()
                text = label("\n".join(f"{printable(m.src.name)} → {short(m.dst.parent, home)}"
                                       for m in moves) or "Пока нечего перемещать",
                             selectable=True, margin_start=28)
                text.set_line_wrap(False)
                scroll = Gtk.ScrolledWindow(propagate_natural_height=True, max_content_height=180)
                scroll.add(text)
                revealer.add(scroll)
                scroll.show_all()
            revealer.set_reveal_child(show)
            arrow.set_text("▾" if show else "▸")

        click.connect("button-press-event", lambda *_: toggle())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.pack_start(head, False, False, 0)
        box.pack_start(revealer, False, False, 0)
        box.toggle = toggle
        return box

    def show_trash(self):
        kinds = [kind for kind in organizer.TRASH_KINDS
                 if any(item.kind == kind for item in self.trash_items)]
        if not kinds:
            return
        self.rows.pack_start(Gtk.Separator(), False, False, 6)
        self.rows.pack_start(label("В корзину (не навсегда, можно вернуть):"), False, False, 0)
        for kind in kinds:
            chosen = [item for item in self.trash_items if item.kind == kind]
            check = Gtk.CheckButton(active=False)
            check.connect("toggled", self.trash_toggled, kind)
            head = Gtk.Box(spacing=8, margin_start=4)
            head.pack_start(check, False, False, 0)
            head.pack_start(label(organizer.TRASH_KINDS[kind], hexpand=True), True, True, 0)
            head.pack_start(Gtk.Label(label=f"{len(chosen)} шт., "
                                            f"{human(sum(i.size for i in chosen))}"), False, False, 0)
            names = label("\n".join(printable(i.path.name) for i in chosen[:SHOWN])
                          + (f"\n… и ещё {len(chosen) - SHOWN}" if len(chosen) > SHOWN else ""),
                          margin_start=32)
            names.get_style_context().add_class("dim-label")
            self.rows.pack_start(head, False, False, 0)
            self.rows.pack_start(names, False, False, 0)

    def trash_toggled(self, check, kind):
        (self.trash_checked.add if check.get_active() else self.trash_checked.discard)(kind)
        self.refresh_controls()

    def show_only(self, plan):
        lines = []
        if plan.duplicates and not any(i.kind == "dups" for i in self.trash_items):
            lines.append(f"Дубли: {len(plan.duplicates)} групп (только показ: они в папках "
                         "синхронизации с телефоном)")
        if plan.junk and not any(i.kind == "junk" for i in self.trash_items):
            lines.append("Похоже на мусор, только показ: "
                         + ", ".join(printable(p.name) for p in plan.junk))
        lines += [f"{title}: {human(size)}, файлов: {count} (только показ)"
                  for title, size, count in plan.notes]
        if lines:
            self.rows.pack_start(Gtk.Separator(), False, False, 6)
            self.rows.pack_start(label("Только показ:"), False, False, 0)
            for line in lines:
                self.rows.pack_start(label(line, margin_start=28), False, False, 0)

    def toggled(self, check, key):
        (self.checked.add if check.get_active() else self.checked.discard)(key)
        self.refresh_controls()

    # --- перенос и откат ---------------------------------------------------

    def ask_move(self):
        keys = [rule.key for rule in organizer.RULES if rule.key in self.checked]
        self.win.set_busy("Готовлю список…")
        paths = self.win.app.paths
        # Список строится заново: переносится ровно то, что покажет диалог.
        work(lambda: organizer.build_plan(paths, keys), self.plan_ready)

    def plan_ready(self, plan, error):
        self.win.set_busy()
        if error:
            return self.win.message("Не удалось составить список", error, Gtk.MessageType.ERROR)
        if not plan.moves:
            return self.win.message("Перемещать нечего", "Список пуст.", Gtk.MessageType.INFO)
        text = (f"Переместить {len(plan.moves)} шт.? Ничего не удаляется и не заменяется. "
                "Вернуть можно кнопкой «Откатить последний».")
        if self.confirm("Переместить файлы?", text, organizer.describe(plan, full=True), "Переместить"):
            self.win.set_busy("Перемещаю…")
            paths = self.win.app.paths
            work(lambda: organizer.execute(plan.moves, paths), self.moved)

    def ask_trash(self):
        kinds = [kind for kind in organizer.TRASH_KINDS if kind in self.trash_checked]
        self.win.set_busy("Готовлю список…")
        paths = self.win.app.paths
        # Список строится заново: в корзину идёт ровно то, что покажет диалог.
        work(lambda: organizer.build_trash_plan(paths, kinds), self.trash_ready)

    def trash_ready(self, items, error):
        self.win.set_busy()
        if error:
            return self.win.message("Не удалось составить список", error, Gtk.MessageType.ERROR)
        if not items:
            return self.win.message("Класть в корзину нечего", "Список пуст.", Gtk.MessageType.INFO)
        text = (f"В корзину: {len(items)} шт. Это не удаление навсегда: файлы лежат в корзине GNOME, "
                "а кнопка «Откатить последний» вернёт их на место.")
        if self.confirm("Положить в корзину?", text, organizer.trash_text(items), "В корзину"):
            self.win.set_busy("Кладу в корзину…")
            paths = self.win.app.paths
            work(lambda: organizer.execute_trash(items, paths), self.trashed)

    def trashed(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Остановлено", error, Gtk.MessageType.ERROR)
        else:
            _batch, done, failed = result
            text = f"Положено в корзину: {len(done)}."
            if failed:
                text += f"\nНе положено: {len(failed)}"
                text += "".join(f"\n{printable(i.path.name)}: {why}" for i, why in failed[:SHOWN])
            self.win.message("Готово", text, Gtk.MessageType.INFO)
        self.scan()

    def confirm(self, title, text, details, button):
        dialog = Gtk.Dialog(title=title, transient_for=self.win, modal=True)
        dialog.add_button("Отмена", Gtk.ResponseType.CANCEL)
        dialog.add_button(button, Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        box = dialog.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        box.pack_start(label(text), False, False, 0)
        if details:
            view = Gtk.TextView(editable=False, monospace=True, cursor_visible=False)
            view.get_buffer().set_text(details)
            scroll = Gtk.ScrolledWindow(min_content_width=620, min_content_height=320)
            scroll.add(view)
            box.pack_start(scroll, True, True, 0)
        dialog.show_all()
        answer = dialog.run()
        dialog.destroy()
        return answer == Gtk.ResponseType.ACCEPT

    def moved(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Перенос остановлен", error, Gtk.MessageType.ERROR)
        else:
            _batch, done, failed = result
            text = f"Перемещено: {len(done)}."
            if failed:
                text += f"\nНе перемещено: {len(failed)}"
                text += "".join(f"\n{printable(m.src.name)}: {why}" for m, why in failed[:SHOWN])
            self.win.message("Готово", text, Gtk.MessageType.INFO)
        self.scan()

    def ask_undo(self):
        info = self.last_info()
        if not info:
            return
        batch, count = info
        if self.confirm("Откатить перенос?",
                        f"Вернуть {count} шт. из переноса {organizer.batch_time(batch)} "
                        "на прежние места?", "", "Откатить"):
            self.win.set_busy("Возвращаю…")
            paths = self.win.app.paths
            work(lambda: organizer.undo(paths, batch), self.undone)

    def undone(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Откат остановлен", error, Gtk.MessageType.ERROR)
        else:
            back, skipped = result
            text = f"Возвращено: {len(back)}."
            if skipped:
                text += f"\nОсталось на месте: {len(skipped)}"
                text += "".join(f"\n{printable(p)}: {why}" for p, why in skipped[:SHOWN])
            self.win.message("Готово", text, Gtk.MessageType.INFO)
        self.scan()


REVIEW_SHOWN = 100  # строк на группу в окне; остальное в консоли: system-sweep review --full


def show_in_files(path):
    """Открывает файловый менеджер с выделенным файлом; иначе просто его папку. Только показ."""
    uri = Gio.File.new_for_path(str(path)).get_uri()
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1",
                      "org.freedesktop.FileManager1", "ShowItems",
                      GLib.Variant("(ass)", ([uri], "")), None, Gio.DBusCallFlags.NONE,
                      3000, None)
    except GLib.Error:
        folder = Gio.File.new_for_path(str(Path(path).parent)).get_uri()
        try:
            Gio.AppInfo.launch_default_for_uri(folder, None)
        except GLib.Error:
            pass


SHOT_STATUS = {"done": "✓ готово", "doing": "в работе", "todo": "ждёт", "skip": "не задача",
               "none": "—"}
SHOT_PARKED = "✓ можно удалить"  # уже в папке «Можно удалить»


def open_file(path):
    """Открыть файл в программе по умолчанию (журнал: в текстовом редакторе или Obsidian)."""
    try:
        Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(str(path)).get_uri(), None)
    except GLib.Error:
        show_in_files(path)


class ReviewPage(Gtk.Box):
    """Вкладка «Разбор файлов»: советы по Загрузкам, Видео и Изображениям и общий список
    скриншотов с телефона и ноутбука. Двигает только готовые скриншоты в «Можно удалить»,
    а оттуда в корзину (1.0), и отмеченные советы (1.3): по кнопкам и после диалога со
    списком; сам ничего не удаляет."""

    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.win = window
        self.review = None
        self.chosen = {}  # путь -> Tip, отмеченное галочками
        self.shots = None  # раскрывающийся общий список скриншотов
        self.looked = False
        self.scanning = False
        self.summary = label("Откройте вкладку, чтобы посмотреть папки.", hexpand=True)
        self.pack_start(self.summary, False, False, 0)
        self.folders = label()
        self.folders.get_style_context().add_class("dim-label")
        self.pack_start(self.folders, False, False, 0)
        self.rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.add(self.rows)
        self.pack_start(scroll, True, True, 0)
        bottom = Gtk.Box(spacing=8)
        self.recheck = Gtk.Button(label="Проверить")
        self.recheck.connect("clicked", lambda *_: self.scan())
        self.tips_trash = Gtk.Button(label="В корзину…", tooltip_text="Отмеченное: сначала "
                                     "покажет список, вернуть можно")
        self.tips_trash.connect("clicked", lambda *_: self.ask_tips(act.TRASH))
        self.tips_move = Gtk.Button(label="Переместить…", tooltip_text="Отмеченное в «Можно "
                                    "перенести»: сначала покажет список, вернуть можно")
        self.tips_move.connect("clicked", lambda *_: self.ask_tips(act.MOVE))
        self.tips_undo = Gtk.Button(label="Вернуть")
        self.tips_undo.connect("clicked", lambda *_: self.ask_undo_tips())
        bottom.pack_start(self.recheck, False, False, 0)
        bottom.pack_end(self.tips_trash, False, False, 0)
        bottom.pack_end(self.tips_move, False, False, 0)
        bottom.pack_end(self.tips_undo, False, False, 0)
        self.tip_buttons()
        self.pack_start(bottom, False, False, 0)

    def first_look(self):
        if not self.looked:
            self.scan()

    def scan(self):
        if self.scanning:
            return
        self.looked = self.scanning = True
        self.chosen = {}  # отмечает только пользователь и только то, что видит
        self.tip_buttons()
        self.recheck.set_sensitive(False)
        self.summary.set_text("Смотрю Загрузки, Видео, Изображения и скриншоты…")
        home = self.win.app.paths.home
        work(lambda: review.build(home), self.scanned)

    def scanned(self, found, error):
        self.scanning = False
        self.recheck.set_sensitive(True)
        for child in self.rows.get_children():
            self.rows.remove(child)
        if error:
            self.summary.set_text(f"Не удалось посмотреть папки: {printable(error)}")
            return
        self.review = found
        home = self.win.app.paths.home
        self.summary.set_text(review.summary(found))
        self.folders.set_text("  ·  ".join(
            f"{f.title}: {'≥ ' if f.partial else ''}{human(f.size)}" for f in found.folders))
        for action, tips in found.by_action().items():
            head = Gtk.Box(spacing=8, margin_top=6)
            title = Gtk.Label(xalign=0, hexpand=True)
            title.set_markup(f"<b>{GLib.markup_escape_text(review.ACTIONS[action])}</b>")
            head.pack_start(title, True, True, 0)
            head.pack_start(Gtk.Label(label=f"{len(tips)} шт., "
                                            f"{human(sum(t.size for t in tips))}"), False, False, 0)
            self.rows.pack_start(head, False, False, 0)
            for tip in tips[:REVIEW_SHOWN]:
                self.rows.pack_start(self.row(tip, home), False, False, 0)
            if len(tips) > REVIEW_SHOWN:
                self.rows.pack_start(label(f"… и ещё {len(tips) - REVIEW_SHOWN}: все в консоли "
                                           "system-sweep review --full"), False, False, 0)
        self.screens(found.screens, home)
        if found.errors:
            self.rows.pack_start(label(f"Не прочитано: {len(found.errors)} шт."), False, False, 0)
        self.rows.show_all()

    def screens(self, found, home):
        """Скриншоты с телефона и ноутбука: папки, копии и общий список, новые сверху."""
        head = Gtk.Box(spacing=8, margin_top=6)
        title = Gtk.Label(xalign=0, hexpand=True)
        title.set_markup("<b>Скриншоты: телефон и ноутбук</b>")
        head.pack_start(title, True, True, 0)
        head.pack_start(Gtk.Label(label=f"{len(found.shots)} шт., "
                                        f"{human(sum(s.size for s in found.shots))}"),
                        False, False, 0)
        self.rows.pack_start(head, False, False, 0)
        if not found.folders:
            self.rows.pack_start(label("Папок «Скриншоты», «Screenshots», «Снимки экрана» "
                                       "не нашлось."), False, False, 0)
            return
        for folder in found.folders:
            line = Gtk.Label(label=f"{'⇄ телефон' if folder.phone else 'ноутбук'}: "
                                   f"{printable(review.short(folder.path, home))} · "
                                   f"{folder.files} шт., {human(folder.size)}",
                             xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE, margin_start=4,
                             tooltip_text=printable(folder.path))
            line.get_style_context().add_class("dim-label")
            self.rows.pack_start(line, False, False, 0)
        copies = found.copies()
        text = (f"Одинаковых копий: {len(copies)} ({human(sum(s.size for s in copies))}), "
                "советы по ним в «Дублях» выше." if copies
                else "Одинаковых по содержимому скриншотов нет.")
        self.rows.pack_start(label(text, margin_start=4), False, False, 0)
        self.rows.pack_start(self.journal_row(found, home), False, False, 0)
        self.rows.pack_start(self.done_row(found), False, False, 0)
        if not found.shots:
            return
        listing = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        # Колонки общего списка: одна ширина во всех строках.
        (self.date_column, self.source_column, self.status_column, self.copy_column,
         self.size_column) = (Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _ in range(5))
        for shot in found.shots[:REVIEW_SHOWN]:
            listing.pack_start(self.shot_row(shot, home), False, False, 0)
        if len(found.shots) > REVIEW_SHOWN:
            listing.pack_start(label(f"… и ещё {len(found.shots) - REVIEW_SHOWN}: все в консоли "
                                     "system-sweep review --screens"), False, False, 0)
        self.shots = Gtk.Expander(label="Общий список (новые сверху)", margin_start=4)
        self.shots.add(listing)
        self.rows.pack_start(self.shots, False, False, 0)

    def journal_row(self, found, home):
        """Строка журнала задач: где он, сколько готово и ждёт, кнопки «Открыть» и «Дописать»."""
        journal = found.journal
        # В окне путь только в подсказке, чтобы строка помещалась целиком.
        text = review.journal_line(found, home)
        short_text = text
        if journal.exists and not journal.error:
            short_text = "Журнал задач: " + todo.counts_text(found.shots)
            gone = journal.orphans(found.shots)
            if gone:
                short_text += f"; строк без файла: {len(gone)}"
        line = Gtk.Label(label=short_text, xalign=0, hexpand=True,
                         ellipsize=Pango.EllipsizeMode.END, tooltip_text=text)
        self.journal_open = Gtk.Button(label="Открыть журнал", relief=Gtk.ReliefStyle.NONE,
                                       tooltip_text=printable(journal.path))
        self.journal_open.set_sensitive(journal.exists and not journal.error)
        self.journal_open.connect("clicked", lambda *_: open_file(journal.path))
        new = len(todo.new_shots(found.shots))
        self.journal_add = Gtk.Button(label=f"Дописать новые ({new})" if new else "Дописать новые",
                                      relief=Gtk.ReliefStyle.NONE,
                                      tooltip_text="Добавить в конец журнала строки «ждёт» для "
                                      "скриншотов, которых в нём нет. Старые строки и сами "
                                      "скриншоты не меняются.")
        self.journal_add.set_sensitive(bool(new) and not journal.error)
        self.journal_add.connect("clicked", lambda *_: self.add_to_journal(journal.path,
                                                                           found.shots))
        box = Gtk.Box(spacing=8, margin_start=4)
        box.pack_start(line, True, True, 0)
        box.pack_start(self.journal_add, False, False, 0)
        box.pack_start(self.journal_open, False, False, 0)
        return box

    def done_row(self, found):
        """Готовые скриншоты: сколько ждут переноса, сколько уже в «Можно удалить», кнопки."""
        ready, parked = done.ready(found), found.parked()
        parts = [f"готово к переносу: {len(ready)}" if ready else "готовых к переносу нет"]
        if parked:
            parts.append(f"уже там: {len(parked)}")
        line = Gtk.Label(label=f"«{done.DONE_DIR}»: " + ", ".join(parts), xalign=0, hexpand=True,
                         ellipsize=Pango.EllipsizeMode.END,
                         tooltip_text="Скриншоты со статусом «готово» переезжают в папку "
                         f"«{done.DONE_DIR}» рядом с ними. Ничего не удаляется.")
        self.done_move = Gtk.Button(label=f"Перенести готовые ({len(ready)})…" if ready
                                    else "Перенести готовые…", relief=Gtk.ReliefStyle.NONE,
                                    tooltip_text="Покажет список и что будет на телефоне, "
                                    "перенесёт после «да»")
        self.done_move.set_sensitive(bool(ready))
        self.done_move.connect("clicked", lambda *_: self.ask_move_done())
        info = done.last_info(self.win.app.paths)
        self.done_undo = Gtk.Button(label="Вернуть", relief=Gtk.ReliefStyle.NONE,
                                    tooltip_text="Вернуть последний перенос на прежние места"
                                    + (f" ({info[1]} шт., {organizer.batch_time(info[0])})"
                                       if info else ""))
        self.done_undo.set_sensitive(bool(info))
        self.done_undo.connect("clicked", lambda *_: self.ask_undo_done())
        box = Gtk.Box(spacing=8, margin_start=4)
        box.pack_start(line, True, True, 0)
        box.pack_start(self.done_move, False, False, 0)
        box.pack_start(self.done_undo, False, False, 0)
        both = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        both.pack_start(box, False, False, 0)
        both.pack_start(self.trash_row(found), False, False, 0)
        return both

    def trash_row(self, found):
        """1.0: сколько лежит в «Можно удалить», кнопки «В корзину…» и «Вернуть из корзины»."""
        home = self.win.app.paths.home
        try:
            plan = done.build_trash(found, home)
        except OSError:
            plan = done.TrashPlan()
        count, phone = len(plan.items), len(plan.phone())
        if count:
            text = f"В «{done.DONE_DIR}»: {count} шт., {human(plan.size())}"
            if phone:
                text += f", на телефоне тоже удалятся: {phone}"
        else:
            text = f"В «{done.DONE_DIR}» пусто"
        line = Gtk.Label(label=text, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                         tooltip_text="Файлы из этих папок уходят в корзину ноутбука только по "
                         "кнопке, после списка. Что лежит в папке Syncthing, удалится и на телефоне.")
        self.trash_button = Gtk.Button(label=f"В корзину ({count})…" if count else "В корзину…",
                                       relief=Gtk.ReliefStyle.NONE,
                                       tooltip_text="Покажет список и сколько удалится на телефоне, "
                                       "уберёт в корзину после «да»")
        self.trash_button.set_sensitive(bool(count))
        self.trash_button.connect("clicked", lambda *_: self.ask_trash_done())
        info = done.trash_last_info(self.win.app.paths)
        self.trash_undo = Gtk.Button(label="Вернуть из корзины", relief=Gtk.ReliefStyle.NONE,
                                     tooltip_text=f"Вернуть последнее удалённое в «{done.DONE_DIR}»"
                                     + (f" ({info[1]} шт., {organizer.batch_time(info[0])})"
                                        if info else ""))
        self.trash_undo.set_sensitive(bool(info))
        self.trash_undo.connect("clicked", lambda *_: self.ask_undo_trash())
        box = Gtk.Box(spacing=8, margin_start=4)
        box.pack_start(line, True, True, 0)
        box.pack_start(self.trash_button, False, False, 0)
        box.pack_start(self.trash_undo, False, False, 0)
        return box

    def ask_trash_done(self):
        """Список собирается заново: в папке могло что-то поменяться после проверки."""
        self.trash_button.set_sensitive(False)
        home = self.win.app.paths.home
        work(lambda: done.build_trash(review.screens(home), home), self.trash_plan_ready)

    def trash_plan_ready(self, plan, error):
        if error:
            self.summary.set_text(f"Не удалось собрать список: {printable(error)}")
            self.trash_button.set_sensitive(True)
            return
        home = self.win.app.paths.home
        if not plan.items:
            self.win.message("Удалять нечего", done.trash_text(plan, home), Gtk.MessageType.INFO)
            self.scan()
            return
        phone = len(plan.phone())
        title = (f"В корзину? {phone} {plural(phone, 'удалится', 'удалятся', 'удалятся')} "
                 "и на телефоне" if phone else "Убрать в корзину?")
        if not self.win.order.confirm(title, done.confirm_text(plan),
                                      done.trash_text(plan, home),
                                      f"В корзину ({len(plan.items)})"):
            self.trash_button.set_sensitive(True)
            return
        self.win.set_busy(f"Убираю «{done.DONE_DIR}» в корзину…")
        paths = self.win.app.paths
        work(lambda: done.execute_trash(plan, paths), self.trash_finished)

    def trash_finished(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Удаление остановлено", printable(error), Gtk.MessageType.ERROR)
        else:
            _batch, gone, failed = result
            text = done.trashed_text(gone) if gone else "Ничего не удалено."
            if gone:
                self.win.app.send_note(text, title=f"«{done.DONE_DIR}»: в корзине")
            if failed:
                text += f"\nОсталось на месте: {len(failed)}"
                text += "".join(f"\n{printable(i.path.name)}: {why}" for i, why in failed[:SHOWN])
            self.win.message("Готово", text, Gtk.MessageType.INFO)
        self.scan()

    def ask_undo_trash(self):
        info = done.trash_last_info(self.win.app.paths)
        if not info:
            return
        batch, count = info
        if self.win.order.confirm("Вернуть из корзины?",
                                  f"Вернуть {count} шт. ({organizer.batch_time(batch)}) из "
                                  f"корзины в «{done.DONE_DIR}»? Файлы из папки Syncthing "
                                  "снова уйдут и на телефон.", "", "Вернуть"):
            self.win.set_busy("Возвращаю из корзины…")
            paths = self.win.app.paths
            work(lambda: done.undo_trash(paths, batch), self.trash_undone)

    def trash_undone(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Возврат остановлен", printable(error), Gtk.MessageType.ERROR)
        else:
            back, skipped = result
            text = f"Возвращено в «{done.DONE_DIR}»: {len(back)}."
            if skipped:
                text += f"\nНе вернулось: {len(skipped)}"
                text += "".join(f"\n{printable(p)}: {why}" for p, why in skipped[:SHOWN])
            self.win.message("Готово", text, Gtk.MessageType.INFO)
        self.scan()

    def ask_move_done(self):
        """Список собирается заново: журнал могли поменять после проверки."""
        self.done_move.set_sensitive(False)
        home = self.win.app.paths.home
        work(lambda: done.build_plan(review.screens(home), home), self.done_plan_ready)

    def done_plan_ready(self, plan, error):
        if error:
            self.summary.set_text(f"Не удалось собрать список: {printable(error)}")
            self.done_move.set_sensitive(True)
            return
        home = self.win.app.paths.home
        if not plan.moves:
            self.win.message("Переносить нечего", done.plan_text(plan, home),
                             Gtk.MessageType.INFO)
            self.scan()
            return
        if not self.win.order.confirm(
                f"Перенести в «{done.DONE_DIR}»?",
                f"{len(plan.moves)} {plural(len(plan.moves), 'скриншот', 'скриншота', 'скриншотов')} "
                f"со статусом «готово» переедут в папку «{done.DONE_DIR}» рядом с ними. "
                "Ничего не удаляется, «Вернуть» вернёт их на место.",
                done.plan_text(plan, home), "Перенести"):
            self.done_move.set_sensitive(True)
            return
        self.win.set_busy("Переношу готовые скриншоты…")
        paths = self.win.app.paths
        work(lambda: (plan, done.execute(plan, paths)), self.done_moved)

    def done_moved(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Перенос остановлен", printable(error), Gtk.MessageType.ERROR)
        else:
            plan, (_batch, moved, failed) = result
            shots = [plan.shots[m.src] for m in moved]
            text = done.moved_text(shots) if shots else "Ничего не перенесено."
            if shots:
                self.win.app.send_note(text, title="Скриншоты: готово")
            if failed:
                text += f"\nНе перенесено: {len(failed)}"
                text += "".join(f"\n{printable(m.src.name)}: {why}" for m, why in failed[:SHOWN])
            self.win.message("Готово", text, Gtk.MessageType.INFO)
        self.scan()

    def ask_undo_done(self):
        info = done.last_info(self.win.app.paths)
        if not info:
            return
        batch, count = info
        if self.win.order.confirm("Вернуть перенос?",
                                  f"Вернуть {count} шт. из «{done.DONE_DIR}» "
                                  f"({organizer.batch_time(batch)}) на прежние места?",
                                  "", "Вернуть"):
            self.win.set_busy("Возвращаю…")
            paths = self.win.app.paths
            work(lambda: done.undo(paths, batch), self.done_undone)

    def done_undone(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Возврат остановлен", printable(error), Gtk.MessageType.ERROR)
        else:
            back, skipped = result
            text = f"Возвращено: {len(back)}."
            if skipped:
                text += f"\nОсталось в «{done.DONE_DIR}»: {len(skipped)}"
                text += "".join(f"\n{printable(p)}: {why}" for p, why in skipped[:SHOWN])
            self.win.message("Готово", text, Gtk.MessageType.INFO)
        self.scan()

    def add_to_journal(self, path, shots):
        self.journal_add.set_sensitive(False)
        work(lambda: todo.add_new(path, shots), self.journal_added)

    def journal_added(self, added, error):
        if error:
            self.summary.set_text(f"Не удалось дописать журнал: {printable(error)}")
            self.journal_add.set_sensitive(True)
            return
        self.scan()

    def shot_row(self, shot, home):
        when = Gtk.Label(label=time.strftime("%d.%m.%Y", time.localtime(shot.when)), xalign=0)
        where = Gtk.Label(label="⇄ телефон" if shot.phone else "ноутбук", xalign=0)
        status = Gtk.Label(label=SHOT_PARKED if shot.parked else SHOT_STATUS[shot.status],
                           xalign=0,
                           tooltip_text=(f"{todo.STATUSES[shot.status].capitalize()}"
                                         + (f": {printable(shot.task)}" if shot.task else "")
                                         + (f"; лежит в «{done.DONE_DIR}»" if shot.parked
                                            else "")))
        self.date_column.add_widget(when)
        self.source_column.add_widget(where)
        self.status_column.add_widget(status)
        name = Gtk.Label(label=printable(shot.path.name), xalign=0, hexpand=True,
                         ellipsize=Pango.EllipsizeMode.MIDDLE,
                         tooltip_text=printable(review.short(shot.path, home)))
        show = Gtk.Button(label="Показать", relief=Gtk.ReliefStyle.NONE,
                          tooltip_text="Открыть папку с этим файлом")
        show.connect("clicked", lambda *_: show_in_files(shot.path))
        box = Gtk.Box(spacing=8)
        tip = act.shot_tip(shot)
        if any(t.path == shot.path for t in self.review.tips if t.action != "look"):
            check = self.tip_check(tip or shot, "есть в советах выше: отметьте там")
        elif tip is None:
            check = self.tip_check(shot, "задача ещё не «готово» в журнале")
        else:
            check = self.tip_check(tip)
        box.check = check
        box.pack_start(check, False, False, 0)
        for widget in (when, where, status, name):
            box.pack_start(widget, widget is name, True, 0)
        copy = Gtk.Label(label="")  # пустая у оригинала, чтобы размеры шли ровно
        self.copy_column.add_widget(copy)
        if shot.same_as is not None:
            copy.set_text("копия")
            copy.set_tooltip_text("Такой же по содержимому: "
                                  + printable(review.short(shot.same_as, home)))
        box.pack_start(copy, False, True, 0)
        size = Gtk.Label(label=human(shot.size), xalign=1)
        self.size_column.add_widget(size)
        box.pack_start(size, False, True, 0)
        box.pack_start(show, False, False, 0)
        box.shot = shot
        return box

    # --- отмеченные советы: переместить, в корзину, вернуть -----------------

    def tip_check(self, tip, note=""):
        """Галочка совета, всегда снятая; если трогать нельзя, серая с причиной в подсказке."""
        why = note or act.problem(tip, self.win.app.paths.home)
        check = Gtk.CheckButton(sensitive=not why, tooltip_text=why or None)
        check.connect("toggled", self.tip_toggled, tip)
        return check

    def tip_toggled(self, check, tip):
        if check.get_active():
            self.chosen[tip.path] = tip
        else:
            self.chosen.pop(tip.path, None)
        self.tip_buttons()

    def chosen_tips(self, kind):
        return [tip for tip in self.chosen.values() if act.group(tip) == kind]

    def tip_buttons(self):
        for button, kind, text in ((self.tips_trash, act.TRASH, "В корзину"),
                                   (self.tips_move, act.MOVE, "Переместить")):
            count = len(self.chosen_tips(kind))
            button.set_label(f"{text} ({count})…" if count else f"{text}…")
            button.set_sensitive(bool(count))
        info = act.last_info(self.win.app.paths) if self.looked else None
        self.tips_undo.set_sensitive(bool(info))
        self.tips_undo.set_tooltip_text("Вернуть последнее отсюда на прежние места"
                                        + (f" ({info[1]} шт., {organizer.batch_time(info[0])})"
                                           if info else ""))

    def ask_tips(self, kind):
        if self.win.busy:
            return
        tips, home = self.chosen_tips(kind), self.win.app.paths.home
        self.win.set_busy("Готовлю список…")
        # План строится заново: файлы могли измениться после проверки.
        work(lambda: act.build(tips, home), lambda plan, error: self.tips_ready(kind, plan, error))

    def tips_ready(self, kind, plan, error):
        self.win.set_busy()
        if error:
            return self.win.message("Не удалось собрать список", error, Gtk.MessageType.ERROR)
        details = act.plan_text(plan, self.win.app.paths.home)
        if not plan.count():
            return self.win.message("Делать нечего", details or "Список пуст.",
                                    Gtk.MessageType.INFO)
        what = f"{act.files(plan.count())}, {human(plan.size())}."
        if kind == act.MOVE:
            title, button = "Переместить отмеченное?", "Переместить"
            text = f"{what} Ничего не заменяется, «Вернуть» вернёт на место."
        else:
            title, button = "Убрать отмеченное в корзину?", "В корзину"
            text = f"{what} Это не навсегда: файлы лежат в корзине ноутбука, «Вернуть» вернёт их."
        text = "\n".join(filter(None, (text, act.phone_note(plan))))
        if self.win.order.confirm(title, text, details, button):
            self.win.set_busy("Перемещаю…" if kind == act.MOVE else "Кладу в корзину…")
            paths = self.win.app.paths
            work(lambda: (plan, *act.execute(plan, paths)), self.tips_finished)

    def tips_finished(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Остановлено", printable(error), Gtk.MessageType.ERROR)
        else:
            plan, _batch, ok, failed = result
            self.win.message("Готово", act.result_text(plan, ok, failed), Gtk.MessageType.INFO)
        self.scan()

    def ask_undo_tips(self):
        info = act.last_info(self.win.app.paths)
        if not info or self.win.busy:
            return
        batch, count = info
        if self.win.order.confirm("Вернуть на место?", f"Вернуть {count} шт. "
                                  f"({organizer.batch_time(batch)}) на прежние места?", "",
                                  "Вернуть"):
            self.win.set_busy("Возвращаю…")
            paths = self.win.app.paths
            work(lambda: act.undo(paths, batch), self.tips_undone)

    def tips_undone(self, result, error):
        self.win.set_busy()
        if error:
            self.win.message("Возврат остановлен", printable(error), Gtk.MessageType.ERROR)
        else:
            back, skipped = result
            text = f"Возвращено: {len(back)}."
            if skipped:
                text += f"\nНе вернулось: {len(skipped)}"
                text += "".join(f"\n{printable(p)}: {why}" for p, why in skipped[:SHOWN])
            self.win.message("Готово", text, Gtk.MessageType.INFO)
        self.scan()

    def row(self, tip, home):
        name = Gtk.Label(label=printable(tip.path.name), xalign=0, hexpand=True,
                         ellipsize=Pango.EllipsizeMode.MIDDLE,
                         tooltip_text=printable(review.short(tip.path, home)))
        size = Gtk.Label(label=human(tip.size), xalign=1)
        show = Gtk.Button(label="Показать", relief=Gtk.ReliefStyle.NONE,
                          tooltip_text="Открыть папку с этим файлом")
        show.connect("clicked", lambda *_: show_in_files(tip.path))
        top = Gtk.Box(spacing=8)
        check = self.tip_check(tip)
        top.pack_start(check, False, False, 0)
        top.pack_start(name, True, True, 0)
        if act.project_of(tip.path, home) is not None:
            top.pack_start(Gtk.Label(label="проект", tooltip_text=check.get_tooltip_text(),
                                     sensitive=False), False, False, 0)
        if tip.synced:
            top.pack_start(Gtk.Label(label="⇄ телефон", tooltip_text=review.SYNC_NOTE[:1].upper()
                                     + review.SYNC_NOTE[1:]), False, False, 0)
        top.pack_start(size, False, False, 0)
        top.pack_start(show, False, False, 0)
        why = label(review.tip_line(tip, home, sync=False), margin_start=28)
        why.get_style_context().add_class("dim-label")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_start=4)
        box.pack_start(top, False, False, 0)
        box.pack_start(why, False, False, 0)
        box.tip, box.check = tip, check
        return box


class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="system-sweep", icon_name=APP_ICON,
                         default_width=720, default_height=640)
        self.app = app
        self.checked = set()
        self.busy = False
        self.connect("delete-event", lambda *_: self.hide_on_delete())
        self.notebook = Gtk.Notebook()
        self.add(self.notebook)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.notebook.append_page(root, Gtk.Label(label="Чистка"))
        self.order = OrderPage(self)
        self.notebook.append_page(self.order, Gtk.Label(label="Порядок в папках"))
        self.review = ReviewPage(self)
        self.notebook.append_page(self.review, Gtk.Label(label="Разбор файлов"))
        self.notebook.connect("switch-page", self.page_switched)

        top = Gtk.Box(spacing=8)
        self.total = label("Проверяю…", hexpand=True)
        self.spinner = Gtk.Spinner()
        self.recheck = Gtk.Button(label="Проверить")
        self.recheck.connect("clicked", lambda *_: app.check())
        self.folders = Gtk.Button(label="Крупные папки")
        self.folders.connect("clicked", lambda *_: self.show_folders())
        for widget in (self.total, self.spinner, self.folders, self.recheck):
            top.pack_start(widget, widget is self.total, True, 0)
        root.pack_start(top, False, False, 0)

        self.trend = label(no_show_all=True)
        self.trend.get_style_context().add_class("dim-label")
        root.pack_start(self.trend, False, False, 0)
        self.hint = label(no_show_all=True)
        self.hint.get_style_context().add_class("warning")
        root.pack_start(self.hint, False, False, 0)

        self.status = label(no_show_all=True)
        root.pack_start(self.status, False, False, 0)

        # Обновления и здоровье системы: только показ, обновление идёт в терминале.
        updates = Gtk.Box(spacing=8)
        self.health_label = label("Проверяю обновления…", hexpand=True, selectable=True)
        if update.available():
            self.update_button = Gtk.Button(
                label="Обновить систему",
                tooltip_text="pacman, ненужные пакеты, flatpak и кэш (прошлая версия остаётся) "
                             "без вопросов; при конфликте или новости Arch остановится и скажет")
        else:
            self.update_button = Gtk.Button(label="Обновить…",
                                     tooltip_text="Откроет терминал с yay и flatpak; на вопросы отвечаете вы")
        self.update_button.connect("clicked", lambda *_: app.run_update())
        updates.pack_start(self.health_label, True, True, 0)
        updates.pack_start(self.update_button, False, False, 0)
        root.pack_start(updates, False, False, 0)
        root.pack_start(Gtk.Separator(), False, False, 0)

        self.rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.add(self.rows)
        root.pack_start(scroll, True, True, 0)

        bottom = Gtk.Box(spacing=8)
        self.marked = label("", hexpand=True)
        self.clean = Gtk.Button(label="Очистить…")
        self.clean.get_style_context().add_class("destructive-action")
        self.clean.connect("clicked", lambda *_: self.ask_clean())
        bottom.pack_start(self.marked, True, True, 0)
        bottom.pack_start(self.clean, False, False, 0)
        root.pack_start(bottom, False, False, 0)
        self.notebook.show_all()
        self.refresh_controls()

    # --- состояние ---------------------------------------------------------

    def page_switched(self, _notebook, _page, number):
        if number == 1:
            self.order.first_look()
        elif number == 2:
            self.review.first_look()

    def show_order(self):
        self.notebook.set_current_page(1)
        self.present()

    def show_review(self):
        self.notebook.set_current_page(2)
        self.present()

    def set_busy(self, text=""):
        self.busy = bool(text)
        self.show_status(text)
        self.spinner.set_visible(self.busy)
        self.spinner.start() if self.busy else self.spinner.stop()
        self.app.busy_changed(self.busy)
        self.refresh_controls()

    def show_health(self, state, error=None):
        if error:
            self.health_label.set_text(f"Обновления не проверены: {printable(error)}")
        else:
            self.health_label.set_text(health.report(state))
        warn = bool(state and (state.reboot or state.failed))
        context = self.health_label.get_style_context()
        (context.add_class if warn else context.remove_class)("warning")

    def show_status(self, text):
        self.status.set_text(text)
        self.status.set_visible(bool(text))

    def refresh_controls(self):
        snapshot = self.app.snapshot
        self.recheck.set_sensitive(not self.busy)
        self.folders.set_sensitive(not self.busy)
        self.order.refresh_controls()
        self.clean.set_sensitive(not self.busy and bool(self.checked))
        size = snapshot.selected_size(self.checked) if snapshot else 0
        self.marked.set_text(f"Отмечено: {human(size)}")
        self.app.update_clean_item(not self.busy and bool(self.checked), size)

    def show_snapshot(self, snapshot, trend="", hint=""):
        self.checked = snapshot.default_checked(history.declined_keys(self.app.paths))
        for widget, text in ((self.trend, trend), (self.hint, hint)):
            widget.set_text(text)
            widget.set_visible(bool(text))
        self.total.set_text(f"Можно освободить: {human(snapshot.total)}")
        for child in self.rows.get_children():
            self.rows.remove(child)
        for item in snapshot.rows():
            self.rows.pack_start(self.row(snapshot, item), False, False, 0)
        views = snapshot.view_only()
        if views:
            self.rows.pack_start(Gtk.Separator(), False, False, 6)
            self.rows.pack_start(label("Только просмотр: здесь ничего не удаляется"),
                                 False, False, 0)
            for item in views:
                self.rows.pack_start(self.view_row(item), False, False, 0)
        self.rows.show_all()
        self.refresh_controls()

    # --- строки ------------------------------------------------------------

    def row(self, snapshot, item):
        step = snapshot.steps.get(item.key)
        if step:
            body = targets_text(step)
        else:
            body = item.error or snapshot.skipped.get(item.title) or "Чистить нечего"
        if item.error:
            size = "ошибка"
        else:
            size = ("≥ " if (step or item).partial else "") + human((step or item).size)
        check = Gtk.CheckButton(active=item.key in self.checked, sensitive=step is not None)
        check.connect("toggled", self.toggled, item.key)
        arrow = Gtk.Label(label="▸")
        title = Gtk.Box(spacing=8)
        title.pack_start(arrow, False, False, 0)
        title.pack_start(label(item.title, hexpand=True), True, True, 0)
        title.pack_start(Gtk.Label(label=size), False, False, 0)
        if item.needs_root:
            title.pack_start(Gtk.Label(label="🔒", tooltip_text="Для этого пункта спросят пароль"),
                             False, False, 0)
        click = Gtk.EventBox()
        click.add(title)
        head = Gtk.Box(spacing=8)
        head.pack_start(check, False, False, 0)
        head.pack_start(click, True, True, 0)
        revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.NONE)

        def toggle():
            show = not revealer.get_reveal_child()
            # Подробности строятся при первом раскрытии: путей бывают сотни.
            if show and revealer.get_child() is None:
                details = self.details(item, body)
                revealer.add(details)
                details.show_all()
            revealer.set_reveal_child(show)
            arrow.set_text("▾" if show else "▸")

        click.connect("button-press-event", lambda *_: toggle())
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        row.pack_start(head, False, False, 0)
        row.pack_start(revealer, False, False, 0)
        row.toggle = toggle
        return row

    def details(self, item, body):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_start=28)
        if item.note:
            box.pack_start(label(item.note), False, False, 0)
        text = label(body, selectable=True)
        text.set_line_wrap(False)
        scroll = Gtk.ScrolledWindow(propagate_natural_height=True, max_content_height=180)
        scroll.add(text)
        box.pack_start(scroll, False, False, 0)
        return box

    def view_row(self, item):
        box = Gtk.Box(spacing=8, margin_start=28)
        size = "ошибка" if item.error else ("≥ " if item.partial else "") + human(item.size)
        box.pack_start(label(item.title, hexpand=True, tooltip_text=item.note or None),
                       True, True, 0)
        box.pack_start(Gtk.Label(label=size), False, False, 0)
        return box

    def toggled(self, check, key):
        (self.checked.add if check.get_active() else self.checked.discard)(key)
        self.refresh_controls()

    # --- крупные папки -----------------------------------------------------

    def show_folders(self):
        self.set_busy("Считаю папки…")
        home = self.app.paths.home
        work(lambda: big_folders(home), self.folders_ready)

    def folders_ready(self, found, error):
        self.set_busy()
        if error:
            return self.message("Не удалось посчитать папки", error, Gtk.MessageType.ERROR)
        sizes, partial = found
        dialog = Gtk.Dialog(title="Крупные папки", transient_for=self, modal=True)
        dialog.add_button("Закрыть", Gtk.ResponseType.CLOSE)
        box = dialog.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        box.pack_start(label(f"Крупные папки в {printable(self.app.paths.home)}\n"
                             "Только просмотр: отсюда ничего не удаляется."),
                       False, False, 0)
        grid = Gtk.Grid(column_spacing=12, row_spacing=4, margin_top=4)
        top = max((size for _, size in sizes), default=0) or 1
        for row, (name, size) in enumerate(sizes):
            bar = Gtk.ProgressBar(fraction=size / top, hexpand=True, valign=Gtk.Align.CENTER)
            size_label = Gtk.Label(label=("≥ " if partial else "") + human(size), xalign=1)
            grid.attach(label(printable(name), width_chars=18), 0, row, 1, 1)
            grid.attach(size_label, 1, row, 1, 1)
            grid.attach(bar, 2, row, 1, 1)
        if not sizes:
            grid.attach(label("Папок не нашлось."), 0, 0, 1, 1)
        box.pack_start(grid, False, False, 0)
        if partial:
            box.pack_start(label("Часть папок недоступна, размеры показаны не полностью."),
                           False, False, 0)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    # --- очистка -----------------------------------------------------------

    def ask_clean(self):
        snapshot = self.app.snapshot
        keys = [item.key for item in snapshot.rows() if item.key in self.checked]
        self.set_busy("Готовлю список…")
        # Список строится заново: удаляется ровно то, что покажет диалог.
        work(lambda: build_plan(keys, self.app.paths), self.plan_ready)

    def plan_ready(self, plan, error):
        self.set_busy()
        if error:
            return self.message("Не удалось составить список", error, Gtk.MessageType.ERROR)
        steps, skipped = plan
        if not steps:
            text = "\n".join(f"{title}: {printable(reason)}" for title, reason in skipped)
            return self.message("Чистить нечего", text or "Список пуст.", Gtk.MessageType.INFO)
        if self.confirm(steps, skipped):
            offered = self.app.snapshot.default_checked()
            history.record_decision(self.app.paths, offered, self.checked)
            self.set_busy("Чищу…")
            work(lambda: execute(steps, self.app.paths, lambda _: True, self.app.elevated),
                 self.cleaned)

    def confirm(self, steps, skipped):
        dialog = Gtk.Dialog(title="Удалить без возможности восстановить?",
                            transient_for=self, modal=True)
        dialog.add_button("Отмена", Gtk.ResponseType.CANCEL)
        delete = dialog.add_button("Удалить", Gtk.ResponseType.ACCEPT)
        delete.get_style_context().add_class("destructive-action")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        box = dialog.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        box.pack_start(label("Будет удалено всё, что перечислено ниже. Вернуть нельзя."
                             + ("\nДля системных пунктов спросят пароль."
                                if any(s.key in ROOT_ACTIONS for s in steps) else "")),
                       False, False, 0)
        view = Gtk.TextView(editable=False, monospace=True, cursor_visible=False)
        view.get_buffer().set_text(describe(steps, skipped, full=True))
        scroll = Gtk.ScrolledWindow(min_content_width=620, min_content_height=340)
        scroll.add(view)
        box.pack_start(scroll, True, True, 0)
        dialog.show_all()
        answer = dialog.run()
        dialog.destroy()
        return answer == Gtk.ResponseType.ACCEPT

    def cleaned(self, results, error):
        self.set_busy()
        if error:
            self.message("Очистка остановлена", error, Gtk.MessageType.ERROR)
        elif results is None:
            self.message("Ничего не удалено", "Список пуст.", Gtk.MessageType.INFO)
        else:
            history.record_freed(self.app.paths, sum(r.freed for r in results))
            self.message("Готово", result_text(results, self.app.paths.log),
                         Gtk.MessageType.INFO)
        self.app.check()

    def message(self, title, text, kind):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=kind,
                                   buttons=Gtk.ButtonsType.CLOSE, text=title)
        dialog.set_property("secondary-text", printable(text))
        dialog.run()
        dialog.destroy()


class App(Gtk.Application):
    def __init__(self, paths, scan_job=take, elevated=elevate, app_id=APP_ID,
                 flags=Gio.ApplicationFlags.FLAGS_NONE, hidden=False, health_job=health.check):
        super().__init__(application_id=app_id, flags=flags)
        self.hidden = hidden  # первый запуск без окна, например из автозапуска
        self.paths, self.scan_job, self.elevated = paths, scan_job, elevated
        self.health_job = health_job
        self.flatpak_job = health.flatpak_auto_update
        self.look_job = look.check
        self.phone_daily, self.phone_collect = phone.daily, phone.collect
        self.phone_busy = False
        self.look_busy = False
        self.nightly_load = nightly.load
        self.auto_setting = lambda: autoinstall.load_setting(nightly.Places().auto)
        self.one_click = update.available()
        self.update_root = update.root_run
        self.news_tool = update.NEWS_TOOL.exists()  # без пакета кнопки «Прочитано» нет
        self.read_news = update.news_run
        self.news_busy = False
        self.news_note = None
        self.update_user = lambda: (update.user_flatpak(), update.aur_pending())
        self.update_note = None
        self.nightly_note = None
        self.snapshot = None
        self.health = None
        self.health_busy = False
        self.window = None
        self.notification = None
        self.order_notification = None
        self.done_notification = None
        self.trash_notification = None
        self.screens_job = review.screens

    def do_startup(self):
        Gtk.Application.do_startup(self)
        self.hold()  # живёт в трее и без окна
        Notify.init("system-sweep")
        self.follow_dark_theme()
        if ICON_DIR.is_dir():
            Gtk.IconTheme.get_default().append_search_path(str(ICON_DIR))
        self.window = Window(self)
        self.build_tray()
        self.check(notify=True)
        GLib.timeout_add_seconds(TICK, self.tick)
        GLib.timeout_add_seconds(PHONE_TICK, self.phone_tick)

    def follow_dark_theme(self):
        """GTK 3 сам не читает тёмную тему GNOME: переносим color-scheme в настройку GTK."""
        source = Gio.SettingsSchemaSource.get_default()
        if not source or not source.lookup("org.gnome.desktop.interface", True):
            return
        gnome = Gio.Settings.new("org.gnome.desktop.interface")
        gtk = Gtk.Settings.get_default()

        def apply(*_):
            gtk.set_property("gtk-application-prefer-dark-theme",
                             gnome.get_string("color-scheme") == "prefer-dark")
        apply()
        gnome.connect("changed::color-scheme", apply)
        self.gnome_settings = gnome  # иначе слежение пропадёт вместе с объектом

    def do_activate(self):
        if self.hidden:  # окно не нужно только при самом первом запуске
            self.hidden = False
            return
        self.window.present()

    def tick(self):
        """Раз в час смотрит на часы: если с прошлой проверки прошли сутки, проверяет."""
        if schedule.check_due(self.paths):
            self.check(notify=True)
        return True

    def build_tray(self):
        self.indicator = AppIndicator3.Indicator.new(
            "system-sweep", ICON, AppIndicator3.IndicatorCategory.SYSTEM_SERVICES)
        if ICON_DIR.is_dir():
            self.indicator.set_icon_theme_path(str(ICON_DIR))
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.menu = Gtk.Menu()
        self.total_item = Gtk.MenuItem(label="Проверяю…", sensitive=False)
        self.health_item = Gtk.MenuItem(label="Проверяю обновления…", sensitive=False)
        self.update_item = Gtk.MenuItem(label="Обновить систему" if update.available()
                                        else "Обновить систему…")
        self.update_item.connect("activate", lambda *_: self.run_update())
        open_item = Gtk.MenuItem(label="Открыть")
        open_item.connect("activate", lambda *_: self.activate())
        self.clean_item = Gtk.MenuItem(label="Очистить отмеченное…", sensitive=False)
        self.clean_item.connect("activate", lambda *_: self.clean_marked())
        self.review_item = Gtk.MenuItem(label="Разбор файлов…")
        self.review_item.connect("activate", lambda *_: self.window.show_review())
        self.settings_item = Gtk.MenuItem(label="Настройки…")
        self.settings_item.connect("activate", lambda *_: self.show_settings())
        self.check_item = Gtk.MenuItem(label="Проверить сейчас")
        self.check_item.connect("activate", lambda *_: self.check())
        self.quit_item = Gtk.MenuItem(label="Выход")
        self.quit_item.connect("activate", lambda *_: self.quit())
        for item in (self.total_item, self.health_item, open_item, self.clean_item,
                     self.update_item, self.review_item, self.check_item, self.settings_item,
                     Gtk.SeparatorMenuItem(), self.quit_item):
            self.menu.append(item)
        self.menu.show_all()
        self.indicator.set_menu(self.menu)

    def clean_marked(self):
        """Чистка по отмеченным в окне пунктам; перед удалением всё равно показывается список."""
        self.window.present()
        self.window.ask_clean()

    def update_clean_item(self, enabled, size):
        if not hasattr(self, "clean_item"):  # окно строится раньше меню
            return
        self.clean_item.set_sensitive(enabled)
        self.clean_item.set_label(f"Очистить отмеченное ({human(size)})…" if enabled
                                  else "Очистить отмеченное…")

    def show_settings(self):
        dialog = Gtk.Dialog(title="Настройки", transient_for=self.window, modal=True)
        dialog.add_button("Отмена", Gtk.ResponseType.CANCEL)
        dialog.add_button("Сохранить", Gtk.ResponseType.OK)
        spin = Gtk.SpinButton.new_with_range(schedule.LIMIT_MIN_GB, schedule.LIMIT_MAX_GB, 0.5)
        spin.set_digits(1)
        spin.set_value(schedule.limit_gb(self.paths))
        row = Gtk.Box(spacing=8)
        row.pack_start(label("Уведомлять, если можно освободить больше, ГБ:"), False, False, 0)
        row.pack_start(spin, False, False, 0)
        note = label("Уведомление приходит не чаще раза в день.")
        note.get_style_context().add_class("dim-label")
        order_spin = Gtk.SpinButton.new_with_range(schedule.ORDER_MIN, schedule.ORDER_MAX, 5)
        order_spin.set_value(schedule.order_limit(self.paths))
        order_row = Gtk.Box(spacing=8)
        order_row.pack_start(label("Напоминать о порядке в папках, если набралось файлов:"),
                             False, False, 0)
        order_row.pack_start(order_spin, False, False, 0)
        quiet = Gtk.CheckButton(label="Чистить тихо раз в сутки, без списка и вопросов")
        quiet.set_active(schedule.quiet_enabled(self.paths))
        quiet_spin = Gtk.SpinButton.new_with_range(schedule.LIMIT_MIN_GB, schedule.LIMIT_MAX_GB, 0.5)
        quiet_spin.set_digits(1)
        quiet_spin.set_value(schedule.quiet_gb(self.paths))
        quiet_row = Gtk.Box(spacing=8, margin_start=24)
        quiet_row.pack_start(label("Если набралось больше, ГБ:"), False, False, 0)
        quiet_row.pack_start(quiet_spin, False, False, 0)
        quiet.bind_property("active", quiet_row, "sensitive", GObject.BindingFlags.SYNC_CREATE)
        quiet_note = label("Считаются кэш сборки yay и кэши pip, go, npm, миниатюры; чистятся без "
                           "пароля, если их не меньше порога. Локальные правки в клонах AUR пропадут, -git-пакеты "
                           "склонируются заново. Каждая чистка пишется в журнал и показывается "
                           "уведомлением; при идущей сборке откладывается.", max_width_chars=48)
        quiet_note.get_style_context().add_class("dim-label")
        quiet_note.set_margin_start(24)
        flatpak = Gtk.CheckButton(label="Обновлять flatpak сам раз в день")
        flatpak.set_active(schedule.flatpak_auto_enabled(self.paths))
        flatpak_note = label("Только приложения flatpak, без вопросов, не на лимитном трафике. "
                             "Итог приходит уведомлением и пишется в журнал. Пакеты pacman и AUR "
                             "по-прежнему обновляете вы кнопкой «Обновить…».", max_width_chars=48)
        flatpak_note.get_style_context().add_class("dim-label")
        flatpak_note.set_margin_start(24)
        keep_look = Gtk.CheckButton(label="Беречь вид папок приложений после обновлений")
        keep_look.set_active(schedule.look_enabled(self.paths))
        look_note = label("Для расширения Blur my Shell: если его обновление собьёт цвет текста, "
                          "стекло или размытие папок, вид вернётся сам. Ваши ручные изменения "
                          "запоминаются.", max_width_chars=48)
        look_note.get_style_context().add_class("dim-label")
        look_note.set_margin_start(24)
        phone_cfg = phone.load(self.paths)
        by_phone = Gtk.CheckButton(label="Спрашивать на телефоне через ntfy")
        by_phone.set_active(phone.enabled(self.paths))
        by_phone.set_sensitive(phone.ready(phone_cfg))
        phone_note = label("Раз в день, если есть что убрать или разложить: на телефон придёт "
                           "список с кнопками, без вашего нажатия ничего не меняется. Имена "
                           "файлов проходят через сервер ntfy."
                           + ("" if phone.ready(phone_cfg) else
                              " Сначала в терминале:\nsystem-sweep phone --on"),
                           max_width_chars=48, selectable=True)
        phone_note.get_style_context().add_class("dim-label")
        phone_note.set_margin_start(24)
        night = label(f"Ночное обслуживание: {nightly_timer_state()}")
        night_note = label("Раз в сутки от root: быстрые зеркала рядом (раз в неделю), заранее "
                           "скачанные обновления pacman, кэш пакетов (2 версии) и журнал до 200 МБ. "
                           "Пакеты не ставит, если не включена автоустановка. Включить в терминале:\n"
                           "sudo systemctl enable --now system-sweep-nightly.timer\n"
                           "Быстрая загрузка pacman: sudo system-sweep tune-pacman",
                           max_width_chars=48, selectable=True)
        night_note.get_style_context().add_class("dim-label")
        night_note.set_margin_start(24)
        enabled = self.auto_setting().enabled
        auto = label(f"Автоустановка обновлений: {'включена' if enabled else 'выключена'}")
        auto_note = label("Ночью ставит скачанные обновления pacman целиком (pacman -Syu), только от "
                          "сети, при свободном месте и без новых новостей Arch; если pacman о чём-то "
                          "спросил бы, останавливается и пишет в уведомлении. AUR не трогает, "
                          "не перезагружает. "
                          + ("Выключить: sudo system-sweep auto-install --off" if enabled
                             else "Включить: sudo system-sweep auto-install --on"),
                          max_width_chars=48, selectable=True)
        auto_note.get_style_context().add_class("dim-label")
        auto_note.set_margin_start(24)
        who = update.enabled_for()
        click = label("Кнопка «Обновить систему»: " + ("без пароля" if who else "спрашивает пароль"))
        click_note = label("Одно нажатие: pacman, ненужные пакеты, flatpak, кэш (прошлая версия каждого "
                           "пакета и ядра остаётся для отката), обычные вопросы pacman получают ответ по "
                           "умолчанию. Конфликт пакетов или новость Arch останавливают. AUR потом в "
                           "терминале, yay спросит пароль один раз. "
                           + ("Снова с паролем: sudo system-sweep one-click --off" if who
                              else "Без пароля: sudo system-sweep one-click --on"),
                           max_width_chars=48, selectable=True)
        click_note.get_style_context().add_class("dim-label")
        click_note.set_margin_start(24)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        # Пунктов много: на низком экране настройки прокручиваются, кнопки всегда видны.
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    propagate_natural_height=True, max_content_height=640,
                                    width_request=570)
        scroll.add(box)
        dialog.get_content_area().pack_start(scroll, True, True, 0)
        for child in (row, note, Gtk.Separator(), order_row, Gtk.Separator(),
                      quiet, quiet_row, quiet_note, Gtk.Separator(), flatpak, flatpak_note,
                      Gtk.Separator(), keep_look, look_note,
                      Gtk.Separator(), by_phone, phone_note,
                      Gtk.Separator(), night, night_note, auto, auto_note,
                      click, click_note):
            child.set_margin_start(12)
            child.set_margin_end(12)
            box.pack_start(child, False, False, 0)
        box.set_margin_top(8)
        dialog.show_all()
        answer = dialog.run()
        if answer == Gtk.ResponseType.OK:
            schedule.set_limit_gb(self.paths, spin.get_value())
            schedule.set_order_limit(self.paths, order_spin.get_value())
            schedule.set_quiet(self.paths, quiet.get_active(), quiet_spin.get_value())
            schedule.set_flatpak_auto(self.paths, flatpak.get_active())
            if by_phone.get_active() != phone.enabled(self.paths):
                if by_phone.get_active():
                    phone.turn_on(self.paths)
                else:
                    phone.turn_off(self.paths)
            schedule.set_look(self.paths, keep_look.get_active())
            self.check_look()
        dialog.destroy()

    def show_total(self, snapshot, error=False):
        """Размер на значке (там, где GNOME показывает подпись) и в подсказке."""
        if error:
            text, short = "Проверка не удалась", ""
        else:
            total = snapshot.total
            text = f"Можно освободить: {human(total)}" if total else "Чисто"
            short = human(total) if total else ""
            text += time.strftime("\nПроверено в %H:%M")
        self.total_item.set_label(text.splitlines()[0])
        self.indicator.set_label(short, "99,9 ГБ")
        self.indicator.set_title(text)

    def busy_changed(self, busy):
        # Выйти посреди очистки значит бросить удаление на полпути.
        self.quit_item.set_sensitive(not busy)
        self.check_item.set_sensitive(not busy)

    def check(self, notify=False):
        if self.window.busy:
            return
        self.check_health(notify)
        self.window.set_busy("Проверяю…")
        work(lambda: self.scan_job(self.paths),
             lambda snapshot, error: self.checked(snapshot, error, notify))

    def checked(self, snapshot, error, notify):
        self.window.set_busy()
        if error:
            self.window.total.set_text("Проверка не удалась")
            self.window.show_status(printable(error))
            self.show_total(None, error=True)
            return
        self.snapshot = snapshot
        schedule.save(self.paths, checked=time.time())
        history.record_total(self.paths, snapshot.total)
        self.window.show_snapshot(snapshot, history.trend_text(self.paths),
                                  history.fast_growth_text(self.paths))
        self.show_total(snapshot)
        if notify:
            self.nightly_news()
            self.check_done()
            self.check_look()
            self.ask_phone()
        if notify and schedule.order_due(self.paths):
            self.check_order()
        if notify and schedule.quiet_enabled(self.paths) \
                and quiet_steps(snapshot.steps.values(), schedule.quiet_bytes(self.paths)):
            self.clean_quietly(snapshot)
            return
        if notify and should_notify(snapshot, schedule.limit_bytes(self.paths)) and schedule.remind_due(self.paths):
            schedule.save(self.paths, reminded=time.time())
            self.notify(snapshot)

    def nightly_news(self):
        """Итог ночного обслуживания (root пишет его в /var/lib/system-sweep), один раз."""
        result = self.nightly_load()
        if result is None:
            return
        seen = schedule.load(self.paths).get("nightly_seen")
        if isinstance(seen, (int, float)) and result.time <= seen:
            return
        schedule.save(self.paths, nightly_seen=result.time)
        # Пропуск из-за лимитного трафика и пустая ночь не стоят уведомления.
        installing = result.installed or result.install_skipped or result.install_error
        if result.skipped or not (result.downloaded or result.freed >= NIGHTLY_WORTH or result.errors
                                  or installing):
            return
        actions = "actions" in (Notify.get_server_caps() or [])
        button = actions and self.news_tool and bool(result.news)
        note = Notify.Notification.new("system-sweep", nightly.text(result, button), APP_ICON)
        if actions and result.downloaded and not result.installed:
            note.add_action("update", "Обновить…", lambda *_: self.run_update())
        if actions and result.news:
            self.add_news_actions(note, button)
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.nightly_note = note  # иначе кнопка в уведомлении перестанет работать

    def add_news_actions(self, note, button):
        note.add_action("news", "Новости Arch", lambda *_: self.open_news(button))
        if button:
            note.add_action("read", "Прочитано", lambda *_: self.mark_news())

    def open_news(self, offer=False):
        try:
            Gio.AppInfo.launch_default_for_uri(autoinstall.NEWS_PAGE, None)
        except GLib.Error as exc:
            print(f"новости не открылись: {exc.message}", file=sys.stderr)
        if offer:  # GNOME закрыл уведомление после нажатия: кнопку даём ещё раз
            self.news_message("Прочитали новость? Нажмите «Прочитано», и обновление сможет продолжиться.",
                              "read", "Прочитано", self.mark_news)

    def news_message(self, text, action="", title="", callback=None):
        note = Notify.Notification.new("system-sweep", text, APP_ICON)
        if action and "actions" in (Notify.get_server_caps() or []):
            note.add_action(action, title, lambda *_: callback())
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.news_note = note  # иначе кнопка перестанет работать

    def mark_news(self):
        """«Прочитано»: root-часть через pkexec, пароль спросит polkit."""
        if self.news_busy:
            return
        self.news_busy = True
        work(self.read_news, self.news_marked)

    def news_marked(self, outcome, error):
        self.news_busy = False
        if error:
            outcome = {"marked": [], "error": printable(error)}
        if outcome["error"]:
            self.news_message(f"Новости не отмечены: {outcome['error']}", "read", "Прочитано", self.mark_news)
            return
        titles = "; ".join(printable(title) for title, _ in outcome["marked"])
        text = f"Отмечено прочитанным: {titles}" if titles else "Эти новости уже отмечены прочитанными."
        if self.one_click:
            self.news_message(text, "update", "Обновить систему", self.update_system)
        else:
            self.news_message(text)

    def check_look(self):
        """Вид папок GNOME: по галочке возвращает то, что сбило обновление расширения."""
        if self.look_busy or not schedule.look_enabled(self.paths):
            return
        ext = look.folder(self.paths.home)
        if ext is None:
            return
        self.look_busy = True
        saved = schedule.load(self.paths).get("look")
        work(lambda: self.look_job(ext, saved), self.look_checked)

    def look_checked(self, found, error):
        self.look_busy = False
        if error:  # снимок не меняем: следующая проверка попробует снова
            print(f"вид папок не проверен: {printable(error)}", file=sys.stderr)
            return
        if not schedule.look_enabled(self.paths):  # галочку сняли, пока шла проверка
            return
        result, snapshot = found
        schedule.save(self.paths, look=snapshot)
        if result.restored or result.doubtful:
            health.log_event(self.paths, event="look", restored=result.restored,
                             doubtful=result.doubtful)
            self.send_note(look.text(result))

    def check_health(self, notify=False):
        """Обновления, перезагрузка, службы. Идёт отдельно от проверки диска: нужна сеть."""
        if self.health_busy:
            return
        self.health_busy = True
        work(self.health_job, lambda state, error: self.health_ready(state, error, notify))

    def health_ready(self, state, error, notify):
        self.health_busy = False
        self.window.show_health(state, error)
        if error:
            self.health_item.set_label("Обновления не проверены")
            return
        self.health = state
        self.health_item.set_label(health.summary(state))
        if notify and state.flatpak and schedule.flatpak_auto_due(self.paths) \
                and not self.metered():
            self.update_flatpak()
            return  # после обновления проверка повторится, напоминание решится там
        if notify and schedule.health_remind_due(self.paths, state):
            schedule.save(self.paths, health_reminded=time.time())
            self.notify_health(state)

    def metered(self):
        """Лимитный трафик (раздача с телефона): автообновление ждёт обычной сети."""
        monitor = Gio.NetworkMonitor.get_default()
        return monitor.get_network_metered() or not monitor.get_network_available()

    def update_flatpak(self):
        """Единственное, что приложение обновляет само: flatpak, по галочке в настройках."""
        schedule.save(self.paths, flatpak_updated=time.time())
        self.health_busy = True
        self.health_item.set_label("Обновляю flatpak…")
        work(self.flatpak_job, self.flatpak_updated)

    def flatpak_updated(self, count, error):
        self.health_busy = False
        if error:
            health.log_event(self.paths, event="flatpak_update", error=printable(error))
            self.send_note(f"Flatpak не обновлён: {printable(error)}")
        elif count:
            health.log_event(self.paths, event="flatpak_update", updated=count)
            self.send_note(f"Flatpak обновлён: {count}")
        self.check_health(notify=True)  # новые цифры; flatpak второй раз не тронет: отметка на сутки

    def run_update(self):
        """Установлен пакетом: обновление одной кнопкой. Иначе терминал с yay и flatpak."""
        if self.one_click:
            return self.update_system()
        command = health.terminal_command()
        if command is None:
            return self.window.message(
                "Терминал не найден",
                "Выполните в терминале по очереди:\n" + "\n".join(health.update_steps()),
                Gtk.MessageType.INFO)
        try:
            Gio.Subprocess.new(command, Gio.SubprocessFlags.NONE)
        except GLib.Error as exc:
            self.window.message("Не удалось открыть терминал", exc.message, Gtk.MessageType.ERROR)

    def update_system(self):
        """Кнопка «Обновить систему»: root-часть через pkexec, потом flatpak пользователя и AUR."""
        if self.window.busy:
            return
        self.window.set_busy("Обновляю систему…")

        def progress(event):
            if event.get("text"):
                GLib.idle_add(self.window.show_status, event["text"])

        def job():
            summary = self.update_root(progress)
            flatpak_error, aur = self.update_user()
            return summary, flatpak_error, aur

        work(job, self.system_updated)

    def system_updated(self, outcome, error):
        self.window.set_busy()
        if error:
            summary, flatpak_error, aur = {"error": printable(error)}, "", 0
        else:
            summary, flatpak_error, aur = outcome
        actions = "actions" in (Notify.get_server_caps() or [])
        button = actions and self.news_tool and bool(summary.get("news"))
        message = update.text(summary, flatpak_error, aur, button)
        health.log_event(self.paths, event="system_update", installed=len(summary.get("installed") or []),
                         stopped=summary.get("skipped", ""), error=summary.get("error", ""), aur=aur)
        self.window.show_status(message.splitlines()[0])
        note = Notify.Notification.new("system-sweep", message, APP_ICON)
        if actions:
            if aur:
                note.add_action("aur", "AUR в терминале", lambda *_: self.run_aur())
            if summary.get("news"):
                self.add_news_actions(note, button)
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.update_note = note  # иначе кнопки в уведомлении перестанут работать
        self.check_health()

    def run_aur(self):
        command = update.aur_terminal()
        if command is None:
            return self.window.message("Терминал не найден", "Выполните в терминале:\n" + update.AUR,
                                       Gtk.MessageType.INFO)
        try:
            Gio.Subprocess.new(command, Gio.SubprocessFlags.NONE)
        except GLib.Error as exc:
            self.window.message("Не удалось открыть терминал", exc.message, Gtk.MessageType.ERROR)

    def notify_health(self, state):
        note = Notify.Notification.new("system-sweep", health.summary(state), APP_ICON)
        if "actions" in (Notify.get_server_caps() or []):
            note.add_action("update", "Обновить", lambda *_: self.run_update())
            note.add_action("open", "Открыть", lambda *_: self.activate())
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.health_note = note  # иначе кнопки в уведомлении перестанут работать

    def check_order(self):
        """Тихо считает, сколько файлов можно разложить; ничего не двигает."""
        paths = self.paths
        keys = [rule.key for rule in organizer.RULES if rule.preselect]
        work(lambda: organizer.pending_count(organizer.build_plan(paths, keys)),
             self.order_checked)

    def order_checked(self, count, error):
        schedule.save(self.paths, order_checked=time.time())
        if error:
            print(f"порядок в папках не проверен: {printable(error)}", file=sys.stderr)
            return
        if count >= schedule.order_limit(self.paths) and schedule.order_remind_due(self.paths):
            schedule.save(self.paths, order_reminded=time.time())
            self.notify_order(count)

    def notify_order(self, count):
        text = (f"В папках набралось {count} {plural(count, 'файл', 'файла', 'файлов')}, "
                "которые можно разложить. Ничего не двигается без вашего «да».")
        note = Notify.Notification.new("Порядок в папках", text, APP_ICON)
        note.add_action("open", "Открыть", lambda *_: self.window.show_order())
        if "actions" in (Notify.get_server_caps() or []):
            note.add_action("snooze", "Напомнить через неделю",
                            lambda *_: schedule.order_snooze(self.paths))
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.order_notification = note  # иначе кнопки в уведомлении перестанут работать

    def clean_quietly(self, snapshot):
        """Единственное удаление без показа списка: включено галочкой, пишет журнал, сообщает итог."""
        limit = schedule.quiet_bytes(self.paths)
        self.window.set_busy("Чищу тихо…")
        work(lambda: execute_quiet(list(snapshot.steps.values()), self.paths, limit),
             self.quietly_cleaned)

    def quietly_cleaned(self, results, error):
        self.window.set_busy()
        if error:
            text = f"Тихая чистка не выполнена: {printable(error)}"
        else:
            freed = sum(r.freed for r in results or [])
            problems = [e for r in results or [] for e in r.errors]
            kept = [n for r in results or [] for n in r.skipped]
            text = f"Тихо освобождено {human(freed)}"
            if kept:
                text += f"; оставлено: {len(kept)}"
            if problems:
                text += f"; ошибок: {len(problems)}"
            if kept or problems:
                text += ", подробности в журнале"
        self.send_note(text)
        if not isinstance(error, Busy):
            self.check()  # обновить цифры после чистки

    def ask_phone(self):
        """Раз в день спрашивает на телефоне про советы, если это включено."""
        if self.phone_busy or not phone.enabled(self.paths):
            return
        self.phone_busy = True
        paths = self.paths
        work(lambda: self.phone_daily(paths), self.phone_asked)

    def phone_asked(self, _sent, error):
        self.phone_busy = False
        if error:
            print(f"вопрос на телефон не отправлен: {printable(error)}", file=sys.stderr)
            # При входе в систему сети часто ещё нет: пробуем снова через 10 минут.
            GLib.timeout_add_seconds(PHONE_RETRY, lambda: self.ask_phone() or False)

    def phone_tick(self):
        """Ответ с телефона: выполняется только то, что было в вопросе."""
        if not self.phone_busy and not self.window.busy and phone.poll_due(self.paths):
            self.phone_busy = True
            paths = self.paths
            work(lambda: self.phone_collect(paths), self.phone_answered)
        return True

    def phone_answered(self, texts, error):
        self.phone_busy = False
        if error:
            print(f"ответ с телефона не прочитан: {printable(error)}", file=sys.stderr)
            return
        for text in texts:
            health.log_event(self.paths, event="phone", text=text)
            self.send_note(text, title="Ответ с телефона")
        if texts and self.window.review.looked:
            self.window.review.scan()

    def check_done(self):
        """Тихо смотрит журнал скриншотов: есть ли новые «готово» и что лежит в «Можно удалить».
        Ничего не двигает и не удаляет: только напоминает."""
        home = self.paths.home

        def job():
            found = self.screens_job(home)
            return done.ready(found), done.build_trash(found, home)

        work(job, self.done_checked)

    def done_checked(self, result, error):
        if error:
            print(f"журнал скриншотов не проверен: {printable(error)}", file=sys.stderr)
            return
        shots, doomed = result
        self.remind_trash(doomed)
        seen = schedule.load(self.paths).get("done_seen")
        fresh = done.unseen(shots or [], seen if isinstance(seen, list) else [])
        if not fresh:
            return
        schedule.save(self.paths, done_seen=done.remember(fresh, seen if isinstance(seen, list)
                                                          else []))
        self.notify_done(fresh)

    def remind_trash(self, plan):
        """Раз в неделю: «в «Можно удалить» N файлов». Удаляет только кнопка в окне."""
        if not plan.items or not done.remind_due(schedule.load(self.paths).get("trash_reminded"),
                                                 time.time()):
            return
        schedule.save(self.paths, trash_reminded=time.time())
        self.notify_trash(plan)

    def notify_trash(self, plan):
        note = Notify.Notification.new(f"«{done.DONE_DIR}»", done.remind_text(plan), APP_ICON)
        if "actions" in (Notify.get_server_caps() or []):
            note.add_action("open", "Посмотреть", lambda *_: self.window.show_review())
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.trash_notification = note  # иначе кнопка в уведомлении перестанет работать

    def notify_done(self, shots):
        note = Notify.Notification.new("Скриншоты: готово", done.notify_text(shots), APP_ICON)
        if "actions" in (Notify.get_server_caps() or []):
            note.add_action("open", "Посмотреть", lambda *_: self.window.show_review())
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.done_notification = note  # иначе кнопка в уведомлении перестанет работать

    def send_note(self, text, title="system-sweep"):
        note = Notify.Notification.new(title, text, APP_ICON)
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.notification = note

    def notify(self, snapshot):
        note = Notify.Notification.new("system-sweep", notification_text(snapshot), APP_ICON)
        note.add_action("open", "Открыть", lambda *_: self.activate())
        if "actions" in (Notify.get_server_caps() or []):
            note.add_action("snooze", "Напомнить через неделю",
                            lambda *_: schedule.snooze(self.paths))
        try:
            note.show()
        except GLib.Error as exc:
            print(f"уведомление не показано: {exc.message}", file=sys.stderr)
        self.notification = note  # иначе кнопка в уведомлении перестанет работать


def main(hidden=False):
    try:
        return App(Paths(home=Path.home()), hidden=hidden).run(sys.argv[:1])
    except KeyboardInterrupt:  # Ctrl+C в терминале: обычный выход
        return 0
