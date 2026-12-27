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
    """Итоги, записанные root: журналы ночей и кнопки «Обновить систему».

    Берутся журналы, а не nightly.json: пропущенная ночь перезаписывает его без новостей,
    а уведомление со вчерашней кнопкой ещё висит.
    """
    for journal in (places.log, places.state / "update.jsonl"):
        try:
            lines = journal.read_text(encoding="utf-8").splitlines()
        except (OSError, ValueError):
            continue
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
    try:
        data = get()
        items = autoinstall.parse_news(data)
    except Exception as exc:  # noqa: BLE001  нет сети, сайт молчит, кривой RSS
        return {"marked": [], "error": f"не удалось открыть новости Arch ({type(exc).__name__})"}
    # Настройку читаем после сети: `auto-install --off` за это время не должен пропасть.
    setting = autoinstall.load_setting(places.auto)
    marked = autoinstall.mark_shown(setting, links, lambda: data)
    if marked:
        autoinstall.save_setting(places.auto, setting)
    elif autoinstall.unread(items, setting) or not any(link in links for _, _, link in items):
        return {"marked": [], "error": "список новостей на сайте изменился, нажмите «Обновить систему», "
                                       "чтобы увидеть новый"}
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
