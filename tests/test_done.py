import io
import os
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from sweep import __main__ as cli
from sweep import done, organizer, review
from sweep.scanner import Paths

from .test_review import Base

LAPTOP = "Изображения/Screenshots"
PHONE = "Документы/Pictures/Screenshots"


def cmd(**kw):
    args = dict(add_new=False, rule=False, add_rule=None, as_json=False, move_done=False,
                undo_done=None, trash_done=False, undo_trash=None)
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
            code = cli.todo_cmd(cmd(**kw), self.home, confirm_done=lambda moves: answer,
                                confirm_trash=lambda plan: answer)
        return code, out.getvalue()

    def trash_plan(self):
        return done.build_trash(review.screens(self.home), self.home)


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


class TrashPlan(Fixture):
    def test_only_regular_files_right_in_the_folder(self):
        keep = self.make(f"{LAPTOP}/a.png")  # не в «Можно удалить»
        doomed = self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png", b"b" * 50)
        self.make(f"{LAPTOP}/{done.DONE_DIR}/.nomedia")
        self.make(f"{LAPTOP}/{done.DONE_DIR}/~syncthing~c.png.tmp")
        self.make(f"{LAPTOP}/{done.DONE_DIR}/подпапка/d.png")
        os.symlink(keep, self.home / LAPTOP / done.DONE_DIR / "ссылка.png")
        plan = self.trash_plan()
        self.assertEqual([i.path for i in plan.items], [doomed])
        self.assertEqual((plan.size(), plan.phone(), plan.syncs), (50, [], []))
        text = done.trash_text(plan, self.home)
        self.assertIn("В корзину: 1 файл, 50", text)
        self.assertIn("На телефоне ничего не удалится.", text)
        self.assertIn("На телефоне ничего не удалится.", done.confirm_text(plan))

    def test_empty(self):
        self.make(f"{LAPTOP}/a.png")
        plan = self.trash_plan()
        self.assertEqual(plan.items, [])
        self.assertIn("пусто", done.trash_text(plan, self.home))

    def test_send_receive_phone_files_are_counted_and_explained(self):
        self.phone()
        self.config()
        phone = self.make(f"{PHONE}/{done.DONE_DIR}/Screenshot_1.jpg", b"p" * 10)
        self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png", b"b" * 10)
        plan = self.trash_plan()
        self.assertEqual([i.path for i in plan.phone()], [phone])
        self.assertEqual(len(plan.items), 2)
        confirm = done.confirm_text(plan)
        self.assertIn("2 файла (20 Б) из «Можно удалить» уйдут в корзину ноутбука", confirm)
        self.assertIn("1 из них Syncthing удалит и на телефоне", confirm)
        text = done.trash_text(plan, self.home)
        self.assertIn("Из них удалятся и на телефоне: 1", text)
        self.assertIn("Screenshot_1.jpg  10 Б  ⇄ и на телефоне", text)
        self.assertIn("«Отправка и приём»: Syncthing удалит эти файлы и на телефоне", text)
        self.assertIn("«Версионирование файлов»", text)
        self.assertIn("system-sweep todo --undo-trash", text)

    def test_send_only_and_unknown_mode_also_delete_on_phone(self):
        self.phone()
        self.make(f"{PHONE}/{done.DONE_DIR}/a.jpg")
        self.assertEqual(len(self.trash_plan().phone()), 1)
        self.assertIn("режим не прочитан", done.trash_text(self.trash_plan(), self.home))
        self.config(kind="sendonly")
        self.assertEqual(len(self.trash_plan().phone()), 1)

    def test_receive_only_keeps_phone_files(self):
        self.phone()
        self.config(kind="receiveonly")
        self.make(f"{PHONE}/{done.DONE_DIR}/a.jpg")
        plan = self.trash_plan()
        self.assertEqual(plan.phone(), [])
        self.assertIn("на телефоне файлы останутся", done.trash_text(plan, self.home))
        self.assertIn("На телефоне ничего не удалится.", done.confirm_text(plan))

    def test_ignored_folder_is_laptop_only(self):
        self.phone()
        self.config()
        (self.home / "Документы/Pictures/.stignore").write_text("Можно удалить\n",
                                                                encoding="utf-8")
        self.make(f"{PHONE}/{done.DONE_DIR}/a.jpg")
        plan = self.trash_plan()
        self.assertEqual(plan.phone(), [])
        self.assertIn("удалятся только на ноутбуке", done.trash_text(plan, self.home))

    def test_short_list(self):
        for n in range(5):
            self.make(f"{LAPTOP}/{done.DONE_DIR}/{n}.png")
        text = done.trash_text(self.trash_plan(), self.home, full=False, shown=2)
        self.assertIn("… и ещё 3", text)


