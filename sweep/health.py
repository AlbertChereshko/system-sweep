"""Обновления и здоровье системы: что ждёт обновления, нужна ли перезагрузка, упавшие службы.

Модуль только читает. Сам ничего не обновляет и не ставит: обновление идёт в терминале,
где пользователь видит вывод и сам отвечает на вопросы yay и flatpak.
"""

import json
import os
import shlex
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .scanner import run

MODULES = Path("/usr/lib/modules")
# Терминал и как ему передать команду; первый найденный в системе.
TERMINALS = (("ghostty", "-e"), ("kgx", "--"), ("gnome-terminal", "--"), ("konsole", "-e"),
             ("xterm", "-e"))


@dataclass
class Health:
    pacman: int = 0                 # обновления из репозиториев
    aur: int = 0                    # обновления AUR, если есть yay
    flatpak: int = 0                # обновления flatpak, если он есть
    reboot: bool = False            # ядро обновлено, а работает старое
    running: str = ""               # работающее ядро
    failed: list = field(default_factory=list)  # упавшие службы systemd
    errors: dict = field(default_factory=dict)  # источник -> почему не проверен

    @property
    def updates(self):
        return self.pacman + self.aur + self.flatpak

    @property
    def attention(self):
        """Есть ли что-то, о чём стоит сказать."""
        return bool(self.updates or self.reboot or self.failed)


def _lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


def pacman_updates(runner=run):
    """checkupdates берёт базу во временной папке и не трогает базу pacman."""
    code, out, err = runner("checkupdates", timeout=180)
    if code == 2:  # обновлений нет
        return 0
    if code != 0:
        raise RuntimeError(err.strip() or f"checkupdates: код {code}")
    return len(_lines(out))


def aur_updates(runner=run):
    code, out, err = runner("yay", "-Qua", timeout=180)
    # Как и pacman -Qu, yay возвращает 1, когда обновлять нечего.
    if code != 0 and (out.strip() or err.strip()):
        raise RuntimeError(err.strip() or f"yay -Qua: код {code}")
    return len(_lines(out))


def flatpak_updates(runner=run):
    code, out, err = runner("flatpak", "remote-ls", "--updates", "--columns=application",
                            timeout=180)
    if code != 0:
        raise RuntimeError(err.strip() or f"flatpak remote-ls: код {code}")
    return len([line for line in _lines(out) if line != "Application ID"])


def flatpak_auto_update(runner=run, have=shutil.which):
    """Автообновление flatpak: только обновить, без удаления и без вопросов.

    Возвращает, сколько приложений и сред обновлялось; 0, если обновлять нечего.
    Пакеты pacman и AUR сюда не входят: их обновляет пользователь сам.
    """
    if not have("flatpak"):
        return 0
    pending = flatpak_updates(runner)
    if not pending:
        return 0
    code, out, err = runner("flatpak", "update", "-y", "--noninteractive", timeout=3600)
    if code != 0:
        lines = _lines(err) or _lines(out)
        raise RuntimeError(lines[-1] if lines else f"flatpak update: код {code}")
    return pending


def log_event(paths, **entry):
    """Строка в общий журнал. Сбой записи не мешает работе: обновление уже прошло."""
    entry = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), **entry}
    try:
        paths.log.parent.mkdir(parents=True, exist_ok=True)
        with open(paths.log, "a", encoding="utf-8", errors="backslashreplace") as journal:
            journal.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def reboot_needed(release=None, modules=MODULES):
    """После обновления ядра pacman удаляет модули старого: их папки нет, значит нужна перезагрузка."""
    release = release or os.uname().release
    return modules.is_dir() and not (modules / release).is_dir()


def failed_units(runner=run):
    names = []
    for scope in ((), ("--user",)):
        code, out, err = runner("systemctl", *scope, "--failed", "--no-legend", "--plain",
                                timeout=30)
        if code != 0:
            raise RuntimeError(err.strip() or f"systemctl: код {code}")
        names += [line.split()[0] for line in _lines(out)]
    return names


def check(runner=run, have=shutil.which, release=None, modules=MODULES):
    """Одна проверка всего; сбой одного источника не мешает остальным."""
    health = Health(running=release or os.uname().release)
    sources = [("pacman", "репозитории", pacman_updates, "checkupdates"),
               ("aur", "AUR", aur_updates, "yay"),
               ("flatpak", "flatpak", flatpak_updates, "flatpak")]
    for attr, title, job, command in sources:
        if not have(command):
            if attr == "pacman":
                health.errors[title] = "нет checkupdates (пакет pacman-contrib)"
            continue
        try:
            setattr(health, attr, job(runner))
        except Exception as exc:  # noqa: BLE001  нет сети и т. п.: покажем, остальное проверим
            health.errors[title] = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    health.reboot = reboot_needed(health.running, modules)
    try:
        health.failed = failed_units(runner)
    except Exception as exc:  # noqa: BLE001
        health.errors["службы"] = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    return health


def summary(health):
    """Одна строка для меню значка."""
    parts = []
    if health.updates:
        parts.append(f"Обновлений: {health.updates}")
    if health.reboot:
        parts.append("нужна перезагрузка")
    if health.failed:
        parts.append(f"упавших служб: {len(health.failed)}")
    if not parts:
        return "Обновлять нечего"
    text = ", ".join(parts)
    return text[0].upper() + text[1:]


def report(health):
    """Несколько строк для окна и консоли."""
    if health.updates:
        counts = [f"{name} {count}" for name, count in
                  (("репозитории", health.pacman), ("AUR", health.aur), ("flatpak", health.flatpak))
                  if count]
        lines = [f"Ждут обновления: {health.updates} ({', '.join(counts)})"]
    else:
        lines = ["Обновлять нечего"]
    if health.reboot:
        lines.append(f"Ядро обновлено, а работает старое ({health.running}): нужна перезагрузка")
    if health.failed:
        lines.append("Упали службы: " + ", ".join(health.failed)
                     + ". Подробнее: systemctl status ИМЯ")
    for title, reason in health.errors.items():
        lines.append(f"Не проверено ({title}): {reason}")
    return "\n".join(lines)


# yay без лишних пауз: sudo не истекает посреди долгой сборки, меню чистки и сравнения
# не спрашиваются, зависимости сборки убираются после. Итоговое «Приступить?» остаётся.
YAY = "yay --sudoloop --answerclean None --answerdiff None --removemake"
# Сироты: pacman сам покажет список и спросит [Y/n]; нет сирот, нет и вопроса.
ORPHANS = 'o=$(pacman -Qdtq); [ -z "$o" ] || sudo pacman -Rns $o'


def update_steps(have=shutil.which):
    """Команды обновления по порядку: система, flatpak и его неиспользуемые части, сироты."""
    steps = [YAY if have("yay") else "sudo pacman -Syu"]
    if have("flatpak"):
        steps += ["flatpak update", "flatpak uninstall --unused"]
    steps.append(ORPHANS)
    return steps


def update_script(have=shutil.which):
    """Что выполнить в терминале. Вопросы yay и flatpak видны пользователю, он отвечает сам."""
    steps = update_steps(have)
    shown = "; ".join(steps)
    return (f"echo {shlex.quote('Выполняю: ' + shown)}; echo; {'; '.join(steps)}; "
            "echo; read -r -p 'Готово. Enter закроет окно. '")


def terminal_command(have=shutil.which):
    """Команда, которая откроет терминал с обновлением, или None, если терминала нет."""
    for name, flag in TERMINALS:
        if have(name):
            return [name, flag, "bash", "-c", update_script(have)]
    return None
