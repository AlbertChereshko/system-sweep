"""«Можно удалить»: готовые по журналу скриншоты переезжают в отдельную папку,
а оттуда, в 1.0, по кнопке в корзину.

Без GTK. Сам ничего не удаляет. Переносит только по команде пользователя (кнопка в окне или
`system-sweep todo --move-done` с вопросом «да»), пишет свой журнал и умеет вернуть всё назад.
В корзину (freedesktop, не навсегда) кладёт только кнопка «В корзину…» или
`system-sweep todo --trash-done` с вопросом «да»; перед этим показывает, сколько файлов
удалится и на телефоне через Syncthing. Вернуть: «Вернуть из корзины» или `todo --undo-trash`.

Куда: папка «Можно удалить» внутри той же папки скриншотов, где лежит файл. Так файл с
телефона не выходит из папки Syncthing: для Syncthing это переименование, а не удаление,
и на телефоне он тоже переедет в «Можно удалить», но останется. Перенос из папки Syncthing
наружу Syncthing понял бы как удаление и удалил бы файл и на телефоне, поэтому так не делаем.

Занятое имя не перезаписывается: такой файл остаётся на месте с причиной.
"""

import fnmatch
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from . import organizer
from .text import human, plural, printable

DONE_DIR = organizer.PARKED_DIR  # «Можно удалить»
RULE = "done"  # пометка партии в журнале переносов
# Где Syncthing держит настройки: новые версии в ~/.local/state, старые в ~/.config.
SYNC_CONFIGS = (".local/state/syncthing/config.xml", ".config/syncthing/config.xml")
SYNC_KINDS = {
    "sendreceive": "«Отправка и приём»",
    "sendonly": "«Только отправка»",
    "receiveonly": "«Только приём»",
    "receiveencrypted": "«Только приём (зашифровано)»",
}


def journal_file(paths):
    """Свой журнал: «Откатить последний» во вкладке «Порядок в папках» его не трогает."""
    return paths.home / ".local/state/system-sweep/done.jsonl"


def is_parked(path):
    """Лежит ли файл уже в папке «Можно удалить»."""
    return DONE_DIR in Path(path).parts


# --- Syncthing ------------------------------------------------------------------

@dataclass
class SyncFolder:
    root: Path              # папка с .stfolder
    kind: str = ""          # sendreceive, sendonly, receiveonly, …; "" если настройки не прочитаны
    label: str = ""
    ignored: bool = False   # «Можно удалить» попадает под .stignore: перенос стал бы удалением


def sync_config(home):
    """{реальный путь папки: (тип, название)} из config.xml Syncthing. Только читает."""
    home = Path(home)
    found = {}
    for rel in SYNC_CONFIGS:
        try:
            tree = ET.parse(home / rel)
        except (OSError, ET.ParseError):
            continue
        for folder in tree.getroot().iter("folder"):
            path = folder.get("path") or ""
            if not path:
                continue
            if path == "~" or path.startswith("~/"):
                path = str(home) + path[1:]
            try:
                real = Path(path).resolve()
            except (OSError, RuntimeError):
                continue
            found.setdefault(real, (folder.get("type") or "sendreceive",
                                    folder.get("label") or ""))
    return found


def sync_root(path):
    """Ближайшая родительская папка с .stfolder (включая саму папку) или None."""
    path = Path(path)
    for folder in (path, *path.parents):
        if (folder / ".stfolder").exists():
            return folder
    return None


def _ignore_patterns(root):
    try:
        lines = (root / ".stignore").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith(("//", "#include", "!")):
            continue
        fold = False
        while line.startswith(("(?i)", "(?d)")):
            fold = fold or line.startswith("(?i)")
            line = line[4:]
        if line:
            out.append((line, fold))
    return out


def ignored(root, folder):
    """Попадает ли папка (внутри root) под шаблоны .stignore. Проверка простая, по fnmatch:
    лучше лишний раз не переносить, чем Syncthing сочтёт перенос удалением."""
    rel = Path(folder).relative_to(root).as_posix()
    for pattern, fold in _ignore_patterns(root):
        name, text = (pattern.casefold(), rel.casefold()) if fold else (pattern, rel)
        name = name.rstrip("/")
        parts = text.split("/")
        if name.startswith("/"):  # от корня папки: сама папка или любой её родитель
            spans = [(0, end) for end in range(1, len(parts) + 1)]
            name = name[1:]
        else:  # на любом уровне
            spans = [(a, b) for a in range(len(parts)) for b in range(a + 1, len(parts) + 1)]
        if any(fnmatch.fnmatchcase("/".join(parts[a:b]), name) for a, b in spans):
            return True
    return False


