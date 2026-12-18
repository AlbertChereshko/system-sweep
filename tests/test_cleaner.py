import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

from sweep import cleaner, root_helper
from sweep.__main__ import ask, clean, parser, printable

from .test_scanner import Base, blocks


def yes(steps):
    return True


def forbidden(*args, **kwargs):
    raise AssertionError(f"это не должно запускаться: {args[:3]}")


def helper_in_process(args, on_line):
    """Вместо pkexec: тот же root_helper, но в тесте и с подменёнными путями."""
    out = io.StringIO()
    with redirect_stdout(out):
        code = root_helper.main(args)
    for line in out.getvalue().splitlines():
        on_line(line)
    return code


class CleanBase(Base):
    def setUp(self):
        super().setUp()
        self.paths.home.mkdir()
        # Ни один тест не может дотянуться до настоящих команд и папок root.
        for name, value in (("COREDUMP", str(self.paths.coredump)),
                            ("run_command", forbidden)):
            patcher = mock.patch.object(root_helper, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def plan(self, *keys, runner=forbidden, mounts=list):
        return cleaner.build_plan(keys, self.paths, runner, mounts)

    def full_disk(self, writes):
        """Журнал, который перестаёт писаться после writes записей."""
        journal = mock.MagicMock()
        journal.write.side_effect = [None] * writes + [OSError("нет места")] * 9
        journal.close.side_effect = OSError("нет места")
        return mock.patch.object(cleaner, "open", create=True, return_value=journal)

    def run_plan(self, steps, confirm=yes, elevated=forbidden, mounts=list):
        return cleaner.execute(steps, self.paths, confirm, elevated, mounts)

    def entries(self):
        return [json.loads(line) for line in self.paths.log.read_text().splitlines()]


class UserFolders(CleanBase):
    def test_plan_deletes_nothing(self):
        cached = self.write("home/.cache/yay/pkg/file")
        steps, _ = self.plan("yay")
        self.assertEqual([p.name for p in steps[0].targets], ["pkg"])
        self.assertTrue(cached.exists())

    def test_no_confirmation_no_deletion(self):
        cached = self.write("home/.cache/yay/pkg/file")
        steps, _ = self.plan("yay")
        for answer in (False, None, "да", 1):
            self.assertIsNone(self.run_plan(steps, confirm=lambda s, a=answer: a))
        self.assertTrue(cached.exists())
        self.assertFalse(self.paths.log.exists())

    def test_deletes_content_keeps_folder_and_logs(self):
        cached = self.write("home/.cache/yay/pkg/file")
        other = self.write("home/.cache/other/file")
        steps, _ = self.plan("yay")
        result = self.run_plan(steps)[0]
        self.assertFalse(cached.parent.exists())
        self.assertTrue((self.paths.home / ".cache/yay").is_dir())
        self.assertTrue(other.exists())
        self.assertEqual(result.errors, [])
        self.assertEqual(result.freed, steps[0].size)
        self.assertEqual([e["event"] for e in self.entries()], ["start", "intent", "done"])

    def test_yay_vcs_database_is_kept(self):
        base = self.write("home/.cache/yay/vcs.json")
        self.write("home/.cache/yay/pkg")
        steps, _ = self.plan("yay")
        self.run_plan(steps)
        self.assertTrue(base.exists())

    def test_new_files_after_plan_survive(self):
        self.write("home/.cache/yay/old")
        steps, _ = self.plan("yay")
        new = self.write("home/.cache/yay/new")
        self.run_plan(steps)
        self.assertTrue(new.exists())

    def test_changed_after_plan_is_kept(self):
        replaced = self.write("home/.local/share/Trash/files/a")
        grown = self.write("home/.local/share/Trash/files/b/old").parent
        steps, _ = self.plan("trash")
        replaced.unlink()
        important = self.write("home/.local/share/Trash/files/a/important")
        added = self.write("home/.local/share/Trash/files/b/new")
        result = self.run_plan(steps)[0]
        self.assertTrue(important.exists() and added.exists() and grown.exists())
        self.assertEqual((result.errors, len(result.skipped), result.freed), ([], 2, 0))
        self.assertIn("повторите", result.skipped[0])
        self.assertEqual([e["event"] for e in self.entries()],
                         ["start", "intent", "kept", "intent", "kept"])

    def test_symlink_inside_is_removed_not_followed(self):
        precious = self.write("precious/file")
        self.write("home/.cache/yay/pkg/file")
        (self.paths.home / ".cache/yay/link").symlink_to(precious.parent)
        (self.paths.home / ".cache/yay/pkg/deep").symlink_to(precious.parent)
        steps, _ = self.plan("yay")
        self.run_plan(steps)
        self.assertTrue(precious.exists())
        self.assertEqual(list((self.paths.home / ".cache/yay").iterdir()), [])

    def test_symlinked_folder_is_refused(self):
        precious = self.write("precious/file")
        (self.paths.home / ".cache").mkdir()
        (self.paths.home / ".cache/yay").symlink_to(precious.parent)
        steps, skipped = self.plan("yay")
        self.assertEqual(steps, [])
        self.assertIn("по ссылке", skipped[0][1])

    def test_folder_swapped_for_link_after_plan(self):
        self.write("home/.cache/yay/file")
        precious = self.write("precious/file")
        steps, _ = self.plan("yay")
        folder = self.paths.home / ".cache/yay"
        folder.rename(self.root / "moved")
        folder.symlink_to(precious.parent)
        result = self.run_plan(steps)[0]
        self.assertTrue(precious.exists())
        self.assertTrue(result.errors)

    def test_foreign_target_is_refused(self):
        precious = self.write("home/Documents/file")
        self.write("home/.cache/yay/file")
        steps, _ = self.plan("yay")
        folder = steps[0].targets[0].parent
        steps[0].targets = [precious, folder, folder / "..", precious.parent]
        result = self.run_plan(steps)[0]
        self.assertEqual(len(result.errors), 4)
        self.assertTrue(precious.exists())
        self.assertTrue((folder / "file").exists())

    def test_mounts_inside_on_and_above_folder(self):
        inner = self.write("home/.cache/yay/pkg/disk/file")
        home = self.paths.home.resolve()
        for point in (inner.parent.resolve(), home / ".cache/yay", home / ".cache"):
            steps, _ = self.plan("yay")
            result = self.run_plan(steps, mounts=lambda p=point: [str(p)])[0]
            self.assertTrue(inner.exists(), point)
            self.assertTrue(result.errors, point)
        steps, _ = self.plan("yay")
        self.assertEqual(self.run_plan(steps, mounts=lambda: ["/", str(home)])[0].errors, [])

    def test_mounted_target_is_left_out_of_plan(self):
        inner = self.write("home/.cache/yay/pkg/disk/file", 1024 * 1024)
        plain = self.write("home/.cache/yay/plain")
        point = str(inner.parent.resolve())
        walked = []
        real = cleaner.walk

        def spy(top, failed):
            walked.append(os.fspath(top))
            return real(top, failed)

        with mock.patch.object(cleaner, "walk", spy):
            steps, skipped = self.plan("yay", mounts=lambda: [point])
        self.assertEqual([p.name for p in steps[0].targets], ["plain"])
        self.assertEqual(steps[0].size, blocks(plain))
        self.assertIn("подключён", skipped[0][1])
        self.assertFalse([top for top in walked if top.endswith("pkg")])

    def test_mountinfo_keeps_unicode_spaces(self):
        line = "1 2 0:1 / /home/x/a\u00a0b\\040c rw - ext4 dev rw\n"
        with mock.patch("builtins.open", mock.mock_open(read_data=line)):
            self.assertEqual(cleaner.mount_points(), ["/home/x/a\u00a0b c"])

    @unittest.skipIf(os.geteuid() == 0, "root игнорирует права")
    def test_read_only_cache_is_removed(self):
        locked = self.write("home/.cache/yay/pkg/mod/file").parent
        locked.chmod(0o500)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o700))
        steps, _ = self.plan("yay")
        self.assertEqual(self.run_plan(steps)[0].errors, [])
        self.assertFalse(locked.exists())

    def test_partial_failure_is_logged_with_real_size(self):
        self.write("home/.cache/yay/pkg/file")
        steps, _ = self.plan("yay")
        with mock.patch.object(cleaner.shutil, "rmtree", side_effect=OSError("занято")):
            result = self.run_plan(steps)[0]
        self.assertEqual((result.freed, result.errors), (0, ["занято"]))
        self.assertEqual(self.entries()[-1]["event"], "failed")

    def test_interrupt_is_logged(self):
        self.write("home/.cache/yay/pkg/file")
        steps, _ = self.plan("yay")
        interrupt = mock.patch.object(cleaner.shutil, "rmtree", side_effect=KeyboardInterrupt)
        with interrupt, self.assertRaises(KeyboardInterrupt):
            self.run_plan(steps)
        self.assertEqual([e["event"] for e in self.entries()], ["start", "intent", "failed"])

    def test_hardlinks_counted_only_when_freed(self):
        shared = self.write("home/.cache/yay/a/f", 1024 * 1024)
        (self.paths.home / ".cache/yay/b").mkdir()
        os.link(shared, self.paths.home / ".cache/yay/b/f")
        outside = self.write("home/.cache/yay/c/g", 1024 * 1024)
        os.link(outside, self.root / "keep")
        expected = blocks(shared) + sum(blocks(self.paths.home / ".cache/yay" / n) for n in "abc")
        steps, _ = self.plan("yay")
        self.assertEqual(steps[0].size, expected)
        self.assertEqual(self.run_plan(steps)[0].freed, expected)

    def test_trash_removes_files_and_info(self):
        file = self.write("home/.local/share/Trash/files/a")
        info = self.write("home/.local/share/Trash/info/a.trashinfo")
        steps, _ = self.plan("trash")
        self.run_plan(steps)
        self.assertFalse(file.exists() or info.exists())

    def test_trash_info_kept_when_file_stays(self):
        file = self.write("home/.local/share/Trash/files/a/disk/f")
        info = self.write("home/.local/share/Trash/info/a.trashinfo")
        steps, _ = self.plan("trash")
        point = str(file.parent.resolve())
        self.run_plan(steps, mounts=lambda: [point])
        self.assertTrue(file.exists() and info.exists())

    def test_view_and_unknown_keys_are_refused(self):
        for key in ("gradle", "android", "huggingface", "/etc"):
            with self.assertRaises(ValueError):
                self.plan(key)

    def test_execute_refuses_forged_plan_before_deleting(self):
        cached = self.write("home/.cache/yay/file")
        gradle = self.write("home/.gradle/x")
        good = self.plan("yay")[0][0]
        for bad in (cleaner.Step("gradle", "g", 0, False, [gradle]),
                    cleaner.Step("yay", "y", 0, True, [gradle]),
                    cleaner.Step("coredump", "c", 0, True, [])):
            with self.assertRaises(ValueError):
                self.run_plan([good, bad])
        self.assertTrue(cached.exists() and gradle.exists())
        with self.assertRaises(RuntimeError):
            cleaner.remove_child("gradle", gradle, self.paths, [], cleaner.stamp(gradle))

    def test_no_log_no_deletion(self):
        cached = self.write("home/.cache/yay/file")
        steps, _ = self.plan("yay")
        self.paths.log.mkdir(parents=True)
        with self.assertRaisesRegex(cleaner.LogError, "ничего не удалено"):
            self.run_plan(steps)
        self.assertTrue(cached.exists())


