"""Одна версия везде: код, PKGBUILD, metainfo и CHANGELOG.

Если поднять версию только в одном месте, makepkg соберёт пакет со старым
номером, и pacman напишет «не устарел — переустанавливается».
"""
import re
import unittest
from pathlib import Path

from sweep import __version__

ROOT = Path(__file__).resolve().parent.parent


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class SameVersion(unittest.TestCase):
    def test_pkgbuild_pkgver_matches_code(self):
        found = re.search(r"^pkgver=(\S+)$", read("packaging/PKGBUILD"), re.M)
        self.assertIsNotNone(found, "в PKGBUILD нет строки pkgver=")
        self.assertEqual(found.group(1), __version__)

    def test_pkgbuild_pkgrel_is_number(self):
        found = re.search(r"^pkgrel=(\d+)$", read("packaging/PKGBUILD"), re.M)
        self.assertIsNotNone(found, "pkgrel в PKGBUILD должен быть числом")

    def test_metainfo_newest_release_matches_code(self):
        found = re.search(r'<release version="([^"]+)"', read("packaging/org.albert.SystemSweep.metainfo.xml"))
        self.assertIsNotNone(found, "в metainfo нет <release>")
        self.assertEqual(found.group(1), __version__)

    def test_changelog_mentions_current_version_first(self):
        found = re.search(r"^- (\d+\.\d+\.\d+):", read("CHANGELOG.md"), re.M)
        self.assertIsNotNone(found, "в CHANGELOG нет строки «- X.Y.Z:»")
        self.assertEqual(found.group(1), __version__)

    def test_pkgbuild_checks_version_before_build(self):
        # prepare() сверяет pkgver с sweep/__init__.py, чтобы makepkg остановился,
        # если версии разошлись.
        self.assertIn("sweep/__init__.py", read("packaging/PKGBUILD"))


if __name__ == "__main__":
    unittest.main()
