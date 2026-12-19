"""Когда проверять и когда напоминать, а также автозапуск. Без GTK, ничего не удаляет."""

import json
import math
import shlex
import sys
import time
from pathlib import Path

CHECK_EVERY = 24 * 3600   # проверка раз в сутки
REMIND_EVERY = 20 * 3600  # об одном и том же напоминаем не чаще (запас на сдвиг времени запуска)
SNOOZE_FOR = 7 * 24 * 3600  # «Напомнить через неделю»
UPDATES_REMIND_EVERY = 7 * 24 * 3600  # об одних только обновлениях напоминаем раз в неделю
FLATPAK_EVERY = 20 * 3600  # автообновление flatpak раз в день (запас на сдвиг времени запуска)
LIMIT_DEFAULT_GB, LIMIT_MIN_GB, LIMIT_MAX_GB = 2.0, 0.5, 100.0
ORDER_REMIND_EVERY = 44 * 3600  # о порядке в папках напоминаем раз в два дня (с запасом)
ORDER_DEFAULT, ORDER_MIN, ORDER_MAX = 30, 5, 1000
DESKTOP_NAME = "system-sweep.desktop"
SYSTEM_AUTOSTART = "/etc/xdg/autostart/" + DESKTOP_NAME
PROJECT = Path(__file__).resolve().parent.parent


def state_file(paths):
    return paths.log.parent / "state.json"