class Quiet(CleanBase):
    def quiet(self, steps, limit, code=1):
        return cleaner.execute_quiet(steps, self.paths, limit, runner=lambda *a: (code, "", ""),
                                     lock=self.paths.home / "db.lck")

    def test_below_limit_nothing_happens(self):
        cached = self.write("home/.cache/yay/pkg/file", 100)
        steps, _ = self.plan("yay")
        self.assertIsNone(self.quiet(steps, 10**6))
        self.assertTrue(cached.exists())
        self.assertFalse(self.paths.log.exists())

    def test_over_limit_cleans_without_asking_and_logs_source(self):
        cached = self.write("home/.cache/yay/pkg/file", 100)
        steps, _ = self.plan("yay")
        results = self.quiet(steps, 50)
        self.assertGreater(results[0].freed, 0)
        self.assertFalse(cached.exists())
        self.assertEqual(self.entries()[0]["source"], "quiet")

    def test_dev_caches_are_quiet_but_trash_is_not(self):
        dev = cleaner.Step("dev", "Кэши pip, go, npm, миниатюры", 100, False, targets=["/x"])
        trash = cleaner.Step("trash", "Корзина", 100, False, targets=["/y"])
        self.assertEqual(cleaner.quiet_steps([dev, trash], 0), [dev])

    def test_root_steps_are_never_quiet(self):
        root = cleaner.Step("pacman", "Старые пакеты pacman", 10**9, True, targets=["/x"])
        self.assertEqual(cleaner.quiet_steps([root], 0), [])
        self.assertIsNone(self.quiet([root], 0))

    def test_changed_after_scan_is_kept(self):
        cached = self.write("home/.cache/yay/pkg/file", 100)
        steps, _ = self.plan("yay")
        cached.write_bytes(b"changed content")
        os.utime(cached, (1, 1))
        results = self.quiet(steps, 0)
        self.assertTrue(cached.exists())
        self.assertTrue(results[0].skipped)
        self.assertIn("kept", [e["event"] for e in self.entries()])

    def test_running_builder_postpones_and_deletes_nothing(self):
        cached = self.write("home/.cache/yay/pkg/file", 100)
        steps, _ = self.plan("yay")
        for code in (0, 2):  # процесс найден; pgrep не смог проверить
            with self.assertRaises(cleaner.Busy):
                self.quiet(steps, 0, code=code)
        self.assertTrue(cached.exists())
        self.assertFalse(self.paths.log.exists())

    def test_pacman_lock_postpones(self):
        self.write("home/.cache/yay/pkg/file", 100)
        steps, _ = self.plan("yay")
        (self.paths.home / "db.lck").write_text("")
        with self.assertRaises(cleaner.Busy):
            self.quiet(steps, 0)

    def test_missing_pgrep_postpones(self):
        def broken(*cmd):
            raise FileNotFoundError("pgrep")
        self.assertTrue(cleaner.builders_running(broken, self.paths.home / "none"))

    def test_normal_run_has_no_source(self):
        self.write("home/.cache/yay/pkg/file")
        steps, _ = self.plan("yay")
        self.run_plan(steps)
        self.assertNotIn("source", self.entries()[0])


