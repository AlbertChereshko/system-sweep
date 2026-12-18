"""Очистка по заранее заданному списку мест.

Порядок всегда один: build_plan() только читает и составляет список,
execute() удаляет только перечисленное, после подтверждения, и пишет журнал.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .scanner import FOLDERS, KEEP, SOURCES, run

USER_KEYS = ("yay", "dev", "trash")

# Что делается с правами root; сами действия заданы в root_helper.py.
ROOT_ACTIONS = {
    "coredump": "удалить перечисленные файлы дампов",
    "pacman": "удалить перечисленные файлы из кэша пакетов",
    "journal": "journalctl --vacuum-size=200M (старые записи журнала)",
    "orphans": "pacman -Rn только для перечисленных пакетов",
}

CLEANABLE = (*ROOT_ACTIONS, *USER_KEYS)
# Тихая чистка без показа списка: только то, что чистится без пароля и пересоберётся само.
# Кэш пакетов pacman лежит под root, его чистит ночное обслуживание (sweep/nightly.py).
QUIET_KEYS = ("yay", "dev")
PACKAGE_NAME = re.compile(r"[a-z0-9@_+][a-z0-9@._+-]*")
HELPER = Path(__file__).with_name("root_helper.py")


class Changed(RuntimeError):
    """Цель изменилась после показа списка: оставлена, это не ошибка."""


class LogError(RuntimeError):
    """Журнал не пишется. Не OSError, чтобы не спутать со сбоем pkexec."""


@dataclass
class Step:
    key: str
    title: str
    size: int
    needs_root: bool
    targets: list = field(default_factory=list)  # пути или имена пакетов
    action: str = ""
    partial: bool = False  # часть прочитать не удалось, размер занижен
    stamps: dict = field(default_factory=dict)  # как выглядели цели при показе


@dataclass
class Result:
    key: str
    title: str
    freed: int = 0
    errors: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    restore: str = ""  # команда, которой вернуть удалённое, если оно возвращается


def _source(key):
    return next(source for source in SOURCES if source.key == key)


def walk(top, failed):
    """(путь, lstat) для top и всего внутри; по ссылкам не переходит."""
    stack = [os.fspath(top)]
    while stack:
        path = stack.pop()
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError:
            failed.append(path)
            continue
        yield path, st
        if stat.S_ISDIR(st.st_mode):
            try:
                stack += sorted(os.path.join(path, name) for name in os.listdir(path))
            except OSError:
                failed.append(path)


def stamp(target):
    """Отпечаток цели: меняется, если внутри что-то добавили, заменили или изменили."""
    digest = hashlib.sha256()
    for path, st in walk(target, []):
        digest.update(repr((path, st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode),
                            st.st_size, st.st_mtime_ns)).encode())
    return digest.hexdigest()


def freeable(targets):
    """({inode: байты}, неполно) для того, что действительно освободится.

    Файл с жёсткой ссылкой вне целей место не освобождает и не считается.
    """
    inodes, found, failed = {}, {}, []
    for target in targets:
        for _, st in walk(target, failed):
            key = (st.st_dev, st.st_ino)
            inodes[key] = st
            found[key] = found.get(key, 0) + 1
    sizes = {key: st.st_blocks * 512 for key, st in inodes.items()
             if stat.S_ISDIR(st.st_mode) or found[key] >= st.st_nlink}
    return sizes, bool(failed)


def safe_folders(key, paths):
    """Разрешённые папки пункта. Папка за символической ссылкой отклоняется."""
    home = os.path.realpath(paths.home)
    folders = []
    for relative in FOLDERS[key]:
        expected = os.path.join(home, relative)
        if os.path.realpath(expected) != expected:
            raise RuntimeError(f"{expected} ведёт по ссылке в другое место, не трогаю")
        folders.append(Path(expected))
    return folders


def _user_targets(key, paths):
    targets = []
    for folder in safe_folders(key, paths):
        try:
            targets += sorted(p for p in folder.iterdir() if p.name not in KEEP.get(key, ()))
        except FileNotFoundError:
            pass
    return targets


def _root_targets(key, paths, runner):
    if key == "coredump":
        return sorted(p for p in paths.coredump.glob("*") if p.is_file() and not p.is_symlink())
    if key == "pacman":
        found = set()
        for args in (("-dk2",), ("-duk0",)):
            code, out, err = runner("paccache", *args, "-vv", "--nocolor")
            if code != 0:
                raise RuntimeError(err.strip() or f"paccache вернул {code}")
            found.update(line for line in out.splitlines() if line.startswith("/"))
        return sorted(found)
    if key == "orphans":
        code, out, err = runner("pacman", "-Qdtq")
        if code not in (0, 1) or (code == 1 and err.strip()):
            raise RuntimeError(err.strip() or f"pacman вернул {code}")
        names = out.split()
        bad = [name for name in names if not PACKAGE_NAME.fullmatch(name)]
        if bad:
            raise RuntimeError(f"странное имя пакета: {bad[0]!r}")
        return names
    return []


def mount_points():
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as info:
        # Делим только по пробелу: другие пробельные символы mountinfo не экранирует.
        return [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split(" ")[4])
                for line in info]


def _mounted(target, home, mounts):
    """Есть ли подключение внутри цели или на пути к ней ниже домашней папки."""
    target = os.fspath(target)
    for point in mounts:
        if point == target or point.startswith(target + os.sep):
            return True
        if point.startswith(home + os.sep) and target.startswith(point + os.sep):
            return True
    return False


def _step(key, paths, runner, mounts, skipped):
    title = _source(key).title
    if key in USER_KEYS:
        targets, home, points = [], os.path.realpath(paths.home), mounts()
        for target in _user_targets(key, paths):
            # Отсеиваем до обхода: чужой диск не считаем и не ждём от него ответа.
            if _mounted(target, home, points):
                skipped.append((title, f"{target}: здесь подключён другой диск или папка"))
            else:
                targets.append(target)
        stamps = {os.fspath(t): stamp(t) for t in targets}
        sizes, partial = freeable(targets)
        return Step(key, title, sum(sizes.values()), False, targets,
                    partial=partial, stamps=stamps)
    targets = _root_targets(key, paths, runner)
    if key in ("coredump", "pacman"):
        sizes, partial = freeable(targets)
        size = sum(sizes.values())
    else:
        item = _source(key)(paths, runner)
        size, partial = item.size, item.partial
    return Step(key, title, size, True, targets, ROOT_ACTIONS[key], partial)


def build_plan(keys, paths, runner=run, mounts=mount_points):
    """(шаги, пропущенное). Ничего не удаляет."""
    unknown = [key for key in keys if key not in CLEANABLE]
    if unknown:
        raise ValueError(f"нельзя очистить: {', '.join(unknown)}; можно: {', '.join(CLEANABLE)}")
    steps, skipped = [], []
    for key in dict.fromkeys(keys):
        try:
            step = _step(key, paths, runner, mounts, skipped)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            skipped.append((_source(key).title, str(exc)))
            continue
        if not (step.size if key == "journal" else step.targets):
            skipped.append((step.title, "чистить нечего"))
        else:
            steps.append(step)
    return steps, skipped


def _unlock(top):
    """Возвращает себе права на папки: часть кэшей создаётся только для чтения."""
    def allow(path):
        try:
            mode = os.lstat(path).st_mode
            if stat.S_ISDIR(mode) and mode & stat.S_IRWXU != stat.S_IRWXU:
                os.chmod(path, stat.S_IMODE(mode) | stat.S_IRWXU)
        except OSError:
            pass  # настоящую причину покажет само удаление

    allow(top)
    for current, folders, _ in os.walk(top):
        for name in folders:
            allow(os.path.join(current, name))


def remove_child(key, target, paths, mounts, expected):
    """Удаляет один элемент, лежащий прямо в разрешённой папке пункта."""
    target = Path(target)
    if (key not in USER_KEYS or target.name in ("", ".", "..", *KEEP.get(key, ()))
            or target.parent not in safe_folders(key, paths)):
        raise RuntimeError(f"{target} вне разрешённых мест")
    mode = os.lstat(target).st_mode
    if _mounted(target, os.path.realpath(paths.home), mounts):
        raise RuntimeError(f"{target}: здесь подключён другой диск или папка")
    if stamp(target) != expected:
        raise Changed(f"{target} изменился после показа списка, оставлен: повторите очистку")
    if stat.S_ISDIR(mode):
        _unlock(target)
        shutil.rmtree(target)
    else:
        os.unlink(target)  # ссылка удаляется сама, без того, на что указывает


def _clean_user(step, paths, mounts, log):
    result = Result(step.key, step.title)
    for target in step.targets:
        target = Path(target)
        # Описание в корзине остаётся, пока не удалён сам файл.
        if step.key == "trash" and target.parent.name == "info":
            original = target.parent.parent / "files" / target.name.removesuffix(".trashinfo")
            if os.path.lexists(original):
                continue
        before = freeable([target])[0]
        log(event="intent", key=step.key, path=os.fspath(target))
        error, done, event = "", False, "failed"
        try:
            remove_child(step.key, target, paths, mounts(), step.stamps.get(os.fspath(target)))
            done, event = True, "done"
        except FileNotFoundError:
            result.skipped.append(f"{target}: уже нет")
            done, event = True, "done"
        except Changed as exc:
            error, event = str(exc), "kept"
            result.skipped.append(error)
        except (OSError, RuntimeError) as exc:
            error = str(exc)
            result.errors.append(error)
        finally:
            # Запись остаётся и тогда, когда удаление прервали на середине.
            left = set() if done else {(st.st_dev, st.st_ino) for _, st in walk(target, [])}
            freed = sum(size for key, size in before.items() if key not in left)
            result.freed += freed
            log(event=event, key=step.key, path=os.fspath(target),
                freed=freed, error=error)
    return result


def root_command(args):
    return ["pkexec", "/usr/bin/python3", "-I", "-c", HELPER.read_text(encoding="utf-8"), *args]


def elevate(args, on_line):
    """Запускает root_helper через pkexec и отдаёт его вывод по строке, сразу."""
    with subprocess.Popen(root_command(args), stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as process:
        for raw in process.stdout:
            on_line(raw.decode("utf-8", "replace").rstrip("\n"))
    return process.returncode


def restore_command(step):
    """Как вернуть сирот: они были зависимостями, поэтому --asdeps."""
    return "sudo pacman -S --asdeps " + " ".join(step.targets)


def root_args(steps):
    args = []
    for step in steps:
        if step.key == "journal":
            args.append("journal=")
            continue
        for target in step.targets:
            value = Path(target).name if step.key == "coredump" else os.fspath(target)
            args.append(f"{step.key}={value}")
    return args


def _clean_root(steps, elevated, log):
    results = {step.key: Result(step.key, step.title) for step in steps}
    began, ended, messages = set(), set(), []

    def on_line(line):
        try:
            data = json.loads(line)
            key, event = data["key"], data["event"]
            result = results[key]
        except (ValueError, KeyError, TypeError):
            messages.append(line)
            log(event="message", text=line)
            return
        log(**{**data, "event": f"root-{event}"})
        if event == "begin":
            began.add(key)
        elif event == "removed":
            result.freed += data.get("freed", 0)
        elif event == "skipped":
            result.skipped.append(f"{data.get('target')}: {data.get('text')}")
        elif event == "error":
            result.errors.append(data.get("text", ""))
        elif event == "exit":
            ended.add(key)
            if data.get("code") and not result.errors:
                result.errors.append(f"команда вернула код {data['code']}")

    args = root_args(steps)
    log(event="intent", keys=list(results), targets=args)
    for step in steps:
        if step.key == "orphans":
            # До удаления: имена нужны, даже если pkexec оборвётся на середине.
            results[step.key].restore = restore_command(step)
            log(event="restore", key=step.key, packages=list(step.targets),
                command=results[step.key].restore)
    try:
        code = elevated(args, on_line)
        failure = {126: "запрос пароля отменён",
                   127: "pkexec не дал прав (отказ или некому спросить пароль)",
                   }.get(code, f"pkexec вернул {code}")
    except (OSError, subprocess.SubprocessError) as exc:
        failure = f"не удалось запустить pkexec: {exc}"
    for key, result in results.items():
        if key not in began:
            detail = " ".join(messages[-3:])
            result.errors.append(f"не выполнено: {failure}. {detail}".strip())
        elif key not in ended:
            result.errors.append(f"прервано: часть могла быть удалена ({failure})")
        log(event="result", key=key, freed=result.freed, error="; ".join(result.errors))
    return list(results.values())


def check_plan(steps):
    """Весь план проверяется до первого удаления."""
    keys = [step.key for step in steps]
    for step in steps:
        if (step.key not in CLEANABLE or step.needs_root != (step.key in ROOT_ACTIONS)
                or keys.count(step.key) > 1):
            raise ValueError(f"недопустимый шаг: {step.key}")
        if step.key == "orphans" and not all(PACKAGE_NAME.fullmatch(n) for n in step.targets):
            raise ValueError("странное имя пакета")
        # Пустой список для root_helper означал бы «пункта нет».
        if step.needs_root and step.key != "journal" and not step.targets:
            raise ValueError(f"пустой шаг: {step.key}")


def quiet_steps(steps, limit):
    """Что чистится тихо: только QUIET_KEYS без root и только если набралось не меньше limit байт."""
    chosen = [s for s in steps if s.key in QUIET_KEYS and not s.needs_root and s.targets]
    return chosen if chosen and sum(s.size for s in chosen) >= limit else []


class Busy(RuntimeError):
    """Идёт сборка или установка пакетов: кэш из-под неё не трогаем."""


BUILDERS = "yay|paru|makepkg|pacman"
PACMAN_LOCK = Path("/var/lib/pacman/db.lck")


def builders_running(runner=run, lock=PACMAN_LOCK):
    """True, если работают yay/paru/makepkg/pacman. Не удалось проверить: считаем, что работают."""
    if lock.exists():
        return True
    try:
        code, _, _ = runner("pgrep", "-x", BUILDERS)
    except (OSError, subprocess.SubprocessError):
        return True
    return code != 1


def execute_quiet(steps, paths, limit, mounts=mount_points, runner=run, lock=PACMAN_LOCK):
    """Единственное удаление без вопроса: пишет в журнал, что оно тихое. None, если нечего чистить.

    Busy, если в этот момент идёт сборка или установка пакетов.
    """
    chosen = quiet_steps(steps, limit)
    if chosen and builders_running(runner, lock):
        raise Busy("идёт сборка или установка пакетов, чистка отложена до следующей проверки")
    return execute(chosen, paths, lambda _: True, mounts=mounts, source="quiet") if chosen else None


def execute(steps, paths, confirm, elevated=elevate, mounts=mount_points, source=""):
    """Спрашивает confirm(steps) и только после True удаляет. None, если отказ."""
    if not steps:
        return None
    check_plan(steps)
    if confirm(steps) is not True:
        return None
    # Журнал открывается до удаления: нет журнала, нет и очистки.
    try:
        paths.log.parent.mkdir(parents=True, exist_ok=True)
        # Без with: close ниже должен молчать после сбоя записи.
        journal = open(paths.log, "a", encoding="utf-8",  # noqa: SIM115
                       errors="backslashreplace")
    except OSError as exc:
        raise LogError(f"не смог открыть журнал, ничего не удалено: {exc}") from exc

    def log(**entry):
        entry = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), **entry}
        try:
            journal.write(json.dumps(entry, ensure_ascii=False) + "\n")
            journal.flush()
        except OSError as exc:
            raise LogError("не смог записать журнал, очистка остановлена; "
                           f"часть уже могла быть удалена: {exc}") from exc

    try:
        log(event="start", keys=[step.key for step in steps], **({"source": source} if source else {}))
        results = [_clean_user(s, paths, mounts, log) for s in steps if not s.needs_root]
        root = [s for s in steps if s.needs_root]
        if root:
            results += _clean_root(root, elevated, log)
    finally:
        # После сбоя записи close повторяет его и заслонил бы понятное сообщение.
        with suppress(OSError):
            journal.close()
    return results
