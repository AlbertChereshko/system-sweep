import io
import json
import os
import tempfile
import time
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from sweep import __main__ as cli
from sweep import nightly, tune

DAY = 24 * 3600
MIRRORS = "".join(f"Server = https://m{i}.example/$repo/os/$arch\n" for i in range(10))


class Fake:
    """Выдуманные ответы команд; настоящие команды не запускаются."""

    def __init__(self, places, **answers):
        self.places = places
        self.answers = {
            "busctl": (0, "u 4\n", ""),          # 4: точно не лимитная
            "pgrep": (1, "", ""),
            "reflector": (0, MIRRORS, ""),
            "checkupdates": (0, "clang 23.1.7-2 -> 23.1.7-3\nllvm 23.1.7-2 -> 23.1.7-3\n", ""),
            "paccache -rk2": (0, "==> finished: 4 packages removed (disk space saved: 300.5 MiB)\n", ""),
            "paccache -ruk0": (0, "==> no candidate packages found for pruning\n", ""),
            "journalctl": (0, "", "Vacuuming done, freed 120.0M of archived journals from /var/log/journal.\n"),
            **answers,
        }
        self.calls = []

    def __call__(self, *cmd, timeout=0):
        self.calls.append(cmd)
        key = " ".join(cmd[:2]) if cmd[0] == "paccache" else cmd[0]
        code, out, err = self.answers[key]
        if cmd[0] == "reflector" and code == 0:
            Path(cmd[cmd.index("--save") + 1]).write_text(out)
            out = ""
        return code, out, err

    def ran(self, name):
        return [cmd for cmd in self.calls if cmd[0] == name]


def everything(name):
    return f"/usr/bin/{name}"


