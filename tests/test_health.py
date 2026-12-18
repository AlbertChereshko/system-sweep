import io
import json
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path

from sweep import __main__ as cli
from sweep import health, schedule
from sweep.scanner import Paths

DAY = 24 * 3600


def everything(name):
    return f"/usr/bin/{name}"


def nothing(name):
    return None


class Fake:
    """Выдуманные ответы команд; настоящие команды не запускаются."""

    def __init__(self, **answers):
        self.answers = {
            "checkupdates": (0, "linux 7.3.6.arch1-2 -> 7.3.9.arch1-1\nmesa 1 -> 2\n", ""),
            "yay": (0, "anki 1 -> 2\n", ""),
            "flatpak": (0, "org.telegram.desktop\n", ""),
            "systemctl": (0, "", ""),
            "systemctl --user": (0, "", ""),
            **answers,
        }
        self.calls = []

    def __call__(self, *cmd, timeout=0):
        self.calls.append(cmd)
        key = "systemctl --user" if cmd[:2] == ("systemctl", "--user") else cmd[0]
        if key not in self.answers:
            raise AssertionError(f"неожиданная команда: {cmd}")
        return self.answers[key]


class Check(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.modules = Path(tmp.name)
        (self.modules / "7.3.9-arch1-1").mkdir()

    def check(self, runner, have=everything, release="7.3.9-arch1-1"):
        return health.check(runner, have, release, self.modules)

    def test_counts_every_source(self):
        state = self.check(Fake())
        self.assertEqual((state.pacman, state.aur, state.flatpak, state.updates), (2, 1, 1, 4))
        self.assertFalse(state.reboot)
        self.assertEqual(state.errors, {})

    def test_only_reads(self):
        runner = Fake()
        self.check(runner)
        for cmd in runner.calls:
            self.assertNotIn("-Syu", cmd)
            self.assertNotIn("update", cmd[:2])
            self.assertNotIn("uninstall", cmd)

    def test_no_updates_codes(self):
        # checkupdates отвечает 2, yay 1 без вывода: обновлять нечего, это не ошибка.
        state = self.check(Fake(checkupdates=(2, "", ""), yay=(1, "", ""), flatpak=(0, "", "")))
        self.assertEqual(state.updates, 0)
        self.assertEqual(state.errors, {})
        self.assertEqual(health.summary(state), "Обновлять нечего")

    def test_flatpak_header_is_not_an_update(self):
        state = self.check(Fake(flatpak=(0, "Application ID\norg.gimp.GIMP\n", "")))
        self.assertEqual(state.flatpak, 1)

    def test_one_failing_source_does_not_hide_others(self):
        state = self.check(Fake(checkupdates=(1, "", "==> ERROR: Cannot fetch updates")))
        self.assertEqual(state.pacman, 0)
        self.assertEqual(state.aur, 1)
        self.assertIn("Cannot fetch", state.errors["репозитории"])
        self.assertIn("Не проверено (репозитории)", health.report(state))

    def test_missing_tools_are_skipped(self):
        state = self.check(Fake(), have=nothing)
        self.assertEqual(state.updates, 0)
        self.assertIn("pacman-contrib", state.errors["репозитории"])
        self.assertNotIn("AUR", state.errors)
        self.assertNotIn("flatpak", state.errors)

    def test_reboot_when_running_kernel_modules_are_gone(self):
        state = self.check(Fake(), release="7.3.6-arch1-2")
        self.assertTrue(state.reboot)
        self.assertIn("7.3.6-arch1-2", health.report(state))
        self.assertIn("нужна перезагрузка", health.summary(state))

    def test_no_modules_folder_means_no_verdict(self):
        self.assertFalse(health.reboot_needed("7.3.6-arch1-2", self.modules / "none"))

    def test_failed_units_system_and_user(self):
        state = self.check(Fake(**{
            "systemctl": (0, "reflector.service loaded failed failed Refresh mirrors\n", ""),
            "systemctl --user": (0, "foo.service loaded failed failed Foo\n", "")}))
        self.assertEqual(state.failed, ["reflector.service", "foo.service"])
        self.assertTrue(state.attention)
        self.assertIn("Упали службы: reflector.service, foo.service", health.report(state))

    def test_systemctl_error_is_reported(self):
        state = self.check(Fake(systemctl=(1, "", "Failed to connect to bus")))
        self.assertEqual(state.failed, [])
        self.assertIn("bus", state.errors["службы"])

    def test_summary(self):
        state = health.Health(pacman=3, reboot=True, failed=["a.service"])
        self.assertEqual(health.summary(state),
                         "Обновлений: 3, нужна перезагрузка, упавших служб: 1")
        self.assertEqual(health.summary(health.Health(reboot=True)), "Нужна перезагрузка")


class UpdateCommand(unittest.TestCase):
    def test_steps_with_yay_and_flatpak(self):
        self.assertEqual(health.update_steps(everything),
                         ["yay", "flatpak update", "flatpak uninstall --unused"])

    def test_steps_without_yay_and_flatpak(self):
        self.assertEqual(health.update_steps(nothing), ["sudo pacman -Syu"])

    def test_ghostty_is_preferred(self):
        command = health.terminal_command(everything)
        self.assertEqual(command[:4], ["ghostty", "-e", "bash", "-c"])
        self.assertIn("yay; flatpak update; flatpak uninstall --unused", command[4])
        self.assertIn("read -r -p", command[4])  # окно ждёт, чтобы был виден итог

    def test_other_terminal_when_no_ghostty(self):
        command = health.terminal_command(lambda name: None if name == "ghostty" else name)
        self.assertEqual(command[:2], ["kgx", "--"])

    def test_no_terminal(self):
        self.assertIsNone(health.terminal_command(nothing))


class Reminder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = Paths(home=Path(tmp.name))

    def test_nothing_to_say_is_not_due(self):
        self.assertFalse(schedule.health_remind_due(self.paths, health.Health(), 1000))

    def test_updates_alone_once_a_week(self):
        state = health.Health(pacman=5)
        self.assertTrue(schedule.health_remind_due(self.paths, state, 10 * DAY))
        schedule.save(self.paths, health_reminded=10 * DAY)
        self.assertFalse(schedule.health_remind_due(self.paths, state, 12 * DAY))
        self.assertTrue(schedule.health_remind_due(self.paths, state, 17 * DAY))

    def test_reboot_daily(self):
        state = health.Health(reboot=True)
        schedule.save(self.paths, health_reminded=10 * DAY)
        self.assertFalse(schedule.health_remind_due(self.paths, state, 10 * DAY + 3600))
        self.assertTrue(schedule.health_remind_due(self.paths, state, 11 * DAY))


class Cli(unittest.TestCase):
    def call(self, as_json, state):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.health_cmd(Namespace(as_json=as_json), check=lambda: state)
        return code, out.getvalue()

    def test_json(self):
        code, text = self.call(True, health.Health(pacman=2, reboot=True, running="7.3.6"))
        data = json.loads(text)
        self.assertEqual((code, data["updates"], data["reboot"]), (0, 2, True))

    def test_text(self):
        code, text = self.call(False, health.Health(aur=1))
        self.assertEqual(code, 0)
        self.assertIn("Ждут обновления: 1 (AUR 1)", text)
        self.assertIn("Обновить в терминале:", text)


if __name__ == "__main__":
    unittest.main()
