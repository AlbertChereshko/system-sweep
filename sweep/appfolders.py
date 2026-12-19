"""Значки приложений вне папок GNOME. Только чтение: ничего не двигает и не скрывает."""

import ast
import os
import re
import subprocess
from pathlib import Path

BASE = "org.gnome.desktop.app-folders"
FOLDER = BASE + ".folder:/org/gnome/desktop/app-folders/folders/{}/"


def gsettings(*args):
    out = subprocess.run(["gsettings", *args], capture_output=True, text=True, timeout=10, check=True)
    return out.stdout


def _value(run, *args):
    try:
        value = ast.literal_eval(run(*args).strip().removeprefix("@as "))
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError):
        return []
    return value if isinstance(value, list) else []


def folders(run=gsettings):
    """Для каждой папки обзора: явный список, категории и исключения."""
    result = []
    for key in _value(run, "get", BASE, "folder-children"):
        schema = FOLDER.format(key)
        result.append({name: set(_value(run, "get", schema, name))
                       for name in ("apps", "categories", "excluded-apps")})
    return result


def desktop_dirs(home, environ=os.environ):
    data = Path(environ.get("XDG_DATA_HOME") or home / ".local/share")
    system = [Path(p) for p in (environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":") if p]
    flatpak = [home / ".local/share/flatpak/exports/share", Path("/var/lib/flatpak/exports/share")]
    seen, result = set(), []
    for base in [data, *flatpak, *system]:
        if base not in seen:
            seen.add(base)
            result.append(base / "applications")
    return result


def _field(section, key):
    match = re.search(rf"^{key}=(.*)$", section, re.MULTILINE)
    return match.group(1).strip() if match else ""


def visible_apps(dirs):
    """{id: (название, категории)}; как в обзоре: без NoDisplay, Hidden и чужих окружений."""
    apps = {}
    for directory in dirs:
        for file in sorted(directory.glob("*.desktop")):
            if file.name in apps:
                continue  # первый в порядке поиска главнее: пользовательский файл перекрывает системный
            try:
                text = file.read_text(errors="replace")
            except OSError:
                continue
            section = text.split("[Desktop Entry]", 1)[-1].split("\n[", 1)[0]
            only = _field(section, "OnlyShowIn")
            hidden = (_field(section, "NoDisplay") == "true" or _field(section, "Hidden") == "true"
                      or _field(section, "Type") not in ("Application", "")
                      or (only and "GNOME" not in only.split(";")))
            apps[file.name] = None if hidden else (
                _field(section, "Name") or file.stem, set(filter(None, _field(section, "Categories").split(";"))))
    return {key: value for key, value in apps.items() if value}


def unfiled(home, run=gsettings, dirs=None):
    """Значки, которых нет ни в одной папке, по названию. Если GNOME не отвечает, пусто."""
    groups = folders(run)
    if not groups:
        return []
    placed = set().union(*(g["apps"] for g in groups))
    found = []
    for app_id, (name, categories) in visible_apps(dirs or desktop_dirs(home)).items():
        if app_id in placed:
            continue
        if any(app_id not in g["excluded-apps"] and g["categories"] & categories for g in groups):
            continue  # папка берёт приложение по категории, как в обзоре
        found.append((app_id, name))
    return sorted(found, key=lambda item: item[1].lower())


def new_ones(items, seen):
    return [item for item in items if item[0] not in seen]
