"""Показывает, что можно почистить, и чистит выбранное после подтверждения."""

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__, appfolders, organizer, schedule
from .cleaner import CLEANABLE, LogError, build_plan, elevate, execute
from .scanner import SAFE, VIEW, Paths, reclaimable, run, scan
from .text import SHOWN, describe, human, printable


def report(items):
    lines = [f"Можно освободить: {human(reclaimable(items))}"]
    for kind, header in ((SAFE, "БЕЗОПАСНО"), (VIEW, "ТОЛЬКО ПРОСМОТР")):
        lines += ["", header]
        for item in items:
            if item.kind != kind:
                continue
            if item.error:
                lines.append(f"  {item.title:<32} ошибка: {item.error}")
                continue
            size = ("≥ " if item.partial else "") + human(item.size)
            root = "пароль" if item.needs_root else ""
            lines.append(f"  {item.title:<32} {size:>10}  {root:<6}  {item.note}".rstrip())
    return "\n".join(lines)


def ask(steps):
    try:
        return input("Удалить перечисленное без возможности восстановить? Напишите «да»: ") == "да"
    except (EOFError, KeyboardInterrupt):
        return False


def ask_move(moves):
    try:
        return input(f"Переместить {len(moves)} шт. из списка выше? Ничего не удаляется, "
                     "откат есть. Напишите «да»: ") == "да"
    except (EOFError, KeyboardInterrupt):
        return False


def ask_trash(items):
    try:
        return input(f"Положить в корзину {len(items)} шт. из списка выше? В корзине их можно "
                     "найти, откат есть. Напишите «да»: ") == "да"
    except (EOFError, KeyboardInterrupt):
        return False


def ask_quiet(steps):
    """Вопрос уходит в stderr, чтобы stdout остался чистым JSON."""
    print("Удалить перечисленное без возможности восстановить? Напишите «да»: ",
          end="", file=sys.stderr, flush=True)
    try:
        return input() == "да"
    except (EOFError, KeyboardInterrupt):
        return False


def clean_json(args, steps, skipped, paths, confirm, elevated):
    """Для скриптов: одна JSON-структура в stdout, код возврата как у обычного режима."""
    out = {"applied": False, "total": sum(step.size for step in steps),
           "steps": [{**{k: v for k, v in asdict(step).items() if k not in ("stamps", "targets")},
                      "targets": [printable(target) for target in step.targets]}
                     for step in steps],
           "skipped": [{"title": title, "reason": printable(reason)} for title, reason in skipped]}
    code = 0
    if args.apply:
        try:
            results = execute(steps, paths, confirm, elevated)
        except LogError as exc:
            out["error"] = printable(exc)
            results, code = None, 1
        if results is not None:
            out.update(applied=True, results=[asdict(r) for r in results],
                       freed=sum(r.freed for r in results), log=str(paths.log))
            code = 1 if any(r.errors for r in results) else 0
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return code


def clean(args, paths, runner=run, confirm=ask, elevated=elevate):
    keys, failed = args.keys, []
    if not keys:
        items = [item for item in scan(paths, runner) if item.key in CLEANABLE]
        keys = [item.key for item in items if item.checked]
        failed = [(item.title, item.error) for item in items if item.error]
    try:
        steps, skipped = build_plan(keys, paths, runner)
    except ValueError as exc:
        print(printable(exc))
        return 2
    if args.as_json:
        return clean_json(args, steps, failed + skipped, paths,
                          ask_quiet if confirm is ask else confirm, elevated)
    # Перед удалением список всегда показывается целиком.
    print(describe(steps, failed + skipped, args.full or args.apply))
    if not args.apply:
        print("\nПробный режим: ничего не удалено. Для удаления добавьте --apply.")
        return 0
    try:
        results = execute(steps, paths, confirm, elevated)
    except LogError as exc:
        print(printable(exc))
        return 1
    if results is None:
        print("Ничего не удалено.")
        return 0
    print()
    for result in results:
        print(f"{result.title}: освобождено {human(result.freed)}")
        for label, notes in (("оставлено", result.skipped), ("ошибка", result.errors)):
            for note in notes[:SHOWN]:
                print(f"  {label}: {printable(note)}")
            if len(notes) > SHOWN:
                print(f"  … и ещё {len(notes) - SHOWN} в журнале")
        if result.restore:
            print(f"  вернуть: {result.restore}")
    print(f"Всего освобождено: {human(sum(r.freed for r in results))}. Журнал: {paths.log}")
    return 1 if any(result.errors for result in results) else 0


