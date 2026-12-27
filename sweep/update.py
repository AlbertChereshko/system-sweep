"""Кнопка «Обновить систему»: часть от пользователя.

1. Запускает /usr/lib/system-sweep/update-root через pkexec (pacman, сироты, системный
   flatpak, кэш; см. update_root.py) и читает его события.
2. Обновляет flatpak пользователя и убирает его неиспользуемое (это без root).
3. Считает обновления AUR: их ставит yay в терминале, он спросит пароль один раз,
   вопросов Y/n не будет (`--noconfirm`, меню чистки и сравнения выключены).

Пароль для шага 1 не спрашивается, только если пользователь сам поставил правило polkit
командой `sudo system-sweep one-click --on` (только для него и только для update-root).
Без GTK; команды через runner и popen.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from . import health
from .scanner import run

ROOT_TOOL = Path("/usr/lib/system-sweep/update-root")
ACTION = "org.albert.systemsweep.update"
NEWS_TOOL = Path("/usr/lib/system-sweep/news-root")
NEWS_ACTION = "org.albert.systemsweep.news"
RULE = Path("/etc/polkit-1/rules.d/50-system-sweep-update.rules")
# Папка правил polkit закрыта для чтения обычному пользователю, поэтому отметка лежит рядом.
MARK = Path("/var/lib/system-sweep/one-click")
USER_NAME = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
AUR = ("yay -Sua --sudoloop --noconfirm --answerclean None --answerdiff None "
       "--answeredit None --removemake")
PKEXEC_CODES = {126: "запрос пароля отменён", 127: "pkexec не дал прав (отказ или некому спросить пароль)"}


def available(tool=ROOT_TOOL):
    """Установлено пакетом: без update-root кнопка открывает терминал, как раньше."""
    return tool.exists()


def rule_text(user):
    if not USER_NAME.match(user or ""):
        raise ValueError(f"странное имя пользователя: {user!r}")
    return f"""// system-sweep: кнопка «Обновить систему» без пароля, только для {user}.
// Разрешает одну программу: {ROOT_TOOL} (действие {ACTION}).
// Убрать: sudo system-sweep one-click --off
polkit.addRule(function(action, subject) {{
    if (action.id == "{ACTION}" && subject.user == "{user}" &&
        subject.local && subject.active) {{
        return polkit.Result.YES;
    }}
}});
"""


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.chmod(0o644)
    os.replace(tmp, path)


def enable(user, path=RULE, mark=MARK):
    write(path, rule_text(user))
    write(mark, user + "\n")


def disable(path=RULE, mark=MARK):
    path.unlink(missing_ok=True)
    mark.unlink(missing_ok=True)


def enabled_for(mark=MARK):
    """Для кого кнопка без пароля ("" — пароль спрашивается). Читается без root."""
    try:
        return mark.read_text().strip()
    except OSError:
        return ""


def root_run(on_event, popen=subprocess.Popen, tool=ROOT_TOOL):
    """pkexec update-root; каждое событие в on_event(dict). Возвращает итог от root."""
    summary, lines = None, []
    with popen(["pkexec", str(tool)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            try:
                data = json.loads(line)
                data["step"], data["event"]  # noqa: B018  проверка формата
            except (ValueError, KeyError, TypeError):
                lines.append(line)
                continue
            if data["step"] == "summary":
                summary = data
            else:
                on_event(data)
    code = process.returncode
    if summary is None:
        reason = PKEXEC_CODES.get(code, f"pkexec вернул {code}")
        tail = " ".join(line for line in lines[-3:] if line.strip())
        summary = {"error": f"{reason}. {tail}".strip(), "installed": [], "errors": {}}
    return summary


def news_run(runner=run, tool=NEWS_TOOL):
    """pkexec news-root: отметить показанные новости. {"marked": [...], "error": ""}."""
    try:
        code, out, err = runner("pkexec", str(tool), timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"marked": [], "error": f"pkexec не запустился или не дождался пароля ({type(exc).__name__})"}
    try:
        data = json.loads(out.strip().splitlines()[-1])
        return {"marked": list(data["marked"]), "error": str(data["error"])}
    except (ValueError, KeyError, TypeError, IndexError):
        reason = PKEXEC_CODES.get(code, f"pkexec вернул {code}")
        lines = [line for line in err.splitlines() if line.strip()]
        return {"marked": [], "error": f"{reason}. {lines[-1] if lines else ''}".strip()}


def user_flatpak(runner=run, have=shutil.which):
    """flatpak пользователя: обновить и убрать неиспользуемое. Ошибку отдаёт строкой."""
    if not have("flatpak"):
        return ""
    for args in (("update", "--user", "-y", "--noninteractive"),
                 ("uninstall", "--user", "--unused", "-y", "--noninteractive")):
        code, out, err = runner("flatpak", *args, timeout=3600)
        if code != 0:
            lines = [line for line in (err or out).splitlines() if line.strip()]
            return lines[-1] if lines else f"flatpak {args[0]}: код {code}"
    return ""


def aur_pending(runner=run, have=shutil.which):
    if not have("yay"):
        return 0
    try:
        return health.aur_updates(runner)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return 0


def aur_script():
    return (f"echo {shlex.quote('Выполняю: ' + AUR)}; echo; {AUR}; "
            "echo; read -r -p 'Готово. Enter закроет окно. '")


def aur_terminal(have=shutil.which):
    for name, flag in health.TERMINALS:
        if have(name):
            return [name, flag, "bash", "-c", aur_script()]
    return None


def text(summary, flatpak_error="", aur=0, button=False):
    """Итог для уведомления и консоли: первая строка главное, дальше что сделать."""
    lines = []
    installed = summary.get("installed") or []
    if summary.get("error"):
        lines.append(f"Обновление не прошло: {summary['error']}")
    elif summary.get("skipped"):
        lines.append(f"Обновление остановлено: {summary['skipped']}")
        if summary.get("news"):
            lines.append("Прочитайте новость (кнопка «Новости Arch»), затем нажмите «Прочитано»" if button
                         else "Прочитайте новость (кнопка «Новости Arch»), затем: "
                         "sudo system-sweep auto-install --news-read и снова «Обновить систему»")
    elif installed:
        lines.append(f"Система обновлена: пакетов {len(installed)}")
    else:
        lines.append("Система уже свежая")
    if summary.get("answered") and installed:
        lines.append("pacman спросил, ответ по умолчанию: " + "; ".join(summary["answered"]))
    if summary.get("orphans"):
        lines.append("Убраны ненужные пакеты: " + ", ".join(summary["orphans"]))
    if summary.get("reboot"):
        lines.append("Перезагрузитесь, когда удобно: обновились " + ", ".join(summary["reboot"]))
    if summary.get("pacnew"):
        lines.append("Новые файлы настроек, сравните сами: " + ", ".join(summary["pacnew"]))
    names = {"orphans": "ненужные пакеты", "flatpak": "flatpak", "cache": "кэш пакетов"}
    errors = [names.get(key, key) for key in summary.get("errors") or {}]
    if flatpak_error:
        errors.append("flatpak пользователя")
    if errors:
        lines.append("Не получилось: " + ", ".join(errors))
    if aur:
        lines.append(f"AUR: обновлений {aur}, ставятся в терминале (yay спросит пароль один раз)")
    return "\n".join(lines)
