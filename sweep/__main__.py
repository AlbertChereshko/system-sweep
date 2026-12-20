"""Показывает, что можно почистить, и чистит выбранное после подтверждения."""

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__, done, organizer, review, todo
from .cleaner import CLEANABLE, LogError, build_plan, elevate, execute
from .scanner import SAFE, VIEW, Paths, reclaimable, run, scan
from .text import SHOWN, describe, human, plural, printable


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


def review_cmd(args, home):
    """Разбор файлов: только советы, ничего не перемещается и не удаляется."""
    found = review.build(home)
    if args.as_json:
        print(json.dumps(review.as_json(found), ensure_ascii=False, indent=2))
    elif args.screens:
        print(review.describe_screens(found, home))
    else:
        print(review.describe(found, home, args.full))
    return 0


def ask_rule(targets):
    try:
        return input(f"Добавить правило в {len(targets)} файл(а)? Старые файлы сохранятся "
                     "рядом (.system-sweep.bak). Напишите «да»: ") == "да"
    except (EOFError, KeyboardInterrupt):
        return False


def ask_done(moves):
    try:
        return input(f"Перенести {len(moves)} шт. в «{done.DONE_DIR}»? Ничего не удаляется, "
                     "вернуть можно: system-sweep todo --undo-done. Напишите «да»: ") == "да"
    except (EOFError, KeyboardInterrupt):
        return False


def move_done(home, confirm):
    """Готовые по журналу скриншоты в «Можно удалить», после «да». Ничего не удаляется."""
    found = review.screens(home)
    plan = done.build_plan(found, home)
    print(done.plan_text(plan, home) + "\n")
    if not plan.moves or not confirm(plan.moves):
        print("\nНичего не перенесено.")
        return 0
    paths = Paths(home=home)
    try:
        batch, moved, failed = done.execute(plan, paths)
    except organizer.OrganizeError as exc:
        print(printable(exc))
        return 1
    if moved:
        print("\n" + done.moved_text([plan.shots[m.src] for m in moved])
              + f" Вернуть: system-sweep todo --undo-done {batch}")
    for move, why in failed:
        print(f"  ошибка: {printable(move.src)}: {why}")
    return 1 if failed else 0


def undo_done(home, batch):
    try:
        back, skipped = done.undo(Paths(home=home), batch or None)
    except organizer.OrganizeError as exc:
        print(printable(exc))
        return 1
    print(f"Возвращено на место: {len(back)}")
    for path, why in skipped:
        print(f"  пропущено: {printable(path)}: {why}")
    return 1 if skipped else 0


def ask_trash_done(plan):
    phone = len(plan.phone())
    warn = (f" {phone} из них {plural(phone, 'удалится', 'удалятся', 'удалятся')} и на "
            "телефоне (там корзины нет)." if phone else "")
    try:
        return input(f"Убрать {len(plan.items)} шт. из «{done.DONE_DIR}» в корзину ноутбука?"
                     f"{warn} Вернуть можно: system-sweep todo --undo-trash. "
                     "Напишите «да»: ") == "да"
    except (EOFError, KeyboardInterrupt):
        return False


def trash_done(home, confirm):
    """Файлы из «Можно удалить» в корзину, после списка и «да». Не навсегда."""
    plan = done.build_trash(review.screens(home), home)
    print(done.trash_text(plan, home) + "\n")
    if not plan.items or not confirm(plan):
        print("\nНичего не удалено.")
        return 0
    paths = Paths(home=home)
    try:
        batch, gone, failed = done.execute_trash(plan, paths)
    except organizer.OrganizeError as exc:
        print(printable(exc))
        return 1
    if gone:
        print("\n" + done.trashed_text(gone)
              + f" Из консоли: system-sweep todo --undo-trash {batch}")
    for item, why in failed:
        print(f"  ошибка: {printable(item.path)}: {why}")
    return 1 if failed else 0


def undo_trash(home, batch):
    try:
        back, skipped = done.undo_trash(Paths(home=home), batch or None)
    except organizer.OrganizeError as exc:
        print(printable(exc))
        return 1
    print(f"Возвращено из корзины в «{done.DONE_DIR}»: {len(back)}")
    for path, why in skipped:
        print(f"  пропущено: {printable(path)}: {why}")
    return 1 if skipped else 0


def rule_targets(args, home):
    """Куда писать правило: названные файлы или CLAUDE.md и AGENTS.md агентов, которые есть."""
    if args.add_rule:
        return [(printable(path), Path(path).expanduser()) for path in args.add_rule]
    found = []
    for agent, rel in todo.AGENT_FILES:
        path = Path(home) / rel
        if path.parent.is_dir():
            found.append((agent, path))
        else:
            print(f"{agent}: папки {review.short(path.parent, home)} нет, пропускаю.")
    return found


