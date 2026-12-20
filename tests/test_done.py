import io
import os
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path

from sweep import __main__ as cli
from sweep import done, organizer, review
from sweep.scanner import Paths

from .test_review import Base

LAPTOP = "Изображения/Screenshots"
PHONE = "Документы/Pictures/Screenshots"


def cmd(**kw):
    args = dict(add_new=False, rule=False, add_rule=None, as_json=False, move_done=False,
                undo_done=None)
    args.update(kw)
    return Namespace(**args)


class Fixture(Base):
    def setUp(self):
        super().setUp()
        self.paths = Paths(home=self.home)

    def journal(self, text):
        path = self.home / "Документы/screenshots-todo.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def phone(self):
        (self.home / "Документы/Pictures/.stfolder").mkdir(parents=True)

    def config(self, kind="sendreceive", path="~/Документы/Pictures", where=".local/state"):
        conf = self.home / where / "syncthing/config.xml"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text(f'<configuration><folder id="p" label="Телефон" path="{path}" '
                        f'type="{kind}"></folder></configuration>', encoding="utf-8")

    def plan(self):
        return done.build_plan(review.screens(self.home), self.home)

    def run_cli(self, answer=True, **kw):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.todo_cmd(cmd(**kw), self.home, confirm_done=lambda moves: answer)
        return code, out.getvalue()


class Plan(Fixture):
    def test_only_done_shots_move_into_folder_next_to_them(self):
        ready = self.make(f"{LAPTOP}/2026-12/готов.png", b"a" * 50)
        wait = self.make(f"{LAPTOP}/ждёт.png", b"b" * 50)
        self.journal("- [x] `готов.png` — кнопка в трее; 2026-12-19, PR #12\n"
                     "- [ ] `ждёт.png` — меню\n")
        plan = self.plan()
        self.assertEqual([(m.src, m.dst) for m in plan.moves],
                         [(ready, self.home / LAPTOP / done.DONE_DIR / "готов.png")])
        self.assertEqual(plan.syncs, [])
        self.assertTrue(ready.exists() and wait.exists())  # план ничего не двигает

    def test_taken_name_is_never_overwritten(self):
        self.make(f"{LAPTOP}/готов.png", b"new")
        old = self.make(f"{LAPTOP}/{done.DONE_DIR}/готов.png", b"old")
        self.journal("- [x] `готов.png` — задача\n")
        plan = self.plan()
        self.assertEqual(plan.moves, [])
        self.assertEqual([(s.path.name, why) for s, why in plan.kept],
                         [("готов.png", f"в «{done.DONE_DIR}» уже есть файл с таким именем")])
        self.assertEqual(old.read_bytes(), b"old")

    def test_parked_shot_is_not_moved_again_and_marked_in_review(self):
        parked = self.make(f"{LAPTOP}/{done.DONE_DIR}/готов.png", b"a" * 50)
        self.journal("- [x] `готов.png` — задача\n")
        found = review.screens(self.home)
        self.assertEqual([s.path for s in found.parked()], [parked])
        self.assertEqual(done.ready(found), [])
        plan = done.build_plan(found, self.home)
        self.assertEqual((plan.moves, len(plan.parked)), ([], 1))
        self.assertIn(f"уже в «{done.DONE_DIR}»: 1 шт.", "\n".join(
            review.screens_lines(found, self.home)))
        self.assertIn(f"в «{done.DONE_DIR}»", review.shot_line(found.shots[0], self.home))

    def test_same_name_in_two_folders_gets_its_own_folder_each(self):
        a = self.make(f"{LAPTOP}/a.png", b"1" * 50)
        b = self.make("Скриншоты/a.png", b"2" * 50)
        self.journal("- [x] `a.png` — задача\n")
        dsts = sorted(m.dst for m in self.plan().moves)
        self.assertEqual(dsts, sorted([a.parent / done.DONE_DIR / "a.png",
                                       b.parent / done.DONE_DIR / "a.png"]))

    def test_parked_copy_is_not_the_one_to_keep(self):
        self.make(f"{LAPTOP}/{done.DONE_DIR}/a.png", b"s" * 3000, age=100)
        keep = self.make(f"{LAPTOP}/b.png", b"s" * 3000, age=5)
        found = review.build(self.home)
        copy = next(s for s in found.screens.shots if s.parked)
        self.assertEqual(copy.same_as, keep)

    def test_folder_name_is_the_same_in_review(self):
        self.assertEqual(done.DONE_DIR, review.PARKED)


