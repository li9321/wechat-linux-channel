# -*- coding: utf-8 -*-
"""zstd compatibility layer: standard library or zstandard, explicit failure."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from channels import linux_db  # noqa: E402

try:
    import zstandard
except ImportError:
    zstandard = None


class ZstdTests(unittest.TestCase):
    @unittest.skipIf(zstandard is None, "zstandard not installed")
    def test_decompress_with_fallback(self):
        raw = b"hello zstd" * 100
        packed = zstandard.ZstdCompressor().compress(raw)
        self.assertEqual(linux_db._zstd_decompress(packed), raw)

    def test_missing_backend_raises_explicit_error(self):
        old = (linux_db._ZSTD, linux_db._ZSTD_WARNED, linux_db._ZSTD_ERROR)
        linux_db._ZSTD = None
        linux_db._ZSTD_WARNED = True
        linux_db._ZSTD_ERROR = "test: install zstandard"
        try:
            with self.assertRaises(RuntimeError):
                linux_db._zstd_decompress(b"anything")
        finally:
            linux_db._ZSTD, linux_db._ZSTD_WARNED, linux_db._ZSTD_ERROR = old


if __name__ == "__main__":
    unittest.main()
