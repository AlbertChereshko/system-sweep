"""Кнопка «Прочитано» в уведомлении: часть от root.

Запускается только как /usr/lib/system-sweep/news-root через pkexec (действие polkit
org.albert.systemsweep.news, пароль спрашивается всегда). Аргументы не принимает:
какие новости отмечать, берётся из итогов, которые записал сам root (ночное
обслуживание и кнопка «Обновить систему»). Поэтому через неё нельзя отметить то,
чего приложение не показывало.
"""

import json
import os
import sys

from . import autoinstall, nightly


def records(places):
    """Итоги, записанные root: последняя ночь и журнал кнопки «Обновить систему»."""
    try:
        yield json.loads(places.result.read_text())
    except (OSError, ValueError):
        pass
    try:
        lines = (places.state / "update.jsonl").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return
    for line in lines:
        try:
            yield json.loads(line)
        except ValueError:
            continue


def shown_links(places):
    """Ссылки новостей из самого свежего итога, где они были."""
    newest, links = None, []
    for record in records(places):
        try:
            found = [str(link) for _, link in record["news"]]
            stamp = float(record["time"])
        except (KeyError, TypeError, ValueError):
            continue
        if found and (newest is None or stamp > newest):
            newest, links = stamp, found
    return links


def mark(places, get=autoinstall.fetch):
    """{"marked": [[заголовок, ссылка]], "error": ""}."""
    links = shown_links(places)
    if not links:
        return {"marked": [], "error": "нет новостей из уведомлений"}
    setting = autoinstall.load_setting(places.auto)
    try:
        marked = autoinstall.mark_shown(setting, links, get)
    except Exception as exc:  # noqa: BLE001  нет сети, сайт молчит, кривой RSS
        return {"marked": [], "error": f"не удалось открыть новости Arch ({type(exc).__name__})"}
    if marked:
        autoinstall.save_setting(places.auto, setting)
    return {"marked": [[title, link] for _, title, link in marked], "error": ""}


def main():
    """Вход для news-root. Аргументы командной строки намеренно не читаются."""
    if os.geteuid() != 0:
        outcome = {"marked": [], "error": "нужны права root (запуск через pkexec)"}
    else:
        outcome = mark(nightly.Places())
    print(json.dumps(outcome, ensure_ascii=False))
    return 1 if outcome["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
