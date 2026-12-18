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
                         [health.YAY, "flatpak update", "flatpak uninstall --unused", health.ORPHANS])

    def test_steps_without_yay_and_flatpak(self):
        self.assertEqual(health.update_steps(nothing), ["sudo pacman -Syu", health.ORPHANS])

    def test_yay_does_not_stop_on_sudo_timeout_or_menus(self):
        for flag in ("--sudoloop", "--answerclean None", "--answerdiff None"):
            self.assertIn(flag, health.YAY)
        self.assertNotIn("--noconfirm", health.YAY)  # «Приступить?» остаётся за человеком

    def test_orphans_are_asked_by_pacman_and_skipped_when_none(self):
        self.assertIn("pacman -Qdtq", health.ORPHANS)
        self.assertIn("sudo pacman -Rns", health.ORPHANS)
        self.assertNotIn("--noconfirm", health.ORPHANS)

    def test_ghostty_is_preferred(self):
        command = health.terminal_command(everything)
        self.assertEqual(command[:4], ["ghostty", "-e", "bash", "-c"])
        self.assertIn(health.YAY + "; flatpak update; flatpak uninstall --unused", command[4])
        self.assertIn("read -r -p", command[4])  # окно ждёт, чтобы был виден итог

    def test_other_terminal_when_no_ghostty(self):
        command = health.terminal_command(lambda name: None if name == "ghostty" else name)
        self.assertEqual(command[:2], ["kgx", "--"])

    def test_no_terminal(self):
        self.assertIsNone(health.terminal_command(nothing))


class FlatpakAuto(unittest.TestCase):
    def runner(self, pending, update=(0, "Updating...\nChanges complete.\n", "")):
        calls = []

        def run(*cmd, timeout=0):
            calls.append(cmd)
            if cmd[:2] == ("flatpak", "remote-ls"):
                return 0, "".join(f"app.{n}\n" for n in range(pending)), ""
            if cmd[:2] == ("flatpak", "update"):
                return update
            raise AssertionError(f"неожиданная команда: {cmd}")
        return run, calls

    def test_updates_only_flatpak_without_questions(self):
        run, calls = self.runner(2)
        self.assertEqual(health.flatpak_auto_update(run, everything), 2)
        self.assertEqual(calls[-1], ("flatpak", "update", "-y", "--noninteractive"))
        self.assertFalse(any("uninstall" in cmd for cmd in calls))
        self.assertFalse(any(cmd[0] in ("yay", "pacman", "sudo") for cmd in calls))

    def test_nothing_pending_runs_no_update(self):
        run, calls = self.runner(0)
        self.assertEqual(health.flatpak_auto_update(run, everything), 0)
        self.assertEqual(len(calls), 1)

    def test_no_flatpak_runs_nothing(self):
        run, calls = self.runner(3)
        self.assertEqual(health.flatpak_auto_update(run, nothing), 0)
        self.assertEqual(calls, [])

    def test_failure_is_reported(self):
        run, _ = self.runner(1, update=(1, "", "error: Unable to connect\n"))
        with self.assertRaisesRegex(RuntimeError, "Unable to connect"):
            health.flatpak_auto_update(run, everything)

    def test_log_event_written_and_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(home=Path(tmp))
            health.log_event(paths, event="flatpak_update", updated=2)
            entry = json.loads(paths.log.read_text().splitlines()[-1])
            self.assertEqual((entry["event"], entry["updated"]), ("flatpak_update", 2))
            paths.log.unlink()
            paths.log.mkdir()  # запись невозможна: тихо пропускаем
            health.log_event(paths, event="flatpak_update", updated=1)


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

    def test_flatpak_auto_off_by_default_then_daily(self):
        self.assertFalse(schedule.flatpak_auto_due(self.paths, 10 * DAY))
        schedule.set_flatpak_auto(self.paths, True)
        self.assertTrue(schedule.flatpak_auto_due(self.paths, 10 * DAY))
        schedule.save(self.paths, flatpak_updated=10 * DAY)
        self.assertFalse(schedule.flatpak_auto_due(self.paths, 10 * DAY + 3600))
        self.assertTrue(schedule.flatpak_auto_due(self.paths, 11 * DAY))
        schedule.set_flatpak_auto(self.paths, False)
        self.assertFalse(schedule.flatpak_auto_due(self.paths, 30 * DAY))

    def test_flatpak_auto_garbage_is_off(self):
        schedule.save(self.paths, flatpak_auto="yes")
        self.assertFalse(schedule.flatpak_auto_enabled(self.paths))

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
