import io
import json
import tempfile
import unittest
import unittest.mock
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from sweep import __main__ as cli
from sweep import autoinstall, nightly, update, update_root


class Root:
    """Выдуманные команды для root-части."""

    def __init__(self, **answers):
        self.answers = {"pgrep": (1, "", ""), "pacman -Qdtq": (0, "libxml2-legacy\n", ""),
                        "pacman -Rns": (0, "", ""), "flatpak update": (0, "Updating app/x\n", ""),
                        "flatpak uninstall": (0, "", ""),
                        "paccache -rk2": (0, "==> finished (disk space saved: 10.0 MiB)\n", ""),
                        "paccache -ruk0": (0, "", ""), **answers}
        self.calls = []

    def __call__(self, *cmd, timeout=0):
        self.calls.append(cmd)
        key = " ".join(cmd[:2]) if cmd[0] in ("pacman", "flatpak", "paccache") else cmd[0]
        return self.answers[key]


def places():
    tmp = Path(tempfile.mkdtemp())
    return nightly.Places(mirrorlist=tmp / "mirrorlist", state=tmp / "state", lock=tmp / "db.lck")


class RootPart(unittest.TestCase):
    def go(self, done=None, runner=None):
        runner = runner or Root()
        events, seen = [], []

        def install(setting, runner, button=False):
            seen.append(button)
            return done or autoinstall.Install(installed=["linux", "clang"], reboot=["linux"])

        summary = update_root.update(autoinstall.Setting(), runner,
                                     send=lambda step, event, **data: events.append((step, event)),
                                     have=lambda name: "/usr/bin/" + name, install=install,
                                     places=places())
        return summary, runner, events, seen

    def test_full_pass(self):
        summary, runner, events, seen = self.go()
        self.assertEqual(seen, [True])  # проверки кнопки, не ночные
        self.assertEqual(summary["installed"], ["linux", "clang"])
        self.assertEqual(summary["orphans"], ["libxml2-legacy"])
        self.assertIn(("pacman", "-Rns", "--noconfirm", "--", "libxml2-legacy"), runner.calls)
        self.assertEqual(summary["flatpak"], 1)
        self.assertEqual(summary["freed"], 10 * 1024**2)
        self.assertIn(("paccache", "-rk2"), runner.calls)  # текущая и одна прошлая версия
        self.assertEqual(summary["errors"], {})
        self.assertIn(("cache", "done"), events)

    def test_stop_leaves_orphans_and_cache(self):
        summary, runner, events, _ = self.go(done=autoinstall.Install(skipped="нужно ваше решение: конфликт"))
        self.assertIn("конфликт", summary["skipped"])
        self.assertEqual([cmd for cmd in runner.calls if cmd[0] != "pgrep"], [])
        self.assertIn(("pacman", "stop"), events)

    def test_failed_pacman_leaves_cache(self):
        summary, runner, _, _ = self.go(done=autoinstall.Install(error="error: boom"))
        self.assertEqual(summary["error"], "error: boom")
        self.assertFalse(any(cmd[0] == "paccache" for cmd in runner.calls))

    def test_no_orphans(self):
        summary, runner, _, _ = self.go(runner=Root(**{"pacman -Qdtq": (1, "", "")}))
        self.assertEqual(summary["orphans"], [])
        self.assertFalse(any(cmd[:2] == ("pacman", "-Rns") for cmd in runner.calls))

    def test_one_step_failing_keeps_others(self):
        summary, runner, _, _ = self.go(runner=Root(**{"flatpak update": (1, "", "нет сети\n")}))
        self.assertEqual(summary["errors"], {"flatpak": "нет сети"})
        self.assertIn(("paccache", "-rk2"), runner.calls)

    def test_busy_pacman_stops(self):
        summary, runner, _, seen = self.go(runner=Root(pgrep=(0, "123\n", "")))
        self.assertIn("уже идёт", summary["skipped"])
        self.assertEqual(seen, [])


