import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sweep import autoinstall, news_root, nightly, update

from .test_autoinstall import NEW, NEW_TIME, OLD, OLD_TIME, rss

ROOT = Path(__file__).resolve().parent.parent
LATER = ("Позже", "https://archlinux.org/news/later/", "Sun, 21 Dec 2026 10:00:00 +0000")


class Mark(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.places = nightly.Places(mirrorlist=tmp / "mirrorlist", state=tmp, lock=tmp / "lck")
        autoinstall.save_setting(self.places.auto, autoinstall.Setting(news_read=OLD_TIME))

    def night(self, stamp, *items):
        nightly.save(nightly.Night(time=stamp, news=[[t, u] for t, u, _ in items]), self.places)

    def button(self, *records):
        (self.places.state / "update.jsonl").write_text("".join(
            json.dumps({"time": stamp, "news": [[t, u] for t, u, _ in items]}) + "\n"
            for stamp, items in records) + "мусор\n")

    def read(self):
        return autoinstall.load_setting(self.places.auto).news_read

    def test_marks_only_shown(self):
        self.night(10, NEW)
        outcome = news_root.mark(self.places, get=lambda: rss(LATER, NEW, OLD))
        self.assertEqual(outcome, {"marked": [[NEW[0], NEW[1]]], "error": ""})
        self.assertEqual(self.read(), NEW_TIME)

    def test_newest_record_with_news_wins(self):
        self.night(10, NEW)
        self.button((20, [LATER, NEW]), (30, []))
        self.assertEqual(news_root.shown_links(self.places), [LATER[1], NEW[1]])

    def test_skipped_night_does_not_hide_shown_news(self):
        self.night(10, NEW)
        self.night(20)
        self.assertEqual(news_root.shown_links(self.places), [NEW[1]])

    def test_older_news_outside_the_list_stays_unread(self):
        self.night(10, LATER)
        outcome = news_root.mark(self.places, get=lambda: rss(LATER, NEW, OLD))
        self.assertEqual(outcome["marked"], [])
        self.assertIn("изменился", outcome["error"])
        self.assertEqual(self.read(), OLD_TIME)

    def test_link_gone_from_feed_is_not_a_success(self):
        self.night(10, LATER)
        self.assertTrue(news_root.mark(self.places, get=lambda: rss(OLD))["error"])
        self.assertEqual(self.read(), OLD_TIME)

    def test_bad_feed_changes_nothing(self):
        self.night(10, NEW)
        self.assertTrue(news_root.mark(self.places, get=lambda: b"<not rss")["error"])
        self.assertEqual(self.read(), OLD_TIME)

    def test_turning_off_during_download_is_kept(self):
        self.night(10, NEW)
        autoinstall.save_setting(self.places.auto, autoinstall.Setting(enabled=True, news_read=OLD_TIME))

        def get():
            autoinstall.save_setting(self.places.auto, autoinstall.Setting(news_read=OLD_TIME))
            return rss(NEW)

        news_root.mark(self.places, get=get)
        self.assertFalse(autoinstall.load_setting(self.places.auto).enabled)

    def test_main_without_root_does_nothing(self):
        out = io.StringIO()
        with mock.patch.object(news_root.os, "geteuid", return_value=1000), \
                mock.patch.object(news_root, "mark", side_effect=AssertionError), \
                contextlib.redirect_stdout(out):
            self.assertEqual(news_root.main(), 1)
        self.assertIn("root", out.getvalue())

    def test_nothing_shown(self):
        outcome = news_root.mark(self.places, get=lambda: self.fail("сеть не нужна"))
        self.assertTrue(outcome["error"])
        self.assertEqual(self.read(), OLD_TIME)

    def test_site_unreachable_changes_nothing(self):
        self.night(10, NEW)

        def down():
            raise OSError("нет сети")

        self.assertIn("не удалось открыть", news_root.mark(self.places, get=down)["error"])
        self.assertEqual(self.read(), OLD_TIME)


class Run(unittest.TestCase):
    def test_reply_is_parsed(self):
        calls = []

        def runner(*cmd, timeout=0):
            calls.append(cmd)
            return 0, '{"marked": [["X", "u"]], "error": ""}\n', ""

        self.assertEqual(update.news_run(runner), {"marked": [["X", "u"]], "error": ""})
        self.assertEqual(calls, [("pkexec", "/usr/lib/system-sweep/news-root")])

    def test_timeout_is_reported(self):
        def runner(*cmd, timeout=0):
            raise subprocess.TimeoutExpired(cmd, timeout)

        self.assertIn("TimeoutExpired", update.news_run(runner)["error"])

    def test_cancelled_password(self):
        outcome = update.news_run(lambda *cmd, timeout=0: (126, "", ""))
        self.assertIn("запрос пароля отменён", outcome["error"])

    def test_policy_always_asks_password(self):
        policy = (ROOT / "packaging" / "org.albert.SystemSweep.update.policy").read_text()
        action = policy.split(f'<action id="{update.NEWS_ACTION}">')[1].split("</action>")[0]
        self.assertIn("<allow_active>auth_admin</allow_active>", action)
        self.assertIn(f">{update.NEWS_TOOL}</annotate>", action)
        self.assertNotIn(update.NEWS_ACTION, update.rule_text("user"))


if __name__ == "__main__":
    unittest.main()
