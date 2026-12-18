import unittest
from decimal import Decimal

from botko_engine.notify.telegram import TelegramNotifier, fmt_num


class Resp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body or {}

    def json(self):
        return self._body


class TelegramTests(unittest.TestCase):
    def test_not_configured_is_silent(self):
        n = TelegramNotifier("", "", start_thread=False)
        self.assertFalse(n.configured)
        self.assertFalse(n.notify("x"))
        with self.assertRaises(RuntimeError):
            n.send_now("x")

    def test_send_and_errors_never_leak_token(self):
        calls = []

        def post(url, json, timeout):
            calls.append((url, json))
            return Resp(200)

        n = TelegramNotifier("SECRET123", "42", post=post, start_thread=False)
        n.send_now("ahoj")
        self.assertEqual(calls[0][1], {"chat_id": "42", "text": "ahoj", "disable_web_page_preview": True})
        self.assertIn("SECRET123", calls[0][0])
        self.assertEqual(n.status()["sent"], 1)

        def boom(url, json, timeout):
            raise ConnectionError(f"failed for {url}")

        n._post = boom
        with self.assertRaises(RuntimeError) as ctx:
            n.send_now("x")
        self.assertNotIn("SECRET123", str(ctx.exception))
        self.assertNotIn("SECRET123", n.status()["last_error"])
        n._post = lambda url, json, timeout: Resp(403, {"description": "Forbidden: bot was blocked"})
        with self.assertRaises(RuntimeError):
            n.send_now("x")
        self.assertIn("403", n.status()["last_error"])
        self.assertNotIn("SECRET123", repr(n.status()))

    def test_queue_limit_drops(self):
        n = TelegramNotifier("t", "c", start_thread=False)
        for _ in range(60):
            n.notify("x")
        self.assertEqual(n.status()["dropped"], 10)

    def test_fmt(self):
        self.assertEqual(fmt_num(Decimal("0.00045000")), "0.00045")
        self.assertEqual(fmt_num("44194.0"), "44194")
