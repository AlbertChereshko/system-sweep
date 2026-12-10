import os
import tempfile
import unittest
from pathlib import Path

from sweep import scanner
from sweep.__main__ import human, report


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = scanner.Paths(home=self.root / "home", coredump=self.root / "core")

    def write(self, name, size=8192):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.urandom(size))
        return path


def blocks(path):
    return os.lstat(path).st_blocks * 512


class TreeSize(Base):
    def test_missing_is_zero(self):
        self.assertEqual(scanner.tree_size(self.root / "none"), (0, False))

    def test_symlink_is_not_followed(self):
        big = self.write("outside/big", 1024 * 1024)
        folder = self.root / "folder"
        folder.mkdir()
        (folder / "link").symlink_to(big.parent)
        size, _ = scanner.tree_size(folder)
        self.assertLess(size, 100 * 1024)

    def test_hardlink_counted_once(self):
        first = self.write("f/a", 1024 * 1024)
        os.link(first, self.root / "f/b")
        size, _ = scanner.tree_size(self.root / "f")
        self.assertEqual(size, blocks(self.root / "f") + blocks(first))

    @unittest.skipIf(os.geteuid() == 0, "root читает всё")
    def test_unreadable_marks_partial(self):
        closed = self.write("f/closed/a").parent
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        self.assertTrue(scanner.tree_size(self.root / "f")[1])


class BigFolders(Base):
    def test_sorted_limited_hidden_included_files_ignored(self):
        self.write("h/small/a", 4096)
        self.write("h/.cache/a", 1024 * 1024)
        self.write("h/Projects/a", 2 * 1024 * 1024)
        self.write("h/loose-file", 5 * 1024 * 1024)
        found, partial = scanner.big_folders(self.root / "h", limit=2)
        self.assertEqual([name for name, _ in found], ["Projects", ".cache"])
        self.assertFalse(partial)

    def test_missing_home_is_partial(self):
        self.assertEqual(scanner.big_folders(self.root / "none"), ([], True))

    def test_nothing_is_deleted(self):
        kept = self.write("h/f/a")
        scanner.big_folders(self.root / "h")
        self.assertTrue(kept.exists())


class Parsing(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(scanner.parse_size("1700.11 KiB"), int(1700.11 * 1024))
        self.assertEqual(scanner.parse_size(" 2.0G in the file system."), 2 * 1024**3)
        with self.assertRaises(ValueError):
            scanner.parse_size("нет")


class Sources(Base):
    def test_pacman_overlap_counted_once(self):
        a, b = self.write("pkg/a"), self.write("pkg/b")

        def runner(*cmd):
            names = [a, b] if "-dk2" in cmd else [b]
            return 0, "==> Candidate packages:\n" + "\n".join(map(str, names)), ""

        item = scanner.pacman_cache(self.paths, runner)
        self.assertEqual(item.size, blocks(a) + blocks(b))

    def test_journal_keeps_limit(self):
        def runner(*cmd):
            return 0, "Archived and active journals take up 300.0M in the file system.", ""

        self.assertEqual(scanner.journal(self.paths, runner).size, 100 * 1024**2)

    def test_no_orphans(self):
        item = scanner.orphans(self.paths, lambda *cmd: (1, "", ""))
        self.assertEqual((item.size, item.note, item.error), (0, "нет", ""))

    def test_orphans_sum(self):
        def runner(*cmd):
            if "-Qdtq" in cmd:
                return 0, "a\nb\n", ""
            return 0, "Installed Size  : 1.00 MiB\nInstalled Size  : 2.00 MiB\n", ""

        self.assertEqual(scanner.orphans(self.paths, runner).size, 3 * 1024**2)

    def test_coredump_excludes_folder_itself(self):
        dump = self.write("core/core.x.zst")
        self.assertEqual(scanner.coredumps(self.paths, None).size, blocks(dump))

    def test_failure_does_not_stop_scan(self):
        def runner(*cmd):
            raise FileNotFoundError(cmd[0])

        items = scanner.scan(self.paths, runner)
        self.assertEqual(len(items), len(scanner.SOURCES))
        self.assertEqual({i.key for i in items if i.error},
                         {"pacman", "journal", "orphans"})

    def test_view_items_not_reclaimable(self):
        self.write("home/.gradle/big", 1024 * 1024)
        cached = self.write("home/.cache/yay/pkg")
        items = scanner.scan(self.paths, lambda *cmd: (1, "", "x"))
        self.assertEqual(scanner.reclaimable(items), blocks(cached))
        self.assertIn("ТОЛЬКО ПРОСМОТР", report(items))


class Format(unittest.TestCase):
    def test_human(self):
        self.assertEqual(human(0), "0 Б")
        self.assertEqual(human(37 * 1024**2), "37 МБ")
        self.assertEqual(human(int(3.3 * 1024**3)), "3,3 ГБ")


if __name__ == "__main__":
    unittest.main()
