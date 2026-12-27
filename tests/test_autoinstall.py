import io
import json
import tempfile
import unittest
from argparse import Namespace
from collections import namedtuple
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from sweep import __main__ as cli
from sweep import autoinstall, nightly

Usage = namedtuple("Usage", "total used free")
GB = 1024**3


def rss(*items):
    """Как лента archlinux.org/feeds/news/: заголовок, ссылка, дата."""
    body = "".join(f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate></item>"
                   for title, link, date in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{body}</channel></rss>'.encode()


OLD = ("Старая новость", "https://archlinux.org/news/old/", "Mon, 01 Dec 2026 10:00:00 +0000")
NEW = ("Ручной шаг для mesa", "https://archlinux.org/news/mesa/", "Sat, 20 Dec 2026 10:00:00 +0000")
OLD_TIME = 1796119200.0  # 2026-12-01 10:00 UTC
NEW_TIME = 1797760800.0  # 2026-12-20 10:00 UTC
TARGETS = "clang 23.1.7-4\nllvm 23.1.7-4\nsystemd 262.3-1\nlinux 6.18.2.arch1-1\n"


class Pacman:
    """Выдуманный pacman: пробный прогон и настоящая установка."""

    def __init__(self, sync=(0, "", ""), dry=(0, TARGETS, ""), real=(0, "", ""), snap=(0, "", "")):
        self.answers = {"-Sy": sync, "-Sup": dry, "-Syu": real}
        self.snap = snap
        self.calls = []

    def __call__(self, *cmd, timeout=0):
        self.calls.append(cmd)
        if cmd[0] in ("snapper", "timeshift"):
            return self.snap
        assert cmd[0] == "pacman"
        if cmd[1] != "-Syu":
            assert "--dbpath" in cmd, "пробный прогон только на своей копии базы"
            db = Path(cmd[cmd.index("--dbpath") + 1])
            assert (db / "local").is_symlink()
            # Пользователь alpm (DownloadUser pacman 7) должен пройти в папку и в sync.
            assert db.stat().st_mode & 0o777 == 0o755, oct(db.stat().st_mode)
            assert (db / "sync").stat().st_mode & 0o777 == 0o755
        return self.answers[cmd[1]]

    def installed(self):
        return [cmd for cmd in self.calls if cmd[:2] == ("pacman", "-Syu")]


def go(pacman=None, setting=None, news=rss(OLD), battery=False, free=50 * GB, boot_free=GB,
       boot_mount=False, snapshots="none"):
    pacman = pacman or Pacman()
    setting = setting or autoinstall.Setting(enabled=True, news_read=OLD_TIME)

    def usage(path):
        return Usage(0, 0, boot_free if path == "/boot" else free)

    result = autoinstall.install(setting, pacman, get=lambda: news, battery=lambda: battery,
                                 usage=usage, is_mount=lambda path: boot_mount,
                                 snapshots=lambda have: snapshots)
    return result, pacman


class Install(unittest.TestCase):
    def test_calm_night_installs_full_upgrade(self):
        result, pacman = go()
        self.assertEqual(result.skipped, "")
        self.assertEqual(result.installed, ["clang", "llvm", "systemd", "linux"])
        self.assertEqual(pacman.installed(), [("pacman", "-Syu", "--noconfirm")])
        self.assertEqual(result.reboot, ["linux", "systemd"])

    def test_disabled_does_nothing(self):
        result, pacman = go(setting=autoinstall.Setting(enabled=False))
        self.assertEqual(pacman.calls, [])
        self.assertTrue(result.skipped)

    def test_battery_waits(self):
        result, pacman = go(battery=True)
        self.assertEqual(result.skipped, "ноутбук от батареи")
        self.assertEqual(pacman.calls, [])

    def test_low_disk_waits(self):
        result, pacman = go(free=GB)
        self.assertIn("мало места", result.skipped)
        self.assertEqual(pacman.installed(), [])

    def test_small_boot_waits_only_for_kernel(self):
        result, pacman = go(boot_mount=True, boot_free=20 * 1024**2)
        self.assertIn("/boot", result.skipped)
        self.assertEqual(pacman.installed(), [])
        result, pacman = go(pacman=Pacman(dry=(0, "clang 23.1.7-4\n", "")),
                            boot_mount=True, boot_free=20 * 1024**2)
        self.assertEqual(result.installed, ["clang"])

    def test_unread_news_stops_install(self):
        result, pacman = go(news=rss(NEW, OLD))
        self.assertIn("Ручной шаг для mesa", result.skipped)
        self.assertEqual(result.news, [[NEW[0], NEW[1]]])
        self.assertEqual(pacman.calls, [])

    def test_news_unreachable_stops_install(self):
        def broken():
            raise OSError("нет сети")

        setting = autoinstall.Setting(enabled=True, news_read=OLD_TIME)
        pacman = Pacman()
        result = autoinstall.install(setting, pacman, get=broken, battery=lambda: False,
                                     usage=lambda path: Usage(0, 0, 50 * GB))
        self.assertIn("новости Arch", result.skipped)
        self.assertEqual(pacman.calls, [])

    def test_conflict_and_ignored_stop_install(self):
        for question in (":: a and b are in conflict. Remove b? [y/N]",
                         ":: foo is in IgnorePkg/IgnoreGroup. Install anyway? [Y/n]",
                         "error: failed to prepare transaction (could not satisfy dependencies)"):
            result, pacman = go(pacman=Pacman(dry=(0, ":: Starting full system upgrade...\n"
                                                      + question + "\n" + TARGETS, "")))
            self.assertIn("нужно ваше решение", result.skipped, question)
            self.assertEqual(pacman.installed(), [], question)

    def test_ordinary_questions_get_default_answer(self):
        for question in (":: Replace foo with extra/bar? [Y/n]",
                         ":: There are 2 providers available for java-runtime:"):
            result, pacman = go(pacman=Pacman(dry=(0, question + "\n" + TARGETS, "")))
            self.assertEqual(result.skipped, "", question)
            self.assertEqual(result.answered, [question.lstrip(": ")])
            self.assertEqual(len(pacman.installed()), 1, question)

    def test_button_allows_battery_unless_low(self):
        pacman = Pacman()
        setting = autoinstall.Setting(enabled=False, news_read=OLD_TIME)

        def usage(path):
            return Usage(0, 0, 50 * GB)

        result = autoinstall.install(setting, pacman, get=lambda: rss(OLD), battery=lambda: True,
                                     usage=usage, snapshots=lambda have: "none", button=True,
                                     level=lambda: 80)
        self.assertEqual(len(result.installed), 4)  # выключенная ночная автоустановка не мешает
        pacman = Pacman()
        result = autoinstall.install(setting, pacman, get=lambda: rss(OLD), battery=lambda: True,
                                     usage=usage, snapshots=lambda have: "none", button=True,
                                     level=lambda: 12)
        self.assertIn("заряд 12%", result.skipped)
        self.assertEqual(pacman.calls, [])

    def test_button_still_stops_on_news(self):
        setting = autoinstall.Setting(news_read=OLD_TIME)
        pacman = Pacman()
        result = autoinstall.install(setting, pacman, get=lambda: rss(NEW, OLD), battery=lambda: False,
                                     usage=lambda path: Usage(0, 0, 50 * GB), button=True,
                                     level=lambda: None)
        self.assertIn("новость", result.skipped)
        self.assertEqual(pacman.calls, [])

    def test_dry_run_failure_stops_install(self):
        result, pacman = go(pacman=Pacman(dry=(1, "", "что-то не так\n")))
        self.assertIn("что-то не так", result.skipped)
        self.assertEqual(pacman.installed(), [])
        result, pacman = go(pacman=Pacman(sync=(1, "", "зеркало молчит\n")))
        self.assertIn("зеркало молчит", result.skipped)
        self.assertEqual(pacman.installed(), [])

    def test_warnings_and_progress_are_not_targets(self):
        out = ("resolving dependencies...\nwarning: foo: local (2-1) is newer than extra (1-1)\n"
               + TARGETS)
        result, _ = go(pacman=Pacman(dry=(0, out, "")))
        self.assertEqual(result.installed, ["clang", "llvm", "systemd", "linux"])

    def test_nothing_to_install(self):
        result, pacman = go(pacman=Pacman(dry=(0, " there is nothing to do\n", "")))
        self.assertEqual((result.installed, result.skipped), ([], ""))
        self.assertEqual(pacman.installed(), [])

    def test_pacman_failure_is_reported(self):
        result, _ = go(pacman=Pacman(real=(1, "", "error: failed to commit transaction\n")))
        self.assertEqual(result.error, "error: failed to commit transaction")
        self.assertEqual(result.installed, [])

    def test_pacnew_is_reported(self):
        out = "warning: /etc/pacman.conf installed as /etc/pacman.conf.pacnew\n"
        result, _ = go(pacman=Pacman(real=(0, out, "")))
        self.assertEqual(result.pacnew, ["/etc/pacman.conf.pacnew"])

    def test_snapshot_first_and_failed_snapshot_stops(self):
        result, pacman = go(snapshots="snapper")
        self.assertEqual(pacman.calls[-2][0], "snapper")
        self.assertEqual(pacman.calls[-1][:2], ("pacman", "-Syu"))
        result, pacman = go(pacman=Pacman(snap=(1, "", "нет места\n")), snapshots="timeshift")
        self.assertIn("снимок timeshift не сделан", result.skipped)
        self.assertEqual(pacman.installed(), [])


class Parts(unittest.TestCase):
    def test_news_newest_first(self):
        items = autoinstall.parse_news(rss(OLD, NEW))
        self.assertEqual([title for _, title, _ in items], [NEW[0], OLD[0]])
        self.assertEqual(items[0][0], NEW_TIME)

    def test_battery(self):
        def supply(**kinds):
            root = Path(tempfile.mkdtemp())
            for name, (kind, online) in kinds.items():
                (root / name).mkdir()
                (root / name / "type").write_text(kind + "\n")
                (root / name / "online").write_text(online + "\n")
            return root

        self.assertTrue(autoinstall.on_battery(supply(BAT0=("Battery", "1"), AC=("Mains", "0"))))
        self.assertFalse(autoinstall.on_battery(supply(BAT0=("Battery", "1"), AC=("Mains", "1"))))
        self.assertFalse(autoinstall.on_battery(supply(AC=("Mains", "0"))))  # без батареи
        self.assertFalse(autoinstall.on_battery(Path("/нет/такой/папки")))

    def test_snapshot_tool(self):
        root = Path(tempfile.mkdtemp())
        hooks = root / "hooks"
        hooks.mkdir()
        conf = root / "root"
        conf.write_text("")
        none = root / "nothing"
        have = {"snapper", "timeshift"}.__contains__
        self.assertEqual(autoinstall.snapshot_tool(have, (hooks,), conf, none), "snapper")
        self.assertEqual(autoinstall.snapshot_tool(lambda n: False, (hooks,), conf, none), "none")
        (hooks / "00-snap-pac-pre.hook").write_text("")
        self.assertEqual(autoinstall.snapshot_tool(have, (hooks,), conf, none), "hook")

    def test_reboot_list(self):
        self.assertEqual(autoinstall.reboot_wanted(["linux-api-headers", "linux-firmware-intel", "mesa"]),
                         ["linux-firmware-intel", "mesa"])

    def test_turn_on_marks_existing_news_read(self):
        setting = autoinstall.Setting()
        items = autoinstall.turn_on(setting, get=lambda: rss(OLD, NEW), clock=5.0)
        self.assertTrue(setting.enabled)
        self.assertEqual((setting.since, setting.news_read), (5.0, NEW_TIME))
        self.assertEqual(len(items), 2)

    def test_mark_read(self):
        setting = autoinstall.Setting(enabled=True, news_read=OLD_TIME)
        fresh = autoinstall.mark_read(setting, get=lambda: rss(NEW, OLD))
        self.assertEqual([title for _, title, _ in fresh], [NEW[0]])
        self.assertEqual(setting.news_read, NEW_TIME)

    def test_mark_shown_leaves_newer_news_unread(self):
        later = ("Позже", "https://archlinux.org/news/later/", "Sun, 21 Dec 2026 10:00:00 +0000")
        setting = autoinstall.Setting(enabled=True, news_read=OLD_TIME)
        marked = autoinstall.mark_shown(setting, [NEW[1]], get=lambda: rss(later, NEW, OLD))
        self.assertEqual([title for _, title, _ in marked], [NEW[0]])
        self.assertEqual(setting.news_read, NEW_TIME)
        fresh = autoinstall.unread(autoinstall.parse_news(rss(later, NEW, OLD)), setting)
        self.assertEqual([title for _, title, _ in fresh], [later[0]])

    def test_mark_shown_unknown_link_changes_nothing(self):
        setting = autoinstall.Setting(news_read=OLD_TIME)
        self.assertEqual(autoinstall.mark_shown(setting, ["https://x/"], get=lambda: rss(NEW)), [])
        self.assertEqual(setting.news_read, OLD_TIME)

    def test_several_news_are_counted(self):
        later = ("Позже", "https://archlinux.org/news/later/", "Sun, 21 Dec 2026 10:00:00 +0000")
        result, _ = go(news=rss(later, NEW, OLD))
        self.assertTrue(result.skipped.endswith("Позже (и ещё 1)"))

    def test_setting_round_trip(self):
        path = Path(tempfile.mkdtemp()) / "state" / "auto-install.json"
        self.assertFalse(autoinstall.load_setting(path).enabled)
        autoinstall.save_setting(path, autoinstall.Setting(enabled=True, news_read=3.0))
        self.assertEqual(autoinstall.load_setting(path), autoinstall.Setting(enabled=True, news_read=3.0))
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)


