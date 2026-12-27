"""Бережёт вид папок приложений GNOME (расширение Blur my Shell) после обновлений. Без GTK.

Обновление расширения иногда переписывает настройки: текст в папках становится чёрным
на тёмном. Поэтому запоминаем настройки вместе с версией расширения. Версия та же, а
настройки другие: их поменял пользователь, запоминаем новые. Версия сменилась: возвращаем
прежние, но только те, у которых в схеме осталось то же описание. Если расширение
перенумеровало варианты, старое число значит уже другое: такое не трогаем, а сообщаем.
"""

import json
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .scanner import run

UUID = "blur-my-shell@aunetx"
ROOT_SCHEMA = "org.gnome.shell.extensions.blur-my-shell"
SCHEMA = ROOT_SCHEMA + ".appfolder"
KEYS = {
    "blur": "размытие папок",
    "override-background": "свой фон папки",
    "style-dialogs": "цвет текста",
    "pipeline-auto-mode": "автовыбор эффекта",
    "pipeline": "эффект фона",
    "blur-behind-folders": "размытие позади папки",
}


class LookError(Exception):
    """Настройки не прочитаны или не записаны."""


@dataclass
class Result:
    restored: list = field(default_factory=list)  # вернули прежнее значение
    doubtful: list = field(default_factory=list)  # изменилось, но вернуть нельзя: смысл другой
    learned: bool = False                         # запомнили новые настройки


def folder(home, system=Path("/usr/share/gnome-shell/extensions")):
    """Папка расширения: своя у пользователя важнее системной."""
    for root in (Path(home) / ".local/share/gnome-shell/extensions", Path(system)):
        if (root / UUID / "metadata.json").is_file():
            return root / UUID
    return None


def _gsettings(ext, runner, action, schema, *rest):
    schemas = ext / "schemas"
    where = ("--schemadir", str(schemas)) if (schemas / "gschemas.compiled").is_file() else ()
    try:
        code, out, err = runner("gsettings", *where, action, schema, *rest, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LookError(f"gsettings не сработал: {exc}") from exc
    if code:
        raise LookError(err.strip() or f"gsettings {action} {' '.join(rest)}: код {code}")
    return out.strip()


def _meanings(ext):
    """Описание каждой настройки из схемы: по нему видно, что значения значат то же самое."""
    try:
        files = sorted((ext / "schemas").glob("*.gschema.xml"))
        found = {}
        for file in files:
            for schema in ET.parse(file).getroot().iter("schema"):
                if schema.get("id") != SCHEMA:
                    continue
                for key in schema.iter("key"):
                    found[key.get("name")] = " ".join(
                        [key.get("type") or ""] + (key.findtext("summary") or "").split())
        return found
    except (OSError, ET.ParseError) as exc:
        raise LookError(f"схема расширения не прочитана: {exc}") from exc


def read(ext, runner=run):
    """Снимок: версии расширения и его настроек, значения и их описания."""
    try:
        version = json.loads((ext / "metadata.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError, AttributeError) as exc:
        raise LookError(f"версия расширения не прочитана: {exc}") from exc
    meanings = _meanings(ext)
    keys = [key for key in KEYS if key in meanings]
    if not keys:
        raise LookError("в расширении не нашлось настроек папок")
    return {
        "mark": [str(version), _gsettings(ext, runner, "get", ROOT_SCHEMA, "settings-version")],
        "values": {key: _gsettings(ext, runner, "get", SCHEMA, key) for key in keys},
        "meanings": {key: meanings[key] for key in keys},
    }


def valid(saved):
    return (isinstance(saved, dict) and isinstance(saved.get("mark"), list)
            and all(isinstance(saved.get(part), dict) for part in ("values", "meanings")))


def check(ext, saved, runner=run):
    """Сверяет вид с запомненным и возвращает (Result, что запомнить теперь)."""
    now = read(ext, runner)
    if not valid(saved):
        return Result(learned=True), now
    if saved["mark"] == now["mark"]:
        return Result(learned=saved["values"] != now["values"]), now
    result = Result()
    changed = [key for key in KEYS
               if key in saved["values"] and saved["values"][key] != now["values"].get(key)]
    effects = _gsettings(ext, runner, "get", ROOT_SCHEMA, "pipelines") if "pipeline" in changed else ""
    for key in changed:
        value = saved["values"][key]
        same = key in now["values"] and saved["meanings"].get(key) == now["meanings"][key]
        if not same or (key == "pipeline" and f"{value}:" not in effects):
            result.doubtful.append(key)
            continue
        _gsettings(ext, runner, "set", SCHEMA, key, value)
        # gsettings может ответить успехом и без записи, поэтому читаем обратно.
        if _gsettings(ext, runner, "get", SCHEMA, key) != value:
            raise LookError(f"настройка «{KEYS[key]}» не записалась")
        now["values"][key] = value
        result.restored.append(key)
    return result, now


def text(result):
    """Итог для уведомления; пустая строка, если сообщать нечего."""
    def names(keys):
        return ", ".join(KEYS[key] for key in keys)

    lines = []
    if result.restored:
        lines.append(f"Blur my Shell обновилось, вид папок возвращён: {names(result.restored)}.")
    if result.doubtful:
        lines.append(f"Blur my Shell изменило настройки папок ({names(result.doubtful)}), "
                     "вернуть их сам не могу: проверьте вид папок.")
    return "\n".join(lines)