def sync_folder(path, config):
    """SyncFolder для файла в папке Syncthing или None, если папка не синхронизируется."""
    root = sync_root(Path(path).parent)
    if root is None:
        return None
    try:
        real = root.resolve()
    except (OSError, RuntimeError):
        real = root
    kind, label = config.get(real, ("", ""))
    return SyncFolder(root, kind, label)


def sync_note(sync):
    """Что будет на телефоне, простыми словами."""
    name = f"«{sync.label}»" if sync.label else printable(sync.root.name)
    if sync.ignored:
        return (f"Папка {name} (Syncthing): «{DONE_DIR}» попадает под .stignore. Для Syncthing "
                "перенос туда был бы удалением, файл пропал бы и на телефоне, поэтому из этой "
                "папки ничего не переносится.")
    if sync.kind in ("receiveonly", "receiveencrypted"):
        return (f"Папка {name} в Syncthing {SYNC_KINDS[sync.kind]}: ноутбук не отправляет "
                "изменения, на телефоне файл останется на старом месте. Syncthing на ноутбуке "
                "покажет «Локальные изменения»; кнопка «Отменить локальные изменения» там "
                f"вернёт файлы на старые места с телефона, а «{DONE_DIR}» уберёт.")
    kind = SYNC_KINDS.get(sync.kind)
    head = (f"Папка {name} в Syncthing {kind}" if kind
            else f"Папка {name} в Syncthing (режим не прочитан, считаю «Отправка и приём»)")
    return (f"{head}: на телефоне файл тоже переедет в подпапку «{DONE_DIR}», но не удалится. "
            "«Вернуть» вернёт его на место и там. Если на телефоне эта папка «Только "
            "отправка», телефон перенос не примет и файл там останется на старом месте.")


# --- план -------------------------------------------------------------------------

@dataclass
class Plan:
    moves: list = field(default_factory=list)   # organizer.Move(rule="done", src, dst)
    shots: dict = field(default_factory=dict)   # src -> Shot: задача для итога и уведомления
    kept: list = field(default_factory=list)    # (Shot, почему остаётся на месте)
    syncs: list = field(default_factory=list)   # SyncFolder, которых касается перенос
    parked: list = field(default_factory=list)  # уже в «Можно удалить»

    def tasks(self):
        return [self.shots[m.src] for m in self.moves]


def root_of(path, folders):
    """Папка скриншотов, в которой лежит файл (самая глубокая из подходящих)."""
    path = Path(path)
    matches = [f.path for f in folders if path.is_relative_to(f.path)]
    return max(matches, key=lambda p: len(p.parts)) if matches else None


def build_plan(found, home, config=None):
    """Что переехало бы в «Можно удалить»: скриншоты со статусом «готово». Ничего не двигает."""
    config = sync_config(home) if config is None else config
    plan, taken, syncs = Plan(), set(), {}
    for shot in found.shots:
        if is_parked(shot.path):
            plan.parked.append(shot)
            continue
        if shot.status != "done":
            continue
        root = root_of(shot.path, found.folders)
        if root is None:
            plan.kept.append((shot, "файл вне папок скриншотов"))
            continue
        target = root / DONE_DIR
        sync = sync_folder(shot.path, config)
        if sync is not None:
            key = sync.root
            if key not in syncs:
                sync.ignored = ignored(sync.root, target) if target.is_relative_to(sync.root) else True
                syncs[key] = sync
            sync = syncs[key]
            if sync.ignored:
                plan.kept.append((shot, f"«{DONE_DIR}» под .stignore Syncthing"))
                continue
        dst = target / shot.path.name
        if os.path.lexists(dst):
            plan.kept.append((shot, f"в «{DONE_DIR}» уже есть файл с таким именем"))
            continue
        if dst in taken:
            plan.kept.append((shot, "то же имя у другого готового скриншота этой папки"))
            continue
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            plan.kept.append((shot, f"«{DONE_DIR}» здесь не обычная папка"))
            continue
        taken.add(dst)
        plan.moves.append(organizer.Move(RULE, shot.path, dst))
        plan.shots[shot.path] = shot
    used = {sync_root(m.src.parent) for m in plan.moves}
    plan.syncs = [s for s in syncs.values() if s.root in used or s.ignored]
    return plan


