import io
import json
import os
import tarfile
import tempfile
import time
import unittest
import zipfile
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path

from sweep import __main__ as cli
from sweep import review

NOW = time.time() + 400 * 86400  # ctime в тестах настоящий, поэтому «сейчас» в будущем
DAY = 86400


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()

    def make(self, rel, data=b"x", age=10):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        stamp = NOW - age * DAY
        os.utime(path, (stamp, stamp))
        return path

    def build(self):
        return review.build(self.home, clock=lambda: NOW)

    def tip(self, found, name):
        return next(t for t in found.tips if t.path.name == name)

    def snapshot(self):
        return sorted((str(p.relative_to(self.home)), p.stat().st_size)
                      for p in self.home.rglob("*") if p.is_file())


class Folders(Base):
    def test_russian_and_english_names(self):
        (self.home / "Загрузки").mkdir()
        (self.home / "Videos").mkdir()
        (self.home / "Изображения").mkdir()
        keys = [(f.key, f.path.name) for f in review.find_folders(self.home)]
        self.assertEqual(keys, [("downloads", "Загрузки"), ("videos", "Videos"),
                                ("pictures", "Изображения")])

    def test_xdg_file_first_and_no_double(self):
        (self.home / "Мои загрузки").mkdir()
        (self.home / "Downloads").mkdir()
        conf = self.home / ".config/user-dirs.dirs"
        conf.parent.mkdir()
        conf.write_text('# комментарий\nXDG_DOWNLOAD_DIR="$HOME/Мои загрузки"\n'
                        'XDG_VIDEOS_DIR="$HOME/"\nXDG_PICTURES_DIR="$HOME/Мои загрузки"\n',
                        encoding="utf-8")
        found = [(f.key, f.path.name) for f in review.find_folders(self.home)]
        self.assertEqual(found, [("downloads", "Мои загрузки"), ("downloads", "Downloads")])

    def test_symlinked_folder_skipped(self):
        (self.home / "real").mkdir()
        (self.home / "Downloads").symlink_to(self.home / "real")
        self.assertEqual(review.find_folders(self.home), [])

    def test_no_folders(self):
        self.assertIn("не нашлось", review.summary(self.build()))


