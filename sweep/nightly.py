"""Ночное обслуживание от root.

Запускается системным таймером (system-sweep-nightly.timer) раз в сутки:
1. раз в неделю выбирает быстрые https-зеркала рядом (reflector), старый список сохраняет;
2. заранее скачивает обновления pacman в кэш (`checkupdates -d`: своя копия базы,
   система не обновляется и частичного обновления не бывает);
3. если включена автоустановка (`sudo system-sweep auto-install --on`, по умолчанию выключена),
   ставит их полным `pacman -Syu` с проверками из sweep/autoinstall.py;
4. чистит кэш пакетов (оставляет 2 версии, у удалённых пакетов ни одной) и журнал до 200 МБ.

AUR и сироты остаются на кнопке «Обновить…». Итог пишется в /var/lib/system-sweep/nightly.json,
трей показывает его уведомлением. Без GTK; все команды идут через runner, чтобы их можно
было подменить в тестах.
"""

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import autoinstall

# Хорватия и ближайшие соседи с хорошими зеркалами.
COUNTRIES = "Croatia,Slovenia,Austria,Hungary,Germany"
MIRRORS_EVERY = 7 * 24 * 3600
MIRRORS_MIN = 3  # меньше серверов: что-то пошло не так, старый список остаётся
JOURNAL_KEEP = "200M"
TIMEOUT_MIRRORS = 300
TIMEOUT_DOWNLOAD = 3600
TIMEOUT_SHORT = 300
UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4,
         "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


@dataclass
class Places:
    mirrorlist: Path = Path("/etc/pacman.d/mirrorlist")
    state: Path = Path("/var/lib/system-sweep")
    lock: Path = Path("/var/lib/pacman/db.lck")

    @property
    def result(self):
        return self.state / "nightly.json"

    @property
    def log(self):
        return self.state / "nightly.jsonl"

    @property
    def auto(self):
        return self.state / "auto-install.json"

    @property
    def backup(self):
        return self.mirrorlist.with_name(self.mirrorlist.name + ".system-sweep.bak")


@dataclass
class Night:
    time: float = 0.0
    skipped: str = ""          # почему ничего не делали (лимитный трафик, идёт установка)
    mirrors: str = ""          # updated / fresh / no-reflector / kept
    downloaded: int = 0        # сколько обновлений лежит в кэше и ждёт установки
    freed: int = 0             # байт освобождено (кэш пакетов, журнал)
    errors: dict = field(default_factory=dict)
    # Автоустановка (пусто, если выключена или ставить было нечего).
    installed: list = field(default_factory=list)   # поставленные пакеты
    install_skipped: str = ""  # почему сегодня не ставили
    install_error: str = ""    # pacman упал
    news: list = field(default_factory=list)        # непрочитанные новости Arch: [заголовок, ссылка]
    reboot: list = field(default_factory=list)      # обновилось то, после чего стоит перезагрузиться
    pacnew: list = field(default_factory=list)      # новые файлы настроек .pacnew
    snapshot: str = ""
    answered: list = field(default_factory=list)    # вопросы pacman с ответом по умолчанию

    @property
    def ok(self):
        return not self.skipped and "download" not in self.errors


def run(*cmd, timeout=TIMEOUT_SHORT):
    env = {**os.environ, "LC_ALL": "C"}
    done = subprocess.run(cmd, check=False, capture_output=True, text=True, errors="replace",
                          env=env, timeout=timeout)
    return done.returncode, done.stdout, done.stderr


def size_of(text):
    """Сумма размеров вида «12.5 MiB» в выводе paccache и journalctl."""
    total = 0
    for number, unit in re.findall(r"([\d.]+)\s*(KiB|MiB|GiB|TiB|B|K|M|G|T)\b", text):
        total += int(float(number) * UNITS[unit])
    return total