def execute(plan, paths, clock=None):
    """Переносит по плану; журнал пишется до переноса. (партия, сделано, ошибки)."""
    # Свежесть не проверяем: «готово» поставил человек, а у снимка с телефона время в будущем
    # (часы сбиты) не должно мешать переносу.
    kwargs = {"clock": clock} if clock else {}
    return organizer.execute(plan.moves, paths, fresh=float("-inf"), journal=journal_file(paths),
                             **kwargs)


def undo(paths, batch=None):
    return organizer.undo(paths, batch, journal=journal_file(paths))


def last_info(paths):
    return organizer.last_info(paths, journal=journal_file(paths))


# --- тексты -----------------------------------------------------------------------

def _short(path, home):
    try:
        return "~/" + str(Path(path).relative_to(home))
    except ValueError:
        return printable(path)


def task_names(shots, shown=3):
    """«подпись в Znahar; кнопка входа и ещё 2»: задачи без повторов, иначе имена файлов."""
    seen, names = set(), []
    for shot in shots:
        name = shot.task.split(";")[0].strip() or shot.path.name
        if name not in seen:
            seen.add(name)
            names.append(printable(name))
    text = "; ".join(names[:shown])
    if len(names) > shown:
        text += f" и ещё {len(names) - shown}"
    return text


def plan_text(plan, home, full=True, shown=10):
    home = Path(home)
    lines = []
    if plan.moves:
        size = sum(plan.shots[m.src].size for m in plan.moves)
        lines.append(f"Перенести в «{DONE_DIR}»: {len(plan.moves)} шт., {human(size)}")
        for move in plan.moves if full else plan.moves[:shown]:
            shot = plan.shots[move.src]
            lines.append(f"  {printable(_short(move.src, home))}")
            lines.append(f"    → {printable(_short(move.dst.parent, home))}/"
                         + (f"  · {printable(shot.task)}" if shot.task else ""))
        if len(plan.moves) > shown and not full:
            lines.append(f"  … и ещё {len(plan.moves) - shown}")
    else:
        lines.append("Готовых скриншотов для переноса нет.")
    if plan.kept:
        lines.append(f"Остаются на месте: {len(plan.kept)}")
        lines += [f"  {printable(_short(s.path, home))}: {why}" for s, why in plan.kept]
    if plan.parked:
        lines.append(f"Уже в «{DONE_DIR}»: {len(plan.parked)}")
    for sync in plan.syncs:
        lines += ["", sync_note(sync)]
    return "\n".join(lines)


def notify_text(shots):
    """Уведомление о новых готовых скриншотах (ещё не перенесённых)."""
    count = len(shots)
    return (f"Готово по {count} {plural(count, 'скриншоту', 'скриншотам', 'скриншотам')}: "
            f"{task_names(shots)}. Перенести в «{DONE_DIR}» можно во вкладке «Разбор файлов».")


def moved_text(shots):
    """Итог переноса для уведомления и окна."""
    count = len(shots)
    return (f"В «{DONE_DIR}» {plural(count, 'перенесён', 'перенесено', 'перенесено')} "
            f"{count} {plural(count, 'скриншот', 'скриншота', 'скриншотов')}. "
            f"Выполнено: {task_names(shots)}.")


# --- уведомление о новых «готово» ---------------------------------------------------

SEEN_LIMIT = 2000  # сколько имён помнить в state.json


def ready(found):
    """Готовые, но ещё не перенесённые скриншоты; копии и повторы имён по одному разу."""
    seen, out = set(), []
    for shot in found.shots:
        if shot.status != "done" or is_parked(shot.path) or shot.same_as is not None:
            continue
        if shot.path.name in seen:
            continue
        seen.add(shot.path.name)
        out.append(shot)
    return out


_KEY = re.compile(r"\s+")


def seen_key(shot):
    """Ключ для «уже сообщали»: имя файла и задача (новая задача на то же имя сообщается)."""
    return _KEY.sub(" ", f"{shot.path.name}\t{shot.task}").strip()


def unseen(shots, seen):
    seen = set(seen or ())
    return [shot for shot in shots if seen_key(shot) not in seen]


def remember(shots, seen):
    """Новый список ключей для state.json: старые + новые, не длиннее SEEN_LIMIT."""
    keys = [k for k in (seen or ()) if isinstance(k, str)]
    known = set(keys)
    keys += [k for k in map(seen_key, shots) if k not in known]
    return keys[-SEEN_LIMIT:]


# --- 1.0: из «Можно удалить» в корзину -----------------------------------------------

