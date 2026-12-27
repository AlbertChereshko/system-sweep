"""Автоустановка обновлений pacman ночью. Выключена, пока пользователь не включит её сам.

Вызывается из ночного обслуживания (от root, после скачивания обновлений). Ставит только
полное обновление `pacman -Syu` и только если всё спокойно:

1. включено командой `sudo system-sweep auto-install --on`;
2. ноутбук от сети (не от батареи) и места хватает (/ и отдельный /boot);
3. на archlinux.org нет новостей новее прочитанных (новость бывает о ручных шагах);
4. пробный прогон на своей копии базы не нашёл конфликта пакетов, IgnorePkg и ошибки
   зависимостей. Обычные вопросы (замена пакета, ключ, выбор) получают ответ по умолчанию;
5. если есть snapper или timeshift, сначала снимок (не получился: не ставим).

Не трогает AUR (чужой PKGBUILD собирается без вашего взгляда), не перезагружает,
не сливает .pacnew. Без GTK; все команды через runner, сеть через fetch, для тестов.
"""

import email.utils
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from pathlib import Path

NEWS_URL = "https://archlinux.org/feeds/news/"
NEWS_PAGE = "https://archlinux.org/news/"
NEWS_LIMIT = 2 * 1024**2
MIN_FREE_ROOT = 3 * 1024**3
MIN_FREE_BOOT = 100 * 1024**2
TIMEOUT_SYNC = 600
TIMEOUT_INSTALL = 3600
TIMEOUT_SNAPSHOT = 1800
PACMAN_LOCAL = Path("/var/lib/pacman/local")
SNAPSHOT_NOTE = "system-sweep: перед обновлением"

# После них стоит перезагрузиться: ядро, загрузка, графика, сам systemd.
REBOOT = {"linux", "linux-lts", "linux-zen", "linux-hardened", "linux-rt", "systemd",
          "systemd-libs", "glibc", "mesa", "nvidia", "nvidia-open", "nvidia-dkms", "nvidia-utils",
          "intel-ucode", "amd-ucode", "mutter", "gnome-shell", "dbus", "dbus-broker",
          "xorg-server", "xorg-xwayland", "wayland"}
KERNELS = {"linux", "linux-lts", "linux-zen", "linux-hardened", "linux-rt"}
# Строки пробного прогона, которые не вопрос: остальное с «::» значит, pacman что-то спросил бы.
CALM = (":: Synchronizing package databases", ":: Starting full system upgrade")
# Хуки pacman, которые сами делают снимок перед обновлением.
SNAPSHOT_HOOKS = ("snap-pac", "timeshift-autosnap", "snapper")
TARGET = re.compile(r"^([a-z0-9@_+][a-z0-9@._+-]*) (\S*\d\S*)$")


def reboot_wanted(names):
    return sorted(name for name in names
                  if name in REBOOT or name.startswith("linux-firmware"))


@dataclass
class Setting:
    enabled: bool = False
    since: float = 0.0       # когда включили
    news_read: float = 0.0   # дата самой новой прочитанной новости Arch


@dataclass
class Install:
    installed: list = field(default_factory=list)   # имена пакетов
    skipped: str = ""      # почему не ставили (не ошибка: просто не сегодня)
    error: str = ""        # ставили, но pacman упал
    news: list = field(default_factory=list)        # непрочитанные новости: [заголовок, ссылка]
    reboot: list = field(default_factory=list)      # что обновилось из требующего перезагрузки
    pacnew: list = field(default_factory=list)      # новые файлы настроек рядом со старыми
    snapshot: str = ""     # snapper / timeshift / hook / none
    answered: list = field(default_factory=list)    # вопросы pacman, на которые ушёл ответ по умолчанию


def load_setting(path):
    try:
        data = json.loads(Path(path).read_text())
        return Setting(**{key: data[key] for key in Setting.__dataclass_fields__ if key in data})
    except (OSError, ValueError, TypeError):
        return Setting()