class Popen:
    """Как subprocess.Popen для pkexec: заранее заданные строки и код."""

    def __init__(self, lines, code):
        self.lines, self.returncode = lines, code
        self.cmd = None

    def __call__(self, cmd, **kwargs):
        self.cmd = cmd
        self.stdout = iter(line.encode() + b"\n" for line in self.lines)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class UserPart(unittest.TestCase):
    def test_root_run_reads_events_and_summary(self):
        lines = [json.dumps({"step": "pacman", "event": "begin", "text": "Проверяю…"}),
                 "мусор от pkexec",
                 json.dumps({"step": "summary", "event": "end", "installed": ["a"], "errors": {}})]
        popen = Popen(lines, 0)
        events = []
        summary = update.root_run(events.append, popen, Path("/usr/lib/system-sweep/update-root"))
        self.assertEqual(popen.cmd, ["pkexec", "/usr/lib/system-sweep/update-root"])
        self.assertEqual([event["text"] for event in events], ["Проверяю…"])
        self.assertEqual(summary["installed"], ["a"])

    def test_root_run_cancelled_password(self):
        summary = update.root_run(lambda event: None, Popen([], 126), Path("/x"))
        self.assertIn("запрос пароля отменён", summary["error"])

    def test_text(self):
        message = update.text({"installed": ["linux", "a"], "orphans": ["libxml2-legacy"],
                               "reboot": ["linux"], "pacnew": ["/etc/x.pacnew"], "errors": {},
                               "answered": ["Replace a with b? [Y/n]"]}, "", aur=2)
        first = message.splitlines()[0]
        self.assertEqual(first, "Система обновлена: пакетов 2")
        for part in ("libxml2-legacy", "Перезагрузитесь", "/etc/x.pacnew", "AUR: обновлений 2",
                     "ответ по умолчанию"):
            self.assertIn(part, message)
        self.assertIn("--news-read", update.text({"skipped": "на archlinux.org новость: X",
                                                  "news": [["X", "u"]]}))
        self.assertEqual(update.text({"installed": []}), "Система уже свежая")

    def test_user_flatpak(self):
        calls = []

        def runner(*cmd, timeout=0):
            calls.append(cmd)
            return 0, "", ""

        self.assertEqual(update.user_flatpak(runner, have=lambda name: True), "")
        self.assertEqual([cmd[1] for cmd in calls], ["update", "uninstall"])
        self.assertTrue(all("--user" in cmd for cmd in calls))
        self.assertEqual(update.user_flatpak(runner, have=lambda name: False), "")

    def test_rule_only_for_one_user_and_one_program(self):
        text = update.rule_text("albert")
        self.assertIn('subject.user == "albert"', text)
        self.assertIn('action.id == "org.albert.systemsweep.update"', text)
        for bad in ("", "root;x", 'a"b', "Albert"):
            with self.assertRaises(ValueError):
                update.rule_text(bad)

    def test_policy_matches_tool(self):
        policy = (Path(__file__).resolve().parent.parent / "packaging"
                  / "org.albert.SystemSweep.update.policy").read_text()
        self.assertIn(f'<action id="{update.ACTION}">', policy)
        self.assertIn(f">{update.ROOT_TOOL}</annotate>", policy)
        self.assertIn("<allow_active>auth_admin_keep</allow_active>", policy)


class Commands(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.rule, self.mark = tmp / "rules.d" / "50.rules", tmp / "state" / "one-click"

    def one_click(self, root=True, user="albert", **flags):
        args = Namespace(**{"on": False, "off": False, **flags})
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.one_click_cmd(args, self.rule, self.mark, is_root=lambda: root, user=user)
        return code, out.getvalue() + err.getvalue()

    def test_on_off_status(self):
        self.assertIn("спрашивает пароль", self.one_click()[1])
        self.assertEqual(self.one_click(root=False, on=True)[0], 1)
        self.assertFalse(self.rule.exists())
        self.assertEqual(self.one_click(on=True)[0], 0)
        self.assertIn("albert", self.rule.read_text())
        self.assertEqual(self.rule.stat().st_mode & 0o777, 0o644)
        self.assertIn("без пароля для albert", self.one_click()[1])
        self.one_click(off=True)
        self.assertFalse(self.rule.exists() or self.mark.exists())

    def test_on_without_sudo_user(self):
        code, text = self.one_click(on=True, user="")
        self.assertEqual(code, 1)
        self.assertFalse(self.rule.exists())

    def test_update_runs_aur_in_same_terminal(self):
        ran = []
        with redirect_stdout(io.StringIO()), \
                unittest.mock.patch.object(update, "available", return_value=True):
            code = cli.update_cmd(Namespace(), root_run=lambda show: {"installed": ["a"], "errors": {}},
                                  flatpak=lambda: "", aur=lambda: 3, call=lambda cmd, shell: ran.append(cmd))
        self.assertEqual(code, 0)
        self.assertEqual(ran, [update.AUR])


if __name__ == "__main__":
    unittest.main()