TRASH_KIND = "parked"  # вид в журнале корзины (organizer.trash_one проверяет его по-своему)
REMIND_EVERY = 7 * 24 * 3600  # напоминание «есть что удалить» не чаще раза в неделю


def trash_journal(paths):
    """Свой журнал корзины: «Вернуть» переноса и откат «Порядка в папках» его не трогают."""
    return paths.home / ".local/state/system-sweep/done-trash.jsonl"


@dataclass
class Doomed:
    path: Path
    size: int
    stamp: tuple                # (inode, размер, mtime_ns): перед удалением файл сверяется
    sync: SyncFolder = None     # папка Syncthing, если файл в ней
    phone: bool = False         # Syncthing удалит его и на телефоне


@dataclass
class TrashPlan:
    items: list = field(default_factory=list)   # Doomed, по папкам и именам
    syncs: list = field(default_factory=list)   # SyncFolder, которых касается удаление

    def phone(self):
        return [item for item in self.items if item.phone]

    def size(self, items=None):
        return sum(item.size for item in (self.items if items is None else items))


def _service_name(name):
    """Служебные и временные файлы: .stignore, .nomedia, .syncthing.*.tmp, ~syncthing~*."""
    return name.startswith((".", "~syncthing~"))


def parked_dirs(found):
    """Папки «Можно удалить» в корне каждой папки скриншотов (как их создаёт 0.9)."""
    out, seen = [], set()
    for folder in found.folders:
        path = Path(folder.path) / DONE_DIR
        try:
            if path.is_symlink() or not path.is_dir():
                continue
            real = path.resolve()
        except (OSError, RuntimeError):
            continue
        if real not in seen:
            seen.add(real)
            out.append(path)
    return out


def deletes_on_phone(sync):
    """Удалит ли Syncthing файл и на телефоне, если его удалить на ноутбуке."""
    if sync is None or sync.ignored:
        return False
    return sync.kind not in ("receiveonly", "receiveencrypted")


