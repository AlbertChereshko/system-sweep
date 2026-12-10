import io
import json
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from unittest import mock

from sweep import __main__ as cli
from sweep import cleaner, model, root_helper

from .test_cleaner import CleanBase, helper_in_process


class CleanJson(CleanBase):
    def args(self, **kw):
        return Namespace(**{"keys": ["yay"], "apply": False, "full": False,
                            "as_json": True, **kw})

    def call(self, args, confirm=lambda steps: True, elevated=helper_in_process):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.clean(args, self.paths, lambda *c, **k: (0, "", ""), confirm, elevated)
        return code, json.loads(out.getvalue())

    def test_dry_run_is_pure_json_and_deletes_nothing(self):
        cached = self.write("home/.cache/yay/pkg/file")
        code, data = self.call(self.args())
        self.assertEqual((code, data["applied"]), (0, False))
        self.assertEqual(data["steps"][0]["key"], "yay")
        self.assertNotIn("stamps", data["steps"][0])
        self.assertTrue(cached.exists())

    def test_apply_reports_results_and_log(self):
        cached = self.write("home/.cache/yay/pkg/file")
        code, data = self.call(self.args(apply=True))
        self.assertEqual((code, data["applied"]), (0, True))
        self.assertEqual(data["results"][0]["key"], "yay")
        self.assertEqual(data["log"], str(self.paths.log))
        self.assertFalse(cached.exists())

    def test_refusal_removes_nothing(self):
        cached = self.write("home/.cache/yay/pkg/file")
        code, data = self.call(self.args(apply=True), confirm=lambda steps: False)
        self.assertEqual((code, data["applied"]), (0, False))
        self.assertTrue(cached.exists())

    def test_unknown_key_is_not_json(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.clean(self.args(keys=["rm-rf"]), self.paths)
        self.assertEqual(code, 2)

    def test_restore_command_in_json_and_text(self):
        patcher = mock.patch.object(root_helper, "run_command", lambda *cmd: (0, "", ""))
        patcher.start()
        self.addCleanup(patcher.stop)
        steps = [cleaner.Step("orphans", "o", 1, True, ["a"])]
        results = cleaner.execute(steps, self.paths, lambda s: True, helper_in_process)
        self.assertIn("вернуть: sudo pacman -S --asdeps a", model.result_text(results, "log"))


if __name__ == "__main__":
    unittest.main()