class Command(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.places = nightly.Places(mirrorlist=tmp / "mirrorlist", state=tmp / "state",
                                     lock=tmp / "db.lck")

    def call(self, root=True, timer="enabled", news=rss(OLD), **flags):
        args = Namespace(**{"on": False, "off": False, "news_read": False, **flags})
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.auto_cmd(args, self.places, get=lambda: news, timer=lambda: timer,
                                is_root=lambda: root)
        return code, out.getvalue(), err.getvalue()

    def setting(self):
        return autoinstall.load_setting(self.places.auto)

    def test_status_without_root(self):
        code, out, _ = self.call(root=False)
        self.assertEqual(code, 0)
        self.assertIn("выключена", out)
        self.assertIn("sudo system-sweep auto-install --on", out)

    def test_changes_need_root(self):
        code, _, err = self.call(root=False, on=True)
        self.assertEqual(code, 1)
        self.assertIn("sudo", err)
        self.assertFalse(self.places.auto.exists())

    def test_on_off(self):
        code, out, _ = self.call(on=True, timer="disabled")
        self.assertEqual(code, 0)
        self.assertTrue(self.setting().enabled)
        self.assertIn("Старая новость", out)
        self.assertIn("systemctl enable --now", out)  # таймер выключен: подсказка
        self.call(off=True)
        self.assertFalse(self.setting().enabled)

    def test_on_without_news_changes_nothing(self):
        def broken():
            raise OSError("нет сети")

        args = Namespace(on=True, off=False, news_read=False)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.auto_cmd(args, self.places, get=broken, timer=lambda: "enabled",
                                is_root=lambda: True)
        self.assertEqual(code, 1)
        self.assertFalse(self.places.auto.exists())

    def test_news_read(self):
        self.call(on=True)
        code, out, _ = self.call(news_read=True, news=rss(NEW, OLD))
        self.assertEqual(code, 0)
        self.assertIn("Ручной шаг для mesa", out)
        self.assertEqual(self.setting().news_read, NEW_TIME)

    def test_status_shows_last_night(self):
        self.call(on=True)
        nightly.save(nightly.Night(time=1, downloaded=3, install_skipped="ноутбук от батареи"),
                     self.places)
        _, out, _ = self.call(root=False)
        self.assertIn("включена", out)
        self.assertIn("ноутбук от батареи", out)


class Nightly(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.places = nightly.Places(mirrorlist=tmp / "mirrorlist", state=tmp / "state",
                                     lock=tmp / "db.lck")

    def run_night(self, enabled, done=None, download=(0, "a 1 -> 2\n", "")):
        autoinstall.save_setting(self.places.auto, autoinstall.Setting(enabled=enabled))
        calls = []

        def install(setting, runner):
            calls.append(setting)
            return done or autoinstall.Install(installed=["a"])

        answers = {"busctl": (0, "u 4\n", ""), "pgrep": (1, "", ""), "checkupdates": download,
                   "paccache": (0, "", ""), "journalctl": (0, "", "")}
        result = nightly.night(self.places, runner=lambda *cmd, timeout=0: answers[cmd[0]],
                               have=lambda name: None, install=install)
        return result, calls

    def test_off_never_installs(self):
        result, calls = self.run_night(False)
        self.assertEqual(calls, [])
        self.assertEqual(result.installed, [])
        self.assertIn("кнопкой «Обновить…»", nightly.text(result))

    def test_on_installs_after_download(self):
        result, calls = self.run_night(True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.installed, ["a"])
        self.assertIn("поставлено обновлений: 1", nightly.text(result))

    def test_nothing_downloaded_nothing_installed(self):
        _, calls = self.run_night(True, download=(2, "", ""))
        self.assertEqual(calls, [])

    def test_failed_download_does_not_install(self):
        _, calls = self.run_night(True, download=(1, "", "нет сети"))
        self.assertEqual(calls, [])

    def test_crash_in_install_keeps_cleanup(self):
        def install(setting, runner):
            raise ValueError("сломалось")

        autoinstall.save_setting(self.places.auto, autoinstall.Setting(enabled=True))
        answers = {"busctl": (0, "u 4\n", ""), "pgrep": (1, "", ""), "checkupdates": (0, "a 1 -> 2\n", ""),
                   "paccache": (0, "", ""), "journalctl": (0, "", "")}
        ran = []

        def runner(*cmd, timeout=0):
            ran.append(cmd[0])
            return answers[cmd[0]]

        result = nightly.night(self.places, runner=runner, have=lambda name: None, install=install)
        self.assertIn("сломалось", result.install_error)
        self.assertIn("paccache", ran)

    def test_text_tells_what_to_do(self):
        night = nightly.Night(time=1, downloaded=5, install_skipped="на archlinux.org новость: X",
                              news=[["X", "https://archlinux.org/news/x/"]])
        self.assertIn("--news-read", nightly.text(night))
        night = nightly.Night(time=1, downloaded=5, installed=["linux"], reboot=["linux"],
                              pacnew=["/etc/x.pacnew"])
        text = nightly.text(night)
        self.assertIn("Перезагрузитесь", text)
        self.assertIn("/etc/x.pacnew", text)
        self.assertNotIn("кнопкой", text)
        night = nightly.Night(time=1, downloaded=5, install_error="error: boom")
        self.assertIn("Автоустановка не прошла: error: boom", nightly.text(night))

    def test_old_result_file_still_loads(self):
        self.places.state.mkdir(parents=True)
        self.places.result.write_text(json.dumps({"time": 1, "downloaded": 2}))
        self.assertEqual(nightly.load(self.places.result).installed, [])


if __name__ == "__main__":
    unittest.main()
