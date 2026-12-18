import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from sweep import organizer
from sweep.scanner import Paths

NOW = time.time() + 30 * 86400  # ctime файлов в тестах настоящий, поэтому «сейчас» в будущем
OLD = NOW - 10 * 86400


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()
        self.paths = Paths(home=self.home, coredump=Path(tmp.name) / "core")

    def make(self, rel, data=b"x", mtime=OLD):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))
        return path

    def plan(self, keys=None):
        return organizer.build_plan(self.paths, keys, clock=lambda: NOW)


SHOTS = "Изображения/Снимки экрана"


class Screens(Base):
    def test_month_from_name(self):
        self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png", b"a")
        plan = self.plan(["screens"])
        self.assertEqual(len(plan.moves), 1)
        self.assertEqual(plan.moves[0].dst, (self.home / SHOTS / "2026-11" /
                                             "Снимок экрана от 2026-11-08 23-01-52.png").resolve())

    def test_planning_moves_nothing(self):
        src = self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png")
        self.plan()
        self.assertTrue(src.exists())

    def test_fresh_stays(self):
        self.make(f"{SHOTS}/Снимок экрана от 2026-12-15 10-00-00.png", mtime=NOW - 3600)
        plan = self.plan(["screens"])
        self.assertEqual(plan.moves, [])
        self.assertIn("свежий", plan.kept[0][1])

    def test_not_media_and_hidden_stay(self):
        self.make(f"{SHOTS}/notes.txt")
        self.make(f"{SHOTS}/.hidden.png")
        self.assertEqual(self.plan(["screens"]).moves, [])

    def test_existing_subfolders_not_entered(self):
        self.make(f"{SHOTS}/2026-11/Снимок экрана от 2026-11-08 23-01-52.png")
        self.assertEqual(self.plan(["screens"]).moves, [])

    def test_name_taken_stays(self):
        name = "Снимок экрана от 2026-11-08 23-01-52.png"
        self.make(f"{SHOTS}/{name}", b"a")
        self.make(f"{SHOTS}/2026-11/{name}", b"b")
        plan = self.plan(["screens"])
        self.assertEqual(plan.moves, [])
        self.assertIn("уже есть", plan.kept[0][1])

    def test_symlink_ignored(self):
        target = self.make("other/pic.png")
        link = self.home / SHOTS / "Снимок экрана от 2026-11-08 23-01-52.png"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        self.assertEqual(self.plan(["screens"]).moves, [])

    def test_duplicates_shown_not_moved_or_deleted(self):
        a = self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png", b"same")
        b = self.make(f"{SHOTS}/Снимок экрана от 2026-11-09 23-01-52.png", b"same")
        self.make(f"{SHOTS}/Снимок экрана от 2026-11-10 23-01-52.png", b"other!")
        plan = self.plan(["screens"])
        self.assertEqual(plan.duplicates, [sorted([a.resolve(), b.resolve()])])
        self.assertTrue(a.exists() and b.exists())