class Syncthing(Fixture):
    def test_phone_shot_stays_inside_synced_folder(self):
        self.phone()
        self.config()
        shot = self.make(f"{PHONE}/Screenshot_20261201-100000.jpg", b"p" * 50)
        self.journal("- [x] `Screenshot_20261201-100000.jpg` — подпись в Znahar\n")
        plan = self.plan()
        dst = plan.moves[0].dst
        self.assertEqual(dst, self.home / PHONE / done.DONE_DIR / shot.name)
        self.assertTrue(dst.is_relative_to(self.home / "Документы/Pictures"))
        self.assertEqual([(s.kind, s.label) for s in plan.syncs], [("sendreceive", "Телефон")])
        text = done.plan_text(plan, self.home)
        self.assertIn("«Отправка и приём»", text)
        self.assertIn("на телефоне файл тоже переедет", text)
        self.assertIn("не удалится", text)

    def test_old_config_place_and_receive_only(self):
        self.phone()
        self.config(kind="receiveonly", where=".config")
        self.make(f"{PHONE}/a.jpg", b"p" * 50)
        self.journal("- [x] `a.jpg` — задача\n")
        text = done.plan_text(self.plan(), self.home)
        self.assertIn("«Только приём»", text)
        self.assertIn("на телефоне файл останется на старом месте", text)

    def test_unknown_mode_is_treated_as_send_receive(self):
        self.phone()
        self.make(f"{PHONE}/a.jpg", b"p" * 50)
        self.journal("- [x] `a.jpg` — задача\n")
        plan = self.plan()
        self.assertEqual(len(plan.moves), 1)
        self.assertIn("режим не прочитан", done.plan_text(plan, self.home))

    def test_ignored_folder_blocks_moves(self):
        self.phone()
        (self.home / "Документы/Pictures/.stignore").write_text(
            "// заметка\n*.tmp\n(?i)можно удалить\n", encoding="utf-8")
        shot = self.make(f"{PHONE}/a.jpg", b"p" * 50)
        self.journal("- [x] `a.jpg` — задача\n")
        plan = self.plan()
        self.assertEqual(plan.moves, [])
        self.assertIn(".stignore", plan.kept[0][1])
        self.assertIn("ничего не переносится", done.plan_text(plan, self.home))
        self.assertTrue(shot.exists())

    def test_ignore_patterns(self):
        root = self.home / "sync"
        (root / ".stfolder").mkdir(parents=True)
        target = root / "Screenshots" / done.DONE_DIR
        for patterns, hit in (("*.tmp\n", False), ("/Screenshots\n", True),
                              ("/Можно удалить\n", False), ("Можно*\n", True),
                              ("!Можно удалить\n", False), ("#include x\n", False),
                              ("(?i)/screenshots/можно удалить\n", True)):
            (root / ".stignore").write_text(patterns, encoding="utf-8")
            self.assertEqual(done.ignored(root, target), hit, patterns)


class Move(Fixture):
    def test_move_and_undo_round_trip(self):
        shot = self.make(f"{LAPTOP}/готов.png", b"a" * 50)
        self.journal("- [x] `готов.png` — кнопка в трее; 2026-12-19, PR #12\n")
        plan = self.plan()
        batch, moved, failed = done.execute(plan, self.paths)
        target = self.home / LAPTOP / done.DONE_DIR / "готов.png"
        self.assertEqual((len(moved), failed), (1, []))
        self.assertFalse(shot.exists())
        self.assertEqual(target.read_bytes(), b"a" * 50)
        self.assertEqual(done.moved_text(plan.tasks()),
                         f"В «{done.DONE_DIR}» перенесён 1 скриншот. Выполнено: кнопка в трее.")
        self.assertEqual(done.last_info(self.paths), (batch, 1))
        # Свой журнал: «Откатить последний» в «Порядке в папках» эту партию не видит.
        self.assertIsNone(organizer.last_batch(self.paths))
        back, skipped = done.undo(self.paths)
        self.assertEqual((back, skipped), ([shot], []))
        self.assertTrue(shot.exists())
        self.assertFalse((self.home / LAPTOP / done.DONE_DIR).exists())  # пустую папку убрали
        self.assertIsNone(done.last_info(self.paths))

    def test_file_taken_between_plan_and_move_stays(self):
        shot = self.make(f"{LAPTOP}/a.png", b"a" * 50)
        self.journal("- [x] `a.png` — задача\n")
        plan = self.plan()
        self.make(f"{LAPTOP}/{done.DONE_DIR}/a.png", b"other")
        _batch, moved, failed = done.execute(plan, self.paths)
        self.assertEqual(moved, [])
        self.assertEqual(len(failed), 1)
        self.assertTrue(shot.exists())
        self.assertEqual((self.home / LAPTOP / done.DONE_DIR / "a.png").read_bytes(), b"other")


