"""Разбор файлов: что в Загрузках, Видео и Изображениях можно перенести или удалить.

Без GTK. Только читает и советует: ни один файл здесь не перемещается и не удаляется.
Папки берутся из ~/.config/user-dirs.dirs (XDG), русские и английские имена тоже смотрятся.
С 0.7 ещё и скриншоты: папки «Скриншоты», «Screenshots», «Снимки экрана» на ноутбуке и
из Syncthing (телефон) сводятся в один список, одинаковые находятся по содержимому.
С 0.8 у каждого скриншота статус из журнала задач screenshots-todo.md (см. todo.py).
С 0.9 готовые скриншоты можно перенести в «Можно удалить» (см. done.py); здесь только
пометка, что файл уже там.
"""

import hashlib
import os
import re
import shlex
import tarfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import todo
from .scanner import tree_size
from .text import human, plural, printable

DAY = 86400
FRESH = 2 * DAY           # свежее не трогаем: файл ещё могут открывать
OLD_INSTALLER = 30 * DAY  # установщик после установки не нужен
OLD_ARCHIVE = 90 * DAY
STALE = 180 * DAY         # «давно не трогали» в Загрузках
BIG_VIDEO = 500 * 1024**2  # большое старое видео можно унести на внешний диск
DUP_MIN = 10 * 1024       # мелкие одинаковые файлы (значки, превью) не показываем

# (ключ, название, переменная XDG, запасные имена папок)
FOLDERS = (
    ("downloads", "Загрузки", "XDG_DOWNLOAD_DIR", ("Загрузки", "Downloads")),
    ("videos", "Видео", "XDG_VIDEOS_DIR", ("Видео", "Videos")),
    ("pictures", "Изображения", "XDG_PICTURES_DIR", ("Изображения", "Pictures")),
)
DOCUMENTS = ("XDG_DOCUMENTS_DIR", ("Документы", "Documents"))

ACTIONS = {"delete": "Можно удалить", "move": "Можно перенести",
           "dup": "Дубли (оставить один)", "look": "Посмотреть самому"}

PARTIAL = (".crdownload", ".part", ".partial", ".download", ".tmp")
INSTALLERS = (".exe", ".msi", ".deb", ".rpm", ".appimage", ".dmg", ".apk", ".flatpakref",
              ".pkg.tar.zst", ".pkg.tar.xz", ".run")
DISK_IMAGES = (".iso", ".img")
ARCHIVES = (".tar.gz", ".tar.xz", ".tar.zst", ".tar.bz2", ".tgz", ".tbz2", ".txz",
            ".zip", ".7z", ".rar", ".tar")
VIDEO = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".3gp", ".wmv", ".flv"}
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".gif", ".bmp", ".tif", ".tiff", ".svg"}
# Папка скриншотов: «Скриншоты», «Скриншот», «Screenshots», «Screenshot», «Снимки экрана»,
# и с хвостом после пробела или «_» («Screenshots_sorted», «Скриншоты 2025»).
SCREEN_NAME = re.compile(r"(screen ?shots?|скриншоты?|снимки экрана)(?![^\W\d_])",
                         re.IGNORECASE)
SCREEN_DEPTH = 4       # насколько глубоко от домашней папки искать папки скриншотов
SCREEN_LIMIT = 20000   # сколько папок обойти самое большее, чтобы поиск не затягивался
SKIP_DIRS = {"node_modules", "__pycache__", "site-packages", "venv", "Secure", "keys"}
MARKED = "к удалению"  # папка, которую пользователь сам пометил: копию оттуда не оставляем
PARKED = "Можно удалить"  # куда System Sweep 0.9 переносит готовые скриншоты (done.DONE_DIR)
SHOT_DATE = re.compile(r"(?<!\d)(20[0-4]\d)[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
                       r"(?:[-_ T]{0,3}([01]\d|2[0-3])[-_.:]?([0-5]\d)[-_.:]?([0-5]\d))?")
DOCS = {".pdf", ".doc", ".docx", ".odt", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".odp",
        ".txt", ".md", ".csv", ".epub", ".djvu", ".rtf"}


@dataclass
class Folder:
    key: str
    title: str
    path: Path
    size: int = 0
    files: int = 0
    partial: bool = False


@dataclass
class Tip:
    action: str            # delete, move, dup, look
    path: Path
    size: int
    reason: str
    folder: str = ""       # ключ папки, где лежит
    target: Path = None    # куда перенести; для дубля: какой файл остаётся
    synced: bool = False   # лежит в папке Syncthing: на телефоне тоже уйдёт