class Tips(Base):
    def test_old_installer_delete_fresh_one_not(self):
        self.make("Загрузки/setup.AppImage", b"a" * 100, age=40)
        self.make("Загрузки/new.deb", b"b", age=5)
        self.make("Загрузки/today.exe", b"c", age=0)
        found = self.build()
        tip = self.tip(found, "setup.AppImage")
        self.assertEqual(tip.action, "delete")
        self.assertIn("установщик", tip.reason)
        self.assertEqual([t.path.name for t in found.tips], ["setup.AppImage"])

    def test_partial_download(self):
        self.make("Загрузки/film.mkv.crdownload", age=3)
        self.assertEqual(self.tip(self.build(), "film.mkv.crdownload").action, "delete")

    def test_zip_unpacked_next_to_it(self):
        zpath = self.home / "Загрузки/fonts.zip"
        zpath.parent.mkdir()
        with zipfile.ZipFile(zpath, "w") as z:
            z.writestr("fonts/a.ttf", "a")
        self.make("Загрузки/fonts/a.ttf", age=10)
        os.utime(zpath, (NOW - 10 * DAY, NOW - 10 * DAY))
        tip = self.tip(self.build(), "fonts.zip")
        self.assertEqual(tip.action, "delete")
        self.assertIn("распакован", tip.reason)

    def test_zip_not_unpacked_is_kept_until_old(self):
        zpath = self.home / "Загрузки/new.zip"
        zpath.parent.mkdir()
        with zipfile.ZipFile(zpath, "w") as z:
            z.writestr("inside.txt", "a")
        (self.home / "Загрузки/new").mkdir()  # папка с тем же именем, но не то содержимое
        for path in (zpath, self.home / "Загрузки/new"):
            os.utime(path, (NOW - 10 * DAY, NOW - 10 * DAY))
        self.assertEqual(self.build().tips, [])
        os.utime(zpath, (NOW - 100 * DAY, NOW - 100 * DAY))
        self.assertEqual(self.tip(self.build(), "new.zip").action, "look")

    def test_tar_gz_by_folder_name(self):
        tpath = self.home / "Загрузки/tool-1.0.tar.gz"
        tpath.parent.mkdir()
        with tarfile.open(tpath, "w:gz"):
            pass
        os.utime(tpath, (NOW - 10 * DAY, NOW - 10 * DAY))
        (self.home / "Загрузки/tool-1.0").mkdir()
        self.assertEqual(self.tip(self.build(), "tool-1.0.tar.gz").action, "delete")

    def test_media_and_docs_get_a_place(self):
        (self.home / "Видео").mkdir()
        (self.home / "Изображения").mkdir()
        (self.home / "Документы").mkdir()
        self.make("Загрузки/clip.mp4", b"v")
        self.make("Загрузки/photo.jpg", b"p")
        self.make("Загрузки/bill.pdf", b"d")
        self.make("Изображения/screen.webm", b"w")
        found = self.build()
        where = {t.path.name: (t.action, t.target.name) for t in found.tips}
        self.assertEqual(where, {"clip.mp4": ("move", "Видео"), "photo.jpg": ("move", "Изображения"),
                                 "bill.pdf": ("move", "Документы"),
                                 "screen.webm": ("move", "Видео")})

    def test_pictures_in_pictures_and_video_in_videos_are_fine(self):
        self.make("Изображения/a.png")
        self.make("Видео/b.mp4")
        self.assertEqual(self.build().tips, [])

    def test_big_old_video_can_go_to_external_disk(self):
        path = self.make("Видео/old.mkv", age=200)
        os.truncate(path, review.BIG_VIDEO)
        os.utime(path, (NOW - 200 * DAY, NOW - 200 * DAY))
        tip = self.tip(self.build(), "old.mkv")
        self.assertEqual((tip.action, tip.target), ("move", None))
        self.assertIn("внешний диск", tip.reason)

    def test_stale_downloads_to_look_at(self):
        self.make("Загрузки/old.bin", age=200)
        self.make("Загрузки/recent.bin", age=20)
        found = self.build()
        self.assertEqual([(t.path.name, t.action) for t in found.tips], [("old.bin", "look")])

    def test_hidden_and_symlinks_ignored(self):
        self.make("Загрузки/.secret.exe", age=100)
        target = self.make("elsewhere.exe", age=100)
        (self.home / "Загрузки/link.exe").symlink_to(target)
        self.assertEqual(self.build().tips, [])


class Duplicates(Base):
    BLOB = b"z" * (review.DUP_MIN + 1)

    def test_copy_in_downloads_goes_original_stays(self):
        keep = self.make("Изображения/cat.jpg", self.BLOB, age=50)
        self.make("Загрузки/cat (1).jpg", self.BLOB, age=10)
        found = self.build()
        dups = found.by_action()["dup"]
        self.assertEqual([(t.path.name, t.target) for t in dups], [("cat (1).jpg", keep)])
        # Тот же файл не советуют ещё и переносить.
        self.assertEqual([t.action for t in found.tips if t.path.name == "cat (1).jpg"], ["dup"])

    def test_synced_copy_is_kept(self):
        phone = self.home / "Изображения/Camera"
        phone.mkdir(parents=True)
        (self.home / "Изображения/.stfolder").mkdir()
        keep = self.make("Изображения/Camera/IMG_1.jpg", self.BLOB, age=5)
        self.make("Видео/IMG_1.jpg", self.BLOB, age=100)
        found = self.build()
        dup = found.by_action()["dup"][0]
        self.assertEqual((dup.path.name, dup.target), ("IMG_1.jpg", keep))
        self.assertEqual(dup.folder, "videos")
        self.assertFalse(dup.synced)

    def test_small_or_different_files_are_not_duplicates(self):
        self.make("Загрузки/a.bin", b"a", age=1)
        self.make("Видео/a.bin", b"a", age=1)
        self.make("Загрузки/b.bin", self.BLOB, age=1)
        self.make("Видео/b.bin", self.BLOB[:-1] + b"y", age=1)
        self.assertEqual(self.build().tips, [])


