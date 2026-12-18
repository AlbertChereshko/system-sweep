"""Показывает, что можно почистить, и чистит выбранное после подтверждения."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__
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
    tray = commands.add_parser("tray", help="значок в трее и окно со списком")
    tray.add_argument("--hidden", action="store_true", help="не показывать окно при запуске")
    upd = commands.add_parser("health", help="обновления, нужна ли перезагрузка, упавшие службы")
    upd.add_argument("--json", dest="as_json", action="store_true", help="вывод в JSON")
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
    if args.command == "clean":
        return clean(args, Paths(home=Path.home()))
    items = scan()
    if args.json:
        print(json.dumps([asdict(item) for item in items], ensure_ascii=False, indent=2))
    else:
        print(report(items))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
