# -*- coding: utf-8 -*-
"""Bridge text idempotency: client_msg_id, not same-text dedupe."""
from __future__ import annotations

import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import channels.linux_bridge as bridge  # noqa: E402


class BridgeIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.old = dict(bridge.SENT_IDS)
        bridge.SENT_IDS.clear()
        bridge.SENT_IDS["text"] = {}

    def tearDown(self):
        bridge.SENT_IDS.clear()
        bridge.SENT_IDS.update(self.old)

    def _run(self, cid, text="hello"):
        return bridge.send("chat", text, cid)

    def test_same_client_id_returns_cached_result(self):
        calls = []

        def fake(to, text, cid=""):
            calls.append((to, text, cid))
            return {"ok": True, "status": "sent", "may_have_sent": True,
                    "why": "db_confirmed", "base_id": 7}

        with patch.object(bridge, "_send_impl", side_effect=fake), \
                patch.object(bridge, "_clip_guard", return_value=nullcontext()), \
                patch.object(bridge, "_persist_sent_ids"):
            first = self._run("cid-1")
            second = self._run("cid-1")
        self.assertEqual(first["status"], "sent")
        self.assertTrue(second.get("duplicate"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(bridge.SENT_IDS["text"][bridge._idem_key("chat", "cid-1")]["why"], "db_confirmed")

    def test_different_ids_allow_same_text(self):
        calls = []

        def fake(to, text, cid=""):
            calls.append((to, text, cid))
            return {"ok": True, "status": "sent", "may_have_sent": True,
                    "why": "db_confirmed", "base_id": 7}

        with patch.object(bridge, "_send_impl", side_effect=fake), \
                patch.object(bridge, "_clip_guard", return_value=nullcontext()), \
                patch.object(bridge, "_persist_sent_ids"):
            self._run("cid-1", "same")
            self._run("cid-2", "same")
        self.assertEqual(len(calls), 2)

    def test_chat_is_part_of_idempotency_key(self):
        calls = []

        def fake(to, text, cid=""):
            calls.append((to, cid))
            return {"ok": True, "status": "sent", "may_have_sent": True,
                    "why": "db_confirmed", "base_id": 7}

        with patch.object(bridge, "_send_impl", side_effect=fake),                 patch.object(bridge, "_clip_guard", return_value=nullcontext()),                 patch.object(bridge, "_persist_sent_ids"):
            bridge.send("chat-a", "same", "shared-cid")
            bridge.send("chat-b", "same", "shared-cid")
        self.assertEqual(len(calls), 2, calls)


    def test_chat_alias_resolves_to_same_key(self):
        calls = []

        class FakeDB:
            def resolve(self, name):
                return {"文件传输助手": "filehelper", "filehelper": "filehelper"}.get(name)

        def fake(to, text, cid=""):
            calls.append((to, cid))
            return {"ok": True, "status": "sent", "may_have_sent": True,
                    "why": "db_confirmed", "base_id": 7}

        with patch.object(bridge, "linux_db", FakeDB()),                 patch.object(bridge, "_send_impl", side_effect=fake),                 patch.object(bridge, "_clip_guard", return_value=nullcontext()),                 patch.object(bridge, "_persist_sent_ids"):
            bridge.send("文件传输助手", "same", "alias-cid")
            bridge.send("filehelper", "same", "alias-cid")
        self.assertEqual(len(calls), 1, calls)


    def test_not_sent_is_not_cached(self):
        calls = []

        def fake(to, text, cid=""):
            calls.append((to, text, cid))
            return {"ok": False, "status": "not_sent",
                    "may_have_sent": False, "why": "chat_not_open"}

        with patch.object(bridge, "_send_impl", side_effect=fake), \
                patch.object(bridge, "_clip_guard", return_value=nullcontext()), \
                patch.object(bridge, "_persist_sent_ids"):
            self._run("cid-fail")
            self._run("cid-fail")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("cid-fail", bridge.SENT_IDS.get("text", {}))


if __name__ == "__main__":
    unittest.main()
