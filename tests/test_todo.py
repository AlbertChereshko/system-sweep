import io
import json
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path

from sweep import __main__ as cli
from sweep import review, todo

from .test_review import NOW, Base

JOURNAL = """# Скриншоты: задачи

```text
- [ ] `пример.png` — из пояснения, не в счёт
```

- [ ] `Screenshot_20261218-091500_Chrome.jpg` — поправить кнопку входа
- [/] Снимок экрана от 2026-12-19 14-22-33.png - меню в трее
* [x] [[Screenshot_20261201-100000.jpg]] — подпись в Znahar; 2026-12-19, PR #12
- [Х] ![[b.png|превью]] готово русской буквой
- [-] `мем.png`
- [?] `странный.png` — неизвестная отметка, не в счёт
- [ ] phone/Screenshots/c.png — по хвосту пути
просто текст
"""


def cmd(**kw):
    args = dict(add_new=False, rule=False, add_rule=None, as_json=False)
    args.update(kw)
    return Namespace(**args)


class Parse(Base):
    def test_all_spellings(self):
        entries = todo.parse(JOURNAL)
        self.assertEqual([(e.status, e.name, e.task) for e in entries], [
            ("todo", "Screenshot_20261218-091500_Chrome.jpg", "поправить кнопку входа"),
            ("doing", "Снимок экрана от 2026-12-19 14-22-33.png", "меню в трее"),
            ("done", "Screenshot_20261201-100000.jpg", "подпись в Znahar; 2026-12-19, PR #12"),
            ("done", "b.png", "готово русской буквой"),
            ("skip", "мем.png", ""),
            ("todo", "phone/Screenshots/c.png", "по хвосту пути"),
        ])
        self.assertEqual(entries[0].line, 7)

    def test_plain_name_without_extension_split_by_dash(self):
        self.assertEqual(todo.split_name("скрин без расширения — задача"),
                         ("скрин без расширения", "задача"))
        self.assertEqual(todo.split_name("Screen - 2026.png - задача"),
                         ("Screen - 2026.png", "задача"))

    def test_find_by_name_tail_and_last_line_wins(self):
        journal = todo.Journal(Path("j.md"), True, todo.parse(
            "- [ ] `a.png` — раз\n- [x] `a.png` — два\n- [/] phone/Screenshots/c.png\n"))
        self.assertEqual(journal.find(Path("/x/Скриншоты/a.png")).task, "два")
        self.assertEqual(journal.find(Path("/h/phone/Screenshots/c.png")).status, "doing")
        self.assertIsNone(journal.find(Path("/h/laptop/Screenshots/c.png")))

    def test_default_path(self):
        docs = self.home / "Документы"
        self.assertEqual(todo.default_path(self.home, docs, {}), docs / todo.FILE_NAME)
        self.assertEqual(todo.default_path(self.home, docs, {todo.ENV: "notes/t.md"}),
                         self.home / "notes/t.md")
        self.assertEqual(todo.default_path(self.home, docs, {todo.ENV: "/tmp/t.md"}),
                         Path("/tmp/t.md"))


class Statuses(Base):
    def journal(self, text):
        (self.home / "Документы").mkdir(exist_ok=True)
        path = self.home / "Документы" / todo.FILE_NAME
        path.write_text(text, encoding="utf-8")
        return path

    def test_review_marks_shots_and_counts(self):
        self.make("Скриншоты/Screenshot_20261218-091500_Chrome.jpg", b"a" * 50, age=3)
        self.make("Скриншоты/мем.png", b"b" * 50, age=2)
        self.make("Скриншоты/новый.png", b"c" * 50, age=1)
        self.journal(JOURNAL)
        found = self.build()
        shots = {s.path.name: (s.status, s.task) for s in found.screens.shots}
        self.assertEqual(shots, {
            "Screenshot_20261218-091500_Chrome.jpg": ("todo", "поправить кнопку входа"),
            "мем.png": ("skip", ""), "новый.png": ("none", "")})
        line = review.journal_line(found.screens, self.home)
        self.assertEqual(line, "Журнал задач: ~/Документы/screenshots-todo.md: ждёт 1, "
                               "не задача 1, нет в журнале 1; строк без файла: 4")
        listing = review.describe_screens(found, self.home)
        self.assertIn("ждёт           ~/Скриншоты/Screenshot_20261218-091500_Chrome.jpg", listing)
        self.assertIn("· поправить кнопку входа", listing)
        self.assertIn(line, review.describe(found, self.home))
        data = review.as_json(found)["screens"]
        self.assertEqual(data["journal"]["counts"], {"todo": 1, "skip": 1, "none": 1})
        self.assertEqual(len(data["journal"]["orphans"]), 4)
        self.assertEqual({s["status"] for s in data["shots"]}, {"todo", "skip", "none"})

    def test_no_journal_yet(self):
        self.make("Скриншоты/a.png", age=3)
        found = self.build()
        self.assertEqual(found.screens.shots[0].status, "none")
        self.assertIn("ещё нет (создать: system-sweep todo --add-new)",
                      review.journal_line(found.screens, self.home))

    def test_unreadable_journal_is_reported(self):
        self.make("Скриншоты/a.png", age=3)
        self.journal("").write_bytes(b"\xff\xfe\x00 bad")
        found = self.build()
        self.assertTrue(found.screens.journal.error)
        self.assertIn("не прочитан", review.journal_line(found.screens, self.home))

    def test_review_never_writes_journal(self):
        self.make("Скриншоты/a.png", age=3)
        before = self.snapshot()
        found = self.build()
        review.describe(found, self.home, full=True)
        review.describe_screens(found, self.home)
        self.assertEqual(self.snapshot(), before)