class Night(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.places = nightly.Places(mirrorlist=tmp / "mirrorlist", state=tmp / "state",
                                     lock=tmp / "db.lck")
        self.places.mirrorlist.write_text("Server = https://old.example/$repo/os/$arch\n")
        old = time.time() - 10 * DAY
        os.utime(self.places.mirrorlist, (old, old))

    def night(self, have=everything, **answers):
        fake = Fake(self.places, **answers)
        return nightly.night(self.places, fake, have), fake

    def test_full_night(self):
        result, fake = self.night()
        self.assertEqual((result.mirrors, result.downloaded), ("updated", 2))
        self.assertEqual(result.freed, int(300.5 * 1024**2) + 120 * 1024**2)
        self.assertEqual(result.errors, {})
        self.assertEqual(self.places.mirrorlist.read_text(), MIRRORS)
        self.assertIn("old.example", self.places.backup.read_text())  # старый список сохранён

    def test_never_installs_or_removes_packages(self):
        _, fake = self.night()
        for cmd in fake.calls:
            self.assertNotIn(cmd[0], ("pacman", "yay", "sudo"))
        self.assertEqual(fake.ran("checkupdates"), [("checkupdates", "-d")])

    def test_nearby_https_mirrors(self):
        _, fake = self.night()
        cmd = fake.ran("reflector")[0]
        self.assertEqual(cmd[cmd.index("--country") + 1], nightly.COUNTRIES)
        self.assertIn("Croatia", nightly.COUNTRIES)
        self.assertEqual(cmd[cmd.index("--protocol") + 1], "https")

    def test_fresh_mirrors_are_not_touched(self):
        os.utime(self.places.mirrorlist, None)
        result, fake = self.night()
        self.assertEqual(result.mirrors, "fresh")
        self.assertEqual(fake.ran("reflector"), [])

    def test_bad_reflector_keeps_old_mirrors(self):
        result, _ = self.night(reflector=(0, "Server = https://one.example\n", ""))
        self.assertEqual(result.mirrors, "kept")
        self.assertIn("mirrors", result.errors)
        self.assertIn("old.example", self.places.mirrorlist.read_text())
        self.assertFalse(list(self.places.mirrorlist.parent.glob("*.new")))
        self.assertEqual(result.downloaded, 2)  # остальное всё равно сделано

    def test_no_reflector(self):
        result, fake = self.night(have=lambda name: None)
        self.assertEqual(result.mirrors, "no-reflector")
        self.assertEqual(fake.ran("reflector"), [])

    def test_no_updates(self):
        result, _ = self.night(checkupdates=(2, "", ""))
        self.assertEqual(result.downloaded, 0)
        self.assertTrue(result.ok)

    def test_download_failure_is_reported(self):
        result, _ = self.night(checkupdates=(1, "", "==> ERROR: Cannot fetch updates"))
        self.assertFalse(result.ok)
        self.assertIn("Cannot fetch", result.errors["download"])
        self.assertGreater(result.freed, 0)

    def test_metered_network_skips_everything(self):
        result, fake = self.night(busctl=(0, "u 1\n", ""))
        self.assertEqual(result.skipped, "лимитный трафик")
        self.assertEqual([cmd[0] for cmd in fake.calls], ["busctl"])

    def test_running_install_skips_everything(self):
        self.places.lock.touch()
        result, fake = self.night()
        self.assertTrue(result.skipped)
        self.assertEqual(fake.ran("checkupdates"), [])

    def test_save_and_load(self):
        result, _ = self.night()
        nightly.save(result, self.places)
        loaded = nightly.load(self.places.result)
        self.assertEqual((loaded.downloaded, loaded.freed), (result.downloaded, result.freed))
        self.assertEqual(oct(self.places.result.stat().st_mode & 0o777), "0o644")
        self.assertEqual(len(self.places.log.read_text().splitlines()), 1)

    def test_load_garbage(self):
        self.places.state.mkdir()
        self.places.result.write_text("{не json")
        self.assertIsNone(nightly.load(self.places.result))
        self.assertIsNone(nightly.load(self.places.state / "нет.json"))

    def test_text(self):
        result, _ = self.night()
        line = nightly.text(result)
        self.assertIn("скачано обновлений: 2", line)
        self.assertIn("«Обновить…»", line)
        self.assertIn("зеркала обновлены", line)
        bad = nightly.Night(errors={"download": "x"})
        self.assertIn("Не получилось: скачивание", nightly.text(bad))
        self.assertIn("лимитный", nightly.text(nightly.Night(skipped="лимитный трафик")))


class Cli(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.places = nightly.Places(mirrorlist=tmp / "mirrorlist", state=tmp / "state",
                                     lock=tmp / "db.lck")

    def call(self, status=False, uid=0, result=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(os, "geteuid", return_value=uid):
            code = cli.nightly_cmd(Namespace(status=status), run_night=lambda places: result,
                                   places=self.places)
        return code, out.getvalue(), err.getvalue()

    def test_needs_root(self):
        code, _, err = self.call(uid=1000, result=nightly.Night())
        self.assertEqual(code, 1)
        self.assertIn("root", err)
        self.assertFalse(self.places.result.exists())

    def test_runs_and_saves(self):
        code, out, _ = self.call(result=nightly.Night(time=5, downloaded=3))
        self.assertEqual(code, 0)
        self.assertIn("скачано обновлений: 3", out)
        self.assertEqual(json.loads(self.places.result.read_text())["downloaded"], 3)

    def test_failed_download_asks_for_retry(self):
        code, _, _ = self.call(result=nightly.Night(errors={"download": "нет сети"}))
        self.assertEqual(code, 1)  # служба повторит через 15 минут

    def test_status_without_root(self):
        code, out, _ = self.call(status=True, uid=1000)
        self.assertEqual(code, 0)
        self.assertIn("ещё не запускалось", out)


CONF = """[options]
HoldPkg     = pacman glibc
#Color
#ParallelDownloads = 5

[core]
Include = /etc/pacman.d/mirrorlist
"""


class Tune(unittest.TestCase):
    def test_uncomments_and_adds(self):
        new, changes = tune.tune(CONF)
        self.assertEqual(len(changes), 2)
        self.assertIn("\nParallelDownloads = 5\n", new)
        options = new.split("[core]")[0]
        self.assertIn("\nDisableDownloadTimeout\n", options)
        self.assertTrue(new.endswith("[core]\nInclude = /etc/pacman.d/mirrorlist\n"))

    def test_second_run_changes_nothing(self):
        new, _ = tune.tune(CONF)
        self.assertEqual(tune.tune(new), (new, []))

    def test_keeps_own_parallel_value(self):
        new, changes = tune.tune(CONF.replace("#ParallelDownloads = 5", "ParallelDownloads = 10"))
        self.assertIn("ParallelDownloads = 10", new)
        self.assertNotIn("ParallelDownloads = 5", new)
        self.assertEqual(len(changes), 1)

    def test_repo_sections_are_not_touched(self):
        conf = CONF + "\n[extra]\n#DisableDownloadTimeout\n"
        new, _ = tune.tune(conf)
        self.assertTrue(new.endswith("[extra]\n#DisableDownloadTimeout\n"))

    def test_no_options_section(self):
        with self.assertRaises(ValueError):
            tune.tune("[core]\n")

    def test_apply_asks_and_backs_up(self):
        path = Path(tempfile.mkdtemp()) / "pacman.conf"
        path.write_text(CONF)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(tune.apply(path, confirm=lambda _: "нет"), 1)
            self.assertEqual(path.read_text(), CONF)
            self.assertEqual(tune.apply(path, confirm=lambda _: "да"), 0)
        self.assertIn("DisableDownloadTimeout", path.read_text())
        self.assertEqual(path.with_name("pacman.conf.system-sweep.bak").read_text(), CONF)


if __name__ == "__main__":
    unittest.main()