def organize(args, paths, confirm=ask_move, confirm_trash=ask_trash):
    """Порядок в папках: без --apply только показ; перенос после «да», откат --undo."""
    if args.undo is not None:
        try:
            back, skipped = organizer.undo(paths, args.undo or None)
        except organizer.OrganizeError as exc:
            print(printable(exc))
            return 1
        print(f"Возвращено на место: {len(back)}")
        for path, why in skipped:
            print(f"  пропущено: {printable(path)}: {why}")
        return 1 if skipped else 0
    if args.as_json and args.apply:
        print("--json работает только как показ плана, без --apply.")
        return 2
    if args.trash:
        if args.as_json:
            print("--json для --trash не поддерживается.")
            return 2
        return trash(args, paths, confirm_trash)
    try:
        plan = organizer.build_plan(paths, args.keys or None,
                                    fresh=0 if args.include_fresh else organizer.FRESH)
    except ValueError as exc:
        print(printable(exc))
        return 2
    if args.as_json:
        print(json.dumps({"moves": [{"rule": m.rule, "src": str(m.src), "dst": str(m.dst)}
                                    for m in plan.moves],
                          "kept": [[str(p), why] for p, why in plan.kept],
                          "duplicates": [[str(p) for p in g] for g in plan.duplicates],
                          "junk": [str(p) for p in plan.junk]}, ensure_ascii=False, indent=2))
        return 0
    # Перед переносом список всегда показывается целиком.
    print(organizer.describe(plan, args.full or args.apply))
    if not args.apply:
        print("\nПробный режим: ничего не перемещено. Для переноса добавьте --apply.")
        return 0
    if not plan.moves or not confirm(plan.moves):
        print("Ничего не перемещено.")
        return 0
    try:
        batch, done, failed = organizer.execute(plan.moves, paths,
                                                fresh=0 if args.include_fresh else None)
    except organizer.OrganizeError as exc:
        print(printable(exc))
        return 1
    if args.include_fresh:
        print("Двигались и свежие файлы (--include-fresh).")
    print(f"\nПеремещено: {len(done)}."
          + (f" Откат: python -m sweep organize --undo {batch}" if done else ""))
    for move, why in failed:
        print(f"  ошибка: {printable(move.src)}: {why}")
    return 1 if failed else 0


def trash(args, paths, confirm):
    """В корзину (не навсегда): дубли, мусор, папка «К удалению»."""
    if args.include_fresh:
        print("--include-fresh для --trash не работает: свежие файлы в корзину не кладём.")
        return 2
    try:
        items = organizer.build_trash_plan(paths, args.trash)
    except ValueError as exc:
        print(printable(exc))
        return 2
    print(organizer.trash_text(items, args.full or args.apply))
    if not args.apply:
        print("\nПробный режим: в корзину ничего не положено. Для переноса добавьте --apply.")
        return 0
    if not items or not confirm(items):
        print("Ничего не перенесено.")
        return 0
    try:
        batch, done, failed = organizer.execute_trash(items, paths)
    except organizer.OrganizeError as exc:
        print(printable(exc))
        return 1
    print(f"\nПоложено в корзину: {len(done)}."
          + (f" Вернуть: python -m sweep organize --undo {batch}" if done else ""))
    for item, why in failed:
        print(f"  ошибка: {printable(item.path)}: {why}")
    return 1 if failed else 0


def autostart(args, home):
    from . import schedule

    if args.remove:
        target = schedule.uninstall(home)
        if target and "Hidden=true" in target.read_text():
            print(f"Автозапуск из пакета отключён файлом {target}")
        else:
            print(f"Убрано: {target}" if target else "В автозапуске ничего нет.")
        return 0
    print(f"Добавлено в автозапуск: {schedule.install(home)}")
    return 0


def health_cmd(args, check=None):
    from . import health

    state = (check or health.check)()
    if args.as_json:
        print(json.dumps({**asdict(state), "updates": state.updates}, ensure_ascii=False, indent=2))
    else:
        print(health.report(state))
        if state.updates:
            print("\nОбновить в терминале: " + "; ".join(health.update_steps()))
    return 0


def nightly_cmd(args, run_night=None, places=None):
    from . import nightly

    places = places or nightly.Places()
    if args.status:
        result = nightly.load(places.result)
        print(nightly.text(result) if result else "Ночное обслуживание ещё не запускалось.")
        return 0
    if os.geteuid() != 0:
        print("Нужны права root: ночное обслуживание запускает таймер "
              "(sudo systemctl enable --now system-sweep-nightly.timer).", file=sys.stderr)
        return 1
    result = (run_night or nightly.night)(places)
    nightly.save(result, places)
    print(nightly.text(result))
    # Не скачалось: таймер повторит через 15 минут (Restart=on-failure в службе).
    return 1 if "download" in result.errors else 0


def tune_cmd(args):
    from . import tune

    if os.geteuid() != 0:
        print("Нужны права root: sudo system-sweep tune-pacman", file=sys.stderr)
        return 1
    return tune.apply()