class AddNew(Statuses):
    def test_creates_journal_with_header(self):
        self.make("Скриншоты/a.png", b"a" * 50, age=5)
        self.make("Скриншоты/b`c.png", b"b" * 50, age=1)
        shots = self.build().screens.shots
        path = self.home / "Документы" / todo.FILE_NAME
        added = todo.add_new(path, shots, clock=lambda: NOW)
        self.assertEqual([s.path.name for s in added], ["b`c.png", "a.png"])
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(todo.HEADER))
        self.assertIn("- [ ] `b'c.png` — \n- [ ] `a.png` — \n", text)
        self.assertEqual([e.name for e in todo.parse(text)], ["b'c.png", "a.png"])

    def test_appends_only_new_and_keeps_old_text(self):
        old = "# мой журнал\n- [x] `a.png` — сделано\nмоя заметка без перевода строки"
        path = self.journal(old)
        keep = self.make("Скриншоты/a.png", b"a" * 3000, age=50)
        self.make("Скриншоты/b.png", b"b" * 50, age=5)
        self.make("Screenshots/копия a.png", b"a" * 3000, age=3)  # дубль не дописываем
        self.make("Screenshots/b.png", b"x" * 60, age=4)          # то же имя: одна строка
        shots = self.build().screens.shots
        added = todo.add_new(path, shots, clock=lambda: NOW)
        self.assertEqual([s.path.name for s in added], ["b.png"])
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(old + "\n\n## Новые скриншоты, "))
        self.assertTrue(text.endswith("\n- [ ] `b.png` — \n"))
        self.assertTrue(keep.exists())
        self.assertEqual(todo.add_new(path, self.build().screens.shots), [])
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_cli_add_new_and_show(self):
        self.make("Скриншоты/a.png", b"a" * 50, age=5)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.todo_cmd(cmd(add_new=True), self.home), 0)
        self.assertIn("Дописано в ~/Документы/screenshots-todo.md: 1 шт.", out.getvalue())
        path = self.home / "Документы" / todo.FILE_NAME
        path.write_text(path.read_text(encoding="utf-8").replace(
            "- [ ] `a.png` — ", "- [x] `a.png` — готово\n- [/] `нет.png` — потерян"),
            encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            cli.todo_cmd(cmd(), self.home)
        text = out.getvalue()
        self.assertIn("Готово: 1\n  ~/Скриншоты/a.png  · готово", text)
        self.assertIn("В журнале, но файла нет: 1", text)
        self.assertIn("не перемещаются и не удаляются", text)
        out = io.StringIO()
        with redirect_stdout(out):
            cli.todo_cmd(cmd(as_json=True), self.home)
        self.assertEqual(json.loads(out.getvalue())["counts"], {"done": 1})
        self.assertTrue((self.home / "Скриншоты/a.png").exists())


class Rule(Base):
    def test_rule_names_the_journal(self):
        rule = todo.rule_text(self.home / "Документы" / todo.FILE_NAME, self.home)
        self.assertIn("`~/Документы/screenshots-todo.md`", rule)
        self.assertIn("поставь `[x]`", rule)

    def test_add_rule_appends_then_updates_in_place(self):
        target = self.home / ".claude/CLAUDE.md"
        target.parent.mkdir()
        target.write_text("# мои правила\nне трогать\n", encoding="utf-8")
        self.assertEqual(todo.add_rule(target, "правило 1"), "added")
        self.assertEqual(todo.add_rule(target, "правило 1"), "same")
        target.write_text(target.read_text(encoding="utf-8") + "\n## ещё моё\n",
                          encoding="utf-8")
        self.assertEqual(todo.add_rule(target, "правило 2"), "updated")
        text = target.read_text(encoding="utf-8")
        self.assertEqual(text, f"# мои правила\nне трогать\n\n{todo.BEGIN}\nправило 2\n"
                               f"{todo.END}\n## ещё моё\n")
        backup = target.with_name("CLAUDE.md.system-sweep.bak")
        self.assertIn("правило 1", backup.read_text(encoding="utf-8"))

    def test_add_rule_follows_symlink(self):
        real = self.home / "dotfiles/AGENTS.md"
        real.parent.mkdir()
        real.write_text("моё\n", encoding="utf-8")
        link = self.home / ".codex/AGENTS.md"
        link.parent.mkdir()
        link.symlink_to(real)
        todo.add_rule(link, "правило")
        self.assertTrue(link.is_symlink())
        self.assertIn("правило", real.read_text(encoding="utf-8"))

    def test_cli_add_rule_asks_and_skips_missing_agent(self):
        (self.home / ".claude").mkdir()
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.todo_cmd(cmd(add_rule=[]), self.home, confirm=lambda targets: False)
        self.assertEqual(code, 0)
        self.assertIn("Codex: папки ~/.codex нет, пропускаю.", out.getvalue())
        self.assertIn("Ничего не изменено.", out.getvalue())
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())
        with redirect_stdout(io.StringIO()):
            cli.todo_cmd(cmd(add_rule=[]), self.home, confirm=lambda targets: True)
        text = (self.home / ".claude/CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("~/Документы/screenshots-todo.md", text)
        self.assertFalse((self.home / ".codex").exists())

    def test_docs_carry_the_same_rule(self):
        docs = Path(__file__).resolve().parent.parent / "docs/screenshots-todo.md"
        rule = todo.RULE.format(path="~/Документы/screenshots-todo.md")
        self.assertIn(rule, docs.read_text(encoding="utf-8"))
