"""Подсчёт того, что можно почистить. Модуль только читает и ничего не удаляет."""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

SAFE = "safe"  # можно очистить
VIEW = "view"  # только показываем

JOURNAL_KEEP = 200 * 1024**2
UNITS = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


@dataclass
class Item:
    key: str
    title: str
    kind: str = SAFE
    size: int = 0
    needs_root: bool = False
    checked: bool = False
    note: str = ""
    partial: bool = False  # часть файлов прочитать не удалось, размер занижен
    error: str = ""


@dataclass
class Paths:
    home: Path
    coredump: Path = Path("/var/lib/systemd/coredump")

    @property
    def log(self):
        return self.home / ".local/state/system-sweep/cleanup.log"


def run(*cmd, timeout=120):
    """Запускает команду и возвращает (код, stdout, stderr) в локали C."""
    env = {**os.environ, "LC_ALL": "C"}
    done = subprocess.run(cmd, check=False, capture_output=True, text=True,
                          env=env, timeout=timeout)
    return done.returncode, done.stdout, done.stderr


def tree_size(*roots):
    """Занятое на диске место и признак неполного подсчёта.

    Не переходит по ссылкам и на другие файловые системы,
    жёсткие ссылки считает один раз.
    """
    total, partial, seen = 0, False, set()
    for root in roots:
        try:
            top = os.lstat(root)
        except FileNotFoundError:
            continue
        except OSError:
            partial = True
            continue
        stack = [(os.fspath(root), top)]
        while stack:
            path, st = stack.pop()
            if st.st_dev != top.st_dev or (st.st_dev, st.st_ino) in seen:
                continue
            seen.add((st.st_dev, st.st_ino))
            total += st.st_blocks * 512
            if not os.path.stat.S_ISDIR(st.st_mode):
                continue
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        try:
                            stack.append((entry.path, entry.stat(follow_symlinks=False)))
                        except FileNotFoundError:
                            pass
                        except OSError:
                            partial = True
            except FileNotFoundError:
                pass
            except OSError:
                partial = True
    return total, partial


def big_folders(home, limit=10):
    """Самые крупные папки первого уровня в домашней папке: ([(имя, размер)], неполно).

    Только считает. Скрытые папки входят, файлы и ссылки в корне не считаются.
    """
    sizes, partial = [], False
    try:
        with os.scandir(home) as entries:
            children = [e for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError:
        return [], True
    for entry in children:
        size, cut = tree_size(entry.path)
        partial = partial or cut
        sizes.append((entry.name, size))
    sizes.sort(key=lambda pair: (-pair[1], pair[0]))
    return sizes[:limit], partial


def parse_size(text):
    """'200.3M', '1700.11 KiB' -> байты."""
    match = re.search(r"([\d.]+)\s*([BKMGT])", text)
    if not match:
        raise ValueError(f"не разобрал размер: {text!r}")
    return int(float(match[1]) * UNITS[match[2]])


def pacman_cache(paths, runner):
    """Всё, кроме двух последних версий, плюс пакеты удалённых программ."""
    files = set()
    for args in (("-dk2",), ("-duk0",)):
        code, out, err = runner("paccache", *args, "-vv", "--nocolor")
        if code != 0:
            raise RuntimeError(err.strip() or f"paccache вернул {code}")
        files.update(line for line in out.splitlines() if line.startswith("/"))
    # Списки пересекаются, поэтому размеры считаем по объединению файлов.
    size, partial = tree_size(*files)
    return Item("pacman", "Старые пакеты pacman", size=size, partial=partial,
                needs_root=True, checked=True, note="остаются две последние версии")


def coredumps(paths, runner):
    size, partial = tree_size(*_children(paths.coredump))
    return Item("coredump", "Дампы падений", size=size, partial=partial,
                needs_root=True, checked=True, note="нужны только для разбора сбоев")


def journal(paths, runner):
    code, out, err = runner("journalctl", "--disk-usage")
    if code != 0:
        raise RuntimeError(err.strip() or f"journalctl вернул {code}")
    used = parse_size(out.split("take up", 1)[-1])
    return Item("journal", "Системный журнал", size=max(0, used - JOURNAL_KEEP),
                needs_root=True, checked=True, note="остаётся 200 МБ")


def orphans(paths, runner):
    code, out, err = runner("pacman", "-Qdtq")
    # Код 1 без сообщения означает, что сирот нет.
    if code not in (0, 1) or (code == 1 and err.strip()):
        raise RuntimeError(err.strip() or f"pacman вернул {code}")
    names = out.split()
    size = 0
    if names:
        code, info, err = runner("pacman", "-Qi", *names)
        if code != 0:
            raise RuntimeError(err.strip() or f"pacman вернул {code}")
        size = sum(parse_size(line.split(":", 1)[1])
                   for line in info.splitlines() if line.startswith("Installed Size"))
    return Item("orphans", "Пакеты-сироты", size=size, needs_root=True,
                note=", ".join(names) or "нет")


def _children(folder):
    """Содержимое папки без неё самой: сама папка при очистке остаётся."""
    try:
        return list(Path(folder).iterdir())
    except FileNotFoundError:
        return []


# Папки в домашнем каталоге. Очистка берёт пути только отсюда.
FOLDERS = {
    "yay": (".cache/yay",),
    "dev": (".cache/pip", ".cache/go-build", ".npm/_cacache", ".cache/thumbnails"),
    "trash": (".local/share/Trash/files", ".local/share/Trash/info"),
    "gradle": (".gradle",),
    "android": (".android", "Android"),
    "huggingface": (".cache/huggingface",),
}

# Не кэш, а рабочие данные: vcs.json — база отслеживания -git пакетов.
KEEP = {"yay": ("vcs.json",)}


def _folders(key, title, **fields):
    def scan(paths, runner):
        children = [child for name in FOLDERS[key] for child in _children(paths.home / name)
                    if child.name not in KEEP.get(key, ())]
        size, partial = tree_size(*children)
        return Item(key, title, size=size, partial=partial, **fields)

    scan.key, scan.title = key, title
    return scan


for _source, _key, _title in (
    (coredumps, "coredump", "Дампы падений"),
    (pacman_cache, "pacman", "Старые пакеты pacman"),
    (journal, "journal", "Системный журнал"),
    (orphans, "orphans", "Пакеты-сироты"),
):
    _source.key, _source.title = _key, _title


SOURCES = (
    coredumps,
    pacman_cache,
    journal,
    orphans,
    _folders("yay", "Кэш сборки yay", checked=True, note="соберётся заново"),
    _folders("dev", "Кэши pip, go, npm, миниатюры", checked=True,
             note="скачаются или создадутся заново"),
    _folders("trash", "Корзина", note="проверьте, нет ли нужного"),
    _folders("gradle", "Gradle", kind=VIEW, note="следующая сборка Android будет долгой"),
    _folders("android", "Android (эмуляторы и SDK)", kind=VIEW),
    _folders("huggingface", "Модели huggingface", kind=VIEW),
)


def scan(paths=None, runner=run, sources=SOURCES):
    """Список Item. Сбой одного источника не мешает остальным."""
    paths = paths or Paths(home=Path.home())
    items = []
    for source in sources:
        try:
            items.append(source(paths, runner))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            items.append(Item(source.key, source.title, error=str(exc)))
    return items


def reclaimable(items):
    """Сколько можно освободить: только безопасные пункты."""
    return sum(item.size for item in items if item.kind == SAFE)