class Screens(Base):
    SHOT = b"s" * 3000  # скриншот бывает и мельче DUP_MIN

    def phone_dir(self):
        """Как у Albert: телефонные скриншоты в папке Syncthing ~/Документы/Pictures."""
        root = self.home / "Документы/Pictures"
        (root / ".stfolder").mkdir(parents=True)
        return root

    def test_folders_found_by_russian_and_english_names(self):
        self.phone_dir()
        for rel in ("Документы/Pictures/Screenshots", "Документы/Pictures/Screenshots_sorted",
                    "Изображения/Снимки экрана", "Скриншоты", "work/Screenshot",
                    "Изображения/Screenshotter", ".cache/Screenshots",
                    "a/b/c/d/Screenshots"):
            (self.home / rel).mkdir(parents=True)
        found = [(review.short(f.path, self.home), f.phone)
                 for f in review.find_screen_folders(self.home)]
        self.assertEqual(found, [("~/Документы/Pictures/Screenshots", True),
                                 ("~/Документы/Pictures/Screenshots_sorted", True),
                                 ("~/work/Screenshot", False),
                                 ("~/Изображения/Снимки экрана", False),
                                 ("~/Скриншоты", False)])

    def test_subfolders_belong_to_the_found_folder(self):
        (self.home / "Screenshots/2026-12/Screenshots").mkdir(parents=True)
        self.assertEqual([f.path.name for f in review.find_screen_folders(self.home)],
                         ["Screenshots"])

    def test_syncthing_folder_itself_is_phone(self):
        (self.home / "Phone/Screenshots/.stfolder").mkdir(parents=True)
        self.assertTrue(review.find_screen_folders(self.home)[0].phone)

    def test_one_list_newest_first_with_date_from_name(self):
        self.phone_dir()
        self.make("Документы/Pictures/Screenshots/2026-12/Screenshot_20261218-091500_Chrome.jpg",
                  b"a" * 50, age=1)
        self.make("Изображения/Снимки экрана/Снимок экрана от 2026-12-19 14-22-33.png",
                  b"b" * 60, age=300)
        self.make("Изображения/Снимки экрана/notes.txt", b"c", age=1)
        self.make("Документы/Pictures/Screenshots/.stversions/old.jpg", b"d", age=1)
        found = self.build().screens
        self.assertEqual([(s.path.name, s.phone) for s in found.shots],
                         [("Снимок экрана от 2026-12-19 14-22-33.png", False),
                          ("Screenshot_20261218-091500_Chrome.jpg", True)])
        self.assertEqual(time.localtime(found.shots[0].when)[:6], (2026, 12, 19, 14, 22, 33))
        self.assertEqual([(f.files, f.size) for f in found.folders], [(1, 50), (1, 60)])

    def test_same_content_found_not_same_name(self):
        self.phone_dir()
        keep = self.make("Документы/Pictures/Screenshots/Screenshot_20261201-100000.jpg",
                         self.SHOT, age=18)
        self.make("Изображения/Снимки экрана/копия с телефона.jpg", self.SHOT, age=10)
        self.make("Изображения/Снимки экрана/Screenshot_20261201-100000.jpg",
                  self.SHOT[:-1] + b"x", age=10)  # то же имя, другое содержимое
        found = self.build()
        dups = found.by_action()["dup"]
        self.assertEqual([(t.path.name, t.target, t.folder) for t in dups],
                         [("копия с телефона.jpg", keep, "pictures")])
        self.assertEqual(dups[0].reason, "такой же скриншот есть в папке с телефона")
        self.assertFalse(dups[0].synced)  # удаляется копия ноутбука, телефон не трогается
        self.assertEqual([(s.path.name, s.same_as) for s in found.screens.copies()],
                         [("копия с телефона.jpg", keep)])

    def test_copy_in_marked_folder_goes_and_phone_note_stays(self):
        self.phone_dir()
        keep = self.make("Документы/Pictures/Screenshots/a.png", self.SHOT, age=10)
        extra = self.make("Документы/Pictures/Screenshots_sorted/99 К удалению/a.png",
                          self.SHOT, age=100)
        dup = self.build().by_action()["dup"][0]
        self.assertEqual((dup.path, dup.target, dup.folder), (extra, keep, "screens"))
        self.assertTrue(dup.synced)
        self.assertIn(review.SYNC_NOTE, review.tip_line(dup, self.home))

    def test_copies_in_one_folder_and_not_twice_via_pictures(self):
        keep = self.make("Изображения/Снимки экрана/a.png", self.SHOT, age=100)
        self.make("Изображения/Снимки экрана/2026-12/a (1).png", self.SHOT, age=50)
        dups = self.build().by_action()["dup"]
        self.assertEqual([(t.path.name, t.target) for t in dups], [("a (1).png", keep)])
        self.assertEqual(dups[0].reason, "такой же скриншот уже есть в этой же папке")

    def test_fresh_copy_is_listed_but_not_advised(self):
        keep = self.make("Скриншоты/a.png", self.SHOT, age=10)
        self.make("Screenshots/a.png", self.SHOT, age=0)
        found = self.build()
        self.assertEqual(found.tips, [])
        self.assertEqual([s.same_as for s in found.screens.copies()], [keep])

    def test_text_and_screens_list(self):
        self.phone_dir()
        self.make("Документы/Pictures/Screenshots/a.png", self.SHOT, age=10)
        self.make("Скриншоты/b.png", self.SHOT, age=5)
        found = self.build()
        text = review.describe(found, self.home)
        self.assertIn("Скриншоты: 2 шт.", text)
        self.assertIn("одинаковых копий: 1", text)
        self.assertIn("  телефон: ~/Документы/Pictures/Screenshots: 1 шт.", text)
        listing = review.describe_screens(found, self.home)
        self.assertIn("ноутбук  нет в журнале  ~/Скриншоты/b.png", listing)
        self.assertIn("= копия ~/Документы/Pictures/Screenshots/a.png", listing)
        self.assertIn("Только список", listing)

    def test_no_screens_folders(self):
        self.assertIn("не нашлось", review.describe(self.build(), self.home))
        self.assertIn("скриншотов не нашлось", review.summary(self.build()))


