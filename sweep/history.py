"""Что запоминает программа: размеры по дням, сколько очищено и какие пункты вы снимаете.

Всё хранится в history.json рядом с журналом, наружу ничего не уходит. Модуль ничего не удаляет,
кроме записей старше KEEP_DAYS в собственном файле. Сбой чтения или записи не мешает работе.
Вызывать только из потока GTK: чтение и запись файла не защищены от одновременных вызовов.
"""

import json
import math
import os
from datetime import date, timedelta
from itertools import pairwise

from .text import human

KEEP_DAYS = 90
WINDOW = 30                  # за сколько дней показывать тренд
WEEK = 7
MAX_GAP = 10                 # опорная точка недели старше этого (ноутбук не включали): не считаем
MIN_BASE_DAYS = 14           # меньше истории: «обычного» темпа ещё нет, подсказку не показываем
FAST_FACTOR = 2              # быстрее обычного: минимум вдвое
FAST_MIN = 1024**3           # и не меньше гигабайта за неделю
DECLINED_AFTER = 2           # столько раз подряд сняли галочку: дальше пункт не отмечается сам


def history_file(paths):
    return paths.log.parent / "history.json"


def load(paths):
    try:
        data = json.loads(history_file(paths).read_text())
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        data = {}
    for key in ("totals", "freed", "declined"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def _write(paths, data):
    target = history_file(paths)
    temp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps(data))
        os.replace(temp, target)  # обрезанного файла не бывает: либо старый, либо новый
    except OSError:
        pass


def _number(value):
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    return value if ok and math.isfinite(value) and value >= 0 else None


def _day(text):
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def record_total(paths, total, today=None):
    """Размер на сегодня: одна запись в сутки, повторная проверка её обновляет."""
    today = today or date.today()
    data = load(paths)
    key = today.isoformat()
    # За сутки хранится пик: после очистки повторная проверка не должна стереть то, что набежало.
    data["totals"][key] = max(int(total), _number(data["totals"].get(key)) or 0)
    cutoff = today - timedelta(days=KEEP_DAYS)
    for name in ("totals", "freed"):
        data[name] = {d: v for d, v in data[name].items()
                      if (day := _day(d)) is not None and cutoff <= day <= today}
    _write(paths, data)


def record_freed(paths, size, today=None):
    today = (today or date.today()).isoformat()
    data = load(paths)
    data["freed"][today] = (_number(data["freed"].get(today)) or 0) + int(size)
    _write(paths, data)


def record_decision(paths, offered, chosen):
    """Предлагали отметить offered, оставили chosen: снятые считаем, оставленные обнуляем."""
    data = load(paths)
    data["declined"] = {k: v for k, v in data["declined"].items()
                        if isinstance(k, str) and _number(v) is not None}  # мусор не копим
    for key in offered:
        if key in chosen:
            data["declined"][key] = 0
        else:
            data["declined"][key] = (_number(data["declined"].get(key)) or 0) + 1
    _write(paths, data)


def declined_keys(paths):
    return {key for key, count in load(paths)["declined"].items()
            if (_number(count) or 0) >= DECLINED_AFTER}


def _series(paths, today, days):
    """Размеры за последние days дней по порядку: [(дата, размер)]."""
    since = today - timedelta(days=days)
    points = []
    for text, value in load(paths)["totals"].items():
        day, size = _day(text), _number(value)
        if day is not None and size is not None and since <= day <= today:
            points.append((day, size))
    return sorted(points)


def _growth(points):
    """Сколько набежало: сумма подъёмов между соседними проверками, спады (очистка) не считаются."""
    return sum(max(0, b[1] - a[1]) for a, b in pairwise(points))


def trend_text(paths, today=None):
    today = today or date.today()
    points = _series(paths, today, WINDOW)
    if len(points) < 2:
        return ""
    span = (points[-1][0] - points[0][0]).days
    freed = sum(_number(v) or 0 for d, v in load(paths)["freed"].items()
                if (_day(d) or date.min) >= today - timedelta(days=WINDOW))
    head = "за 30 дней" if span >= WINDOW else f"за {span} дн."
    return f"{head}: +{human(_growth(points))} набежало · очищено {human(freed)}"


def fast_growth_text(paths, today=None):
    """Подсказка, если за последнюю неделю набежало заметно больше обычного. Иначе пусто."""
    today = today or date.today()
    points = _series(paths, today, WINDOW)
    if len(points) < 2 or (points[-1][0] - points[0][0]).days < MIN_BASE_DAYS:
        return ""
    edge = today - timedelta(days=WEEK)
    recent = [p for p in points if p[0] >= edge]
    # Точка перед неделей нужна как начало отсчёта, иначе первый подъём недели потеряется.
    before = [p for p in points if p[0] < edge]
    anchor = [before[-1]] if before and (edge - before[-1][0]).days <= MAX_GAP else []
    week = _growth(anchor + recent)
    older_days = (before[-1][0] - before[0][0]).days if len(before) > 1 else 0
    if older_days < WEEK:
        return ""
    usual = _growth(before) * WEEK / older_days
    if week >= FAST_MIN and week > FAST_FACTOR * usual:
        return (f"Диск заполняется быстрее обычного: +{human(week)} за неделю "
                f"при норме ≈{human(usual)}")
    return ""