class Others(Base):
    def test_phone_screens_and_records(self):
        base = "Документы/Pictures/Screenshots"
        self.make(f"{base}/Screenshot_2026-12-14-11-30-29-81_x.jpg")
        self.make(f"{base}/Record_2026-12-14-11-30-29.mp4")
        self.make(f"{base}/file_0000.png")
        self.assertEqual(self.plan().moves, [])  # без названия правило не работает
        dst = {m.src.name: m.dst.relative_to((self.home / base).resolve()).parent.as_posix()
               for m in self.plan(["phone"]).moves}
        self.assertEqual(dst, {"Screenshot_2026-12-14-11-30-29-81_x.jpg": "2026-12",
                               "Record_2026-12-14-11-30-29.mp4": "Записи экрана/2026-12"})

    def test_docs_by_type_root_only(self):
        self.make("Документы/a.pdf")
        self.make("Документы/b.xlsx")
        self.make("Документы/Pictures/c.pdf")
        self.make("Документы/data.xyz")
        got = {m.src.name: m.dst.parent.name for m in self.plan(["docs"]).moves}
        self.assertEqual(got, {"a.pdf": "PDF", "b.xlsx": "Таблицы"})

    def test_home_named_groups_only(self):
        self.make("security-first-candidate-a.tar.gz")
        self.make("AI-Project-Architect-v1.0.1.zip")
        self.make("ai-competitive/x.txt")
        os.utime(self.home / "ai-competitive", (OLD, OLD))
        self.make("random.txt")
        self.make("Secure/secret.txt")
        self.make("projects/p.txt")
        plan = self.plan(["home"])
        self.assertEqual(sorted(m.src.name for m in plan.moves),
                         ["AI-Project-Architect-v1.0.1.zip", "ai-competitive",
                          "security-first-candidate-a.tar.gz"])
        for move in plan.moves:
            self.assertEqual(move.dst.parent, (self.home / "Архив/security-first-2026-12").resolve())

    def test_junk_listed_not_moved(self):
        junk = self.make("AGENTS.md.bak")
        plan = self.plan(["home"])
        self.assertEqual(plan.junk, [junk.resolve()])
        self.assertEqual(plan.moves, [])

    def test_look_only_notes(self):
        self.make(".local/share/Trash/files/x", b"12345")
        notes = {title: (size, count) for title, size, count in self.plan().notes}
        self.assertEqual(notes["Корзина"][1], 1)

    def test_fresh_home_group_stays(self):
        self.make("n31_evidence_v1.txt", mtime=NOW - 60)
        self.assertEqual(self.plan(["home"]).moves, [])


class Options(Base):
    def test_unknown_rule(self):
        with self.assertRaises(ValueError):
            self.plan(["nope"])

    def test_include_fresh(self):
        self.make(f"{SHOTS}/Снимок экрана от 2026-12-15 10-00-00.png", mtime=NOW - 60)
        plan = organizer.build_plan(self.paths, ["screens"], clock=lambda: NOW, fresh=0)
        self.assertEqual(len(plan.moves), 1)

    def test_dups_skip_hidden(self):
        self.make(f"{SHOTS}/.stfolder/DO_NOT_DELETE", b"m")
        self.make(f"{SHOTS}/.stversions/DO_NOT_DELETE", b"m")
        self.assertEqual(self.plan(["screens"]).duplicates, [])


