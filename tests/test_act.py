import os
import tempfile
import unittest
from pathlib import Path

from sweep import act, organizer, review
from sweep.review import Shot, Tip
from sweep.scanner import Paths


class Act(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.paths = Paths(home=self.home)

    def file(self, rel, data=b"x" * 10):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def tip(self, action, path, target=None):
        return Tip(action, path, path.stat().st_size, "причина", target=target)

    def run_plan(self, tips):
        plan = act.build(tips, self.home, {})
        return plan, act.execute(plan, self.paths, fresh=-10**12)

    def test_trash_and_undo(self):
        path = self.file("Загрузки/a.exe")
        plan, (batch, ok, failed) = self.run_plan([self.tip("delete", path)])
        self.assertEqual((ok, failed, path.exists()), ([path], [], False))
        self.assertTrue((self.home / ".local/share/Trash/files/a.exe").exists())
        self.assertIsNone(organizer.last_info(self.paths) if organizer.journal_file(
            self.paths).exists() else None)  # чужой журнал не тронут
        act.undo(self.paths, batch)
        self.assertTrue(path.exists())
        self.assertIsNone(act.last_info(self.paths))

    def test_move_and_undo(self):
        path = self.file("Загрузки/a.pdf")
        docs = self.home / "Документы"
        _, (_, ok, _) = self.run_plan([self.tip("move", path, docs)])
        self.assertEqual((ok, (docs / "a.pdf").exists()), ([path], True))
        act.undo(self.paths)
        self.assertTrue(path.exists())

    def test_taken_name_stays(self):
        path = self.file("Загрузки/a.pdf")
        self.file("Документы/a.pdf", b"other")
        plan = act.build([self.tip("move", path, self.home / "Документы")], self.home, {})
        self.assertEqual((plan.count(), len(plan.skipped)), (0, 1))

    def test_project_files_are_protected(self):
        path = self.file("projects/app/test/a.png")
        (self.home / "projects/app/.git").mkdir()
        tip = self.tip("delete", path)
        self.assertIn("файл проекта «app»", act.problem(tip, self.home))
        self.assertEqual(act.build([tip], self.home, {}).count(), 0)

    def test_git_in_home_itself_does_not_block(self):
        (self.home / ".git").mkdir()
        self.assertEqual(act.problem(self.tip("delete", self.file("a.exe")), self.home), "")

    def test_original_is_kept_with_its_copy_gone(self):
        keep, copy = self.file("Загрузки/a.exe"), self.file("Загрузки/b.exe")
        plan, (_, ok, _) = self.run_plan([self.tip("delete", keep), self.tip("dup", copy, keep)])
        self.assertEqual((ok, keep.exists(), len(plan.skipped)), ([copy], True, 1))

    def test_changed_file_stays(self):
        path = self.file("Загрузки/a.exe")
        plan = act.build([self.tip("delete", path)], self.home, {})
        path.write_bytes(b"y" * 10)
        os.utime(path, ns=(1, 1))
        _, ok, failed = act.execute(plan, self.paths)
        self.assertEqual((ok, len(failed), path.exists()), ([], 1, True))

    def test_big_video_without_target_cannot_be_marked(self):
        self.assertTrue(act.problem(self.tip("move", self.file("Видео/a.mkv")), self.home))

    def test_phone_mark(self):
        (self.home / "Sync/.stfolder").mkdir(parents=True)
        path = self.file("Sync/a.md")
        out = act.build([self.tip("move", path, self.home / "Документы")], self.home, {})
        inside = act.build([self.tip("move", path, self.home / "Sync/docs")], self.home, {})
        self.assertEqual((out.phone, inside.phone), ({path}, set()))
        self.assertIn("с телефона", act.phone_note(out))
        only = {self.home / "Sync": ("receiveonly", "")}
        self.assertEqual(act.build([self.tip("delete", path)], self.home, only).phone, set())

    def test_only_done_shots_get_tip(self):
        path = self.file("Скриншоты/a.png")
        self.assertIsNone(act.shot_tip(Shot(path, 10, 0, False, status="todo")))
        self.assertEqual(act.shot_tip(Shot(path, 10, 0, False, status="done")).action, "delete")
        self.assertIsInstance(act.shot_tip(Shot(path, 10, 0, False, parked=True)), review.Tip)


if __name__ == "__main__":
    unittest.main()
