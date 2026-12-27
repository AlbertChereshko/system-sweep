"""Порядок в папках: план перемещений по правилам, журнал и откат.

Без GTK. Ничего не удаляет и не перезаписывает: файл с занятым именем остаётся на месте.
Дубли и мусор только показываются.
"""

import contextlib
import ctypes
import errno
import fnmatch
import hashlib
import json
import os
import re
import stat
import time
import urllib.parse
from dataclasses import dataclass, field, replace
from pathlib import Path

from .scanner import tree_size
from .text import human, printable

FRESH = 2 * 86400  # файлы моложе двух суток не двигаем: их ещё могут открывать
JUNK = ("*.crdownload", "*.part", "*.tmp", "*.bak", "*.bak.*", "*.bak-*", "*~")
MEDIA = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".gif", ".mp4", ".webm", ".mov", ".mkv"}
DOC_TYPES = {".pdf": "PDF", ".xlsx": "Таблицы", ".xls": "Таблицы", ".ods": "Таблицы",
             ".csv": "Таблицы", ".txt": "Тексты", ".md": "Тексты", ".doc": "Тексты",
             ".docx": "Тексты", ".odt": "Тексты", ".json": "Данные"}
# Домашняя папка: только то, что названо явно; остальное не трогаем.
HOME_GROUPS = (("Архив/security-first-2026-12",
                ("security-first-candidate-*", "AI-Project-Architect-v*", "n31_evidence_*",
                 "Security First Implementation*", "security-first-tests", "ai-competitive")),)
SECRET = {"Secure", "keys", ".ssh", ".gnupg", ".config", ".local", ".git-credentials"}  # не трогаем никогда
# Папки, которые пользователь сам пометил «к удалению» прежней сортировкой.
MARKED_DIRS = ("Документы/Pictures/Screenshots_sorted/99 К удалению",)
PARKED_DIR = "Можно удалить"  # папка готовых скриншотов (done.DONE_DIR), вид корзины «parked»
TRASH_KINDS = {"dups": "Дубли (оставляем по одному)", "junk": "Мусор (*.bak и подобное)",
               "marked": "Папка «К удалению»"}
LOOK_ONLY = (("Корзина", ".local/share/Trash"), ("Выгрузка Viber", "viber2"),
             ("Documents (англ.)", "Documents"))


class OrganizeError(Exception):
    pass


@dataclass
class Move:
    rule: str
    src: Path
    dst: Path


@dataclass
class Plan:
    moves: list = field(default_factory=list)
    kept: list = field(default_factory=list)        # (путь, причина): остаётся на месте
    fresh: dict = field(default_factory=dict)       # правило -> сколько файлов ждут двух суток
    duplicates: list = field(default_factory=list)  # группы одинаковых файлов, только показ
    junk: list = field(default_factory=list)        # похожее на мусор, только показ
    notes: list = field(default_factory=list)       # (название, размер, файлов), только показ
    dup_groups: list = field(default_factory=list)  # (правило, группа одинаковых файлов)
    junk_items: list = field(default_factory=list)  # (правило, путь)

    def by_rule(self):
        groups = {}
        for move in self.moves:
            groups.setdefault(move.rule, []).append(move)
        return groups


_DATE = re.compile(r"(?<!\d)(20[0-4]\d)[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])")


def _month(path, mtime):
    found = _DATE.search(path.name)
    if found:
        return f"{found.group(1)}-{found.group(2)}"
    return time.strftime("%Y-%m", time.localtime(mtime))


def by_month(path, mtime):
    return _month(path, mtime) if path.suffix.lower() in MEDIA else None


def phone_screens(path, mtime):
    if path.suffix.lower() not in MEDIA or not path.name.startswith(("Screenshot_", "Record_")):
        return None
    return ("Записи экрана/" if path.name.startswith("Record_") else "") + _month(path, mtime)


def by_doc_type(path, mtime):
    return DOC_TYPES.get(path.suffix.lower())


