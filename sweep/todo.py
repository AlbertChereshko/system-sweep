"""Журнал задач по скриншотам: screenshots-todo.md.

Без GTK. Одна строка журнала на скриншот: имя файла, статус, что сделать.

    - [ ] `Screenshot_20261218-091500_Chrome.jpg` — поправить кнопку входа
    - [/] `Снимок экрана от 2026-12-19 14-22-33.png` — меню в трее
    - [x] `Screenshot_20261201-100000.jpg` — подпись в Znahar; 2026-12-19, PR #12
    - [-] `мем.png` — не задача

Статус в скобках: [ ] ждёт, [/] в работе, [x] готово (и русская «х»), [-] не задача.
Имя пишется в обратных кавычках, в [[двойных скобках]] Obsidian или просто так.

Журнал только читается. Пишется он в двух случаях, и оба по команде пользователя:
дописать в конец строки новых скриншотов (todo --add-new или кнопка в окне) и добавить
правило в CLAUDE.md / AGENTS.md (todo --add-rule, с вопросом). Сами скриншоты здесь не
перемещаются и не удаляются.
"""

import os
import re
import shutil
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .text import printable

FILE_NAME = "screenshots-todo.md"
ENV = "SYSTEM_SWEEP_TODO"  # свой путь к журналу, если папка «Документы» не подходит

# Порядок важен: так статусы идут в итогах и списках.
STATUSES = {"done": "готово", "doing": "в работе", "todo": "ждёт", "skip": "не задача",
            "none": "нет в журнале"}
MARKS = {" ": "todo", "/": "doing", "x": "done", "X": "done", "х": "done", "Х": "done",
         "-": "skip"}
MARK_OF = {"todo": " ", "doing": "/", "done": "x", "skip": "-"}

LINE = re.compile(r"^\s*[-*+]\s+\[(.)\]\s+(.*?)\s*$")
SHOT_EXT = re.compile(r"^(.+?\.(?:png|jpe?g|webp|heic|gif|bmp|tiff?|svg|mp4|mkv|webm|mov|avi"
                      r"|m4v|3gp))(?=\s|$)", re.IGNORECASE)
SEPARATORS = " \t—–-|:"

HEADER = """# Скриншоты: задачи

Журнал System Sweep. Одна строка на скриншот, например:

```text
- [ ] `Screenshot_20261218-091500_Chrome.jpg` — поправить кнопку входа
```

Статус в скобках: `[ ]` ждёт, `[/]` в работе, `[x]` готово, `[-]` не задача.
Claude Code и Codex ставят `[x]`, когда закончили задачу по скриншоту.
Новые строки дописывает System Sweep (кнопка «Дописать новые» или `system-sweep todo --add-new`).
"""

BEGIN = "<!-- system-sweep: screenshots-todo -->"
END = "<!-- /system-sweep: screenshots-todo -->"

RULE = """## Журнал скриншотов (System Sweep)

Задачи по скриншотам ведутся в журнале `{path}`.
Одна строка на скриншот, например:

```text
- [ ] `Screenshot_20261218-091500_Chrome.jpg` — поправить кнопку входа
```

Статус в скобках: `[ ]` ждёт, `[/]` в работе, `[x]` готово, `[-]` не задача.

- Если задача пришла со скриншота (пользователь прислал его или назвал файл из папок «Скриншоты», «Screenshots», «Снимки экрана»), найди строку этого файла в журнале по имени. Строки нет: допиши её в конец журнала со статусом `[/]` и коротко, что делаешь.
- Начал работу: поставь `[/]` и коротко впиши задачу, если её нет.
- Задача сделана и проверена (или пользователь сказал, что готово): поставь `[x]` и допиши в конце строки дату и где результат, например `; 2026-12-19, PR #12`.
- Меняй только строки своих скриншотов. Другие строки и заголовок журнала не трогай.
- Сами скриншоты не перемещай и не удаляй: это делает System Sweep."""

AGENT_FILES = (("Claude Code", ".claude/CLAUDE.md"), ("Codex", ".codex/AGENTS.md"))


@dataclass
class Entry:
    line: int      # номер строки в файле, с 1
    status: str    # ключ из STATUSES
    name: str      # имя файла или хвост пути, как записано
    task: str = ""


@dataclass
class Journal:
    path: Path
    exists: bool = False
    entries: list = field(default_factory=list)
    error: str = ""

    def find(self, path):
        """Строка журнала для скриншота: по имени файла, а с «/» по хвосту пути.
        Если строк несколько, берётся последняя: её дописали позже."""
        path = Path(path)
        name = path.name.replace("`", "'")  # так имя с обратной кавычкой пишет entry_line
        found = None
        for entry in self.entries:
            if "/" in entry.name:
                if path.as_posix().endswith("/" + entry.name.lstrip("/")):
                    found = entry
            elif entry.name in (path.name, name):
                found = entry
        return found

    def orphans(self, shots):
        """Строки журнала, для которых скриншота не нашлось (уже убран или имя с ошибкой)."""
        used = set()
        for shot in shots:
            entry = self.find(shot.path)
            if entry is not None:
                used.add(entry.line)
        return [e for e in self.entries if e.line not in used]