class Root(CleanBase):
    def patch(self, run_command):
        patcher = mock.patch.object(root_helper, "run_command", run_command)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_shown_coredumps_are_deleted(self):
        shown = self.write("core/core.a.zst")
        size = blocks(shown)
        steps, _ = self.plan("coredump")
        new = self.write("core/core.new.zst")
        result = self.run_plan(steps, elevated=helper_in_process)[0]
        self.assertFalse(shown.exists())
        self.assertTrue(new.exists())
        self.assertEqual((result.freed, result.errors), (size, []))

    def test_pacman_deletes_only_shown_and_still_extra(self):
        old, kept, new = (self.write(f"pkg/{n}") for n in ("old", "kept", "new"))
        current = [old, kept]

        def command(*cmd):
            return 0, "\n".join(map(str, current)), ""

        steps, _ = self.plan("pacman", runner=command)
        current[:] = [old, new]  # после показа списка вышло обновление
        self.patch(command)
        result = self.run_plan(steps, elevated=helper_in_process)[0]
        self.assertFalse(old.exists())
        self.assertTrue(kept.exists() and new.exists())
        self.assertIn("больше не лишний", result.skipped[0])

    def test_orphans_rechecked_and_sized_by_removed(self):
        calls = []

        def planned(*cmd):
            if "-Qdtq" in cmd:
                return 0, "a\nb\n", ""
            return 0, "Installed Size  : 2.00 MiB\n", ""

        def as_root(*cmd):
            calls.append(cmd)
            if "-Qdtq" in cmd:
                return 0, "a\n", ""
            if "-Qi" in cmd:
                return 0, "Installed Size  : 10.00 MiB\n", ""
            return 0, "b\n" if "-Qq" in cmd else "", ""

        steps, _ = self.plan("orphans", runner=planned)
        self.patch(as_root)
        result = self.run_plan(steps, elevated=helper_in_process)[0]
        removal = next(c for c in calls if "-Rn" in c)
        self.assertEqual(removal[-2:], ("--", "a"))
        self.assertEqual((result.freed, result.errors), (10 * 1024**2, []))

    def test_orphans_restore_command_logged_before_removal(self):
        self.patch(lambda *cmd: (0, "", ""))
        steps = [cleaner.Step("orphans", "o", 1, True, ["a", "b"])]
        result = self.run_plan(steps, elevated=helper_in_process)[0]
        command = "sudo pacman -S --asdeps a b"
        self.assertEqual(result.restore, command)
        events = [e["event"] for e in self.entries()]
        self.assertLess(events.index("restore"), events.index("root-begin"))
        saved = next(e for e in self.entries() if e["event"] == "restore")
        self.assertEqual((saved["packages"], saved["command"]), (["a", "b"], command))

    def test_other_steps_have_no_restore(self):
        self.patch(lambda *cmd: (0, "journals take up 1.0M in the file system.", ""))
        result = self.run_plan([cleaner.Step("journal", "j", 1, True)],
                               elevated=helper_in_process)[0]
        self.assertEqual(result.restore, "")
        self.assertNotIn("restore", [e["event"] for e in self.entries()])

    def test_journal_freed_is_measured(self):
        sizes = iter(("300.0M", "180.0M"))

        def as_root(*cmd):
            if "--disk-usage" in cmd:
                return 0, f"journals take up {next(sizes)} in the file system.", ""
            return 0, "Vacuuming done", ""

        self.patch(as_root)
        step = cleaner.Step("journal", "j", 1, True)
        result = self.run_plan([step], elevated=helper_in_process)[0]
        self.assertEqual(result.freed, 120 * 1024**2)

    def test_one_password_and_failure_of_one_step(self):
        dump = self.write("core/core.a.zst")
        calls = []

        def elevated(args, on_line):
            calls.append(args)
            return helper_in_process(args, on_line)

        self.patch(lambda *cmd: (2, "", "база занята"))
        steps = [self.plan("coredump")[0][0], cleaner.Step("orphans", "o", 1, True, ["a"])]
        first, second = self.run_plan(steps, elevated=elevated)
        self.assertEqual(calls, [["coredump=core.a.zst", "orphans=a"]])
        self.assertFalse(dump.exists())
        self.assertEqual((first.errors, second.errors), ([], ["база занята"]))

    def test_password_cancelled(self):
        dump = self.write("core/core.a.zst")
        steps, _ = self.plan("coredump")
        result = self.run_plan(steps, elevated=lambda args, on_line: 126)[0]
        self.assertTrue(dump.exists())
        self.assertIn("отменён", result.errors[0])
        self.assertEqual(result.freed, 0)

    def test_missing_pkexec(self):
        self.write("core/core.a.zst")
        steps, _ = self.plan("coredump")

        def elevated(args, on_line):
            raise FileNotFoundError("pkexec")

        result = self.run_plan(steps, elevated=elevated)[0]
        self.assertIn("не удалось запустить pkexec", result.errors[0])

    def test_interrupted_helper_keeps_what_was_removed(self):
        self.write("core/core.a.zst")
        steps, _ = self.plan("coredump")

        def elevated(args, on_line):
            on_line(json.dumps({"key": "coredump", "event": "begin"}))
            on_line(json.dumps({"key": "coredump", "event": "removed",
                                "target": "/x", "freed": 5}))
            on_line("мусор без перевода строки")
            return -9

        result = self.run_plan(steps, elevated=elevated)[0]
        self.assertEqual(result.freed, 5)
        self.assertIn("часть могла быть удалена", result.errors[0])
        self.assertIn("/x", [e.get("target") for e in self.entries()])

    def test_log_written_while_helper_runs(self):
        self.write("core/core.a.zst")
        steps, _ = self.plan("coredump")

        def elevated(args, on_line):
            on_line(json.dumps({"key": "coredump", "event": "begin"}))
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_plan(steps, elevated=elevated)
        self.assertEqual([e["event"] for e in self.entries()], ["start", "intent", "root-begin"])
        self.assertEqual(self.entries()[1]["targets"], ["coredump=core.a.zst"])

    def test_full_disk_is_not_reported_as_pkexec(self):
        self.write("core/core.a.zst")
        steps, _ = self.plan("coredump")
        # start, intent, root-begin записаны, на root-removed место кончилось.
        with self.full_disk(3), self.assertRaisesRegex(cleaner.LogError, "записать журнал") as got:
            self.run_plan(steps, elevated=helper_in_process)
        self.assertNotIn("pkexec", str(got.exception))

    def test_closed_pipe_stops_helper(self):
        for number in range(3000):
            self.write(f"core/core.{number:04}.{'x' * 100}", 0)
        steps, _ = self.plan("coredump")
        # Тот же root_helper отдельным процессом, но с временной папкой дампов.
        script = ("import sys; from sweep import root_helper as h; "
                  "h.COREDUMP = sys.argv[1]; sys.exit(h.main(sys.argv[2:]))")
        command = [sys.executable, "-c", script, str(self.paths.coredump),
                   *cleaner.root_args(steps)]

        def reader(line):
            if '"removed"' in line:
                raise cleaner.LogError("стоп")

        with mock.patch.object(cleaner, "root_command", return_value=command), \
                self.assertRaises(cleaner.LogError):
            cleaner.elevate([], reader)
        # В буфер канала помещается лишь часть событий, дальше helper обязан встать.
        self.assertGreater(len(list(self.paths.coredump.iterdir())), 1000)

    def test_helper_refuses_paths_and_unknown_keys(self):
        precious = self.write("precious")
        for args in (["coredump=../precious"], ["coredump=/etc/passwd"], ["gradle=x"]):
            self.assertNotEqual(helper_in_process(args, lambda line: None), 0)
        self.assertTrue(precious.exists())

    def test_command_is_fixed_helper(self):
        command = cleaner.root_command(["journal="])
        self.assertEqual(command[:4], ["pkexec", "/usr/bin/python3", "-I", "-c"])
        self.assertEqual(command[4], cleaner.HELPER.read_text(encoding="utf-8"))
        self.assertLess(len(command[4].encode()), 100_000)  # предел одного аргумента
        # Сам текст запускается отдельно; неизвестный пункт ничего не делает.
        done = subprocess.run([sys.executable, "-I", "-c", command[4], "nothing=x"],
                              check=False, capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)

    def test_elevate_streams_lines(self):
        fake = [sys.executable, "-c", "print('один'); print('два', end='')"]
        lines = []
        with mock.patch.object(cleaner, "root_command", return_value=fake):
            self.assertEqual(cleaner.elevate([], lines.append), 0)
        self.assertEqual(lines, ["один", "два"])

    def test_bad_package_name(self):
        steps, skipped = self.plan("orphans", runner=lambda *c, **k: (0, "--cascade\n", ""))
        self.assertEqual(steps, [])
        self.assertIn("странное имя", skipped[0][1])

    def test_hung_command_does_not_break_plan(self):
        def hung(*cmd):
            raise subprocess.TimeoutExpired(cmd, 1)

        self.write("home/.cache/yay/file")
        steps, skipped = self.plan("pacman", "journal", "orphans", "yay", runner=hung)
        self.assertEqual([s.key for s in steps], ["yay"])
        self.assertEqual(len(skipped), 3)


