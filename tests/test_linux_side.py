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
    media_ok = False
    health_code = 200
    health_delay = 0.0

    def do_GET(self):
        u = urlparse(self.path)
        query = parse_qs(u.query)
        type(self).calls.append((u.path, query))
        if u.path == "/health":
            if type(self).health_delay:
                time.sleep(type(self).health_delay)
            body = {"ok": type(self).health_code == 200, "display": ":99"}
        elif u.path == "/send":
            body = {"ok": True, "status": "sent", "may_have_sent": True,
                    "why": "db_confirmed", "base_id": 10}
        elif u.path in ("/send_file", "/send_image", "/send_voice"):
            body = {"ok": type(self).media_ok, "status": type(self).media_status,
                    "may_have_sent": type(self).media_ok, "why": "fake_failure",
                    "base_id": 7}
        else:
            body = {"ok": False, "err": "not_found"}
        raw = json.dumps(body).encode("utf-8")
        self.send_response(getattr(type(self), "health_code", 200)
                           if u.path == "/health" else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (ConnectionAbortedError, BrokenPipeError):
            pass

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
        _FakeHandler.media_ok = False
        _FakeHandler.health_code = 200
        _FakeHandler.health_delay = 0.0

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

    def test_read_error_is_not_silent_and_ocr_rows_are_kept(self):
        ch = LinuxChannel(base=self.base)
        ch._call = lambda *_a, **_k: (_ for _ in ()).throw(OSError("bridge down"))
        self.assertEqual(ch.messages("chat"), [])
        self.assertIn("bridge down", ch.last_read_error)

        ch = LinuxChannel(base=self.base)
        ch._call = lambda *_a, **_k: {
            "ok": True, "source": "ocr",
            "messages": [{"id": -2, "time": 1.0, "side": "them", "text": "a"},
                         {"id": -1, "time": 1.0, "side": "them", "text": "b"}]}
        rows = ch.messages("chat", limit=10, since_id=5)
        self.assertEqual([r["id"] for r in rows], [-2, -1])
        self.assertTrue(all(r["source"] == "ocr" for r in rows))
        self.assertEqual(ch.last_source, "ocr")
        self.assertIn("since_id", ch.last_read_error)

    def test_media_unconfirmed_starts_kind_verify(self):
        from unittest.mock import MagicMock
        _FakeHandler.media_status = "unconfirmed"
        _FakeHandler.media_ok = True
        ch = LinuxChannel(base=self.base)
        ch._start_verify = MagicMock()
        res = ch.send_file("chat", "/tmp/a.txt")
        self.assertEqual(res.status, "unconfirmed")
        ch._start_verify.assert_called_once()
        kw = ch._start_verify.call_args.kwargs
        self.assertEqual(kw.get("kind"), "file")
        self.assertEqual(kw.get("base_id"), 7)


    def test_direct_media_send_returns_client_msg_id(self):
        ch = LinuxChannel(base=self.base)
        res = ch.send_image("chat", "/tmp/a.png")
        self.assertTrue(res.client_msg_id)
        self.assertEqual(_FakeHandler.calls[-1][1].get("client_msg_id"),
                         [res.client_msg_id])

    def test_poll_and_multi_part(self):
        ch = LinuxChannel(base=self.base)
        ch.last_result = None
        from channels.contract import Part, SendRequest
        ch._call = lambda *_a, **_k: {"ok": True, "source": "db",
                                      "messages": [{"id": 1, "time": 1.0,
                                                    "side": "them", "text": "[图片]",
                                                    "kind": "image"}]}
        events = ch.poll("chat")
        self.assertEqual(events[0].kind, "image")
        req = SendRequest(chat_id="chat", parts=(Part(type="text", text="a"),
                                                Part(type="text", text="b")))
        res = ch.send(req)
        self.assertEqual(res.status, "not_sent")
        self.assertEqual(res.why, "multi_part_unsupported")


    def test_media_verify_matches_kind_and_baseline(self):
        ch = LinuxChannel(base=self.base)
        rows = [{"id": 11, "time": 200.0, "side": "me", "kind": "image",
                 "text": "[图片]"}]
        self.assertTrue(ch._verify_match(rows, 10, 190.0, "", kind="image"))
        self.assertFalse(ch._verify_match(rows, 10, 190.0, "", kind="file"))
        self.assertFalse(ch._verify_match(rows, 12, 190.0, "", kind="image"))


    def test_bridge_health_200(self):
        ch = LinuxChannel(base=self.base)
        h = ch.bridge_health()
        self.assertTrue(h.get("ok"))
        self.assertEqual(h.get("display"), ":99")

    def test_bridge_health_401_is_http_error(self):
        _FakeHandler.health_code = 401
        ch = LinuxChannel(base=self.base)
        h = ch.bridge_health()
        self.assertFalse(h.get("ok"))
        self.assertEqual(h.get("kind"), "http")
        self.assertIn("401", h.get("err", ""))

    def test_bridge_health_timeout(self):
        _FakeHandler.health_delay = 1.2
        ch = LinuxChannel(base=self.base, timeout=0.2)
        h = ch.bridge_health()
        self.assertFalse(h.get("ok"))
        self.assertEqual(h.get("kind"), "timeout")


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