def default_path(home, documents, environ=os.environ):
    """Где журнал: $SYSTEM_SWEEP_TODO, иначе «Документы/screenshots-todo.md»."""
    own = environ.get(ENV, "").strip()
    if own:
        path = Path(own).expanduser()
        return path if path.is_absolute() else Path(home) / path
    return Path(documents) / FILE_NAME


def split_name(text):
    """(имя, задача) из того, что стоит после [ ]."""
    for start, end in (("`", "`"), ("![[", "]]"), ("[[", "]]")):
        if text.startswith(start):
            close = text.find(end, len(start))
            if close == -1:
                break
            name = text[len(start):close].split("|")[0].strip()
            return name, text[close + len(end):].strip(SEPARATORS)
    found = SHOT_EXT.match(text)
    if found:
        return found.group(1).strip(), text[found.end():].strip(SEPARATORS)
    parts = re.split(r"\s+[—–|-]\s+", text, maxsplit=1)
    task = parts[1] if len(parts) > 1 else ""
    return parts[0].strip(), task.strip(SEPARATORS)


def parse(text):
    """Строки «- [ ] имя — задача»; примеры внутри ``` не в счёт."""
    entries, fenced = [], False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        found = None if fenced else LINE.match(line)
        if not found or found.group(1) not in MARKS:
            continue
        name, task = split_name(found.group(2))
        if name:
            entries.append(Entry(number, MARKS[found.group(1)], name, task))
    return entries


def load(path):
    journal = Journal(Path(path))
    try:
        text = journal.path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return journal
    except (OSError, UnicodeDecodeError) as exc:
        journal.exists = True
        journal.error = printable(getattr(exc, "strerror", None) or exc)
        return journal
    journal.exists = True
    journal.entries = parse(text)
    return journal


def mark(shots, journal):
    """Проставляет скриншотам статус и задачу из журнала."""
    for shot in shots:
        entry = journal.find(shot.path)
        shot.status = entry.status if entry else "none"
        shot.task = entry.task if entry else ""


def counts(shots):
    """{статус: сколько}, только непустые, в порядке STATUSES."""
    found = Counter(getattr(shot, "status", "none") for shot in shots)
    return {key: found[key] for key in STATUSES if found[key]}


def counts_text(shots):
    numbers = counts(shots)
    return ", ".join(f"{STATUSES[key]} {count}" for key, count in numbers.items()) or "пусто"


# --- запись: только по команде пользователя ------------------------------------

def new_shots(shots):
    """Скриншоты без строки в журнале: без копий (их уберут как дубли), имя один раз."""
    seen, out = set(), []
    for shot in shots:
        if getattr(shot, "status", "none") != "none" or shot.same_as is not None:
            continue
        if shot.path.name in seen:
            continue
        seen.add(shot.path.name)
        out.append(shot)
    return out


def entry_line(shot):
    name = shot.path.name.replace("`", "'")
    return f"- [ ] `{name}` — "


def add_new(path, shots, clock=time.time):
    """Дописывает в конец журнала строки «ждёт» для новых скриншотов. Старое не трогает.

    Файла нет: создаётся с коротким пояснением сверху. Возвращает дописанные скриншоты.
    """
    path = Path(path)
    added = new_shots(shots)
    if not added:
        return []
    day = time.strftime("%Y-%m-%d", time.localtime(clock()))
    block = [f"## Новые скриншоты, {day}", ""] + [entry_line(s) for s in added]
    try:
        with open(path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                tail = stream.read(1)
            else:
                tail = b"\n"
        lead = "\n" if tail == b"\n" else "\n\n"
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(lead + "\n".join(block) + "\n")
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8") as stream:
            stream.write(HEADER + "\n" + "\n".join(block) + "\n")
    return added


def rule_text(path, home):
    try:
        shown = "~/" + str(Path(path).relative_to(home))
    except ValueError:
        shown = str(path)
    return RULE.format(path=shown)


def with_rule(text, rule):
    """Текст файла агента с правилом: свой блок заменяется, иначе дописывается в конец."""
    block = f"{BEGIN}\n{rule}\n{END}\n"
    start, end = text.find(BEGIN), text.find(END)
    if start != -1 and end > start:
        return text[:start] + block + text[end + len(END):].lstrip("\n")
    if not text:
        return block
    return text + ("\n" if text.endswith("\n") else "\n\n") + block


def add_rule(target, rule):
    """Пишет правило в CLAUDE.md или AGENTS.md. Старый файл сохраняется рядом (.system-sweep.bak).

    Возвращает «added», «updated», «same».
    """
    target = Path(target)
    try:
        old = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        old = None
    new = with_rule(old or "", rule)
    if new == old:
        return "same"
    target.parent.mkdir(parents=True, exist_ok=True)
    if old is not None:
        shutil.copy2(target, target.with_name(target.name + ".system-sweep.bak"))
    real = target.resolve()  # ссылку не заменяем файлом, пишем туда, куда она ведёт
    tmp = real.with_name(real.name + ".system-sweep.new")
    tmp.write_text(new, encoding="utf-8")
    if old is not None:
        shutil.copymode(real, tmp)
    os.replace(tmp, real)
    return "updated" if old is not None and BEGIN in old else "added"