def home_group(path, mtime):
    for target, patterns in HOME_GROUPS:
        if any(fnmatch.fnmatchcase(path.name, pattern) for pattern in patterns):
            return target
    return None


@dataclass
class Rule:
    key: str
    title: str
    folder: str       # относительно домашней папки
    classify: object  # (путь, mtime) -> подпапка или None
    in_folder: bool = True  # подпапка внутри самой папки; иначе от домашней
    dirs: bool = False      # можно ли переносить папки (только названные явно)
    dups: bool = True
    default: bool = True    # входит в план, когда правила не названы; False: только по просьбе
    synced: bool = False    # лежит в папке Syncthing: перенос повторится на телефоне
    preselect: bool = True  # в окне отмечено само; False: пользователь отмечает сам


RULES = (
    Rule("screens", "Снимки экрана", "Изображения/Снимки экрана", by_month),
    Rule("camera", "Камера (по месяцам)", "Изображения/Camera", by_month,
         default=False, synced=True, preselect=False),
    Rule("phone", "Скриншоты с телефона", "Документы/Pictures/Screenshots", phone_screens,
         default=False, synced=True, preselect=False),
    Rule("docs", "Документы по типам", "Документы", by_doc_type, dups=False),
    Rule("home", "Домашняя папка · названные группы", ".", home_group, in_folder=False, dirs=True,
         dups=False, default=False, preselect=False),
)


def _secret(path):
    return any(part in SECRET for part in Path(path).parts)


def _inside(path, home):
    try:
        return Path(path).resolve().is_relative_to(home)
    except (OSError, RuntimeError):
        return False