def metered(runner=run):
    """NetworkManager считает сеть лимитной (1 да, 3 похоже на да). Нет NetworkManager: не лимитная."""
    try:
        code, out, _ = runner("busctl", "get-property", "org.freedesktop.NetworkManager",
                              "/org/freedesktop/NetworkManager", "org.freedesktop.NetworkManager",
                              "Metered")
    except (OSError, subprocess.SubprocessError):
        return False
    match = re.search(r"u\s+(\d+)", out) if code == 0 else None
    return bool(match) and match[1] in ("1", "3")


def busy(places, runner=run):
    """Идёт установка или сборка: ночью не мешаем."""
    if places.lock.exists():
        return True
    try:
        code, _, _ = runner("pgrep", "-x", "yay|paru|makepkg|pacman")
    except (OSError, subprocess.SubprocessError):
        return False
    return code == 0


def servers(text):
    return [line for line in text.splitlines() if line.strip().startswith("Server =")]


def refresh_mirrors(places, runner=run, have=shutil.which, clock=None):
    """Раз в неделю: reflector пишет во временный файл, и только хороший список заменяет старый."""
    clock = clock if clock is not None else time.time()
    if not have("reflector"):
        return "no-reflector"
    try:
        if clock - places.mirrorlist.stat().st_mtime < MIRRORS_EVERY:
            return "fresh"
    except OSError:
        pass
    fresh = places.mirrorlist.with_name(places.mirrorlist.name + ".system-sweep.new")
    code, _, err = runner("reflector", "--country", COUNTRIES, "--protocol", "https",
                          "--age", "12", "--latest", "20", "--fastest", "10",
                          "--sort", "rate", "--download-timeout", "5",
                          "--save", str(fresh), timeout=TIMEOUT_MIRRORS)
    try:
        text = fresh.read_text() if code == 0 else ""
        if len(servers(text)) < MIRRORS_MIN:
            reason = err.strip() or f"reflector вернул {code}, серверов: {len(servers(text))}"
            raise RuntimeError(f"зеркала оставлены прежние: {reason}")
        if places.mirrorlist.exists():
            shutil.copy2(places.mirrorlist, places.backup)
        os.replace(fresh, places.mirrorlist)
        places.mirrorlist.chmod(0o644)
    finally:
        fresh.unlink(missing_ok=True)
    return "updated"


def download(runner=run):
    """Скачивает обновления в кэш pacman, не трогая базу системы. Сколько пакетов ждёт установки."""
    code, out, err = runner("checkupdates", "-d", timeout=TIMEOUT_DOWNLOAD)
    if code == 2:
        return 0  # обновлений нет
    if code != 0:
        raise RuntimeError(err.strip() or f"checkupdates вернул {code}")
    return len([line for line in out.splitlines() if "->" in line])


def clean_cache(runner=run):
    freed = 0
    for args in (("-rk2",), ("-ruk0",)):
        code, out, err = runner("paccache", *args)
        if code != 0:
            raise RuntimeError(err.strip() or f"paccache {args[0]} вернул {code}")
        saved = re.search(r"disk space saved:\s*([\d.]+\s*\S+)", out)
        freed += size_of(saved[1]) if saved else 0
    return freed


def vacuum_journal(runner=run):
    code, out, err = runner("journalctl", f"--vacuum-size={JOURNAL_KEEP}")
    if code != 0:
        raise RuntimeError(err.strip() or f"journalctl вернул {code}")
    freed = re.search(r"freed\s+([\d.]+\s*\S+)", out + err)
    return size_of(freed[1]) if freed else 0


def auto_install(result, places, runner=run, install=autoinstall.install):
    """Ставит скачанное, если пользователь включил автоустановку. Итог в полях result."""
    setting = autoinstall.load_setting(places.auto)
    if not setting.enabled or not result.downloaded or "download" in result.errors:
        return
    done = install(setting, runner)
    result.installed = done.installed
    result.install_skipped = done.skipped
    result.install_error = done.error
    result.news = done.news
    result.reboot = done.reboot
    result.pacnew = done.pacnew
    result.snapshot = done.snapshot
    result.answered = done.answered


