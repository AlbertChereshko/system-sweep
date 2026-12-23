"""Показывает, что можно почистить, и чистит выбранное после подтверждения."""

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from . import __version__, done, organizer, review, todo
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


def todo_cmd(args, home, confirm=ask_rule, confirm_done=ask_done):
    """Журнал задач по скриншотам: показ, дописать новые, правило для агентов,
    перенос готовых в «Можно удалить» и возврат."""
    home = Path(home)
    if getattr(args, "move_done", False):
        return move_done(home, confirm_done)
    if getattr(args, "undo_done", None) is not None:
        return undo_done(home, args.undo_done)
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
    print("\nБез --move-done скриншоты не перемещаются и не удаляются.")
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


def auto_cmd(args, places=None, get=None, timer=None, is_root=None):
    """Включить, выключить, показать автоустановку; отметить новости Arch прочитанными."""
    from . import autoinstall, nightly

    places = places or nightly.Places()
    get = get or autoinstall.fetch
    setting = autoinstall.load_setting(places.auto)
    root = (is_root or (lambda: os.geteuid() == 0))()
    if args.on or args.off or args.news_read:
        if not root:
            flag = "--on" if args.on else "--off" if args.off else "--news-read"
            print(f"Нужны права root: sudo system-sweep auto-install {flag}", file=sys.stderr)
            return 1
        try:
            if args.on:
                items = autoinstall.turn_on(setting, get)
            elif args.news_read:
                items = autoinstall.mark_read(setting, get)
        except Exception as exc:  # noqa: BLE001  нет сети или кривой RSS
            print(f"Не удалось прочитать новости Arch ({exc}). Ничего не изменено.", file=sys.stderr)
            return 1
        if args.off:
            setting.enabled = False
        autoinstall.save_setting(places.auto, setting)
        if args.on:
            print("Автоустановка включена: ночное обслуживание само поставит скачанные "
                  "обновления pacman (pacman -Syu), если всё спокойно.")
            if items:
                print("Эти новости Arch теперь считаются прочитанными, загляните, если ещё не видели:")
                for stamp, title, link in items[:3]:
                    print(f"  {time.strftime('%Y-%m-%d', time.localtime(stamp))}  {title}  {link}")
            state = (timer or nightly_timer)()
            if state != "enabled":
                print("Таймер ночного обслуживания выключен, без него ничего не поставится:\n"
                      "  sudo systemctl enable --now system-sweep-nightly.timer")
        elif args.off:
            print("Автоустановка выключена: обновления снова только скачиваются, ставите вы "
                  "кнопкой «Обновить…».")
        else:
            print("Новости Arch отмечены прочитанными." + (
                "" if items else " Новых и не было.") + " Следующей ночью автоустановка продолжится.")
            for _, title, link in items:
                print(f"  {title}  {link}")
        return 0
    print(f"Автоустановка: {'включена' if setting.enabled else 'выключена'}")
    if setting.enabled and setting.news_read:
        print("Новости Arch прочитаны до " + time.strftime("%Y-%m-%d %H:%M", time.localtime(setting.news_read)))
    last = nightly.load(places.result)
    if last and (last.installed or last.install_skipped or last.install_error):
        print(nightly.text(last))
    if not setting.enabled:
        print("Включить: sudo system-sweep auto-install --on")
    return 0


