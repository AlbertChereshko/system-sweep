"""«Можно удалить»: готовые по журналу скриншоты переезжают в отдельную папку.

Без GTK. Ничего не удаляет. Переносит только по команде пользователя (кнопка в окне или
`system-sweep todo --move-done` с вопросом «да»), пишет свой журнал и умеет вернуть всё назад.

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

DONE_DIR = "Можно удалить"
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