class ReadOnly(Base):
    def test_build_and_text_change_nothing(self):
        self.make("Загрузки/setup.exe", age=100)
        self.make("Загрузки/x.mp4", age=100)
        self.make("Загрузки/part.part", age=100)
        self.make("Изображения/a.png", Duplicates.BLOB, age=100)
        self.make("Загрузки/a.png", Duplicates.BLOB, age=100)
        before = self.snapshot()
        found = self.build()
        text = review.describe(found, self.home, full=True)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("Только совет", text)
        self.assertIn("~/Загрузки/setup.exe", text)
        self.assertIn("Можно освободить", text)

    def test_screens_change_nothing(self):
        (self.home / "Документы/Pictures/.stfolder").mkdir(parents=True)
        self.make("Документы/Pictures/Screenshots/a.png", Duplicates.BLOB, age=100)
        self.make("Изображения/Снимки экрана/a.png", Duplicates.BLOB, age=100)
        before = self.snapshot()
        found = self.build()
        review.describe_screens(found, self.home)
        review.describe(found, self.home, full=True)
        review.as_json(found)
        self.assertEqual(self.snapshot(), before)

    def test_cli_screens_list(self):
        self.make("Скриншоты/a.png", age=100)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.review_cmd(Namespace(as_json=False, full=False, screens=True), self.home)
        self.assertEqual(code, 0)
        self.assertIn("~/Скриншоты/a.png", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            cli.review_cmd(Namespace(as_json=True, full=False, screens=False), self.home)
        data = json.loads(out.getvalue())["screens"]
        self.assertEqual([s["path"] for s in data["shots"]], [str(self.home / "Скриншоты/a.png")])
        self.assertFalse(data["folders"][0]["phone"])

    def test_cli_json(self):
        self.make("Загрузки/setup.exe", age=100)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.review_cmd(Namespace(as_json=True, full=False, screens=False), self.home)
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["folders"][0]["key"], "downloads")
        self.assertEqual(data["tips"], [])  # «сейчас» в CLI настоящее: файл ещё не старый
        self.assertTrue((self.home / "Загрузки/setup.exe").exists())

    def test_age_text(self):
        self.assertEqual(review.age_text(3 * DAY), "3 дня")
        self.assertEqual(review.age_text(95 * DAY), "3 месяца")
        self.assertEqual(review.age_text(400 * DAY), "больше года")
        self.assertEqual(review.age_text(800 * DAY), "больше 2 лет")


if __name__ == "__main__":
    unittest.main()