class Texts(Fixture):
    def shots(self, *tasks):
        return [review.Shot(Path(f"/x/{n}.png"), 1, 0, False, status="done", task=t)
                for n, t in enumerate(tasks)]

    def test_task_names_without_repeats_and_with_tail(self):
        shots = self.shots("а; 2026-12-19, PR #1", "а", "б", "", "г")
        self.assertEqual(done.task_names(shots), "а; б; 3.png и ещё 1")

    def test_plural(self):
        self.assertIn("перенесено 3 скриншота", done.moved_text(self.shots("а", "б", "в")))
        self.assertIn("перенесено 5 скриншотов", done.moved_text(self.shots(*"абвгд")))
        self.assertTrue(done.notify_text(self.shots("а")).startswith("Готово по 1 скриншоту: а."))
        self.assertTrue(done.notify_text(self.shots("а", "б")).startswith("Готово по 2 скриншотам"))

    def test_notify_once_and_again_for_new_task(self):
        first = self.shots("а", "б")
        seen = done.remember(done.unseen(first, []), [])
        self.assertEqual(done.unseen(first, seen), [])
        changed = self.shots("а", "другая")
        self.assertEqual([s.task for s in done.unseen(changed, seen)], ["другая"])

    def test_remember_is_bounded(self):
        many = [review.Shot(Path(f"/x/{n}.png"), 1, 0, False) for n in range(done.SEEN_LIMIT + 5)]
        self.assertEqual(len(done.remember(many, ["старый"])), done.SEEN_LIMIT)

    def test_ready_skips_copies_and_repeated_names(self):
        a = review.Shot(Path("/x/a.png"), 1, 0, False, status="done")
        copy = review.Shot(Path("/y/b.png"), 1, 0, False, status="done", same_as=Path("/z"))
        twin = review.Shot(Path("/y/a.png"), 1, 0, False, status="done")
        wait = review.Shot(Path("/x/c.png"), 1, 0, False, status="todo")
        self.assertEqual(done.ready(review.Screens(shots=[a, copy, twin, wait])), [a])


class Cli(Fixture):
    def test_move_done_asks_and_no_means_nothing(self):
        shot = self.make(f"{LAPTOP}/a.png", b"a" * 50)
        self.journal("- [x] `a.png` — задача\n")
        code, out = self.run_cli(answer=False, move_done=True)
        self.assertEqual(code, 0)
        self.assertIn(f"Перенести в «{done.DONE_DIR}»: 1 шт.", out)
        self.assertIn("Ничего не перенесено.", out)
        self.assertTrue(shot.exists())

    def test_move_done_then_undo(self):
        shot = self.make(f"{LAPTOP}/a.png", b"a" * 50)
        self.journal("- [x] `a.png` — задача\n")
        code, out = self.run_cli(move_done=True)
        self.assertEqual(code, 0)
        self.assertIn("Выполнено: задача.", out)
        self.assertIn("system-sweep todo --undo-done", out)
        self.assertFalse(shot.exists())
        code, out = self.run_cli(undo_done="")
        self.assertEqual((code, out.splitlines()[0]), (0, "Возвращено на место: 1"))
        self.assertTrue(shot.exists())

    def test_undo_without_journal(self):
        code, out = self.run_cli(undo_done="")
        self.assertEqual(code, 1)
        self.assertIn("журнала нет", out)

    def test_plain_todo_hints_at_move_and_counts_parked(self):
        self.make(f"{LAPTOP}/a.png", b"a" * 50)
        self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png", b"b" * 50)
        self.journal("- [x] `a.png` — задача\n- [x] `b.png` — старая\n")
        _code, out = self.run_cli()
        self.assertIn(f"Уже в «{done.DONE_DIR}»: 1", out)
        self.assertIn("system-sweep todo --move-done", out)
        self.assertTrue((self.home / LAPTOP / "a.png").exists())

    def test_parser_knows_the_options(self):
        args = cli.parser().parse_args(["todo", "--move-done"])
        self.assertTrue(args.move_done)
        args = cli.parser().parse_args(["todo", "--undo-done"])
        self.assertEqual(args.undo_done, "")


if __name__ == "__main__":
    import unittest

    unittest.main()