def apps(args, paths, items=None):
    """Значки приложений вне папок GNOME; --seen запоминает их, и трей о них больше не напоминает."""
    items = appfolders.unfiled(paths.home) if items is None else items
    seen = schedule.apps_seen(paths)
    fresh = {item[0] for item in appfolders.new_ones(items, seen if seen is not None else set())}
    if args.as_json:
        print(json.dumps([{"id": i, "name": n, "new": i in fresh} for i, n in items], ensure_ascii=False, indent=2))
    elif not items:
        print("Все значки лежат в папках.")
    else:
        print(f"Вне папок: {len(items)} (новых: {len(fresh)})")
        for app_id, name in items:
            print(f"  {name}  [{app_id}]{'  — новое' if app_id in fresh else ''}")
    if args.seen:
        schedule.set_apps_seen(paths, [i for i, _ in items])
    return 0


def parser():
    top = argparse.ArgumentParser(prog="system-sweep", description=__doc__)
    top.add_argument("--version", action="version", version=f"system-sweep {__version__}")
    top.add_argument("--json", action="store_true", help="вывод сканера в JSON")
    commands = top.add_subparsers(dest="command")
    sub = commands.add_parser("clean", help="очистка; без --apply только пробный режим")
    sub.add_argument("keys", nargs="*",
                     help=f"пункты: {', '.join(CLEANABLE)}; без них берутся отмеченные по умолчанию")
    sub.add_argument("--apply", action="store_true", help="удалить после подтверждения")
    sub.add_argument("--full", action="store_true", help="показать все пути")
    sub.add_argument("--json", dest="as_json", action="store_true", help="результат в JSON (вопрос уходит в stderr)")
    org = commands.add_parser("organize", help="порядок в папках; без --apply только показ")
    org.add_argument("keys", nargs="*",
                     help="правила: " + ", ".join(
                         f"{r.key}{'' if r.default else ' (только по названию)'}" for r in organizer.RULES))
    org.add_argument("--trash", nargs="+", choices=list(organizer.TRASH_KINDS), metavar="ВИД",
                     help="не перемещать, а класть в корзину: " + ", ".join(organizer.TRASH_KINDS)
                     + " (не навсегда, откат есть)")
    org.add_argument("--apply", action="store_true", help="переместить после подтверждения")
    org.add_argument("--include-fresh", action="store_true",
                     help="двигать и файлы моложе двух суток")
    org.add_argument("--full", action="store_true", help="показать всё")
    org.add_argument("--json", dest="as_json", action="store_true", help="план в JSON")
    org.add_argument("--undo", nargs="?", const="", metavar="ПАРТИЯ",
                     help="вернуть файлы партии на место (без номера: последняя)")
    ap = commands.add_parser("apps", help="значки приложений вне папок GNOME; только показ")
    ap.add_argument("--seen", action="store_true", help="запомнить текущие значки как просмотренные")
    ap.add_argument("--json", dest="as_json", action="store_true", help="список в JSON")
    tray = commands.add_parser("tray", help="значок в трее и окно со списком")
    tray.add_argument("--hidden", action="store_true", help="не показывать окно при запуске")
    upd = commands.add_parser("health", help="обновления, нужна ли перезагрузка, упавшие службы")
    upd.add_argument("--json", dest="as_json", action="store_true", help="вывод в JSON")
    night = commands.add_parser("nightly", help="ночное обслуживание от root: зеркала, "
                                "скачать обновления, кэш пакетов и журнал (ничего не ставит)")
    night.add_argument("--status", action="store_true", help="показать итог последнего запуска")
    commands.add_parser("tune-pacman", help="быстрая загрузка pacman: ParallelDownloads и "
                        "DisableDownloadTimeout (покажет и спросит)")
    auto = commands.add_parser("autostart", help="запуск трея при входе в систему")
    auto.add_argument("--remove", action="store_true", help="убрать из автозапуска")
    return top


def main():
    args = parser().parse_args()
    if args.command == "tray":
        from .tray import main as tray  # GTK нужен только окну

        return tray(hidden=args.hidden)
    if args.command == "autostart":
        return autostart(args, Path.home())
    if args.command == "health":
        return health_cmd(args)
    if args.command == "nightly":
        return nightly_cmd(args)
    if args.command == "tune-pacman":
        return tune_cmd(args)
    if args.command == "clean":
        return clean(args, Paths(home=Path.home()))
    if args.command == "organize":
        return organize(args, Paths(home=Path.home()))
    if args.command == "apps":
        return apps(args, Paths(home=Path.home()))
    items = scan()
    if args.json:
        print(json.dumps([asdict(item) for item in items], ensure_ascii=False, indent=2))
    else:
        print(report(items))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