@dataclass
class ScreenFolder:
    path: Path
    phone: bool            # папка Syncthing: скриншоты с телефона
    files: int = 0
    size: int = 0


@dataclass
class Shot:
    path: Path
    size: int
    when: float            # дата снимка из имени файла, иначе время изменения
    phone: bool
    same_as: Path = None   # такой же по содержимому файл, который остаётся
    status: str = "none"   # статус из журнала задач: todo.STATUSES
    task: str = ""         # что сделать, из журнала
    parked: bool = False   # уже в папке «Можно удалить»


@dataclass
class Screens:
    folders: list = field(default_factory=list)
    shots: list = field(default_factory=list)   # один общий список, новые сверху
    journal: todo.Journal = None                 # журнал задач screenshots-todo.md

    def copies(self):
        return [shot for shot in self.shots if shot.same_as is not None]

    def parked(self):
        return [shot for shot in self.shots if shot.parked]


@dataclass
class Review:
    folders: list = field(default_factory=list)
    tips: list = field(default_factory=list)
    errors: list = field(default_factory=list)  # (путь, почему не прочитали)
    screens: Screens = field(default_factory=Screens)

    def by_action(self):
        groups = {action: [] for action in ACTIONS}
        for tip in self.tips:
            groups[tip.action].append(tip)
        return {action: tips for action, tips in groups.items() if tips}

    def size(self, *actions):
        return sum(tip.size for tip in self.tips if tip.action in actions)


# --- папки --------------------------------------------------------------------

def read_user_dirs(home):
    """XDG_*_DIR из ~/.config/user-dirs.dirs; папка, равная домашней, не в счёт."""
    found = {}
    try:
        text = (home / ".config/user-dirs.dirs").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return found
    for line in text.splitlines():
        name, sep, value = line.strip().partition("=")
        if not sep or not name.startswith("XDG_") or line.lstrip().startswith("#"):
            continue
        try:
            value = shlex.split(value)[0] if value.strip() else ""
        except (ValueError, IndexError):
            continue
        if value.startswith("$HOME"):
            value = str(home) + value[len("$HOME"):]
        path = Path(value)
        if path.is_absolute() and path != home:
            found[name] = path
    return found


def _candidates(home, xdg, variable, names):
    out = [xdg[variable]] if variable in xdg else []
    return out + [home / name for name in names]


def find_folders(home):
    """Папки для разбора: из XDG и запасные имена, каждая реальная папка один раз."""
    xdg = read_user_dirs(home)
    folders, seen = [], set()
    for key, title, variable, names in FOLDERS:
        for path in _candidates(home, xdg, variable, names):
            try:
                if path.is_symlink() or not path.is_dir():
                    continue
                real = path.resolve()
            except OSError:
                continue
            if real in seen or real == home.resolve():
                continue
            seen.add(real)
            folders.append(Folder(key, title, path))
    return folders


def target_dir(home, kind):
    """Куда советовать перенос: первая существующая папка вида (videos, pictures, documents)."""
    xdg = read_user_dirs(home)
    if kind == "documents":
        variable, names = DOCUMENTS
    else:
        variable, names = next((v, n) for k, _t, v, n in FOLDERS if k == kind)
    paths = _candidates(home, xdg, variable, names)
    return next((p for p in paths if p.is_dir()), paths[0])


# --- признаки файлов ----------------------------------------------------------

def _ends(name, suffixes):
    low = name.lower()
    return next((s for s in suffixes if low.endswith(s)), None)


