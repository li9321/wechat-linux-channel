# -*- coding: utf-8 -*-
"""Client-side regression tests against a fake HTTP bridge."""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from channels.contract import SendRequest  # noqa: E402
from channels.linux_side import LinuxChannel  # noqa: E402


class _FakeHandler(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict]] = []
    media_status = "not_sent"

    def do_GET(self):
        u = urlparse(self.path)
        query = parse_qs(u.query)
        type(self).calls.append((u.path, query))
        if u.path == "/send":
            body = {"ok": True, "status": "sent", "may_have_sent": True,
                    "why": "db_confirmed", "base_id": 10}
        elif u.path in ("/send_file", "/send_image", "/send_voice"):
            body = {"ok": False, "status": type(self).media_status,
                    "may_have_sent": False, "why": "fake_failure"}
        else:
            body = {"ok": False, "err": "not_found"}
        raw = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        return


class LinuxSideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _FakeHandler.calls = []
        _FakeHandler.media_status = "not_sent"

    def test_text_send_passes_client_msg_id(self):
        ch = LinuxChannel(base=self.base)
        res = ch.send(SendRequest.text("chat", "hello", client_msg_id="cid-123"))
        self.assertEqual(res.status, "sent")
        self.assertTrue(res.ok)
        path, query = _FakeHandler.calls[-1]
        self.assertEqual(path, "/send")
        self.assertEqual(query.get("client_msg_id"), ["cid-123"])
        self.assertEqual(query.get("text"), ["hello"])
        self.assertEqual(ch.health()["state"], "ready")

    def test_direct_media_failures_update_health(self):
        for method, arg in (("send_file", "/tmp/a.txt"),
                            ("send_image", "/tmp/a.png"),
                            ("send_voice", "/tmp/a.wav")):
            with self.subTest(method=method):
                ch = LinuxChannel(base=self.base)
                res = getattr(ch, method)("chat", arg)
                self.assertEqual(res.status, "not_sent")
                self.assertEqual(ch.health()["state"], "degraded")
                self.assertEqual(ch.health()["last_status"], "not_sent")

    def test_health_uses_status_if_no_result(self):
        ch = LinuxChannel(base=self.base)
        ch.last_status = "maybe_sent"
        self.assertEqual(ch.health()["state"], "degraded")

    def test_verify_match_requires_post_send_id_and_time(self):
        old = {"id": 5, "time": 100.0, "side": "me", "text": "hi"}
        new = {"id": 11, "time": 200.0, "side": "me", "text": "hi"}
        self.assertFalse(LinuxChannel._verify_match([old], 10, 190.0, "hi"))
        self.assertTrue(LinuxChannel._verify_match([new], 10, 190.0, "hi"))
        self.assertFalse(LinuxChannel._verify_match([new], 10, 210.0, "hi"))
        self.assertFalse(LinuxChannel._verify_match([new], 10, 190.0, "bye"))
        # 没有基线时，至少要求 id > 0 且时间在发送之后。
        self.assertFalse(LinuxChannel._verify_match([old], 0, 190.0, "hi"))

    def test_start_verify_uses_new_message_not_old_same_text(self):
        ch = LinuxChannel(base=self.base)
        ch.verify_delay = 0.01
        ch.verify_gap = 0.01
        ch.verify_tries = 1
        now = time.time()
        ch.messages = lambda chat, limit=80, since_id=None: [
            {"id": 5, "time": now - 30, "side": "me", "text": "same"},
            {"id": 11, "time": now + 0.5, "side": "me", "text": "same"},
        ]
        ch._start_verify("chat", "same", base_id=10, sent_at=now)
        deadline = time.time() + 2
        while ch.verify_pending and time.time() < deadline:
            time.sleep(0.01)
        self.assertFalse(ch.verify_pending)
        self.assertEqual(ch.verify_status, "ok")


if __name__ == "__main__":
    unittest.main()