class Cli(CleanBase):
    def call(self, *argv, confirm=yes, runner=forbidden):
        out = io.StringIO()
        with redirect_stdout(out):
            code = clean(parser().parse_args(["clean", *argv]), self.paths,
                         runner, confirm, forbidden)
        return code, out.getvalue()

    def test_dry_run_by_default(self):
        cached = self.write("home/.cache/yay/file")
        code, out = self.call("yay", confirm=forbidden)
        self.assertEqual(code, 0)
        self.assertIn("Пробный режим", out)
        self.assertTrue(cached.exists())

    def test_apply_shows_every_target(self):
        for number in range(25):
            self.write(f"home/.cache/yay/f{number:02}")
        self.assertIn("и ещё 15", self.call("yay")[1])
        code, out = self.call("yay", "--apply", confirm=lambda steps: False)
        self.assertEqual(code, 0)
        self.assertNotIn("и ещё", out)
        self.assertIn("f24", out)
        self.assertIn("Ничего не удалено", out)

    def test_apply(self):
        cached = self.write("home/.cache/yay/file")
        code, out = self.call("yay", "--apply")
        self.assertEqual(code, 0)
        self.assertFalse(cached.exists())
        self.assertIn("Всего освобождено", out)

    def test_full_disk_message_instead_of_traceback(self):
        cached = self.write("home/.cache/yay/file")
        with self.full_disk(1):
            code, out = self.call("yay", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("не смог записать журнал", out)
        self.assertTrue(cached.exists())  # намерение не записано, значит не удаляем

    def test_only_exact_yes(self):
        for answer, expected in (("да", True), ("Да", False), ("y", False), ("", False)):
            with mock.patch("builtins.input", return_value=answer):
                self.assertIs(ask([]), expected)
        with mock.patch("builtins.input", side_effect=EOFError):
            self.assertIs(ask([]), False)

    def test_strange_names_are_escaped(self):
        self.assertEqual(printable("a\nb\x1b[2K\udcff"), "a\\nb\\x1b[2K\\udcff")
        with open(os.fsencode(self.write("home/.cache/yay/x").parent) + b"/bad\xff\n", "wb"):
            pass
        out = self.call("yay")[1]
        out.encode("utf-8")
        self.assertIn("bad\\udcff\\n", out)

    def test_scan_error_is_reported(self):
        def broken(*cmd):
            raise FileNotFoundError(cmd[0])

        self.assertIn("Пропущено: Пакеты-сироты", self.call(runner=broken)[1])

    def test_view_key(self):
        self.assertEqual(self.call("gradle", "--apply")[0], 2)