def age_text(seconds):
    days = int(seconds // DAY)
    if days < 60:
        return f"{days} {plural(days, 'день', 'дня', 'дней')}"
    if days < 365:
        months = days // 30
        return f"{months} {plural(months, 'месяц', 'месяца', 'месяцев')}"
    years = days // 365
    return "больше года" if years == 1 else f"больше {years} {plural(years, 'года', 'лет', 'лет')}"


def synced(path):
    """Лежит ли путь в папке Syncthing (есть .stfolder в одном из родителей)."""
    return any((parent / ".stfolder").exists() for parent in Path(path).parents)


def _archive_names(path):
    """Имена верхнего уровня в архиве; zip читается быстро, tar без сжатия тоже. Иначе None."""
    try:
        if path.name.lower().endswith(".zip"):
            with zipfile.ZipFile(path) as archive:
                return {n.split("/")[0] for n in archive.namelist() if n.strip("/")}
        if path.name.lower().endswith(".tar"):
            with tarfile.open(path) as archive:
                return {n.split("/")[0] for n in archive.getnames() if n.strip("/")}
    except (OSError, zipfile.BadZipFile, tarfile.TarError, ValueError):
        return None
    return None


def unpacked_into(path, suffix):
    """Папка рядом, куда архив, похоже, уже распакован, или None.

    Своё имя без расширения: «foo.zip» и папка «foo». Для zip и tar ещё и сверка:
    всё верхнего уровня из архива лежит рядом или в этой папке.
    """
    stem = path.name[: -len(suffix)]
    folder = path.parent
    sibling = folder / stem
    names = _archive_names(path)
    if names:
        if sibling.is_dir() and all(os.path.lexists(sibling / n) for n in names):
            return sibling
        if path.name not in names and all(os.path.lexists(folder / n) for n in names):
            return folder / min(names)
        return None
    if stem and sibling.is_dir() and not sibling.is_symlink():
        return sibling
    return None


# --- разбор -------------------------------------------------------------------

def _entry_size(path, st):
    if path.is_dir():
        size, _partial = tree_size(path)
        return size
    return st.st_size


def classify(entry, st, folder, now, targets):
    """Совет по одному файлу или папке верхнего уровня, или None."""
    name = entry.name
    if now - max(st.st_mtime, st.st_ctime) < FRESH:  # ctime ловит недавно скопированное
        return None
    age = now - st.st_mtime
    is_dir = entry.is_dir()
    ext = "" if is_dir else Path(name.lower()).suffix
    if not is_dir and _ends(name, PARTIAL):
        return Tip("delete", entry, st.st_size, "недокачанный файл, браузер его уже не докачает")
    if not is_dir and _ends(name, INSTALLERS) and age >= OLD_INSTALLER:
        return Tip("delete", entry, st.st_size,
                   f"установщик, лежит {age_text(age)}; после установки он не нужен")
    if not is_dir and _ends(name, DISK_IMAGES) and age >= OLD_INSTALLER:
        return Tip("look", entry, st.st_size,
                   f"образ диска, лежит {age_text(age)}; если флешку уже записали, не нужен")
    suffix = None if is_dir else _ends(name, ARCHIVES)
    if suffix:
        inside = unpacked_into(entry, suffix)
        if inside:
            return Tip("delete", entry, st.st_size,
                       f"архив уже распакован: рядом есть {printable(inside.name)}")
        if age >= OLD_ARCHIVE:
            return Tip("look", entry, st.st_size, f"архив, лежит {age_text(age)}")
        return None
    if ext in VIDEO and folder != "videos":
        return Tip("move", entry, st.st_size, "видео не в папке «Видео»",
                   target=targets["videos"])
    if ext in IMAGES and folder == "downloads":
        return Tip("move", entry, st.st_size, "картинка в Загрузках",
                   target=targets["pictures"])
    if ext in DOCS and folder in ("downloads", "videos", "pictures"):
        return Tip("move", entry, st.st_size, "документ не в папке «Документы»",
                   target=targets["documents"])
    if ext in VIDEO and folder == "videos" and st.st_size >= BIG_VIDEO and age >= STALE:
        return Tip("move", entry, st.st_size,
                   f"большое видео, не менялось {age_text(age)}: можно унести на внешний диск")
    if folder == "downloads" and age >= STALE:
        what = "папка не менялась" if is_dir else "файл не менялся"
        return Tip("look", entry, _entry_size(entry, st), f"{what} {age_text(age)}")
    return None


def _digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _keep_order(path, folders):
    """Какой из одинаковых файлов оставить: не из папки «К удалению», не в Загрузках,
    в синхронизируемой папке (тогда на телефоне ничего не уйдёт), старший."""
    marked = MARKED in str(path).casefold() or PARKED in Path(path).parts
    in_downloads = any(f.key == "downloads" and path.is_relative_to(f.path) for f in folders)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0
    return (marked, in_downloads, not synced(path), mtime, str(path))


def _walk_files(root):
    """Все файлы под папкой, без скрытых (.stfolder, .stversions) и ссылок: (путь, stat)."""
    for top, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            if name.startswith("."):
                continue
            path = Path(top, name)
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                st = path.stat()
            except OSError:
                continue
            yield path, st


def duplicates(folders, errors, extra=(), small=frozenset()):
    """Группы одинаковых по содержимому файлов во всех папках (вглубь, без скрытых).

    extra: ещё папки (скриншоты), small: файлы, которые сверяются и мельче DUP_MIN.
    Файл, который виден из двух папок сразу, считается один раз.
    """
    by_size, seen = {}, set()
    for root in [f.path for f in folders] + list(extra):
        for path, st in _walk_files(root):
            if (st.st_dev, st.st_ino) in seen:
                continue
            seen.add((st.st_dev, st.st_ino))
            if st.st_size >= DUP_MIN or (st.st_size and path in small):
                by_size.setdefault(st.st_size, []).append(path)
    groups = {}
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        for path in paths:
            try:
                groups.setdefault((size, _digest(path)), []).append(path)
            except OSError as exc:
                errors.append((path, printable(exc.strerror or exc)))
    return [sorted(g, key=lambda p: _keep_order(p, folders))
            for g in groups.values() if len(g) > 1]


def _folder_of(path, folders):
    return next((f.key for f in folders if path.is_relative_to(f.path)), "")


# --- скриншоты ----------------------------------------------------------------

def in_sync(path):
    """Папка сама из Syncthing или лежит в такой."""
    path = Path(path)
    return (path / ".stfolder").exists() or synced(path)


def find_screen_folders(home, depth=SCREEN_DEPTH, limit=SCREEN_LIMIT):
    """Папки скриншотов в домашней папке, на глубину depth, без скрытых и чужих дисков.

    Внутрь найденной папки не заходим: её подпапки (по месяцам и т. п.) входят в неё саму.
    """
    home = Path(home)
    try:
        device = home.stat().st_dev
    except OSError:
        return []
    found, seen, stack, visited = [], set(), [(home, 0)], 0
    while stack and visited < limit:
        folder, level = stack.pop()
        visited += 1
        try:
            with os.scandir(folder) as scan:
                entries = sorted(scan, key=lambda e: e.name, reverse=True)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name in SKIP_DIRS:
                continue
            try:
                if entry.is_symlink() or not entry.is_dir() or entry.stat().st_dev != device:
                    continue
            except OSError:
                continue
            path = Path(entry.path)
            if SCREEN_NAME.match(name):
                real = path.resolve()
                if real not in seen:
                    seen.add(real)
                    found.append(ScreenFolder(path, in_sync(path)))
            elif level + 1 < depth:
                stack.append((path, level + 1))
    return sorted(found, key=lambda f: (not f.phone, str(f.path)))


def shot_time(path, mtime):
    """Дата снимка: из имени (Screenshot_20261219-142233, «Снимок экрана от 2026-12-19
    14-22-33»), иначе время изменения файла."""
    found = SHOT_DATE.search(path.name)
    if not found:
        return mtime
    parts = [int(x) for x in found.groups(default="0")]
    try:
        return time.mktime((*parts, 0, 0, -1))
    except (OverflowError, ValueError):
        return mtime


def collect_shots(folders):
    """Один общий список картинок и записей экрана из всех папок скриншотов."""
    shots, seen = [], set()
    for folder in folders:
        for path, st in _walk_files(folder.path):
            if path.suffix.lower() not in IMAGES | VIDEO or (st.st_dev, st.st_ino) in seen:
                continue
            seen.add((st.st_dev, st.st_ino))
            shots.append(Shot(path, st.st_size, shot_time(path, st.st_mtime), folder.phone,
                              parked=PARKED in path.relative_to(folder.path).parts))
            folder.files += 1
            folder.size += st.st_size
    shots.sort(key=lambda s: (-s.when, str(s.path)))
    return shots


def journal_path(home):
    """Где журнал задач по скриншотам: «Документы/screenshots-todo.md» или $SYSTEM_SWEEP_TODO."""
    return todo.default_path(home, target_dir(home, "documents"))


def screens(home):
    found = Screens(folders=find_screen_folders(home))
    found.shots = collect_shots(found.folders)
    found.journal = todo.load(journal_path(home))
    todo.mark(found.shots, found.journal)
    return found


def _shot_reason(extra, keep, folders):
    def home_of(shot):
        return next((f.path for f in folders if shot.path.is_relative_to(f.path)), None)
    if home_of(extra) is not None and home_of(extra) == home_of(keep):
        return "такой же скриншот уже есть в этой же папке"
    return ("такой же скриншот есть в папке с телефона" if keep.phone
            else "такой же скриншот есть в папке ноутбука")


def build(home, clock=time.time):
    """Совет по папкам. Ничего не двигает и не удаляет."""
    home = Path(home)
    now = clock()
    review = Review(folders=find_folders(home))
    targets = {kind: target_dir(home, kind) for kind in ("videos", "pictures", "documents")}
    for folder in review.folders:
        folder.size, folder.partial = tree_size(folder.path)
        folder.files = sum(len(names) for _r, _d, names in os.walk(folder.path))
        try:
            entries = sorted(folder.path.iterdir())
        except OSError as exc:
            review.errors.append((folder.path, printable(exc.strerror or exc)))
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            try:
                st = entry.stat()
            except OSError as exc:
                review.errors.append((entry, printable(exc.strerror or exc)))
                continue
            tip = classify(entry, st, folder.key, now, targets)
            if tip:
                tip.folder = folder.key
                review.tips.append(tip)
    review.screens = screens(home)
    shots = {shot.path: shot for shot in review.screens.shots}
    dup_paths = set()
    for group in duplicates(review.folders, review.errors,
                            extra=[f.path for f in review.screens.folders], small=set(shots)):
        keep = group[0]
        for extra in group[1:]:
            reason, folder = "такой же файл уже есть", _folder_of(extra, review.folders)
            if extra in shots:
                shots[extra].same_as = keep  # в общем списке пометка есть и у свежих
                if keep in shots:
                    reason = _shot_reason(shots[extra], shots[keep], review.screens.folders)
                folder = folder or "screens"
            try:
                st = extra.stat()
            except OSError:
                continue
            if now - max(st.st_mtime, st.st_ctime) < FRESH:
                continue
            dup_paths.add(extra)
            review.tips.append(Tip("dup", extra, st.st_size, reason, folder=folder, target=keep))
    # Дубль важнее прочих советов по тому же файлу: его проще всего убрать.
    review.tips = [t for t in review.tips if t.action == "dup" or t.path not in dup_paths]
    for tip in review.tips:
        tip.synced = synced(tip.path)
    order = list(ACTIONS)
    review.tips.sort(key=lambda t: (order.index(t.action), -t.size, str(t.path)))
    return review


# --- текст --------------------------------------------------------------------

def short(path, home):
    try:
        return "~/" + str(Path(path).relative_to(home))
    except ValueError:
        return printable(path)


SYNC_NOTE = "папка синхронизируется с телефоном: там файл тоже уйдёт"


def tip_line(tip, home, sync=True):
    """«причина; куда» для строки списка. sync=False: пометку о телефоне окно рисует само."""
    parts = [tip.reason]
    if tip.target is not None:
        word = "остаётся" if tip.action == "dup" else "куда"
        parts.append(f"{word}: {printable(short(tip.target, home))}")
    if tip.synced and sync:
        parts.append(SYNC_NOTE)
    return "; ".join(parts)


def summary(review):
    if not review.folders and not review.screens.folders:
        return "Папок Загрузки, Видео, Изображения и скриншотов не нашлось."
    if not review.tips:
        return "Всё в порядке: советов нет."
    free = review.size("delete", "dup")
    move = review.size("move")
    parts = []
    if free:
        parts.append(f"можно освободить {human(free)}")
    if move:
        parts.append(f"перенести {human(move)}")
    look = len(review.by_action().get("look", []))
    if look:
        parts.append(f"посмотреть самому: {look} шт.")
    text = ", ".join(parts)
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")


def source(phone):
    return "телефон" if phone else "ноутбук"


def journal_line(found, home):
    """«Журнал задач: ~/Документы/screenshots-todo.md: готово 2, ждёт 5, нет в журнале 40»."""
    journal = found.journal
    if journal is None:
        return ""
    where = printable(short(journal.path, home))
    if journal.error:
        return f"Журнал задач: {where}: не прочитан ({journal.error})"
    if not journal.exists:
        return (f"Журнал задач: {where}: ещё нет (создать: system-sweep todo --add-new)")
    line = f"Журнал задач: {where}: {todo.counts_text(found.shots)}"
    gone = journal.orphans(found.shots)
    if gone:
        line += f"; строк без файла: {len(gone)}"
    return line


def screens_lines(found, home):
    """Строки о скриншотах: папки, сколько всего, сколько копий, журнал задач."""
    if not found.folders:
        return ["Скриншоты: папок «Скриншоты», «Screenshots», «Снимки экрана» не нашлось."]
    copies = found.copies()
    lines = [f"Скриншоты: {len(found.shots)} шт., {human(sum(s.size for s in found.shots))}; "
             f"одинаковых копий: {len(copies)} ({human(sum(s.size for s in copies))})"]
    for folder in found.folders:
        lines.append(f"  {source(folder.phone)}: {printable(short(folder.path, home))}: "
                     f"{folder.files} шт., {human(folder.size)}")
    parked = found.parked()
    if parked:
        lines.append(f"  уже в «{PARKED}»: {len(parked)} шт., "
                     f"{human(sum(s.size for s in parked))}")
    journal = journal_line(found, home)
    if journal:
        lines.append("  " + journal)
    return lines


def shot_line(shot, home):
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(shot.when))
    status = f"в «{PARKED}»" if shot.parked else todo.STATUSES[shot.status]
    line = (f"{when}  {source(shot.phone):7}  {status:13}  {printable(short(shot.path, home))}  "
            f"{human(shot.size)}")
    if shot.same_as is not None:
        line += f"  = копия {printable(short(shot.same_as, home))}"
    if shot.task:
        line += f"  · {printable(shot.task)}"
    return line


