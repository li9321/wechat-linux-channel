# -*- coding: utf-8 -*-
"""A-class hardening regressions for the public standalone bridge."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import channels.linux_bridge as bridge  # noqa: E402


def _wav(path: str, seconds: float = 1.0) -> str:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * int(8000 * seconds))
    return path


def _has_imagemagick() -> bool:
    exe = shutil.which("convert")
    if not exe:
        return False
    try:
        r = subprocess.run([exe, "-version"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=5)
    except Exception:  # noqa: BLE001
        return False
    return "ImageMagick" in (r.stdout or "")


class VoiceAndSendTests(unittest.TestCase):
    def setUp(self):
        self.old_voice = dict(bridge.VOICE_SENT)
        self.old_sent = dict(bridge.SENT_IDS)
        bridge.VOICE_SENT.clear()
        bridge.SENT_IDS.clear()
        bridge.SENT_IDS["text"] = {}

    def tearDown(self):
        bridge.VOICE_SENT.clear()
        bridge.VOICE_SENT.update(self.old_voice)
        bridge.SENT_IDS.clear()
        bridge.SENT_IDS.update(self.old_sent)

    def test_split_voice_uses_unique_directories(self):
        with tempfile.TemporaryDirectory() as d:
            src = _wav(os.path.join(d, "long.wav"))
            d1, p1 = bridge._split_wav(src, 0.4)
            d2, p2 = bridge._split_wav(src, 0.4)
            try:
                self.assertNotEqual(d1, d2)
                self.assertTrue(p1 and p2)
                self.assertTrue(all(os.path.exists(p) for p in p1 + p2))
                self.assertTrue(all(os.path.dirname(p) == d1 for p in p1))
            finally:
                shutil.rmtree(d1, ignore_errors=True)
                shutil.rmtree(d2, ignore_errors=True)

    def test_voice_same_client_id_is_serialized(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            src = _wav(os.path.join(d, "short.wav"))

            def fake_once(to, path, cid="", confirm=True):
                calls.append(cid)
                time.sleep(0.15)
                out = {"ok": True, "status": "sent", "may_have_sent": True,
                       "why": "fake"}
                if cid:
                    bridge.VOICE_SENT[bridge._idem_key(to, cid)] = dict(
                        out, at=time.time(), to=to)
                return out

            with patch.object(bridge, "_send_voice_once", side_effect=fake_once), \
                    patch.object(bridge, "_persist_voice_sent"), \
                    patch.object(bridge, "_wsl_path", side_effect=lambda p: p):
                results = []

                def run():
                    results.append(bridge.send_voice("chat", src, "voice-cid"))

                t1 = threading.Thread(target=run)
                t2 = threading.Thread(target=run)
                t1.start()
                t2.start()
                t1.join()
                t2.join()
            self.assertEqual(len(calls), 1, calls)
            self.assertEqual(len(results), 2)
            self.assertTrue(any(r.get("duplicate") for r in results), results)

    def test_text_same_client_id_is_serialized(self):
        calls = []

        def fake_impl(to, text, cid=""):
            calls.append(cid)
            time.sleep(0.15)
            return {"ok": True, "status": "sent", "may_have_sent": True,
                    "why": "fake", "base_id": 1}

        with patch.object(bridge, "_send_impl", side_effect=fake_impl), \
                patch.object(bridge, "_clip_guard", return_value=nullcontext()), \
                patch.object(bridge, "_persist_sent_ids"):
            results = []

            def run():
                results.append(bridge.send("chat", "same", "text-cid"))

            t1 = threading.Thread(target=run)
            t2 = threading.Thread(target=run)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        self.assertEqual(len(calls), 1, calls)
        self.assertTrue(any(r.get("duplicate") for r in results), results)

    def test_file_and_image_wait_for_idempotency_lock(self):
        for fn, path in ((bridge.send_file, "/no/such/file.txt"),
                         (bridge.send_image, "/no/such/image.png")):
            got = []
            with bridge.SEND_IDEM_LOCK:
                th = threading.Thread(target=lambda: got.append(fn("chat", path)))
                th.start()
                time.sleep(0.05)
                self.assertTrue(th.is_alive(), fn.__name__)
            th.join()
            self.assertTrue(got, fn.__name__)


    def test_public_send_helpers_are_locked(self):
        for fn in (bridge.send_file, bridge.send_image, bridge.send_voice):
            self.assertTrue(callable(fn))
            self.assertTrue(hasattr(fn, "__wrapped__"), fn)

    def test_health_uses_cached_lock_and_hides_chat_name(self):
        old_last = dict(bridge.LAST_SEND)
        bridge.LAST_SEND.clear()
        bridge.LAST_SEND.update({"at": 1.0, "to": "secret-chat", "status": "sent"})
        try:
            with patch.object(bridge, "window_state", return_value={"ok": True}), \
                    patch.object(bridge, "db_state", return_value={"ok": True}), \
                    patch.object(bridge, "_key_health", return_value={"ok": True}), \
                    patch.object(bridge, "locked_state", return_value=False) as locked:
                h = bridge.health()
            locked.assert_called_once_with(refresh=False)
            self.assertNotIn("to", h["last_send"])
            self.assertEqual(h["last_send"].get("status"), "sent")
        finally:
            bridge.LAST_SEND.clear()
            bridge.LAST_SEND.update(old_last)

    def test_run_has_default_timeout(self):
        r = bridge.run([sys.executable, "-c", "import time; time.sleep(2)"],
                       timeout=0.05)
        self.assertEqual(r.returncode, 124)

    def test_jobs_are_capped_and_expired(self):
        old_jobs, old_max, old_ttl = dict(bridge.JOBS), bridge.JOBS_MAX, bridge.JOBS_TTL
        bridge.JOBS.clear()
        bridge.JOBS_MAX = 1
        bridge.JOBS_TTL = 0.01
        try:
            r1 = bridge._job_start("test", lambda: time.sleep(0.1))
            self.assertTrue(r1.get("ok"), r1)
            r2 = bridge._job_start("test", lambda: None)
            self.assertFalse(r2.get("ok"), r2)
            time.sleep(0.25)
            bridge._prune_jobs(time.time() + 1.0)
            self.assertEqual(bridge.JOBS, {})
        finally:
            bridge.JOBS.clear()
            bridge.JOBS.update(old_jobs)
            bridge.JOBS_MAX, bridge.JOBS_TTL = old_max, old_ttl


    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_temp_dir_is_private(self):
        mode = stat.S_IMODE(os.stat(bridge._TMP_DIR).st_mode)
        self.assertEqual(mode, 0o700)

    @unittest.skipUnless(_has_imagemagick(), "ImageMagick convert not installed")
    def test_non_png_is_converted_for_clipboard(self):
        with tempfile.TemporaryDirectory() as d:
            jpg = os.path.join(d, "sample.jpg")
            r = subprocess.run(["convert", "-size", "2x2", "xc:red", jpg],
                               capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 0, r.stderr)
            with bridge._png_for_clip(jpg) as png:
                self.assertNotEqual(png, jpg)
                self.assertTrue(png.endswith(".png"))
                with open(png, "rb") as f:
                    self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
            self.assertFalse(os.path.exists(png))


class ImageKeyTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_existing_image_key_cache_is_tightened(self):
        with tempfile.TemporaryDirectory() as d:
            cache = os.path.join(d, "image_key.json")
            Path(cache).write_text('{"key": "0123456789abcdef", "xor": 0}',
                                   encoding="utf-8")
            os.chmod(cache, 0o644)
            from channels import linux_db
            old = linux_db.IMAGE_KEY_CACHE
            linux_db.IMAGE_KEY_CACHE = cache
            try:
                got = linux_db._image_key()
            finally:
                linux_db.IMAGE_KEY_CACHE = old
            self.assertIsNotNone(got)
            self.assertEqual(stat.S_IMODE(os.stat(cache).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
