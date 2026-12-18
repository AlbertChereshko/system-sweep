"""Настройка pacman для быстрой загрузки: параллельно и без обрыва на медленном зеркале.

Меняет только раздел [options] файла /etc/pacman.conf и только две строки:
ParallelDownloads (если её нет или она закомментирована) и DisableDownloadTimeout.
Уже заданное значение ParallelDownloads не трогает. Перед записью показывает изменения
и сохраняет копию старого файла рядом.
"""

import os
import re
import shutil
from pathlib import Path

PACMAN_CONF = Path("/etc/pacman.conf")
PARALLEL = 5


def tune(text, parallel=PARALLEL):
    """Новый текст и список изменений словами. Если менять нечего, список пуст."""
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.strip() == "[options]"), None)
    if start is None:
        raise ValueError("в pacman.conf нет раздела [options]")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")),
               len(lines))
    changes, add = [], []

    def find(name, commented):
        pattern = re.compile(rf"^\s*{'#' if commented else ''}\s*{name}\b")
        return next((i for i in range(start + 1, end) if pattern.match(lines[i])), None)

    if find("ParallelDownloads", commented=False) is None:
        hidden = find("ParallelDownloads", commented=True)
        line = f"ParallelDownloads = {parallel}\n"
        if hidden is not None:
            lines[hidden] = line
        else:
            add.append(line)
        changes.append(f"pacman будет качать {parallel} пакетов сразу (ParallelDownloads = {parallel})")
    if find("DisableDownloadTimeout", commented=False) is None:
        hidden = find("DisableDownloadTimeout", commented=True)
        if hidden is not None:
            lines[hidden] = "DisableDownloadTimeout\n"
        else:
            add.append("DisableDownloadTimeout\n")
        changes.append("медленное зеркало не обрывается по тайм-ауту (DisableDownloadTimeout)")
    if add:
        # Вставляем в конец [options], перед пустыми строками, которые отделяют следующий раздел.
        at = end
        while at > start + 1 and not lines[at - 1].strip():
            at -= 1
        if at > 0 and not lines[at - 1].endswith("\n"):
            lines[at - 1] += "\n"
        lines[at:at] = ["# system-sweep: быстрая загрузка\n", *add]
    return "".join(lines), changes


def apply(path=PACMAN_CONF, confirm=input):
    """Показывает изменения, спрашивает «да», сохраняет копию и пишет. Код выхода для консоли."""
    old = path.read_text()
    new, changes = tune(old)
    if not changes:
        print("pacman уже настроен, менять нечего.")
        return 0
    print(f"В {path} будет изменено:")
    for change in changes:
        print(f"  • {change}")
    backup = path.with_name(path.name + ".system-sweep.bak")
    print(f"Старый файл сохранится как {backup}.")
    if confirm("Изменить? Напишите «да»: ").strip().lower() != "да":
        print("Ничего не изменено.")
        return 1
    shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".system-sweep.new")
    tmp.write_text(new)
    shutil.copymode(path, tmp)
    os.replace(tmp, path)
    print("Готово.")
    return 0