def describe_screens(review, home):
    """Общий список скриншотов с телефона и ноутбука, новые сверху (review --screens)."""
    home = Path(home)
    lines = screens_lines(review.screens, home)
    if review.screens.shots:
        lines.append("")
        lines += [shot_line(shot, home) for shot in review.screens.shots]
    lines += ["", "Только список: файлы не перемещаются и не удаляются. Перенести готовые в "
              f"«{PARKED}»: system-sweep todo --move-done; убрать оттуда в корзину: "
              "system-sweep todo --trash-done"]
    return "\n".join(lines)


def describe(review, home, full=False, shown=10):
    home = Path(home)
    lines = []
    for folder in review.folders:
        size = ("≥ " if folder.partial else "") + human(folder.size)
        lines.append(f"{folder.title} ({printable(short(folder.path, home))}): {size}, "
                     f"файлов: {folder.files}")
    lines += screens_lines(review.screens, home)
    if review.screens.shots:
        lines.append("  общий список: system-sweep review --screens")
    lines.append("")
    lines.append(summary(review))
    for action, tips in review.by_action().items():
        lines += ["", f"{ACTIONS[action]}: {len(tips)} шт., {human(sum(t.size for t in tips))}"]
        for tip in tips if full else tips[:shown]:
            lines.append(f"  {printable(short(tip.path, home))}  {human(tip.size)}")
            lines.append(f"    {tip_line(tip, home)}")
        if len(tips) > shown and not full:
            lines.append(f"  … и ещё {len(tips) - shown} (все: --full)")
    for path, why in review.errors:
        lines.append(f"Не прочитано: {printable(short(path, home))}: {why}")
    lines += ["", "Только совет: здесь файлы не перемещаются и не удаляются. Отметить и убрать: "
              "вкладка «Разбор файлов» или вопрос на телефон (system-sweep phone)."]
    return "\n".join(lines)


