import contextlib
import io
import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from sweep import __main__ as cli
from sweep import look, schedule
from sweep.scanner import Paths

GOOD = {"blur": "true", "override-background": "true", "style-dialogs": "1",
        "pipeline-auto-mode": "false", "pipeline": "'pipeline_liquid_glass'",
        "blur-behind-folders": "true"}


class Look(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = Paths(home=Path(tmp.name))
        self.ext = self.paths.home / ".local/share/gnome-shell/extensions" / look.UUID
        (self.ext / "schemas").mkdir(parents=True)
        self.values, self.sets, self.writable = dict(GOOD), [], True
        self.settings_version, self.effects = "15", "{'pipeline_liquid_glass': {}, 'other': {}}"
        self.install(80)

    def install(self, version, style="0 light, 1 dark"):
        (self.ext / "metadata.json").write_text(json.dumps({"version": version}))
        keys = "".join(f'<key type="s" name="{k}"><summary>{style if k == "style-dialogs" else k}'
                       "</summary></key>" for k in GOOD)
        (self.ext / "schemas/x.gschema.xml").write_text(
            f'<schemalist><schema id="{look.SCHEMA}">{keys}</schema></schemalist>')

    def runner(self, *cmd, timeout=None):
        action, schema, key, *value = cmd[1:]
        if action == "set":
            self.sets.append(key)
            if self.writable:
                self.values[key] = value[0]
            return 0, "", ""
        if schema == look.ROOT_SCHEMA:
            return 0, {"settings-version": self.settings_version, "pipelines": self.effects}[key], ""
        return 0, self.values[key] + "\n", ""

    def check(self, saved):
        return look.check(look.folder(self.paths.home), saved, self.runner)

    def test_first_check_only_remembers(self):
        result, saved = self.check(None)
        self.assertTrue(result.learned)
        self.assertEqual((saved["values"], self.sets), (GOOD, []))
        self.assertEqual(look.text(result), "")

    def test_update_that_breaks_look_is_repaired(self):
        _, saved = self.check(None)
        self.install(81)
        self.values.update({"style-dialogs": "0", "pipeline": "'other'"})
        result, saved = self.check(saved)
        self.assertEqual(result.restored, ["style-dialogs", "pipeline"])
        self.assertEqual((self.values, saved["values"]), (GOOD, GOOD))
        self.assertIn("вид папок возвращён", look.text(result))
        self.assertEqual(look.text(self.check(saved)[0]), "")  # второй раз молчит

    def test_migration_after_first_check_is_still_noticed(self):
        _, saved = self.check(None)
        self.install(81)
        _, saved = self.check(saved)
        self.settings_version, self.values["style-dialogs"] = "16", "0"
        self.assertEqual(self.check(saved)[0].restored, ["style-dialogs"])

    def test_own_change_is_kept_and_survives_update(self):
        _, saved = self.check(None)
        self.values["pipeline"] = "'other'"
        result, saved = self.check(saved)
        self.assertTrue(result.learned)
        self.assertEqual(self.sets, [])
        self.install(81)
        self.assertEqual(self.check(saved)[0].restored, [])
        self.assertEqual(self.values["pipeline"], "'other'")

    def test_renumbered_style_is_not_touched(self):
        _, saved = self.check(None)
        self.install(81, style="0 automatic, 1 light, 2 dark")
        self.values["style-dialogs"] = "2"
        result, saved = self.check(saved)
        self.assertEqual((result.doubtful, self.sets), (["style-dialogs"], []))
        self.assertIn("проверьте вид", look.text(result))
        self.assertEqual(look.text(self.check(saved)[0]), "")

    def test_removed_effect_is_not_restored(self):
        _, saved = self.check(None)
        self.install(81)
        self.values["pipeline"], self.effects = "'other'", "{'other': {}}"
        self.assertEqual((self.check(saved)[0].doubtful, self.sets), (["pipeline"], []))

    def test_silent_write_failure_is_error(self):
        _, saved = self.check(None)
        self.install(81)
        self.values["style-dialogs"], self.writable = "0", False
        with self.assertRaises(look.LookError):
            self.check(saved)

    def test_broken_state_is_replaced(self):
        for bad in ("x", [], {"mark": 1}, {"mark": [], "values": 3, "meanings": {}}):
            self.assertTrue(self.check(bad)[0].learned)

    def call(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.look_cmd(Namespace(**{"on": False, "off": False, "check": False, **kw}),
                                self.paths, self.runner)
        return code, out.getvalue()

    def test_command(self):
        self.assertEqual(self.call(check=True)[0], 1)  # выключено: ничего не трогаем
        self.assertIn("выключена", self.call()[1])
        self.assertFalse(schedule.look_enabled(self.paths))
        self.assertIn("запомнен", self.call(on=True)[1])
        self.install(81)
        self.values["style-dialogs"] = "0"
        self.assertIn("возвращён", self.call(check=True)[1])
        self.assertEqual(self.values, GOOD)
        self.call(off=True)
        self.assertIsNone(schedule.load(self.paths)["look"])

    def test_no_extension(self):
        self.assertIsNone(look.folder(self.paths.home / "x", self.paths.home / "y"))


if __name__ == "__main__":
    unittest.main()