def build_trash(found, home, config=None):
    """Что ушло бы в корзину: обычные файлы прямо в папках «Можно удалить». Ничего не трогает."""
    config = sync_config(home) if config is None else config
    plan, syncs = TrashPlan(), {}
    for folder in parked_dirs(found):
        root = sync_root(folder)
        sync = None
        if root is not None:
            key = (root, ignored(root, folder))  # .stignore может касаться одной папки из двух
            if key not in syncs:
                try:
                    real = root.resolve()
                except (OSError, RuntimeError):
                    real = root
                kind, label = config.get(real, ("", ""))
                syncs[key] = SyncFolder(root, kind, label, ignored=key[1])
            sync = syncs[key]
        try:
            with os.scandir(folder) as scan:
                entries = sorted(scan, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if _service_name(entry.name):
                continue
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue  # подпапки и ссылки не трогаем
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            plan.items.append(Doomed(Path(entry.path), st.st_size,
                                     (st.st_ino, st.st_size, st.st_mtime_ns), sync))
    for item in plan.items:
        item.phone = deletes_on_phone(item.sync)
    used = {id(item.sync) for item in plan.items if item.sync is not None}
    plan.syncs = [s for s in syncs.values() if id(s) in used]
    return plan


def _files(count):
    return f"{count} {plural(count, 'файл', 'файла', 'файлов')}"


def trash_note(sync):
    """Что будет на телефоне при удалении, простыми словами."""
    name = f"«{sync.label}»" if sync.label else printable(sync.root.name)
    if sync.ignored:
        return (f"Папка {name} (Syncthing): «{DONE_DIR}» попадает под .stignore, Syncthing её "
                "не передаёт. Файлы удалятся только на ноутбуке.")
    if sync.kind in ("receiveonly", "receiveencrypted"):
        return (f"Папка {name} в Syncthing {SYNC_KINDS[sync.kind]}: ноутбук не отправляет "
                "изменения, на телефоне файлы останутся. Syncthing на ноутбуке покажет "
                "«Локальные изменения»; «Отменить локальные изменения» там скачает файлы "
                "с телефона обратно.")
    kind = SYNC_KINDS.get(sync.kind)
    head = (f"Папка {name} в Syncthing {kind}" if kind
            else f"Папка {name} в Syncthing (режим не прочитан, считаю «Отправка и приём»)")
    return (f"{head}: Syncthing удалит эти файлы и на телефоне. Корзины там нет: файл "
            "пропадёт с телефона сразу, если в Syncthing на телефоне для этой папки не "
            "включено «Версионирование файлов». Вернуть можно из корзины ноутбука "
            "(«Вернуть из корзины»): тогда Syncthing снова отправит файл на телефон, "
            f"в «{DONE_DIR}». Если на телефоне эта папка «Только отправка», телефон "
            "удаление не примет и файл там останется.")


def confirm_text(plan):
    """Главная строка диалога: сколько, куда и что будет на телефоне."""
    count, phone = len(plan.items), plan.phone()
    text = (f"{_files(count).capitalize()} ({human(plan.size())}) из «{DONE_DIR}» уйдут "
            "в корзину ноутбука. ")
    if phone:
        text += (f"{len(phone)} из них Syncthing удалит и на телефоне, корзины там нет: "
                 "вернуть их можно только из корзины ноутбука.")
    else:
        text += "На телефоне ничего не удалится."
    return text


def trash_text(plan, home, full=True, shown=10):
    """Список для диалога и консоли: по папкам, с пометкой, что удалится и на телефоне."""
    home = Path(home)
    if not plan.items:
        return f"В «{DONE_DIR}» пусто: удалять нечего."
    phone = plan.phone()
    lines = [f"В корзину: {_files(len(plan.items))}, {human(plan.size())}"]
    lines.append(f"Из них удалятся и на телефоне: {len(phone)}" if phone
                 else "На телефоне ничего не удалится.")
    folder, listed = None, 0
    for item in plan.items:
        if not full and listed >= shown:
            lines.append(f"  … и ещё {len(plan.items) - listed}")
            break
        if item.path.parent != folder:
            folder = item.path.parent
            lines.append(f"  {printable(_short(folder, home))}/")
        mark = "  ⇄ и на телефоне" if item.phone else ""
        lines.append(f"    {printable(item.path.name)}  {human(item.size)}{mark}")
        listed += 1
    for sync in plan.syncs:
        lines += ["", trash_note(sync)]
    lines += ["", "Файлы лежат в корзине ноутбука, пока её не очистить. Вернуть: «Вернуть из "
              "корзины» во вкладке «Разбор файлов» или system-sweep todo --undo-trash."]
    return "\n".join(lines)


def execute_trash(plan, paths, clock=None):
    """В корзину по плану, со сверкой каждого файла; журнал пишется до переноса.

    Возвращает (партия, удалено: [Doomed], ошибки: [(Doomed, почему)])."""
    by_path = {item.path: item for item in plan.items}
    items = [organizer.Trash(TRASH_KIND, item.path, None, item.size, item.stamp)
             for item in plan.items]
    kwargs = {"clock": clock} if clock else {}
    batch, done, failed = organizer.execute_trash(items, paths, journal=trash_journal(paths),
                                                  **kwargs)
    return (batch, [by_path[t.path] for t in done],
            [(by_path[t.path], why) for t, why in failed])


def undo_trash(paths, batch=None):
    """Достаёт партию из корзины обратно в «Можно удалить». (возвращено, пропущено)."""
    return organizer.undo(paths, batch, journal=trash_journal(paths))


def trash_last_info(paths):
    return organizer.last_info(paths, journal=trash_journal(paths))


def trashed_text(items):
    """Итог для уведомления и окна."""
    count, phone = len(items), sum(1 for item in items if item.phone)
    text = (f"В корзину {plural(count, 'убран', 'убрано', 'убрано')} {_files(count)} "
            f"из «{DONE_DIR}», {human(sum(item.size for item in items))}.")
    if phone:
        text += f" На телефоне Syncthing тоже удалит: {phone}."
    return text + " Вернуть: «Вернуть из корзины»."


def remind_text(plan):
    """Напоминание при ежедневной проверке: сам System Sweep ничего не удаляет."""
    text = f"В «{DONE_DIR}» {_files(len(plan.items))}, {human(plan.size())}."
    phone = plan.phone()
    if phone:
        text += (f" {len(phone)} из них {plural(len(phone), 'удалится', 'удалятся', 'удалятся')}"
                 " и на телефоне.")
    return text + " Удалить в корзину можно кнопкой во вкладке «Разбор файлов»."


def remind_due(last, now):
    """Пора ли напомнить: прошло REMIND_EVERY с прошлого раза (или напоминаний не было)."""
    try:
        last = float(last)
    except (TypeError, ValueError):
        return True
    return last > now or now - last >= REMIND_EVERY  # время ушло назад: считаем, что пора