def save_setting(path, setting):
    """Читать может трей (без root), менять только root."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(setting.__dict__, ensure_ascii=False))
    tmp.chmod(0o644)
    os.replace(tmp, path)


def fetch(url=NEWS_URL, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": "system-sweep"})
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        return answer.read(NEWS_LIMIT)


def parse_news(data):
    """Новости из RSS: [(время, заголовок, ссылка)], новые первыми."""
    items = []
    for item in ElementTree.fromstring(data).iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        stamp = email.utils.parsedate_to_datetime((item.findtext("pubDate") or "").strip())
        items.append((stamp.timestamp(), title, link))
    return sorted(items, reverse=True)


def news(get=fetch):
    return parse_news(get())


def unread(items, setting):
    return [item for item in items if item[0] > setting.news_read]


LOW_BATTERY = 30  # процентов: ниже кнопка не начинает обновление от батареи


def battery_level(supply=Path("/sys/class/power_supply")):
    """Заряд батареи в процентах, если ноутбук от батареи; None от сети или без батареи."""
    if not on_battery(supply):
        return None
    for entry in sorted(supply.iterdir()):
        try:
            if (entry / "type").read_text().strip() == "Battery":
                return int((entry / "capacity").read_text().strip())
        except (OSError, ValueError):
            continue
    return None


def on_battery(supply=Path("/sys/class/power_supply")):
    """Есть батарея и нет включённой сети. Нет батареи (или не прочитать): считаем, что от сети."""
    mains, battery = False, False
    try:
        entries = list(supply.iterdir())
    except OSError:
        return False
    for entry in entries:
        try:
            kind = (entry / "type").read_text().strip()
        except OSError:
            continue
        if kind == "Battery":
            battery = True
        elif kind in ("Mains", "USB"):
            try:
                mains = mains or (entry / "online").read_text().strip() == "1"
            except OSError:
                pass
    return battery and not mains


def free_space(path, usage=shutil.disk_usage):
    return usage(path).free


def human(size):
    return f"{size / 1024**3:.1f} ГБ".replace(".", ",") if size >= 1024**3 \
        else f"{size / 1024**2:.0f} МБ"


def stop_question(text):
    """Вопрос, на который ответ по умолчанию не годится: остановиться и сказать человеку.

    Конфликт («удалить X ради Y? [y/N]»): по умолчанию «нет», pacman всё равно бросит обновление.
    IgnorePkg («ставить всё равно? [Y/n]»): пакет вы сами держите старым, «да» было бы против вас.
    Остальное (замена пакета, ключ, выбор из нескольких с вариантом 1) отвечается по умолчанию.
    """
    low = text.lower()
    return "conflict" in low or "ignorepkg" in low or "ignoregroup" in low or "anyway" in low


def preflight(runner, local=PACMAN_LOCAL):
    """Пробный прогон на своей копии базы (как checkupdates): система не трогается.

    Возвращает (имена пакетов, причина отказа, вопросы с ответом по умолчанию). Причина не
    пустая: конфликт пакетов, IgnorePkg, ошибка зависимостей или сбой самого прогона.
    """
    tmp = Path(tempfile.mkdtemp(prefix="system-sweep-db-"))
    try:
        # pacman 7 качает базы не от root, а от пользователя alpm (DownloadUser в pacman.conf).
        # mkdtemp создаёт папку 0700, alpm в неё не попадает, и -Sy падает с
        # «failed to retrieve some files». Открываем папку и sync на чтение и проход.
        tmp.chmod(0o755)
        (tmp / "sync").mkdir(mode=0o755)
        (tmp / "sync").chmod(0o755)
        (tmp / "local").symlink_to(local)
        base = ("--dbpath", str(tmp), "--logfile", "/dev/null", "--noconfirm")
        code, out, err = runner("pacman", "-Sy", *base, timeout=TIMEOUT_SYNC)
        if code != 0:
            return [], "не обновилась копия базы: " + last_line(err or out, code), []
        code, out, err = runner("pacman", "-Sup", *base, "--print-format", "%n %v",
                                timeout=TIMEOUT_SYNC)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    names, stops, answered = [], [], []
    for line in (out + "\n" + err).splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("::"):
            if not text.startswith(CALM):
                question = text.lstrip(": ")
                (stops if stop_question(question) else answered).append(question)
        elif text.startswith("error:"):
            stops.append(text)
        elif TARGET.match(text):
            names.append(TARGET.match(text)[1])
    if stops:
        return names, "нужно ваше решение: " + stops[0], answered
    if code != 0:
        return names, "пробный прогон не прошёл: " + last_line(err or out, code), answered
    return names, "", answered


def last_line(text, code):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else f"код {code}"


def snapshot_tool(have=shutil.which, hooks=(Path("/usr/share/libalpm/hooks"), Path("/etc/pacman.d/hooks")),
                  snapper_root=Path("/etc/snapper/configs/root"),
                  timeshift_conf=Path("/etc/timeshift/timeshift.json")):
    for folder in hooks:
        try:
            if any(mark in entry.name for entry in folder.iterdir() for mark in SNAPSHOT_HOOKS):
                return "hook"
        except OSError:
            continue
    if have("snapper") and snapper_root.exists():
        return "snapper"
    if have("timeshift") and timeshift_conf.exists():
        return "timeshift"
    return "none"


def take_snapshot(tool, runner):
    if tool == "snapper":
        cmd = ("snapper", "-c", "root", "create", "--type", "single",
               "--cleanup-algorithm", "number", "--description", SNAPSHOT_NOTE)
    elif tool == "timeshift":
        cmd = ("timeshift", "--create", "--scripted", "--comments", SNAPSHOT_NOTE, "--tags", "D")
    else:
        return
    code, out, err = runner(*cmd, timeout=TIMEOUT_SNAPSHOT)
    if code != 0:
        raise RuntimeError(f"снимок {tool} не сделан: " + last_line(err or out, code))


def pacnew_files(text):
    found = []
    for line in text.splitlines():
        if "installed as" in line and ".pacnew" in line:
            found.append(line.rsplit(" ", 1)[-1].strip().rstrip("."))
    return found


def install(setting, runner, get=fetch, have=shutil.which, battery=on_battery, usage=shutil.disk_usage,
            is_mount=os.path.ismount, snapshots=snapshot_tool, button=False, level=battery_level):
    """Один заход. Не бросает: всё, что пошло не так, в skipped или error.

    Ночью (button=False) нужна включённая автоустановка и сеть, проверки всегда.
    По кнопке «Обновить систему» (button=True) пользователь рядом: от батареи можно, если
    заряд не ниже LOW_BATTERY. Остальные проверки одни и те же.
    """
    result = Install()
    if not button and not setting.enabled:
        result.skipped = "выключена"
        return result
    if not button and battery():
        result.skipped = "ноутбук от батареи"
        return result
    if button:
        charge = level()
        if charge is not None and charge < LOW_BATTERY:
            result.skipped = f"заряд {charge}%, подключите зарядку"
            return result
    root_free = free_space("/", usage)
    if root_free < MIN_FREE_ROOT:
        result.skipped = f"мало места на диске: свободно {human(root_free)}, нужно {human(MIN_FREE_ROOT)}"
        return result
    try:
        fresh = unread(news(get), setting)
    except Exception as exc:  # noqa: BLE001  нет сети, сайт молчит, кривой RSS: не рискуем
        result.skipped = f"не удалось проверить новости Arch ({type(exc).__name__})"
        return result
    if fresh:
        result.news = [[title, link] for _, title, link in fresh]
        more = f" (и ещё {len(fresh) - 1})" if len(fresh) > 1 else ""
        result.skipped = "на archlinux.org новость: " + fresh[0][1] + more
        return result
    try:
        names, refuse, result.answered = preflight(runner)
    except (OSError, subprocess.SubprocessError) as exc:
        names, refuse = [], f"пробный прогон не запустился: {exc}"
    if refuse:
        result.skipped = refuse
        return result
    if not names:
        return result  # ставить нечего
    if KERNELS & set(names) and is_mount("/boot"):
        boot_free = free_space("/boot", usage)
        if boot_free < MIN_FREE_BOOT:
            result.skipped = f"мало места в /boot для ядра: свободно {human(boot_free)}"
            return result
    result.snapshot = snapshots(have)
    try:
        take_snapshot(result.snapshot, runner)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        result.skipped = str(exc)
        return result
    # Только полное обновление: база и пакеты вместе, частичного не бывает.
    try:
        code, out, err = runner("pacman", "-Syu", "--noconfirm", timeout=TIMEOUT_INSTALL)
    except (OSError, subprocess.SubprocessError) as exc:
        result.error = f"pacman не запустился: {exc}"
        return result
    result.pacnew = pacnew_files(out + "\n" + err)
    if code != 0:
        result.error = last_line(err or out, code)
        return result
    result.installed = names
    result.reboot = reboot_wanted(names)
    return result


def turn_on(setting, get=fetch, clock=None):
    """Включает. Новости, которые уже есть, считаются прочитанными; возвращает их для показа."""
    now = clock if clock is not None else time.time()
    items = news(get)
    setting.enabled = True
    setting.since = now
    setting.news_read = max([setting.news_read] + [item[0] for item in items])
    return items


def mark_read(setting, get=fetch):
    """Все новости на сайте сейчас считаются прочитанными. Возвращает непрочитанные до этого."""
    items = news(get)
    fresh = unread(items, setting)
    setting.news_read = max([setting.news_read] + [item[0] for item in items])
    return fresh


def mark_shown(setting, links, get=fetch):
    """Отмечает прочитанными новости из уведомления (по ссылкам), не всё, что есть на сайте.

    Вышедшее позже показанного остаётся непрочитанным и снова остановит обновление.
    Возвращает новости, которые были непрочитанными и теперь отмечены.
    """
    items = news(get)
    # Прочитанное задаётся одной датой, поэтому не поднимаем её до новости, которую не показывали.
    hidden = min((stamp for stamp, _, link in unread(items, setting) if link not in links),
                 default=float("inf"))
    upto = max((stamp for stamp, _, link in items if link in links and stamp < hidden), default=None)
    if upto is None:
        return []
    marked = [item for item in unread(items, setting) if item[0] <= upto]
    setting.news_read = max(setting.news_read, upto)
    return marked