def night(places=None, runner=run, have=shutil.which, clock=None, install=autoinstall.install):
    """Один проход. Сбой одного шага не останавливает остальные и попадает в errors."""
    places = places or Places()
    result = Night(time=clock if clock is not None else time.time())
    if metered(runner):
        result.skipped = "лимитный трафик"
        return result
    if busy(places, runner):
        result.skipped = "идёт установка или сборка пакетов"
        return result
    try:
        result.mirrors = refresh_mirrors(places, runner, have, result.time)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        result.mirrors = "kept"
        result.errors["mirrors"] = str(exc)
    try:
        result.downloaded = download(runner)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        result.errors["download"] = str(exc)
    try:
        auto_install(result, places, runner, install)
    except Exception as exc:  # noqa: BLE001  автоустановка не должна сорвать чистку
        result.install_error = f"{type(exc).__name__}: {exc}"
    for key, step in (("cache", clean_cache), ("journal", vacuum_journal)):
        try:
            result.freed += step(runner)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            result.errors[key] = str(exc)
    return result


def save(result, places):
    """Итог для трея (читается без root) и строка в журнал."""
    places.state.mkdir(parents=True, exist_ok=True)
    places.state.chmod(0o755)
    data = json.dumps(asdict(result), ensure_ascii=False)
    tmp = places.result.with_suffix(".tmp")
    tmp.write_text(data)
    tmp.chmod(0o644)
    os.replace(tmp, places.result)
    with open(places.log, "a", encoding="utf-8") as journal:
        journal.write(data + "\n")


def load(path=None):
    """Последний итог или None. Для трея: только чтение."""
    try:
        data = json.loads((path or Places().result).read_text())
        return Night(**{key: data[key] for key in Night.__dataclass_fields__ if key in data})
    except (OSError, ValueError, TypeError):
        return None


def human(size):
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.0f} {unit}" if unit in ("Б", "КБ") else f"{size:.1f} {unit}".replace(".", ",")
        size /= 1024
    return ""


def text(result, button=False):
    """Одна-две строки для уведомления и консоли."""
    if result.skipped:
        return f"Ночное обслуживание пропущено: {result.skipped}"
    parts = []
    if result.installed:
        parts.append(f"поставлено обновлений: {len(result.installed)}")
    elif result.downloaded:
        parts.append(f"скачано обновлений: {result.downloaded}, поставить можно кнопкой «Обновить…»")
    else:
        parts.append("новых обновлений нет")
    if result.freed:
        parts.append(f"освобождено {human(result.freed)}")
    if result.mirrors == "updated":
        parts.append("зеркала обновлены")
    line = "Ночью: " + "; ".join(parts)
    if result.errors:
        names = {"mirrors": "зеркала", "download": "скачивание", "cache": "кэш пакетов",
                 "journal": "журнал"}
        line += ". Не получилось: " + ", ".join(names.get(k, k) for k in result.errors)
    return line + install_text(result, button)


def install_text(result, button=False):
    """Хвост про автоустановку: что не поставилось и что сделать руками."""
    lines = []
    if result.install_error:
        lines.append(f"Автоустановка не прошла: {result.install_error}. Посмотрите в терминале "
                     "(кнопка «Обновить…»)")
    elif result.install_skipped:
        lines.append(f"Автоустановка отложена: {result.install_skipped}")
        if result.news:
            lines.append("Прочитайте новость (кнопка «Новости Arch»), затем нажмите «Прочитано»" if button
                         else "Прочитайте новость на archlinux.org/news, затем: "
                         "sudo system-sweep auto-install --news-read")
    if result.installed and result.answered:
        lines.append("pacman спросил, ответ по умолчанию: " + "; ".join(result.answered))
    if result.reboot:
        lines.append("Перезагрузитесь, когда удобно: обновились " + ", ".join(result.reboot))
    if result.pacnew:
        lines.append("Новые файлы настроек, сравните сами: " + ", ".join(result.pacnew))
    return "".join("\n" + line for line in lines)