class TrashRun(Fixture):
    def test_trash_and_undo_round_trip(self):
        doomed = self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png", b"b" * 50)
        plan = self.trash_plan()
        batch, gone, failed = done.execute_trash(plan, self.paths)
        self.assertEqual(([i.path for i in gone], failed), ([doomed], []))
        self.assertFalse(doomed.exists())
        trash = self.home / ".local/share/Trash"
        self.assertEqual((trash / "files/b.png").read_bytes(), b"b" * 50)
        info = (trash / "info/b.png.trashinfo").read_text(encoding="utf-8")
        self.assertIn("Path=", info)
        self.assertIn("DeletionDate=", info)
        self.assertEqual(done.trash_last_info(self.paths), (batch, 1))
        self.assertIsNone(done.last_info(self.paths))  # «Вернуть» переноса это не видит
        self.assertIsNone(organizer.last_batch(self.paths))
        self.assertEqual(done.trashed_text(gone),
                         "В корзину убран 1 файл из «Можно удалить», 50 Б. "
                         "Вернуть: «Вернуть из корзины».")
        back, skipped = done.undo_trash(self.paths)
        self.assertEqual((back, skipped), ([doomed], []))
        self.assertEqual(doomed.read_bytes(), b"b" * 50)
        self.assertFalse((trash / "files/b.png").exists())
        self.assertIsNone(done.trash_last_info(self.paths))

    def test_phone_count_in_result(self):
        self.phone()
        self.config()
        self.make(f"{PHONE}/{done.DONE_DIR}/a.jpg")
        _batch, gone, _failed = done.execute_trash(self.trash_plan(), self.paths)
        self.assertIn("На телефоне Syncthing тоже удалит: 1.", done.trashed_text(gone))

    def test_file_changed_after_the_list_stays(self):
        doomed = self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png", b"b" * 50)
        plan = self.trash_plan()
        doomed.write_bytes(b"new" * 30)
        _batch, gone, failed = done.execute_trash(plan, self.paths)
        self.assertEqual(gone, [])
        self.assertIn("изменился", failed[0][1])
        self.assertEqual(doomed.read_bytes(), b"new" * 30)

    def test_file_replaced_by_link_stays(self):
        other = self.make("важное.txt", b"keep")
        doomed = self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png")
        plan = self.trash_plan()
        doomed.unlink()
        os.symlink(other, doomed)
        _batch, gone, failed = done.execute_trash(plan, self.paths)
        self.assertEqual((gone, len(failed)), ([], 1))
        self.assertEqual(other.read_bytes(), b"keep")

    def test_parked_kind_only_inside_done_folder(self):
        outside = self.make(f"{LAPTOP}/a.png")
        item = organizer.Trash(done.TRASH_KIND, outside)
        with self.assertRaises(OSError):
            organizer.trash_one(self.paths, item)
        self.assertTrue(outside.exists())

    def test_same_name_twice_gets_its_own_trash_name(self):
        a = self.make(f"{LAPTOP}/{done.DONE_DIR}/x.png", b"a")
        self.phone()
        b = self.make(f"{PHONE}/{done.DONE_DIR}/x.png", b"b")
        _batch, gone, failed = done.execute_trash(self.trash_plan(), self.paths)
        self.assertEqual((len(gone), failed), (2, []))
        files = sorted(p.name for p in (self.home / ".local/share/Trash/files").iterdir())
        self.assertEqual(files, ["x 2.png", "x.png"])
        done.undo_trash(self.paths)
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b"a", b"b"))

    def test_remind_due(self):
        self.assertTrue(done.remind_due(None, 1000))
        self.assertTrue(done.remind_due("плохо", 1000))
        self.assertFalse(done.remind_due(1000, 1000 + done.REMIND_EVERY - 1))
        self.assertTrue(done.remind_due(1000, 1000 + done.REMIND_EVERY))
        self.assertTrue(done.remind_due(5000, 1000))  # время ушло назад
        plan = done.TrashPlan([done.Doomed(Path("/x/a.png"), 10, (1, 10, 0), phone=True)])
        self.assertEqual(done.remind_text(plan), "В «Можно удалить» 1 файл, 10 Б. 1 из них "
                         "удалится и на телефоне. Удалить в корзину можно кнопкой во вкладке "
                         "«Разбор файлов».")


class TrashCli(Fixture):
    def test_trash_done_asks_and_no_means_nothing(self):
        doomed = self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png")
        code, out = self.run_cli(answer=False, trash_done=True)
        self.assertEqual(code, 0)
        self.assertIn("В корзину: 1 файл", out)
        self.assertIn("Ничего не удалено.", out)
        self.assertTrue(doomed.exists())

    def test_trash_done_then_undo(self):
        doomed = self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png")
        code, out = self.run_cli(trash_done=True)
        self.assertEqual(code, 0)
        self.assertIn("В корзину убран 1 файл", out)
        self.assertIn("system-sweep todo --undo-trash", out)
        self.assertFalse(doomed.exists())
        code, out = self.run_cli(undo_trash="")
        self.assertEqual((code, out.splitlines()[0]), (0, "Возвращено из корзины в «Можно удалить»: 1"))
        self.assertTrue(doomed.exists())

    def test_nothing_to_trash(self):
        code, out = self.run_cli(trash_done=True)
        self.assertEqual(code, 0)
        self.assertIn("пусто", out)

    def test_undo_trash_without_journal(self):
        code, out = self.run_cli(undo_trash="")
        self.assertEqual(code, 1)
        self.assertIn("журнала нет", out)

    def test_plain_todo_hints_at_trash(self):
        self.make(f"{LAPTOP}/{done.DONE_DIR}/b.png")
        _code, out = self.run_cli()
        self.assertIn("system-sweep todo --trash-done", out)
        self.assertIn("Без --move-done и --trash-done", out)
        self.assertTrue((self.home / LAPTOP / done.DONE_DIR / "b.png").exists())

    def test_ask_trash_done_needs_yes(self):
        plan = done.TrashPlan([done.Doomed(Path("/x/a.png"), 1, (1, 1, 0), phone=True)])
        for answer, expected in (("да", True), ("нет", False)):
            with mock.patch("builtins.input", return_value=answer) as ask:
                self.assertEqual(cli.ask_trash_done(plan), expected)
            self.assertIn("1 из них удалится и на телефоне", ask.call_args[0][0])

    def test_parser_knows_the_trash_options(self):
        args = cli.parser().parse_args(["todo", "--trash-done"])
        self.assertTrue(args.trash_done)
        args = cli.parser().parse_args(["todo", "--undo-trash"])
        self.assertEqual(args.undo_trash, "")


if __name__ == "__main__":
    import unittest

    unittest.main()