def load(paths):
    try:
        data = json.loads(state_file(paths).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(paths, **changes):
    """Запоминает время проверки и напоминания. Сбой записи не мешает работе."""
    data = {**load(paths), **changes}
    try:
        state_file(paths).parent.mkdir(parents=True, exist_ok=True)
        state_file(paths).write_text(json.dumps(data))
    except OSError:
        pass


def _age(paths, key, clock):
    stamp = load(paths).get(key)
    if not isinstance(stamp, (int, float)) or stamp > clock:
        return None  # не было или время ушло назад
    return clock - stamp


def check_due(paths, clock=None):
    age = _age(paths, "checked", clock if clock is not None else time.time())
    return age is None or age >= CHECK_EVERY


def remind_due(paths, clock=None):
    clock = clock if clock is not None else time.time()
    if snoozed(paths, clock):
        return False
    age = _age(paths, "reminded", clock)
    return age is None or age >= REMIND_EVERY


def health_remind_due(paths, health, clock=None):
    """Перезагрузка и упавшие службы: не чаще раза в 20 ч; одни обновления: раз в неделю."""
    if not health.attention:
        return False
    age = _age(paths, "health_reminded", clock if clock is not None else time.time())
    every = REMIND_EVERY if (health.reboot or health.failed) else UPDATES_REMIND_EVERY
    return age is None or age >= every


def snoozed(paths, clock=None, key="snooze_until"):
    """Пользователь попросил не напоминать до указанного времени."""
    until = load(paths).get(key)
    if isinstance(until, bool) or not isinstance(until, (int, float)) or not math.isfinite(until):
        return False
    clock = clock if clock is not None else time.time()
    # Дата дальше, чем на неделю вперёд, значит время ушло назад или файл испорчен.
    return clock < until <= clock + SNOOZE_FOR


def snooze(paths, clock=None):
    clock = clock if clock is not None else time.time()
    save(paths, snooze_until=clock + SNOOZE_FOR)


def order_due(paths, clock=None):
    """Порядок в папках смотрим раз в сутки."""
    age = _age(paths, "order_checked", clock if clock is not None else time.time())
    return age is None or age >= CHECK_EVERY


def order_remind_due(paths, clock=None):
    clock = clock if clock is not None else time.time()
    if snoozed(paths, clock, "order_snooze_until"):
        return False
    age = _age(paths, "order_reminded", clock)
    return age is None or age >= ORDER_REMIND_EVERY


def order_snooze(paths, clock=None):
    clock = clock if clock is not None else time.time()
    save(paths, order_snooze_until=clock + SNOOZE_FOR)


def order_limit(paths):
    """Сколько новых файлов должно набраться для напоминания; испорченное значение заменяется."""
    value = load(paths).get("order_limit")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return ORDER_DEFAULT
    return int(min(max(value, ORDER_MIN), ORDER_MAX))


def set_order_limit(paths, count):
    save(paths, order_limit=int(min(max(count, ORDER_MIN), ORDER_MAX)))


def apps_due(paths, clock=None):
    """Значки вне папок смотрим раз в сутки."""
    age = _age(paths, "apps_checked", clock if clock is not None else time.time())
    return age is None or age >= CHECK_EVERY


def apps_seen(paths):
    """Уже показанные значки; None, если проверки ещё не было (первый запуск не шумит)."""
    value = load(paths).get("apps_seen")
    if not isinstance(value, list):
        return None
    return {item for item in value if isinstance(item, str)}


def set_apps_seen(paths, ids):
    save(paths, apps_seen=sorted(set(ids)), apps_checked=time.time())


def limit_gb(paths):
    """Порог уведомления в ГБ из state.json; испорченное значение заменяется обычным."""
    value = load(paths).get("notify_gb")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return LIMIT_DEFAULT_GB
    return min(max(float(value), LIMIT_MIN_GB), LIMIT_MAX_GB)


def set_limit_gb(paths, gb):
    save(paths, notify_gb=min(max(float(gb), LIMIT_MIN_GB), LIMIT_MAX_GB))


def limit_bytes(paths):
    return int(limit_gb(paths) * 1024**3)


QUIET_DEFAULT_GB = 5.0


def quiet_enabled(paths):
    return load(paths).get("quiet") is True


def quiet_gb(paths):
    value = load(paths).get("quiet_gb")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return QUIET_DEFAULT_GB
    return min(max(float(value), LIMIT_MIN_GB), LIMIT_MAX_GB)


def set_quiet(paths, enabled, gb):
    save(paths, quiet=bool(enabled), quiet_gb=min(max(float(gb), LIMIT_MIN_GB), LIMIT_MAX_GB))


def quiet_bytes(paths):
    """Порог тихой чистки не ниже порога уведомления."""
    return int(max(quiet_gb(paths), limit_gb(paths)) * 1024**3)


def flatpak_auto_enabled(paths):
    """Автообновление flatpak выключено, пока пользователь не поставит галочку."""
    return load(paths).get("flatpak_auto") is True


def set_flatpak_auto(paths, enabled):
    save(paths, flatpak_auto=bool(enabled))


def flatpak_auto_due(paths, clock=None):
    if not flatpak_auto_enabled(paths):
        return False
    age = _age(paths, "flatpak_updated", clock if clock is not None else time.time())
    return age is None or age >= FLATPAK_EVERY


def packaged(project=PROJECT):
    """Установлено пакетом: рядом с кодом нет папки data/icons, команда system-sweep есть в системе."""
    return not (Path(project) / "data/icons").is_dir()


def desktop_entry(project=PROJECT, python=sys.executable, hidden=False):
    if hidden:  # отключает системный автозапуск из /etc/xdg/autostart
        return "[Desktop Entry]\nType=Application\nName=system-sweep\nHidden=true\n"
    lines = ["[Desktop Entry]", "Type=Application", "Name=system-sweep",
             "Comment=Подсказывает, что можно почистить"]
    if packaged(project):
        lines += ["Exec=system-sweep tray --hidden", "Icon=system-sweep"]
    else:
        local = Path(project) / "data/icons/hicolor/scalable/apps/system-sweep.svg"
        icon = str(local) if local.is_file() else "system-sweep"
        exec_line = " ".join(shlex.quote(part) for part in (python, "-m", "sweep", "tray", "--hidden"))
        lines += [f"Exec={exec_line}", f"Path={project}", f"Icon={icon}"]
    return "\n".join(lines + ["Terminal=false", "X-GNOME-Autostart-enabled=true", ""])


def autostart_file(home):
    return home / ".config/autostart" / DESKTOP_NAME


def install(home, project=PROJECT, python=sys.executable):
    target = autostart_file(home)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(desktop_entry(project, python))
    return target


def uninstall(home, project=PROJECT, system=SYSTEM_AUTOSTART):
    """Убирает автозапуск. Если он идёт из пакета, пишет отключающий файл Hidden=true."""
    target = autostart_file(home)
    if Path(system).exists() and packaged(project):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(desktop_entry(hidden=True))
        return target
    if not target.exists():
        return None
    target.unlink()
    return target