def as_json(review):
    return {
        "folders": [{"key": f.key, "title": f.title, "path": str(f.path), "size": f.size,
                     "files": f.files, "partial": f.partial} for f in review.folders],
        "tips": [{"action": t.action, "path": str(t.path), "size": t.size, "reason": t.reason,
                  "folder": t.folder, "target": str(t.target) if t.target else None,
                  "synced": t.synced} for t in review.tips],
        "errors": [[str(p), why] for p, why in review.errors],
        "screens": {
            "folders": [{"path": str(f.path), "phone": f.phone, "files": f.files,
                         "size": f.size} for f in review.screens.folders],
            "shots": [{"path": str(s.path), "size": s.size, "when": s.when, "phone": s.phone,
                       "same_as": str(s.same_as) if s.same_as else None,
                       "status": s.status, "task": s.task, "parked": s.parked}
                      for s in review.screens.shots],
            "journal": _journal_json(review.screens),
        },
    }


def _journal_json(found):
    journal = found.journal
    if journal is None:
        return None
    return {"path": str(journal.path), "exists": journal.exists, "error": journal.error or None,
            "counts": todo.counts(found.shots),
            "orphans": [{"line": e.line, "name": e.name, "status": e.status, "task": e.task}
                        for e in journal.orphans(found.shots)]}