class Execute(Base):
    def setUp(self):
        super().setUp()
        self.name = "Снимок экрана от 2026-11-08 23-01-52.png"
        self.src = self.make(f"{SHOTS}/{self.name}", b"data")

    def run_plan(self):
        plan = self.plan(["screens"])
        return organizer.execute(plan.moves, self.paths, clock=lambda: NOW), plan

    def test_move_and_journal(self):
        (_batch, done, failed), plan = self.run_plan()
        self.assertEqual((len(done), failed), (1, []))
        self.assertFalse(self.src.exists())
        self.assertEqual(plan.moves[0].dst.read_bytes(), b"data")
        self.assertIn(self.name, organizer.journal_file(self.paths).read_text(encoding="utf-8"))

    def test_undo(self):
        (batch, _done, _failed), plan = self.run_plan()
        back, skipped = organizer.undo(self.paths, batch)
        self.assertEqual((len(back), skipped), (1, []))
        self.assertEqual(self.src.read_bytes(), b"data")
        self.assertFalse(plan.moves[0].dst.parent.exists())

    def test_undo_last_by_default(self):
        self.run_plan()
        back, _ = organizer.undo(self.paths)
        self.assertEqual(len(back), 1)

    def test_undo_does_not_overwrite(self):
        (batch, _d, _f), plan = self.run_plan()
        self.src.write_bytes(b"new")
        back, skipped = organizer.undo(self.paths, batch)
        self.assertEqual((back, len(skipped)), ([], 1))
        self.assertEqual(self.src.read_bytes(), b"new")
        self.assertTrue(plan.moves[0].dst.exists())

    def test_no_overwrite_when_target_appears_after_plan(self):
        plan = self.plan(["screens"])
        plan.moves[0].dst.parent.mkdir(parents=True)
        plan.moves[0].dst.write_bytes(b"other")
        _batch, done, failed = organizer.execute(plan.moves, self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertEqual(plan.moves[0].dst.read_bytes(), b"other")
        self.assertTrue(self.src.exists())

    def test_outside_home_refused(self):
        outside = self.home.parent / "outside" / "x.png"
        move = organizer.Move("screens", self.src, outside)
        _batch, done, failed = organizer.execute([move], self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(self.src.exists())

    def test_journal_unwritable_moves_nothing(self):
        plan = self.plan(["screens"])
        organizer.journal_file(self.paths).parent.parent.mkdir(parents=True)
        organizer.journal_file(self.paths).parent.write_text("file, not a dir")
        with self.assertRaises(organizer.OrganizeError):
            organizer.execute(plan.moves, self.paths, clock=lambda: NOW)
        self.assertTrue(self.src.exists())

    def test_vanished_source_is_failure_not_crash(self):
        plan = self.plan(["screens"])
        self.src.unlink()
        _batch, done, failed = organizer.execute(plan.moves, self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))

    def test_nothing_deleted_ever(self):
        before = {p.name for p in self.home.rglob("*") if p.is_file()}
        self.run_plan()
        after = {p.name for p in self.home.rglob("*") if p.is_file()} - {"organize.jsonl"}
        self.assertEqual(before, after)


class Describe(Base):
    def test_text(self):
        self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png")
        text = organizer.describe(self.plan())
        self.assertIn("Снимки экрана: 1 шт.", text)
        self.assertIn("2026-11", text)

    def test_empty(self):
        self.assertIn("Перемещать нечего", organizer.describe(self.plan()))


class Hardening(Base):
    def test_noreplace_race(self):
        src = self.make("a.txt", b"mine")
        dst = self.make("b.txt", b"theirs")
        with self.assertRaises(OSError):
            organizer._noreplace(src, dst)
        self.assertEqual(dst.read_bytes(), b"theirs")
        self.assertTrue(src.exists())

    def test_noreplace_dir_onto_empty_dir(self):
        src = self.home / "d1"
        src.mkdir()
        dst = self.home / "d2"
        dst.mkdir()
        with self.assertRaises(OSError):
            organizer._noreplace(src, dst)
        self.assertTrue(src.exists())

    def test_dir_with_symlink_stays(self):
        self.make("ai-competitive/x.txt")
        (self.home / "ai-competitive/link").symlink_to(self.home / "x")
        os.utime(self.home / "ai-competitive", (OLD, OLD))
        plan = self.plan(["home"])
        self.assertEqual(plan.moves, [])
        self.assertIn("ссылка", plan.kept[0][1])

    def test_dir_with_secret_or_fresh_inside_stays(self):
        self.make("ai-competitive/keys/k.txt")
        os.utime(self.home / "ai-competitive", (OLD, OLD))
        self.assertIn("секретная", self.plan(["home"]).kept[0][1])

    def test_dir_with_fresh_file_inside_stays(self):
        self.make("security-first-tests/new.txt", mtime=NOW - 60)
        os.utime(self.home / "security-first-tests", (OLD, OLD))
        self.assertEqual(self.plan(["home"]).moves, [])

    def test_rule_folder_symlinked_to_secret_ignored(self):
        self.make("Secure/a.pdf")
        (self.home / "Документы").symlink_to(self.home / "Secure")
        self.assertEqual(self.plan(["docs"]).moves, [])

    def test_secret_src_refused(self):
        src = self.make("Secure/a.png")
        move = organizer.Move("screens", src, self.home / "Archive/a.png")
        _b, done, failed = organizer.execute([move], self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(src.exists())

    def test_undo_nothing_to_undo(self):
        with self.assertRaises(organizer.OrganizeError):
            organizer.undo(self.paths, "no-such")
        journal = organizer.journal_file(self.paths)
        journal.parent.mkdir(parents=True)
        journal.write_text('7\n"x"\n{"batch": "b"}\n{"batch": "b", "done": true}\n')
        with self.assertRaises(organizer.OrganizeError):
            organizer.undo(self.paths, "b")

    def test_failed_move_not_undone(self):
        src = self.make("a.png")
        journal = organizer.journal_file(self.paths)
        journal.parent.mkdir(parents=True)
        other = self.make("Архив/a.png", b"stranger")
        journal.write_text(json.dumps({"batch": "b", "src": str(src.parent / "gone.png"),
                                       "dst": str(other)}) + "\n")
        with self.assertRaises(organizer.OrganizeError):
            organizer.undo(self.paths, "b")
        self.assertEqual(other.read_bytes(), b"stranger")

    def test_undo_keeps_preexisting_empty_dir(self):
        name = "Снимок экрана от 2026-11-08 23-01-52.png"
        src = self.make(f"{SHOTS}/{name}")
        (self.home / SHOTS / "2026-11").mkdir()
        plan = self.plan(["screens"])
        batch, _d, _f = organizer.execute(plan.moves, self.paths, clock=lambda: NOW)
        organizer.undo(self.paths, batch)
        self.assertTrue(src.exists())
        self.assertTrue((self.home / SHOTS / "2026-11").is_dir())

    def test_month_regex(self):
        for name, want in (("IMG_4202012345.png", None), ("x_2026-11-99.png", None),
                           ("IMG20261025103250.jpg", "2026-10"), ("a 2026-11-08 b.png", "2026-11")):
            found = organizer._DATE.search(name)
            self.assertEqual(found and f"{found.group(1)}-{found.group(2)}", want, name)

    def test_unreadable_folder_no_crash(self):
        folder = self.home / SHOTS
        folder.mkdir(parents=True)
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o755)
        if os.access(folder, os.R_OK):
            self.skipTest("права не действуют (root)")
        self.assertEqual(self.plan(["screens"]).moves, [])

    def test_notes_only_without_keys(self):
        self.make(".local/share/Trash/files/x")
        self.assertEqual(self.plan(["screens"]).notes, [])
        self.assertTrue(self.plan().notes)


class Window(Base):
    def test_everything_includes_optional_rules_and_notes(self):
        self.make("Изображения/Camera/IMG20261025103250.jpg")
        self.make(".local/share/Trash/files/x")
        plan = organizer.build_plan(self.paths, everything=True, clock=lambda: NOW)
        self.assertEqual({m.rule for m in plan.moves}, {"camera"})
        self.assertTrue(plan.notes)
        self.assertEqual(organizer.build_plan(self.paths, clock=lambda: NOW).moves, [])

    def test_fresh_counted_per_rule(self):
        self.make(f"{SHOTS}/Снимок экрана от 2026-12-15 10-00-00.png", mtime=NOW - 60)
        self.make(f"{SHOTS}/Снимок экрана от 2026-12-15 10-00-01.png", mtime=NOW - 60)
        self.assertEqual(self.plan(["screens"]).fresh, {"screens": 2})

    def test_home_not_preselected(self):
        rules = {rule.key: rule.preselect for rule in organizer.RULES}
        self.assertEqual(rules, {"screens": True, "camera": False, "phone": False,
                                 "docs": True, "home": False})

    def test_last_info_and_undone(self):
        self.assertIsNone(organizer.last_info(self.paths))
        self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png")
        batch, _done, _ = organizer.execute(self.plan(["screens"]).moves, self.paths, clock=lambda: NOW)
        self.assertEqual(organizer.last_info(self.paths), (batch, 1))
        organizer.undo(self.paths, batch)
        self.assertIsNone(organizer.last_info(self.paths))  # откатывать больше нечего

    def test_pending_count_only_preselected_rules(self):
        self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png")
        self.make("security-first-candidate-a.tar.gz")
        plan = self.plan(["screens", "home"])
        self.assertEqual(len(plan.moves), 2)
        self.assertEqual(organizer.pending_count(plan), 1)

    def test_plural(self):
        from sweep.text import plural
        got = [plural(n, "файл", "файла", "файлов") for n in (1, 2, 5, 11, 21, 34, 112)]
        self.assertEqual(got, ["файл", "файла", "файлов", "файлов", "файл", "файла", "файлов"])

    def test_batch_time(self):
        self.assertEqual(organizer.batch_time("20261215-124000-77"), "15.12 12:40")
        self.assertEqual(organizer.batch_time("bad"), "bad")


class TrashTests(Base):
    def plan_trash(self, kinds, **kw):
        return organizer.build_trash_plan(self.paths, kinds, clock=lambda: NOW, **kw)

    def two_dups(self):
        a = self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png", b"same", mtime=OLD)
        b = self.make(f"{SHOTS}/Снимок экрана от 2026-11-09 23-01-52.png", b"same", mtime=OLD + 100)
        return a, b

    def test_dups_keep_oldest_and_trash_rest(self):
        a, b = self.two_dups()
        items = self.plan_trash(["dups"])
        self.assertEqual([(i.path, i.keep) for i in items], [(b.resolve(), a.resolve())])
        self.assertTrue(a.exists() and b.exists())  # планирование ничего не двигает

    def test_trash_puts_file_in_freedesktop_trash_and_journals(self):
        a, b = self.two_dups()
        batch, done, failed = organizer.execute_trash(self.plan_trash(["dups"]), self.paths,
                                                      clock=lambda: NOW)
        self.assertEqual((len(done), failed), (1, []))
        self.assertTrue(a.exists())
        self.assertFalse(b.exists())
        trash = organizer.trash_dir(self.paths)
        self.assertEqual((trash / "files" / b.name).read_bytes(), b"same")
        info = (trash / "info" / (b.name + ".trashinfo")).read_text(encoding="utf-8")
        self.assertIn("[Trash Info]", info)
        self.assertIn("Path=", info)
        self.assertEqual(organizer.last_info(self.paths)[0], batch)

    def test_undo_restores_from_trash(self):
        _a, b = self.two_dups()
        batch, _d, _f = organizer.execute_trash(self.plan_trash(["dups"]), self.paths,
                                                clock=lambda: NOW)
        back, skipped = organizer.undo(self.paths, batch)
        self.assertEqual((len(back), skipped), (1, []))
        self.assertEqual(b.read_bytes(), b"same")
        self.assertFalse((organizer.trash_dir(self.paths) / "info" / (b.name + ".trashinfo")).exists())

    def test_undo_when_gone_from_trash_or_name_taken(self):
        _a, b = self.two_dups()
        batch, _d, _f = organizer.execute_trash(self.plan_trash(["dups"]), self.paths,
                                                clock=lambda: NOW)
        b.write_bytes(b"new")
        back, skipped = organizer.undo(self.paths, batch)
        self.assertEqual((back, len(skipped)), ([], 1))
        self.assertEqual(b.read_bytes(), b"new")

    def test_dup_changed_after_plan_is_not_trashed(self):
        _a, b = self.two_dups()
        items = self.plan_trash(["dups"])
        b.write_bytes(b"different!")
        _batch, done, failed = organizer.execute_trash(items, self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(b.exists())

    def test_original_gone_means_dup_not_trashed(self):
        a, b = self.two_dups()
        items = self.plan_trash(["dups"])
        a.unlink()
        _batch, done, failed = organizer.execute_trash(items, self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(b.exists())

    def test_synced_folders_never_trashed(self):
        for name in ("x.jpg", "y.jpg"):
            self.make(f"Изображения/Camera/{name}", b"same")
        self.assertEqual(self.plan_trash(["dups", "junk"]), [])

    def test_junk_and_fresh_junk(self):
        junk = self.make("AGENTS.md.bak")
        self.make("new.bak", mtime=NOW - 60)
        items = self.plan_trash(["junk"])
        self.assertEqual([i.path for i in items], [junk.resolve()])

    def test_junk_renamed_after_plan_is_refused(self):
        junk = self.make("AGENTS.md.bak")
        items = self.plan_trash(["junk"])
        important = junk.with_name("AGENTS.md")
        junk.rename(important)
        items[0].path = important
        _b, done, failed = organizer.execute_trash(items, self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(important.exists())

    def test_marked_folder_goes_whole_and_comes_back(self):
        marked = self.home / organizer.MARKED_DIRS[0]
        self.make(f"{organizer.MARKED_DIRS[0]}/a.png", b"1")
        self.make(f"{organizer.MARKED_DIRS[0]}/b.png", b"2")
        items = self.plan_trash(["marked"])
        self.assertEqual([i.path for i in items], [marked.resolve()])
        batch, done, _f = organizer.execute_trash(items, self.paths, clock=lambda: NOW)
        self.assertEqual(len(done), 1)
        self.assertFalse(marked.exists())
        organizer.undo(self.paths, batch)
        self.assertEqual((marked / "a.png").read_bytes(), b"1")

    def test_missing_marked_folder_is_nothing(self):
        self.assertEqual(self.plan_trash(["marked"]), [])

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            self.plan_trash(["everything"])

    def test_same_name_in_trash_gets_new_name(self):
        _a, b = self.two_dups()
        trash_files = organizer.trash_dir(self.paths) / "files"
        trash_files.mkdir(parents=True)
        (trash_files / b.name).write_bytes(b"old trash")
        organizer.execute_trash(self.plan_trash(["dups"]), self.paths, clock=lambda: NOW)
        self.assertEqual((trash_files / b.name).read_bytes(), b"old trash")
        self.assertEqual(len(list(trash_files.iterdir())), 2)

    def test_secret_and_outside_refused(self):
        secret = self.make("Secure/x.bak")
        item = organizer.Trash("junk", secret)
        _b, done, failed = organizer.execute_trash([item], self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(secret.exists())

    def test_symlink_not_trashed(self):
        target = self.make("t.bak")
        link = self.home / "l.bak"
        link.symlink_to(target)
        _b, done, failed = organizer.execute_trash([organizer.Trash("junk", link)], self.paths,
                                                   clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(link.is_symlink())

    def test_trash_never_unlinks_content(self):
        _a, _b = self.two_dups()
        organizer.execute_trash(self.plan_trash(["dups"]), self.paths, clock=lambda: NOW)
        contents = sorted(p.read_bytes() for p in self.home.rglob("*") if p.is_file()
                          and p.suffix == ".png")
        self.assertEqual(contents, [b"same", b"same"])


class TrashHardening(TrashTests):
    def test_junk_named_directory_not_trashed(self):
        folder = self.home / "stuff.bak"
        self.make("stuff.bak/secret-note.txt")
        os.utime(folder, (OLD, OLD))
        self.assertEqual(self.plan_trash(["junk"]), [])
        _b, done, failed = organizer.execute_trash([organizer.Trash("junk", folder)],
                                                   self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(folder.exists())

    def test_marked_with_secret_or_symlink_inside_stays(self):
        base = organizer.MARKED_DIRS[0]
        self.make(f"{base}/keys/k.txt")
        self.assertEqual(self.plan_trash(["marked"]), [])
        item = organizer.Trash("marked", self.home / base)
        _b, done, failed = organizer.execute_trash([item], self.paths, clock=lambda: NOW)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue((self.home / base / "keys/k.txt").exists())

    def test_marked_with_symlink_inside_stays(self):
        base = organizer.MARKED_DIRS[0]
        self.make(f"{base}/a.png")
        (self.home / base / "link").symlink_to(self.home / "x")
        self.assertEqual(self.plan_trash(["marked"]), [])

    def test_marked_with_fresh_files_still_goes(self):
        base = organizer.MARKED_DIRS[0]
        self.make(f"{base}/a.png", mtime=NOW - 10)  # пользователь сам сложил недавно
        self.assertEqual(len(self.plan_trash(["marked"])), 1)

    def test_changed_recently_after_plan_is_refused(self):
        junk = self.make("a.bak")
        items = self.plan_trash(["junk"])
        _b, done, failed = organizer.execute_trash(items, self.paths, clock=lambda: OLD + 5)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(junk.exists())

    def test_junk_named_original_is_never_both_trashed(self):
        a = self.make(f"{SHOTS}/a.png.bak", b"same", mtime=OLD)
        b = self.make(f"{SHOTS}/b.png", b"same", mtime=OLD + 100)
        items = self.plan_trash(["dups", "junk"])
        paths = {i.path for i in items}
        self.assertFalse(paths >= {a.resolve(), b.resolve()})
        self.assertIn(b.resolve(), {i.keep for i in items if i.keep} | paths)

    def test_all_junk_named_group_has_no_dup_items(self):
        self.make(f"{SHOTS}/a.bak", b"same")
        self.make(f"{SHOTS}/b.bak", b"same", mtime=OLD + 5)
        self.assertEqual([i for i in self.plan_trash(["dups"])], [])

    def test_trashinfo_is_percent_encoded_and_unique(self):
        _a, _b = self.two_dups()
        b2 = self.make(f"{SHOTS}/Снимок экрана от 2026-11-09 23-01-52.png.copy", b"x")
        organizer.execute_trash(self.plan_trash(["dups"]), self.paths, clock=lambda: NOW)
        info = organizer.trash_dir(self.paths) / "info"
        text = next(info.iterdir()).read_text(encoding="utf-8")
        self.assertIn("%D0%A1", text)  # «С» закодирована
        self.assertNotIn(" ", text.splitlines()[1])
        self.assertTrue(b2.exists())

    def test_existing_orphan_info_is_not_overwritten(self):
        _a, b = self.two_dups()
        info = organizer.trash_dir(self.paths) / "info"
        info.mkdir(parents=True)
        orphan = info / (b.name + ".trashinfo")
        orphan.write_text("foreign")
        organizer.execute_trash(self.plan_trash(["dups"]), self.paths, clock=lambda: NOW)
        self.assertEqual(orphan.read_text(), "foreign")

    def test_restore_refuses_foreign_file_with_same_name(self):
        _a, b = self.two_dups()
        batch, _d, _f = organizer.execute_trash(self.plan_trash(["dups"]), self.paths,
                                                clock=lambda: NOW)
        trash = organizer.trash_dir(self.paths)
        (trash / "info" / (b.name + ".trashinfo")).write_text(
            "[Trash Info]\nPath=/somewhere/else\nDeletionDate=2026-01-01T00:00:00\n")
        back, skipped = organizer.undo(self.paths, batch)
        self.assertEqual((back, len(skipped)), ([], 1))
        self.assertFalse(b.exists())

    def test_weird_name_does_not_abort_batch(self):
        bad = self.home / os.fsdecode(b"bad-\xff.bak")
        bad.write_bytes(b"x")
        os.utime(bad, (OLD, OLD))
        good = self.make("good.bak")
        _b, done, failed = organizer.execute_trash(
            [organizer.Trash("junk", bad), organizer.Trash("junk", good)], self.paths,
            clock=lambda: NOW)
        self.assertEqual(len(done) + len(failed), 2)
        self.assertFalse(good.exists())

    def test_trash_dirs_private(self):
        self.two_dups()
        organizer.execute_trash(self.plan_trash(["dups"]), self.paths, clock=lambda: NOW)
        self.assertEqual(organizer.trash_dir(self.paths).stat().st_mode & 0o777, 0o700)


class ReviewFixes(Base):
    def test_home_is_not_in_default_plan(self):
        self.make("security-first-candidate-a.tar.gz")
        self.assertEqual(organizer.build_plan(self.paths, clock=lambda: NOW).moves, [])
        self.assertEqual(len(self.plan(["home"]).moves), 1)

    def test_execute_refuses_file_changed_after_plan(self):
        src = self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png")
        plan = self.plan(["screens"])
        _b, done, failed = organizer.execute(plan.moves, self.paths, clock=lambda: OLD + 5)
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertTrue(src.exists())

    def test_second_undo_of_same_batch_refused(self):
        self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png")
        batch, _d, _f = organizer.execute(self.plan(["screens"]).moves, self.paths,
                                          clock=lambda: NOW)
        organizer.undo(self.paths, batch)
        with self.assertRaises(organizer.OrganizeError):
            organizer.undo(self.paths, batch)

    def test_marked_in_syncthing_folder_warns(self):
        base = organizer.MARKED_DIRS[0]
        self.make(f"{base}/a.png")
        (self.home / "Документы/Pictures/.stfolder").mkdir()
        text = organizer.trash_text(self.plan_trash(["marked"]))
        self.assertIn("Syncthing", text)

    def plan_trash(self, kinds):
        return organizer.build_trash_plan(self.paths, kinds, clock=lambda: NOW)


class Cli(Base):
    def args(self, **kw):
        from argparse import Namespace
        base = {"keys": ["screens"], "apply": False, "full": False, "as_json": False,
                    "undo": None, "include_fresh": True, "trash": None}
        return Namespace(**{**base, **kw})

    def setUp(self):
        super().setUp()
        self.src = self.make(f"{SHOTS}/Снимок экрана от 2026-11-08 23-01-52.png",
                             mtime=time.time() - 10 * 86400)  # CLI идёт по настоящим часам

    def no_fresh(self):
        from unittest import mock
        patch = mock.patch.object(organizer, "FRESH", -10**9)
        patch.start()
        self.addCleanup(patch.stop)

    def test_trash_json_refused(self):
        self.assertEqual(self.run_cli(trash=["junk"], as_json=True)[0], 2)

    def test_trash_with_include_fresh_refused(self):
        code, out = self.run_cli(trash=["junk"], include_fresh=True)
        self.assertEqual(code, 2)
        self.assertIn("не работает", out)

    def run_cli(self, confirm=lambda moves: True, confirm_trash=lambda items: True, **kw):
        import contextlib
        import io

        from sweep.__main__ import organize
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = organize(self.args(**kw), self.paths, confirm, confirm_trash)
        return code, out.getvalue()

    def test_dry_run_moves_nothing(self):
        code, out = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("Пробный режим", out)
        self.assertTrue(self.src.exists())

    def test_declined(self):
        _code, out = self.run_cli(apply=True, confirm=lambda moves: False)
        self.assertIn("Ничего не перемещено", out)
        self.assertTrue(self.src.exists())

    def test_apply_then_undo(self):
        code, out = self.run_cli(apply=True)
        self.assertEqual(code, 0)
        self.assertFalse(self.src.exists())
        self.assertIn("--undo", out)
        code, out = self.run_cli(undo="")
        self.assertEqual(code, 0)
        self.assertTrue(self.src.exists())

    def test_unknown_rule_code_2(self):
        self.assertEqual(self.run_cli(keys=["nope"])[0], 2)

    def test_trash_dry_run_apply_and_undo(self):
        self.no_fresh()
        junk = self.make("old.bak", mtime=time.time() - 10 * 86400)
        code, out = self.run_cli(trash=["junk"], include_fresh=False)
        self.assertEqual((code, junk.exists()), (0, True))
        self.assertIn("Мусор", out)
        self.assertIn("Пробный режим", out)
        code, out = self.run_cli(trash=["junk"], apply=True, include_fresh=False)
        self.assertEqual(code, 0)
        self.assertFalse(junk.exists())
        self.assertIn("--undo", out)
        self.run_cli(undo="")
        self.assertTrue(junk.exists())

    def test_trash_declined(self):
        self.no_fresh()
        junk = self.make("old.bak", mtime=time.time() - 10 * 86400)
        _code, out = self.run_cli(trash=["junk"], apply=True, include_fresh=False,
                                  confirm_trash=lambda items: False)
        self.assertIn("Ничего не перенесено", out)
        self.assertTrue(junk.exists())

    def test_json_apply_refused(self):
        code, _out = self.run_cli(as_json=True, apply=True)
        self.assertEqual(code, 2)
        self.assertTrue(self.src.exists())

    def test_json(self):
        import json
        _code, out = self.run_cli(as_json=True)
        self.assertEqual(len(json.loads(out)["moves"]), 1)


if __name__ == "__main__":
    unittest.main()
