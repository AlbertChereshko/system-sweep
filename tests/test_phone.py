import contextlib
import io
import json
import stat
import tempfile
import threading
import unittest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from sweep import __main__ as cli
from sweep import act, phone
from sweep.review import Review, Tip
from sweep.scanner import Paths


class Ntfy:
    """Сервер ntfy в памяти: помнит уведомления и ответы."""

    def __init__(self):
        self.notes, self.replies, self.down, self.polls = [], {}, False, 0

    def __call__(self, url, data=None):
        if self.down:
            raise phone.PhoneError("нет сети")
        if data is not None:
            self.notes.append(json.loads(data))
            return ""
        self.polls += 1
        topics = url.split("/json")[0].rsplit("/", 1)[1].split(",")
        return "\n".join(json.dumps({"event": "message", "topic": t, "message": m})
                         for t in topics for m in self.replies.get(t, []))

    def press(self, label, note=-1):
        action = next(a for a in self.notes[note]["actions"] if a["label"] == label)
        self.replies.setdefault(action["url"].rsplit("/", 1)[1], []).append(action["body"])


class Phone(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.paths, self.net, self.tips = Paths(home=self.home), Ntfy(), []
        phone.turn_on(self.paths, "my-topic")

    def add(self, name, action="delete", target=None):
        path = self.home / "Загрузки" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x" * 10)
        self.tips.append(Tip(action, path, 10, "причина", target=target))
        return path

    def build(self, _home):
        return Review(tips=[t for t in self.tips if t.path.exists()])

    def daily(self, now=1000):
        return phone.daily(self.paths, self.net, self.build, now, {})

    def collect(self, now=1100):
        return phone.collect(self.paths, self.net, self.build, now, {}, fresh=-10**12)

    def test_yes_then_undo(self):
        path = self.add("a.exe")
        self.assertEqual(self.daily(), 1)
        self.assertIn("a.exe", self.net.notes[0]["message"])
        self.assertNotIn(str(self.home), json.dumps(self.net.notes[0]))  # пути не уходят
        self.assertEqual(self.collect(), [])  # без ответа ничего
        self.assertTrue(path.exists())
        self.net.press("В корзину")
        self.assertIn("В корзине: 1 файл", self.collect()[0])
        self.assertFalse(path.exists())
        self.assertEqual(self.collect(), [])  # тот же ответ второй раз не работает
        self.net.press("Вернуть")
        self.assertIn("Возвращено", self.collect()[0])
        self.assertTrue(path.exists())
        self.assertEqual(self.daily(10**6), 0)  # вернули: о том же не спрашиваем

    def test_no_is_remembered(self):
        path = self.add("a.exe")
        self.daily()
        self.net.press("Не сейчас")
        self.assertEqual(self.collect(), [])
        self.assertTrue(path.exists())
        self.assertEqual(self.daily(10**6), 0)

    def test_first_answer_wins(self):
        path = self.add("a.exe")
        self.daily()
        self.net.press("Не сейчас")
        self.net.press("В корзину")
        self.collect()
        self.assertTrue(path.exists())

    def test_move_has_its_own_question(self):
        docs = self.home / "Документы"
        self.add("a.exe")
        doc = self.add("b.pdf", "move", docs)
        self.assertEqual(self.daily(), 2)
        self.net.press("Перенести")
        self.collect()
        self.assertTrue((docs / "b.pdf").exists())
        self.assertFalse(doc.exists())
        self.assertTrue((self.home / "Загрузки/a.exe").exists())

    def test_only_shown_files_are_touched_then_next_portion(self):
        paths = [self.add(f"{i:02}.exe") for i in range(phone.SHOWN + 3)]
        self.daily()
        self.assertIn("Ещё 3", self.net.notes[0]["message"])
        new = self.add("новый.exe")
        self.net.press("В корзину")
        self.collect()
        self.assertEqual(sum(p.exists() for p in paths), 3)
        self.assertTrue(new.exists())
        self.assertIn("4 файла", self.net.notes[-1]["message"])

    def test_changed_file_is_left(self):
        path = self.add("a.exe")
        self.daily()
        self.tips[0].size = 11
        self.net.press("В корзину")
        self.assertIn("не тронуты: 1", self.collect()[0])
        self.assertTrue(path.exists())

    def test_long_names_fit_message(self):
        for i in range(phone.SHOWN):
            self.add("ы" * 115 + f"{i}.exe")
        self.daily()
        self.assertLess(len(self.net.notes[0]["message"].encode()), 4096)

    def test_expired_question_is_dead(self):
        path = self.add("a.exe")
        self.daily()
        self.net.press("В корзину")
        self.assertEqual(self.collect(1000 + phone.ASK_TTL), [])
        self.assertTrue(path.exists())

    def test_off_kills_old_buttons(self):
        path = self.add("a.exe")
        self.daily()
        self.net.press("В корзину")
        phone.turn_off(self.paths)
        self.assertEqual((self.collect(), self.daily(10**6)), ([], 0))
        phone.turn_on(self.paths)
        self.collect()
        self.assertTrue(path.exists())

    def test_once_a_day_and_retry_without_network(self):
        self.add("a.exe")
        self.net.down = True
        with self.assertRaises(phone.PhoneError):
            self.daily()
        self.assertEqual(phone.load(self.paths)["asks"], [])
        self.net.down = False
        self.assertEqual((self.daily(), self.daily(2000)), (1, 0))

    def test_look_and_project_files_are_not_asked(self):
        self.add("a.iso", "look")
        self.add("p/x.exe".replace("/", "_"))
        (self.home / "Загрузки/.git").mkdir()
        self.assertEqual((self.daily(), self.net.notes), (0, []))

    def test_poll_only_while_waiting(self):
        self.assertFalse(phone.poll_due(self.paths, 1000))
        self.collect()
        self.assertEqual(self.net.polls, 0)
        self.add("a.exe")
        self.daily()
        self.assertTrue(phone.poll_due(self.paths, 1100))

    def test_config_is_private_and_checked(self):
        mode = stat.S_IMODE(phone.config_file(self.paths).stat().st_mode)
        self.assertEqual(mode, 0o600)
        for topic, server in (("a b", None), ("ok", "file:///etc"), ("ok", "https://x/y")):
            with self.assertRaises(phone.PhoneError):
                phone.turn_on(self.paths, topic, server)

    def test_test_button(self):
        def sleep(_):
            self.net.press("Проверить связь")
        self.assertTrue(phone.test(self.paths, self.net, 8, sleep))
        self.assertFalse(phone.test(self.paths, self.net, 8, lambda _: None))

    def call(self, **kw):
        base = dict.fromkeys(("on", "off", "test", "ask", "check"), False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.phone_cmd(Namespace(**{**base, "topic": None, "server": None,
                                              "from_file": None, **kw}), self.paths, self.net)
        return code, out.getvalue()

    def test_command(self):
        source = self.home / "c.json"
        source.write_text(json.dumps({"ntfy_topic": "secret-topic", "ntfy_server": "https://n.example"}))
        code, text = self.call(on=True, from_file=str(source))
        self.assertEqual(code, 0)
        self.assertNotIn("secret-topic", text)
        self.assertEqual(phone.load(self.paths)["server"], "https://n.example")
        self.assertEqual(self.call(check=True), (0, "Новых ответов нет.\n"))
        self.call(off=True)
        self.assertEqual(self.call(ask=True)[0], 1)
        self.assertIn("my", self.call(on=True, topic="my")[1] + "my")

    def test_over_real_http(self):
        store = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                topic = self.path.strip("/") or json.loads(body)["topic"]
                store.setdefault(topic, []).append(body)
                self.send_response(200)
                self.end_headers()

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                for topic in self.path.split("/")[1].split(","):
                    for body in store.get(topic, []):
                        line = {"event": "message", "topic": topic, "message": body}
                        self.wfile.write(json.dumps(line).encode() + b"\n")

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        phone.turn_on(self.paths, "t", f"http://127.0.0.1:{server.server_port}")
        path = self.add("a.exe")
        phone.daily(self.paths, build=self.build, now=1000, config={})
        button = json.loads(store["t"][0])["actions"][0]
        phone.fetch(button["url"], button["body"].encode())  # то, что сделает телефон
        phone.collect(self.paths, build=self.build, now=1100, config={}, fresh=-10**12)
        self.assertFalse(path.exists())
        self.assertIsNotNone(act.last_info(self.paths))


if __name__ == "__main__":
    unittest.main()
