"""Та часть очистки, что работает с правами root.

Файл целиком передаётся в `pkexec python3 -I -c`, поэтому не импортирует sweep.
Аргументы вида пункт=цель: это ровно то, что пользователь видел и подтвердил.
Перед удалением каждая цель проверяется заново; ничего сверх списка не удаляется.
Каждое событие сразу печатается строкой JSON.
"""

import json
import os
import re
import stat
import subprocess
import sys

COREDUMP = "/var/lib/systemd/coredump"
PACCACHE = "/usr/bin/paccache"
PACMAN = "/usr/bin/pacman"
JOURNALCTL = "/usr/bin/journalctl"
JOURNAL_KEEP = "200M"
UNITS = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def emit(key, event, **data):
    # Если читать вывод некому, print бросит ошибку и удаление остановится.
    print(json.dumps({"key": key, "event": event, **data}), flush=True)


def run_command(*cmd):
    done = subprocess.run(cmd, check=False, capture_output=True, text=True,
                          errors="replace", env={**os.environ, "LC_ALL": "C"})
    return done.returncode, done.stdout, done.stderr


def checked(*cmd):
    code, out, err = run_command(*cmd)
    if code != 0:
        raise RuntimeError(err.strip() or f"{cmd[0]} вернул {code}")
    return out


def parse_size(text):
    match = re.search(r"([\d.]+)\s*([BKMGT])", text)
    if not match:
        raise ValueError(f"не разобрал размер: {text!r}")
    return int(float(match[1]) * UNITS[match[2]])


def remove_files(key, files):
    failed = False
    for path in files:
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"{path}: это не обычный файл")
            os.unlink(path)
        except FileNotFoundError:
            emit(key, "skipped", target=path, text="уже нет")
        except OSError as exc:
            emit(key, "error", text=str(exc))
            failed = True
        else:
            freed = st.st_blocks * 512 if st.st_nlink == 1 else 0
            emit(key, "removed", target=path, freed=freed)
    return 1 if failed else 0


def coredump(names):
    bad = [name for name in names if "/" in name or name in ("", ".", "..")]
    if bad:
        raise RuntimeError(f"странное имя дампа: {bad[0]!r}")
    return remove_files("coredump", [os.path.join(COREDUMP, name) for name in names])


def pacman(shown):
    current = set()
    for args in (("-dk2",), ("-duk0",)):
        out = checked(PACCACHE, *args, "-vv", "--nocolor")
        current.update(line for line in out.splitlines() if line.startswith("/"))
    for path in shown:
        if path not in current:
            emit("pacman", "skipped", target=path, text="больше не лишний, оставлен")
    return remove_files("pacman", [path for path in shown if path in current])


def journal(_):
    def usage():
        return parse_size(checked(JOURNALCTL, "--disk-usage").split("take up", 1)[-1])

    before = usage()
    code, out, err = run_command(JOURNALCTL, f"--vacuum-size={JOURNAL_KEEP}")
    emit("journal", "output", text=out + err)
    emit("journal", "removed", target="старые записи журнала", freed=max(0, before - usage()))
    return code


def installed():
    return set(checked(PACMAN, "-Qq").split())


def orphans(shown):
    code, out, err = run_command(PACMAN, "-Qdtq")
    if code not in (0, 1) or (code == 1 and err.strip()):
        raise RuntimeError(err.strip() or f"pacman вернул {code}")
    current = set(out.split())
    for name in shown:
        if name not in current:
            emit("orphans", "skipped", target=name, text="больше не сирота, оставлен")
    names = [name for name in shown if name in current]
    if not names:
        return 0
    sizes = {}
    for name in names:
        info = checked(PACMAN, "-Qi", "--", name)
        sizes[name] = sum(parse_size(line.split(":", 1)[1])
                          for line in info.splitlines() if line.startswith("Installed Size"))
    # Только перечисленные пакеты: без -s ничего лишнего не удаляется.
    code, out, err = run_command(PACMAN, "-Rn", "--noconfirm", "--", *names)
    emit("orphans", "output", text=out + err)
    left = installed()
    for name in names:
        if name not in left:
            emit("orphans", "removed", target=name, freed=sizes[name])
    if code != 0:
        emit("orphans", "error", text=(err.strip().splitlines() or ["без сообщения"])[-1])
    return code


ACTIONS = {"coredump": coredump, "pacman": pacman, "journal": journal, "orphans": orphans}


def main(argv):
    wanted = {}
    for arg in argv:
        key, _, target = arg.partition("=")
        wanted.setdefault(key, []).extend([target] if target else [])
    unknown = [key for key in wanted if key not in ACTIONS]
    if unknown:
        emit(unknown[0], "error", text="неизвестный пункт")
        return 2
    failed = 0
    for key, targets in wanted.items():
        emit(key, "begin")
        try:
            code = ACTIONS[key](targets)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            # Сбой одного пункта не отменяет остальные.
            emit(key, "error", text=str(exc))
            code = 1
        emit(key, "exit", code=code)
        failed = failed or code
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
