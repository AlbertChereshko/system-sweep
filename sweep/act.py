"""Действия по отмеченным советам «Разбора файлов»: перенести или положить в корзину.

Без GTK. Двигает только то, что отметил пользователь, после показа списка (в окне или на
телефоне, см. phone.py). Корзина обычная (freedesktop), журнал свой, всё можно вернуть.
Файлы проектов (папка с .git) не трогаются: копия картинки там бывает нужна тестам.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import done, organizer, review
from .text import human, plural, printable

KIND = "review"  # вид в журнале корзины (organizer.trash_one сверяет такой файл по stamp)
MOVE, TRASH = "move", "trash"


def journal_file(paths):
    """Свой журнал: откаты «Порядка в папках» и «Можно удалить» его не трогают."""
    return paths.home / ".local/state/system-sweep/review.jsonl"


def shot_tip(shot):
    """Совет «в корзину» для скриншота, задача по которому готова, иначе None."""
    if not (shot.status == "done" or shot.parked):
        return None
    reason = "задача готова" + (f": {shot.task}" if shot.task else "")
    return review.Tip("delete", shot.path, shot.size, reason, folder="screens",
                      synced=review.synced(shot.path))


def group(tip):
    return MOVE if tip.action == "move" else TRASH


def project_of(path, home):
    """Папка проекта (с .git) ниже домашней, где лежит путь, или None."""
    path, home = Path(path), Path(home)
    for folder in (path, *path.parents):
        if folder == home or not folder.is_relative_to(home):
            return None
        if (folder / ".git").exists():
            return folder
    return None


def problem(tip, home):
    """Почему совет нельзя отметить; пустая строка, если можно."""
    project = project_of(tip.path, home)
    if project is not None:
        return f"файл проекта «{printable(project.name)}»: может быть нужен там, не трогаю"
    if tip.action == "move" and tip.target is None:
        return "куда унести, решаете вы: внешний диск приложение не выбирает"
    return ""


@dataclass
class Plan:
    moves: list = field(default_factory=list)    # organizer.Move
    trash: list = field(default_factory=list)    # organizer.Trash
    skipped: list = field(default_factory=list)  # (Tip, почему)
    tips: dict = field(default_factory=dict)     # путь -> Tip
    phone: set = field(default_factory=set)      # пути, которые пропадут и с телефона

    def count(self):
        return len(self.moves) + len(self.trash)

    def size(self):
        return sum(self.tips[path].size for path in self.paths())

    def paths(self):
        return [m.src for m in self.moves] + [t.path for t in self.trash]


def stamp(path):
    st = os.lstat(path)
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def leaves_phone(path, dst, config):
    """Пропадёт ли файл с телефона: он в папке Syncthing, а уходит из неё."""
    sync = done.sync_folder(path, config)
    if not done.deletes_on_phone(sync):
        return False
    return dst is None or not Path(dst).is_relative_to(sync.root)


def build(tips, home, config=None):
    """План по отмеченным советам. Ничего не двигает."""
    home = Path(home)
    config = done.sync_config(home) if config is None else config
    plan, taken = Plan(), set()
    kept = {tip.target for tip in tips if tip.action == "dup"}
    # Сначала дубли: их оригинал сверяется, пока он на месте.
    for tip in sorted(tips, key=lambda t: t.action != "dup"):
        if tip.path in plan.tips:
            continue
        why = problem(tip, home)
        if not why and group(tip) == TRASH and tip.path in kept:
            why = "это оригинал: его копия уже уходит в корзину"
        try:
            mark = stamp(tip.path)
        except OSError:
            why = why or "файла уже нет"
        if not why and tip.path.is_file() and mark[1] != tip.size:
            why = "файл изменился после проверки"
        dst = tip.target / tip.path.name if not why and group(tip) == MOVE else None
        if dst is not None and (os.path.lexists(dst) or dst in taken):
            why = "в папке назначения уже есть такое имя"
        if why:
            plan.skipped.append((tip, why))
            continue
        plan.tips[tip.path] = tip
        if leaves_phone(tip.path, dst, config):
            plan.phone.add(tip.path)
        if dst is not None:
            taken.add(dst)
            plan.moves.append(organizer.Move(KIND, tip.path, dst))
        elif tip.action == "dup":
            plan.trash.append(organizer.Trash("dups", tip.path, tip.target, tip.size))
        else:
            plan.trash.append(organizer.Trash(KIND, tip.path, None, tip.size, mark))
    return plan


def execute(plan, paths, **kwargs):
    """Выполняет план одного вида. (партия, сделано: [путь], ошибки: [(путь, почему)])."""
    journal = journal_file(paths)
    if plan.moves:
        batch, ok, failed = organizer.execute(plan.moves, paths, journal=journal, **kwargs)
        return batch, [m.src for m in ok], [(m.src, why) for m, why in failed]
    batch, ok, failed = organizer.execute_trash(plan.trash, paths, journal=journal, **kwargs)
    return batch, [t.path for t in ok], [(t.path, why) for t, why in failed]


def undo(paths, batch=None):
    return organizer.undo(paths, batch, journal=journal_file(paths))


def last_info(paths):
    return organizer.last_info(paths, journal=journal_file(paths))


# --- тексты -------------------------------------------------------------------

def files(count):
    return f"{count} {plural(count, 'файл', 'файла', 'файлов')}"


def phone_note(plan):
    if not plan.phone:
        return ""
    count = len(plan.phone)
    return (f"⇄ {files(count)} {plural(count, 'пропадёт', 'пропадут', 'пропадут')} и с телефона: "
            "папка синхронизируется. Если вернуть, файл придёт и на телефон.")


def plan_text(plan, home):
    """Полный список для диалога."""
    lines = []
    for move in plan.moves:
        mark = "  ⇄" if move.src in plan.phone else ""
        lines += [f"{printable(review.short(move.src, home))}{mark}",
                  f"  → {printable(review.short(move.dst.parent, home))}/"]
    for item in plan.trash:
        mark = "  ⇄" if item.path in plan.phone else ""
        lines.append(f"{printable(review.short(item.path, home))}  {human(item.size)}{mark}")
        if item.keep is not None:
            lines.append(f"  остаётся: {printable(review.short(item.keep, home))}")
    if plan.skipped:
        lines += ["", f"Остаются на месте: {len(plan.skipped)}"]
        lines += [f"  {printable(tip.path.name)}: {why}" for tip, why in plan.skipped]
    return "\n".join(lines)


def result_text(plan, ok, failed):
    """Итог для окна, уведомления и телефона."""
    size = human(sum(plan.tips[path].size for path in ok))
    text = f"{'Перенесено' if plan.moves else 'В корзине'}: {files(len(ok))}, {size}."
    left = [(path, why) for path, why in failed] + [(t.path, why) for t, why in plan.skipped]
    if left:
        text += f"\nНа месте осталось: {len(left)}"
        text += "".join(f"\n{printable(path.name)}: {why}" for path, why in left[:5])
    return text