def _noreplace(src, dst):
    """Переименование, которое не заменяет занятое имя даже при гонке (renameat2)."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        done = libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1)  # NOREPLACE
        if done == 0:
            return
        err = ctypes.get_errno()
        if err not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(err, os.strerror(err), str(dst))
    except AttributeError:
        pass
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, "целевое имя уже занято", str(dst))
    if Path(src).is_dir():
        os.rename(src, dst)  # без renameat2 остаётся узкое окно гонки
    else:
        os.link(src, dst)  # link не заменяет существующее; затем снимаем старое имя
        os.unlink(src)


def _dir_problem(path, now, fresh, check_fresh=True):
    """Почему каталог нельзя переносить целиком: ссылки, секреты, свежие файлы внутри."""
    for root, dirs, names in os.walk(path):
        for name in dirs + names:
            full = Path(root, name)
            if full.is_symlink():
                return "внутри есть символическая ссылка"
            if name in SECRET:
                return "внутри есть секретная папка"
            try:
                st = full.lstat()
            except OSError:
                return "внутри есть нечитаемое"
            if check_fresh and now - max(st.st_mtime, st.st_ctime) < fresh:
                return "внутри есть свежие файлы"
    return None


def _is_junk(name):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in JUNK)


def _digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find_duplicates(folder):
    """Одинаковые по содержимому файлы в папке и подпапках. Читает только файлы с равным размером."""
    by_size = {}
    for root, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]  # .stfolder, .stversions
        for name in names:
            if name.startswith("."):
                continue
            path = Path(root, name)
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                by_size.setdefault(path.stat().st_size, []).append(path)
            except OSError:
                continue
    groups = {}
    for size, paths in by_size.items():
        if size == 0 or len(paths) < 2:
            continue
        for path in paths:
            try:
                groups.setdefault((size, _digest(path)), []).append(path)
            except OSError:
                continue
    return sorted(sorted(g) for g in groups.values() if len(g) > 1)


def _plan_rule(rule, paths, plan, clock, taken, fresh):
    home = paths.home.resolve()
    folder = (paths.home / rule.folder).resolve()
    if not folder.is_dir() or not folder.is_relative_to(home) or (
            folder != home and _secret(folder.relative_to(home))):
        return
    base = folder if rule.in_folder else home
    try:
        entries = sorted(folder.iterdir())
    except OSError as exc:
        plan.kept.append((folder, f"папку не прочитать: {exc.strerror}"))
        return
    for entry in entries:
        name = entry.name
        if name in SECRET:
            continue
        if entry.is_symlink():
            continue
        if _is_junk(name):
            plan.junk.append(entry)
            plan.junk_items.append((rule.key, entry))
            continue
        if name.startswith("."):
            continue
        if not (entry.is_file() or (rule.dirs and entry.is_dir())):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        mtime = st.st_mtime
        sub = rule.classify(entry, mtime)
        if not sub:
            continue
        if clock() - max(mtime, st.st_ctime) < fresh:  # ctime ловит cp -p и синхронизацию
            plan.kept.append((entry, "свежий, младше двух суток"))
            plan.fresh[rule.key] = plan.fresh.get(rule.key, 0) + 1
            continue
        if entry.is_dir():
            problem = _dir_problem(entry, clock(), fresh)
            if problem:
                plan.kept.append((entry, problem))
                continue
        dst = base / sub / name
        if dst.exists() or dst.is_symlink():
            plan.kept.append((entry, "в целевой папке уже есть такое имя"))
        elif dst in taken:
            plan.kept.append((entry, "то же имя уже занято другим файлом плана"))
        else:
            taken.add(dst)
            plan.moves.append(Move(rule.key, entry, dst))
    if rule.dups:
        groups = find_duplicates(folder)
        plan.duplicates += groups
        plan.dup_groups += [(rule.key, group) for group in groups]


def build_plan(paths, keys=None, clock=time.time, rules=RULES, fresh=None, everything=False):
    """Что куда переехало бы. Ничего не двигает; keys: названные правила (иначе обычные).

    everything: все правила и справочные строки (для окна, где пользователь сам отмечает).
    """
    fresh = FRESH if fresh is None else fresh
    if everything:
        keys = None
        rules = tuple(replace(rule, default=True) for rule in rules)
    unknown = set(keys or ()) - {rule.key for rule in rules}
    if unknown:
        raise ValueError(f"нет правил: {', '.join(sorted(unknown))}")
    plan, taken = Plan(), set()
    for rule in rules:
        if rule.key in keys if keys is not None else rule.default:
            _plan_rule(rule, paths, plan, clock, taken, fresh)
    for title, rel in (LOOK_ONLY if keys is None else ()):  # справочные строки
        folder = paths.home / rel
        if folder.is_dir():
            size, _partial = tree_size(folder)
            count = sum(len(files) for _r, _d, files in os.walk(folder))
            plan.notes.append((title, size, count))
    return plan


def journal_file(paths):
    return paths.home / ".local/state/system-sweep/organize.jsonl"


def _record(stream, **data):
    stream.write(json.dumps(data, ensure_ascii=False) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def execute(moves, paths, clock=time.time, fresh=None, journal=None):
    """Переносит выбранное. Запись в журнале идёт до переноса; нет журнала, нет переноса.

    Возвращает (batch, сделано, ошибки). Откат: undo(paths, batch).
    journal: свой файл журнала (у «Можно удалить» он отдельный), иначе organize.jsonl.
    """
    batch = time.strftime("%Y%m%d-%H%M%S", time.localtime(clock())) + f"-{os.getpid()}"
    fresh = FRESH if fresh is None else fresh
    home = paths.home.resolve()
    journal = journal or journal_file(paths)
    done, failed = [], []
    with contextlib.ExitStack() as stack:
        try:
            journal.parent.mkdir(parents=True, exist_ok=True)
            stream = stack.enter_context(open(journal, "a", encoding="utf-8"))
        except OSError as exc:
            raise OrganizeError(f"не удалось открыть журнал: {exc}") from exc
        for move in moves:
            src, dst = move.src, move.dst
            try:
                if (not _inside(dst, home) or not _inside(src.parent, home)
                        or _secret(src.relative_to(home) if src.is_relative_to(home) else src)
                        or _secret(dst.relative_to(home) if dst.is_relative_to(home) else dst)):
                    raise OSError("путь вне домашней папки или в секретной")
                if src.is_symlink() or not os.path.lexists(src):
                    raise OSError("файла уже нет или он стал ссылкой")
                if os.path.lexists(dst):
                    raise OSError("целевое имя уже занято")
                st = src.lstat()
                if clock() - max(st.st_mtime, st.st_ctime) < fresh:
                    raise OSError("файл изменился недавно")
                _record(stream, batch=batch, src=str(src), dst=str(dst))
                created = []
                for parent in reversed(dst.parents):
                    if parent.is_relative_to(home) and not parent.exists():
                        created.append(str(parent))
                dst.parent.mkdir(parents=True, exist_ok=True)
                _noreplace(src, dst)
                _record(stream, batch=batch, src=str(src), dst=str(dst), done=True, created=created)
                done.append(move)
            except OSError as exc:
                failed.append((move, printable(exc)))
    return batch, done, failed


def _journal_lines(paths, journal=None):
    for line in (journal or journal_file(paths)).read_text(encoding="utf-8").splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("batch"), str):
            yield data


def last_batch(paths, journal=None):
    """Последняя партия, где что-то перенесено и которую ещё не вернули целиком."""
    try:
        records = list(_journal_lines(paths, journal))
    except OSError:
        return None
    undone = {r["batch"] for r in records if r.get("undone")}
    for data in reversed(records):
        if data.get("done") and data["batch"] not in undone:
            return data["batch"]
    return None


def undo(paths, batch=None, journal=None):
    """Возвращает файлы партии на место. Возвращает (возвращено, пропущено)."""
    journal = journal or journal_file(paths)
    batch = batch or last_batch(paths, journal)
    try:
        lines = journal.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise OrganizeError(f"журнала нет: {exc}") from exc
    home = paths.home.resolve()
    records = []
    for line in lines:
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("batch") == batch and data.get("undone"):
            raise OrganizeError(f"партия {batch} уже возвращена")
        if not (isinstance(data, dict) and data.get("batch") == batch and data.get("done")):
            continue  # откатываем только подтверждённое
        if isinstance(data.get("src"), str) and isinstance(data.get("dst"), str) or isinstance(data.get("trash"), str) and isinstance(data.get("name"), str):
            records.append(data)
    if not records:
        raise OrganizeError(f"в журнале нет выполненных переносов партии {batch}")
    back, skipped = [], []
    for data in reversed(records):
        if "trash" in data:
            try:
                why = restore_trashed(paths, data)
            except OSError as exc:
                why = printable(exc)
            if why:
                skipped.append((Path(data["trash"]), why))
            else:
                back.append(Path(data["trash"]))
            continue
        src, dst = Path(data["src"]), Path(data["dst"])
        if not (_inside(src.parent, home) and _inside(dst.parent, home)):
            skipped.append((dst, "путь вне домашней папки"))
            continue
        if not os.path.lexists(dst) or os.path.lexists(src):
            skipped.append((dst, "уже не на месте или старое имя занято"))
            continue
        try:
            src.parent.mkdir(parents=True, exist_ok=True)
            _noreplace(dst, src)
            back.append(src)
            for made in reversed(data.get("created") or []):
                with contextlib.suppress(OSError):
                    Path(made).rmdir()  # только созданные переносом и только пустые
        except OSError as exc:
            skipped.append((dst, printable(exc)))
    if back and not skipped:
        try:
            with open(journal, "a", encoding="utf-8") as stream:
                _record(stream, batch=batch, undone=True)
        except OSError:
            pass  # откат сделан; метка нужна только окну
    return back, skipped


def pending_count(plan):
    """Сколько файлов окно отметило бы само: по ним и напоминаем."""
    chosen = {rule.key for rule in RULES if rule.preselect}
    return sum(1 for move in plan.moves if move.rule in chosen)


@dataclass
class Trash:
    kind: str      # dups, junk, marked
    path: Path
    keep: Path = None  # для дубля: файл, который остаётся
    size: int = 0
    stamp: tuple = None  # (inode, размер, mtime_ns) на момент показа: файл не подменили


def build_trash_plan(paths, kinds, clock=time.time, fresh=None, plan=None):
    """Что ушло бы в корзину. Ничего не двигает. Синхронизируемые папки не трогаем.

    plan: уже собранный build_plan, чтобы не читать диск дважды.
    """
    unknown = set(kinds) - set(TRASH_KINDS)
    if unknown:
        raise ValueError(f"нет видов: {', '.join(sorted(unknown))}")
    fresh = FRESH if fresh is None else fresh
    synced = {rule.key for rule in RULES if rule.synced}
    home = paths.home.resolve()
    if plan is None:
        plan = build_plan(paths, [r.key for r in RULES if r.key not in synced], clock, fresh=fresh)
    items, seen = [], set()

    def add(kind, path, keep=None):
        try:
            st = path.lstat()
        except OSError:
            return
        if path in seen or not _inside(path.parent, home) or _secret(path.relative_to(home)):
            return
        if kind != "marked" and clock() - max(st.st_mtime, st.st_ctime) < fresh:
            return
        if kind == "junk" and not (path.is_file() and not path.is_symlink()):
            return  # мусором считаем только обычные файлы, не каталоги
        if kind == "marked" and _dir_problem(path, clock(), fresh, check_fresh=False):
            return
        seen.add(path)
        items.append(Trash(kind, path, keep, st.st_size if path.is_file() else 0))

    if "dups" in kinds:
        for rule, group in plan.dup_groups:
            if rule in synced:
                continue
            try:
                ordered = sorted(group, key=lambda p: (p.stat().st_mtime, str(p)))
            except OSError:
                continue
            originals = [p for p in ordered if not _is_junk(p.name)]
            if not originals:
                continue  # одни «мусорные» имена: пусть решает вид junk, оригинал нужен живой
            for extra in ordered:
                if extra != originals[0]:
                    add("dups", extra, originals[0])
    if "junk" in kinds:
        for rule, path in plan.junk_items:
            if rule not in synced:
                add("junk", path)
    if "marked" in kinds:
        for rel in MARKED_DIRS:
            folder = home / rel
            if folder.is_dir() and not folder.is_symlink():
                add("marked", folder)
    marked = [i.path for i in items if i.kind == "marked"]
    gone = {i.path for i in items}
    # Оригинал не должен уйти в корзину сам: ни как мусор, ни вместе с папкой «К удалению».
    return [i for i in items if i.kind != "dups" or (
        i.keep not in gone and not any(i.keep.is_relative_to(m) for m in marked))]


def trash_text(items, full=True, shown=10):
    lines = []
    for kind, title in TRASH_KINDS.items():
        chosen = [i for i in items if i.kind == kind]
        if not chosen:
            continue
        lines.append(f"{title}: {len(chosen)} шт., {human(sum(i.size for i in chosen))}")
        for item in chosen if full else chosen[:shown]:
            keep = f"  (остаётся {printable(item.keep)})" if item.keep else ""
            lines.append(f"  {printable(item.path)}{keep}")
            if kind == "marked" and _synced_tree(item.path):
                lines.append("  ВНИМАНИЕ: папка синхронизируется Syncthing, на других "
                             "устройствах файлы тоже могут уйти.")
    return "\n".join(lines) or "В корзину класть нечего."


def _synced_tree(path):
    """Лежит ли путь внутри папки Syncthing (есть .stfolder в одном из родителей)."""
    return any((parent / ".stfolder").exists() for parent in Path(path).parents)


def trash_dir(paths):
    return paths.home / ".local/share/Trash"


def _trash_name(files, info, name):
    candidate, number = name, 1
    while os.path.lexists(files / candidate) or os.path.lexists(info / (candidate + ".trashinfo")):
        number += 1
        stem, dot, ext = name.rpartition(".")
        candidate = f"{stem} {number}.{ext}" if dot and stem else f"{name} {number}"
    return candidate


def trash_one(paths, item, clock=time.time, fresh=None):
    """В корзину по спецификации freedesktop: файл в files/, запись в info/. Возвращает имя там."""
    home = paths.home.resolve()
    path = item.path
    if path.is_symlink() or not os.path.lexists(path):
        raise OSError("файла уже нет или он стал ссылкой")
    if not _inside(path.parent, home) or _secret(path.relative_to(home)):
        raise OSError("путь вне домашней папки или в секретной")
    fresh = FRESH if fresh is None else fresh
    if item.kind in ("dups", "junk"):
        try:
            st = path.lstat()
        except OSError as exc:
            raise OSError("файла уже нет") from exc
        if clock() - max(st.st_mtime, st.st_ctime) < fresh:
            raise OSError("файл изменился недавно")
    if item.kind == "junk" and not (path.is_file() and _is_junk(path.name)):
        raise OSError("это больше не обычный файл-мусор")
    if item.kind == "dups":
        keep = item.keep
        if (keep is None or keep.is_symlink() or not keep.is_file() or not path.is_file()
                or keep.stat().st_size != path.stat().st_size or _digest(keep) != _digest(path)):
            raise OSError("оригинала нет или содержимое уже отличается")
    if item.kind == "parked":  # файл из «Можно удалить» (System Sweep 1.0)
        try:
            st = path.lstat()
        except OSError as exc:
            raise OSError("файла уже нет") from exc
        if not stat.S_ISREG(st.st_mode) or path.parent.name != PARKED_DIR:
            raise OSError(f"это не обычный файл в «{PARKED_DIR}»")
        if item.stamp is not None and (st.st_ino, st.st_size, st.st_mtime_ns) != tuple(item.stamp):
            raise OSError("файл изменился после показа списка")
    if item.kind == "review":  # отмечено в «Разборе файлов» или на телефоне (act.py)
        try:
            st = path.lstat()
        except OSError as exc:
            raise OSError("файла уже нет") from exc
        if item.stamp is None or (st.st_ino, st.st_size, st.st_mtime_ns) != tuple(item.stamp):
            raise OSError("файл изменился после показа списка")
        problem = path.is_dir() and _dir_problem(path, clock(), fresh)
        if problem:
            raise OSError(problem)
    if item.kind == "marked":
        if not any(path == (home / rel) for rel in MARKED_DIRS):
            raise OSError("не та папка")
        problem = _dir_problem(path, clock(), fresh, check_fresh=False)
        if problem:
            raise OSError(problem)
    trash = trash_dir(paths)
    files, info = trash / "files", trash / "info"
    trash.mkdir(mode=0o700, parents=True, exist_ok=True)
    files.mkdir(mode=0o700, exist_ok=True)
    info.mkdir(mode=0o700, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(clock()))
    text = f"[Trash Info]\nPath={urllib.parse.quote_from_bytes(os.fsencode(path))}\nDeletionDate={stamp}\n"
    while True:  # имя в info/ занимаем атомарно: чужую запись не затираем
        name = _trash_name(files, info, path.name)
        note = info / (name + ".trashinfo")
        try:
            with open(note, "x", encoding="utf-8") as stream:
                stream.write(text)
            break
        except FileExistsError:
            continue
    try:
        _noreplace(path, files / name)
    except OSError:
        note.unlink(missing_ok=True)
        raise
    return name


def execute_trash(items, paths, clock=time.time, fresh=None, journal=None):
    """В корзину по списку; запись в журнале до переноса. Возвращает (партия, сделано, ошибки).

    journal: свой файл журнала (у «Можно удалить» он отдельный), иначе organize.jsonl.
    """
    batch = time.strftime("%Y%m%d-%H%M%S", time.localtime(clock())) + f"-{os.getpid()}"
    done, failed = [], []
    with contextlib.ExitStack() as stack:
        try:
            journal = journal or journal_file(paths)
            journal.parent.mkdir(parents=True, exist_ok=True)
            stream = stack.enter_context(open(journal, "a", encoding="utf-8"))
        except OSError as exc:
            raise OrganizeError(f"не удалось открыть журнал: {exc}") from exc
        for item in items:
            try:
                _record(stream, batch=batch, trash=str(item.path), kind=item.kind)
                name = trash_one(paths, item, clock, fresh)
                _record(stream, batch=batch, trash=str(item.path), kind=item.kind,
                        name=name, done=True)
                done.append(item)
            except (OSError, ValueError) as exc:  # ValueError: имя с недопустимыми символами
                failed.append((item, printable(exc)))
    return batch, done, failed


def restore_trashed(paths, data):
    """Достаёт из корзины то, что туда положила программа. Возвращает None или причину отказа."""
    home = paths.home.resolve()
    origin, name = Path(data["trash"]), data["name"]
    if "/" in name or name in ("", ".", ".."):
        return "странное имя в журнале"
    trash = trash_dir(paths)
    src = trash / "files" / name
    if not os.path.lexists(src):
        return "уже нет в корзине"
    note = trash / "info" / (name + ".trashinfo")
    try:
        lines = note.read_text(encoding="utf-8").splitlines()
        recorded = next(line[5:] for line in lines if line.startswith("Path="))
        recorded = os.fsdecode(urllib.parse.unquote_to_bytes(recorded))
    except (OSError, StopIteration, ValueError):
        return "нет записи о том, откуда файл"
    if recorded != str(origin):
        return "в корзине уже другой файл с этим именем"
    if _secret(origin.relative_to(home) if origin.is_relative_to(home) else origin):
        return "секретный путь"
    if os.path.lexists(origin):
        return "старое имя занято"
    if not _inside(origin.parent, home):
        return "путь вне домашней папки"
    origin.parent.mkdir(parents=True, exist_ok=True)
    _noreplace(src, origin)
    (trash / "info" / (name + ".trashinfo")).unlink(missing_ok=True)
    return None


def last_info(paths, journal=None):
    """(партия, сколько файлов перенесено) последней партии, которую можно откатить."""
    batch = last_batch(paths, journal)
    if not batch:
        return None
    count = sum(1 for data in _journal_lines(paths, journal)
                if data["batch"] == batch and data.get("done"))
    return batch, count


def batch_time(batch):
    """«15.12 12:40» из номера партии."""
    try:
        stamp = time.strptime(batch[:15], "%Y%m%d-%H%M%S")
    except ValueError:
        return batch
    return time.strftime("%d.%m %H:%M", stamp)


def describe(plan, full=False, shown=8):
    titles = {rule.key: rule.title for rule in RULES}
    synced = {rule.key for rule in RULES if rule.synced}
    lines = []
    for key, moves in plan.by_rule().items():
        sync = " (папка синхронизируется с телефоном)" if key in synced else ""
        lines.append(f"{titles[key]}: {len(moves)} шт.{sync}")
        for move in (moves if full else moves[:shown]):
            lines.append(f"  {printable(move.src.name)} → {printable(move.dst.parent)}")
        if len(moves) > shown and not full:
            lines.append(f"  … и ещё {len(moves) - shown} (все: --full)")
    if not plan.moves:
        lines.append("Перемещать нечего.")
    if full:
        lines += [f"Остаётся: {printable(src)}: {reason}" for src, reason in plan.kept]
    elif plan.kept:
        lines.append(f"Остаётся на месте: {len(plan.kept)} (причины: --full)")
    if plan.duplicates:
        lines.append(f"Дубли (только показ): {len(plan.duplicates)} групп")
        for group in plan.duplicates[: None if full else 5]:
            lines.append("  " + " = ".join(printable(p) for p in group))
    if plan.junk:
        lines.append("Похоже на мусор (только показ, ничего не удаляется):")
        lines += [f"  {printable(p)}" for p in plan.junk]
    for title, size, count in plan.notes:
        lines.append(f"{title}: {human(size)}, файлов: {count} (только показ)")
    return "\n".join(lines)
