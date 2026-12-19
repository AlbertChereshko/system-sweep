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

    def test_cli_json(self):
        self.make("Загрузки/setup.exe", age=100)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.review_cmd(Namespace(as_json=True, full=False), self.home)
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