def todo_cmd(args, home, confirm=ask_rule, confirm_done=ask_done, confirm_trash=ask_trash_done):
    """Журнал задач по скриншотам: показ, дописать новые, правило для агентов,
    перенос готовых в «Можно удалить», удаление оттуда в корзину и возврат."""
    home = Path(home)
    if getattr(args, "move_done", False):
        return move_done(home, confirm_done)
    if getattr(args, "undo_done", None) is not None:
        return undo_done(home, args.undo_done)
    if getattr(args, "trash_done", False):
        return trash_done(home, confirm_trash)
    if getattr(args, "undo_trash", None) is not None:
        return undo_trash(home, args.undo_trash)
    path = review.journal_path(home)
    rule = todo.rule_text(path, home)
    if args.rule:
        print(f"{todo.BEGIN}\n{rule}\n{todo.END}")
        return 0
    if args.add_rule is not None:
        targets = rule_targets(args, home)
        if not targets:
            print("Некуда добавить правило: ни ~/.claude, ни ~/.codex не нашлось.")
            return 1
        print("Правило для агентов:\n")
        print(rule)
        print("\nКуда:")
        for agent, target in targets:
            print(f"  {agent}: {printable(review.short(target, home))}")
        if not confirm(targets):
            print("Ничего не изменено.")
            return 0
        for agent, target in targets:
            try:
                result = todo.add_rule(target, rule)
            except OSError as exc:
                print(f"  {agent}: ошибка: {printable(exc.strerror or exc)}")
                return 1
            print(f"  {agent}: " + {"added": "правило добавлено", "updated": "правило обновлено",
                                     "same": "правило уже есть"}[result])
        return 0
    found = review.screens(home)
    if args.add_new:
        try:
            added = todo.add_new(path, found.shots)
        except OSError as exc:
            print(f"Не удалось дописать журнал {printable(path)}: {printable(exc.strerror or exc)}")
            return 1
        print(f"Дописано в {printable(review.short(path, home))}: {len(added)} шт."
              if added else "Новых скриншотов нет: всё уже в журнале.")
        for shot in added:
            print(f"  {printable(shot.path.name)}")
        return 0
    if args.as_json:
        print(json.dumps(review._journal_json(found), ensure_ascii=False, indent=2))
        return 0
    print(review.journal_line(found, home) if found.folders or found.journal.exists
          else "Папок скриншотов не нашлось.")
    for key in todo.STATUSES:
        shots = [s for s in found.shots
                 if s.status == key and s.same_as is None and not s.parked]
        if not shots or key == "none":
            continue
        print(f"\n{todo.STATUSES[key].capitalize()}: {len(shots)}")
        for shot in shots:
            print(f"  {printable(review.short(shot.path, home))}"
                  + (f"  · {printable(shot.task)}" if shot.task else ""))
    gone = found.journal.orphans(found.shots)
    if gone:
        print(f"\nВ журнале, но файла нет: {len(gone)}")
        for entry in gone:
            print(f"  строка {entry.line}: {printable(entry.name)}")
    parked = found.parked()
    if parked:
        print(f"\nУже в «{done.DONE_DIR}»: {len(parked)}")
    missing = len(todo.new_shots(found.shots))
    if missing:
        print(f"\nНет в журнале: {missing}. Дописать их: system-sweep todo --add-new")
    if done.ready(found):
        print(f"\nПеренести готовые в «{done.DONE_DIR}»: system-sweep todo --move-done")
    doomed = done.build_trash(found, home)
    if doomed.items:
        print(f"\nВ «{done.DONE_DIR}» файлов: {len(doomed.items)}, {human(doomed.size())}. "
              "Убрать их в корзину: system-sweep todo --trash-done")
    print("\nБез --move-done и --trash-done скриншоты не перемещаются и не удаляются.")
    return 0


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
    rev = commands.add_parser("review", help="разбор файлов: что в Загрузках, Видео, "
                              "Изображениях и скриншотах перенести или удалить (только совет)")
    rev.add_argument("--full", action="store_true", help="показать все советы")
    rev.add_argument("--json", dest="as_json", action="store_true", help="вывод в JSON")
    rev.add_argument("--screens", action="store_true",
                     help="общий список скриншотов с телефона и ноутбука, новые сверху")
    jot = commands.add_parser("todo", help="журнал задач по скриншотам "
                              f"({todo.FILE_NAME}): статусы, новые строки, правило для агентов")
    jot.add_argument("--add-new", action="store_true",
                     help="дописать в конец журнала скриншоты, которых в нём нет (статус «ждёт»)")
    jot.add_argument("--rule", action="store_true",
                     help="показать правило для CLAUDE.md и AGENTS.md")
    jot.add_argument("--add-rule", nargs="*", metavar="ФАЙЛ",
                     help="добавить правило в файлы (без них: ~/.claude/CLAUDE.md и "
                     "~/.codex/AGENTS.md), спросит «да»")
    jot.add_argument("--move-done", action="store_true",
                     help=f"перенести скриншоты со статусом «готово» в папку «{done.DONE_DIR}» "
                     "рядом с ними (покажет список и спросит «да», ничего не удаляет)")
    jot.add_argument("--undo-done", nargs="?", const="", metavar="ПАРТИЯ",
                     help="вернуть перенесённое в «Можно удалить» на место (без номера: последний перенос)")
    jot.add_argument("--trash-done", action="store_true",
                     help=f"убрать файлы из «{done.DONE_DIR}» в корзину ноутбука (покажет список, "
                     "сколько удалится и на телефоне, и спросит «да»)")
    jot.add_argument("--undo-trash", nargs="?", const="", metavar="ПАРТИЯ",
                     help=f"вернуть удалённое из корзины в «{done.DONE_DIR}» (без номера: последнее)")
    jot.add_argument("--json", dest="as_json", action="store_true", help="вывод в JSON")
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
    if args.command == "review":
        return review_cmd(args, Path.home())
    if args.command == "todo":
        return todo_cmd(args, Path.home())
    items = scan()
    if args.json:
        print(json.dumps([asdict(item) for item in items], ensure_ascii=False, indent=2))
    else:
        print(report(items))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
