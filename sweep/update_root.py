"""Кнопка «Обновить систему»: часть от root.

Запускается только как /usr/lib/system-sweep/update-root через pkexec (действие polkit
org.albert.systemsweep.update). Аргументы не принимает: что делать, задано здесь.
Пароль не спрашивается, только если пользователь сам поставил правило
(`sudo system-sweep one-click --on`).

По порядку, каждое событие строкой JSON (трей и `system-sweep update` читают их):
1. обновление pacman целиком с проверками из autoinstall (кнопка: button=True): обычные
   вопросы pacman получают ответ по умолчанию, конфликт пакетов и новость Arch останавливают;
2. сироты: `pacman -Rns` по списку `pacman -Qdtq`, без вопроса;
3. flatpak системный: обновить и убрать неиспользуемое;
4. кэш pacman: каждый пакет в двух версиях (текущая и одна прошлая для отката),
   у удалённых пакетов ни одной.

AUR не трогает: сборка чужого PKGBUILD с правами root без пароля была бы дырой.
Без GTK; все команды через runner.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import autoinstall, nightly

LOG = Path("/var/lib/system-sweep/update.jsonl")
TIMEOUT_FLATPAK = 3600


def emit(step, event, **data):
    print(json.dumps({"step": step, "event": event, **data}, ensure_ascii=False), flush=True)


def orphans(runner):
    """Удаляет сирот без вопроса. Список имён удалённых."""
    code, out, err = runner("pacman", "-Qdtq")
    if code not in (0, 1) or (code == 1 and err.strip()):
        raise RuntimeError(err.strip() or f"pacman -Qdtq вернул {code}")
    names = out.split()
    if not names:
        return []
    code, out, err = runner("pacman", "-Rns", "--noconfirm", "--", *names,
                            timeout=autoinstall.TIMEOUT_INSTALL)
    if code != 0:
        raise RuntimeError(autoinstall.last_line(err or out, code))
    return names


def flatpak_system(runner, have=shutil.which):
    """Системные flatpak: обновить и убрать неиспользуемое. Сколько строк обновилось."""
    if not have("flatpak"):
        return None
    code, out, err = runner("flatpak", "update", "--system", "-y", "--noninteractive",
                            timeout=TIMEOUT_FLATPAK)
    if code != 0:
        raise RuntimeError(autoinstall.last_line(err or out, code))
    updated = len([line for line in out.splitlines() if line.strip().startswith("Updating")])
    code, out, err = runner("flatpak", "uninstall", "--system", "--unused", "-y", "--noninteractive",
                            timeout=TIMEOUT_FLATPAK)
    if code != 0:
        raise RuntimeError(autoinstall.last_line(err or out, code))
    return updated


def update(setting, runner=nightly.run, send=emit, have=shutil.which, install=autoinstall.install,
           places=None):
    """Весь проход. Возвращает итог словарём (его же пишет в журнал)."""
    places = places or nightly.Places()
    summary = {"time": time.time(), "installed": [], "skipped": "", "answered": [],
               "error": "", "news": [], "reboot": [], "pacnew": [], "snapshot": "",
               "orphans": [], "flatpak": None, "freed": 0, "errors": {}}
    if nightly.busy(places, runner):
        summary["skipped"] = "уже идёт установка или сборка пакетов"
        send("pacman", "stop", text=summary["skipped"])
        return summary
    send("pacman", "begin", text="Проверяю и ставлю обновления pacman…")
    done = install(setting, runner, button=True)
    for key in ("installed", "skipped", "error", "news", "reboot", "pacnew", "snapshot", "answered"):
        summary[key] = getattr(done, key)
    if done.skipped or done.error:
        send("pacman", "stop", text=done.error or done.skipped)
        # Ничего не поставлено (или pacman упал): сирот и кэш не трогаем, разбираться человеку.
        return summary
    send("pacman", "done", count=len(done.installed))
    for step, title, job in (("orphans", "Убираю ненужные пакеты…", orphans),
                             ("flatpak", "Обновляю flatpak…", lambda r: flatpak_system(r, have)),
                             ("cache", "Чищу кэш пакетов (прошлая версия остаётся)…",
                              nightly.clean_cache)):
        send(step, "begin", text=title)
        try:
            value = job(runner)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            summary["errors"][step] = str(exc)
            send(step, "error", text=str(exc))
            continue
        summary[{"cache": "freed"}.get(step, step)] = value
        send(step, "done")
    return summary


def write_log(summary, path=LOG):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as journal:
            journal.write(json.dumps(summary, ensure_ascii=False) + "\n")
        path.chmod(0o644)
    except OSError:
        pass


def main():
    """Вход для update-root. Аргументы командной строки намеренно не читаются."""
    if os.geteuid() != 0:
        emit("pacman", "stop", text="нужны права root (запуск через pkexec)")
        return 1
    places = nightly.Places()
    setting = autoinstall.load_setting(places.auto)
    summary = update(setting, places=places)
    write_log(summary)
    emit("summary", "end", **summary)
    return 1 if summary["error"] or summary["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