def one_click_cmd(args, rule=None, mark=None, is_root=None, user=None):
    """Кнопка «Обновить систему» без пароля: правило polkit только для одного пользователя."""
    from . import update

    rule, mark = rule or update.RULE, mark or update.MARK
    root = (is_root or (lambda: os.geteuid() == 0))()
    if args.on or args.off:
        if not root:
            print(f"Нужны права root: sudo system-sweep one-click {'--on' if args.on else '--off'}",
                  file=sys.stderr)
            return 1
        if args.off:
            update.disable(rule, mark)
            print("Готово: кнопка «Обновить систему» снова спрашивает пароль.")
            return 0
        name = user if user is not None else os.environ.get("SUDO_USER", "")
        try:
            update.enable(name, rule, mark)
        except ValueError:
            print("Запустите через sudo от своего пользователя: sudo system-sweep one-click --on",
                  file=sys.stderr)
            return 1
        print(f"Готово: кнопка «Обновить систему» больше не спрашивает пароль у {name}.\n"
              f"Правило: {rule} (разрешает только {update.ROOT_TOOL}).")
        return 0
    who = update.enabled_for(mark)
    print(f"Кнопка «Обновить систему»: {'без пароля для ' + who if who else 'спрашивает пароль'}")
    if not who:
        print("Без пароля: sudo system-sweep one-click --on")
    return 0


def update_cmd(args, root_run=None, flatpak=None, aur=None, call=None):
    """То же, что кнопка «Обновить систему», в консоли; AUR сразу здесь же через yay."""
    from . import update

    if not update.available():
        print(f"Нет {update.ROOT_TOOL}: команда работает из установленного пакета. "
              "Обновить по-старому: " + "; ".join(health_steps()), file=sys.stderr)
        return 1

    def show(event):
        if event.get("text"):
            print(("! " if event["event"] in ("stop", "error") else "") + event["text"], flush=True)

    summary = (root_run or update.root_run)(show)
    flatpak_error = (flatpak or update.user_flatpak)()
    pending = (aur or update.aur_pending)()
    print("\n" + update.text(summary, flatpak_error))
    if pending:
        print(f"\nAUR: обновлений {pending}. {update.AUR}")
        (call or subprocess.call)(update.AUR, shell=True)
    return 1 if summary.get("error") or summary.get("skipped") else 0


def health_steps():
    from . import health

    return health.update_steps()


def nightly_timer():
    try:
        _, out, _ = run("systemctl", "is-enabled", "system-sweep-nightly.timer", timeout=10)
    except Exception:  # noqa: BLE001
        return ""
    return out.strip()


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
    jot.add_argument("--json", dest="as_json", action="store_true", help="вывод в JSON")
    tray = commands.add_parser("tray", help="значок в трее и окно со списком")
    tray.add_argument("--hidden", action="store_true", help="не показывать окно при запуске")
    upd = commands.add_parser("health", help="обновления, нужна ли перезагрузка, упавшие службы")
    upd.add_argument("--json", dest="as_json", action="store_true", help="вывод в JSON")
    night = commands.add_parser("nightly", help="ночное обслуживание от root: зеркала, "
                                "скачать обновления (и поставить, если включена автоустановка), "
                                "кэш пакетов и журнал")
    night.add_argument("--status", action="store_true", help="показать итог последнего запуска")
    auto = commands.add_parser("auto-install", help="автоустановка обновлений pacman ночью "
                               "(выключена; без ключей показывает состояние)")
    which = auto.add_mutually_exclusive_group()
    which.add_argument("--on", action="store_true", help="включить (нужен root)")
    which.add_argument("--off", action="store_true", help="выключить (нужен root)")
    which.add_argument("--news-read", action="store_true",
                       help="новости Arch прочитаны, можно ставить дальше (нужен root)")
    commands.add_parser("update", help="обновить систему одной командой: pacman, сироты, "
                              "flatpak, кэш (прошлая версия остаётся), потом AUR")
    one = commands.add_parser("one-click", help="кнопка «Обновить систему» без пароля "
                              "(без ключей показывает состояние)")
    side = one.add_mutually_exclusive_group()
    side.add_argument("--on", action="store_true", help="не спрашивать пароль (нужен sudo)")
    side.add_argument("--off", action="store_true", help="снова спрашивать пароль (нужен sudo)")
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
    if args.command == "auto-install":
        return auto_cmd(args)
    if args.command == "one-click":
        return one_click_cmd(args)
    if args.command == "update":
        return update_cmd(args)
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
