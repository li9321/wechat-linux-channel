# -*- coding: utf-8 -*-
"""Bridge HTTP boundary: no /status, token scope, guarded OCR fallback."""
from __future__ import annotations

import json
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(1, str(ROOT))

import channels.linux_bridge as bridge  # noqa: E402


class _FakeDB:
    def messages(self, *args, **kwargs):
        raise RuntimeError("db unavailable")


class BridgeHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_token = bridge.BRIDGE_TOKEN
        bridge.BRIDGE_TOKEN = "test-token"
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.H)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        bridge.BRIDGE_TOKEN = cls.old_token

    def _get(self, path, token=None):
        headers = {"X-Bridge-Token": token} if token else {}
        req = Request("http://127.0.0.1:%d%s" % (self.port, path), headers=headers)
        try:
            with urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_status_removed_and_requires_token(self):
        code, _ = self._get("/status")
        self.assertEqual(code, 401)
        code, _ = self._get("/status", "test-token")
        self.assertEqual(code, 404)

    def test_health_requires_token(self):
        code, _ = self._get("/health")
        self.assertEqual(code, 401)
        with patch.object(bridge, "health", return_value={"ok": True}):
            code, body = self._get("/health", "test-token")
        self.assertEqual(code, 200)
        self.assertTrue(body.get("ok"))


    def test_messages_require_token(self):
        code, _ = self._get("/messages?chat=other")
        self.assertEqual(code, 401)

    def test_messages_rejects_invalid_limit_and_since(self):
        for q in ("limit=0", "limit=999", "since_id=-1", "limit=bad"):
            code, body = self._get("/messages?chat=other&" + q, "test-token")
            self.assertEqual(code, 400, (q, body))
            self.assertFalse(body.get("ok"))

    def test_db_failure_ocr_fallback_keeps_rows(self):
        rows = [{"id": -2, "time": 1.0, "side": "them", "text": "old",
                 "source": "ocr"},
                {"id": -1, "time": 1.0, "side": "them", "text": "new",
                 "source": "ocr"}]
        with patch.object(bridge, "linux_db", _FakeDB()),                 patch.object(bridge, "chat_open", return_value=True),                 patch.object(bridge, "messages", return_value=rows):
            code, body = self._get("/messages?chat=other&limit=1&since_id=5",
                                   "test-token")
        self.assertEqual(code, 200)
        self.assertEqual(body.get("source"), "ocr")
        self.assertEqual(len(body.get("messages") or []), 1)
        self.assertEqual(body["messages"][0]["id"], -1)
        self.assertTrue(body.get("since_id_ignored"))


    def test_db_failure_does_not_return_other_chat_ocr(self):
        with patch.object(bridge, "linux_db", _FakeDB()), \
                patch.object(bridge, "chat_open", return_value=False):
            code, body = self._get("/messages?chat=other", "test-token")
        self.assertEqual(code, 503)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("source"), "db")
        self.assertNotIn("messages", body)


if __name__ == "__main__":
    unittest.main()
