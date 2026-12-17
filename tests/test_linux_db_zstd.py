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
try:
    from compression import zstd as _stdlib_zstd
except ImportError:
    _stdlib_zstd = None


def _pack(raw: bytes) -> bytes:
    if _stdlib_zstd is not None:
        return _stdlib_zstd.compress(raw)
    if zstandard is not None:
        return zstandard.ZstdCompressor().compress(raw)
    raise unittest.SkipTest("zstd backend not installed")


class ZstdTests(unittest.TestCase):
    @unittest.skipUnless(_stdlib_zstd is not None or zstandard is not None,
                         "no zstd backend installed")
    def test_stdlib_or_fallback_decompress(self):
        raw = b"hello zstd" * 100
        self.assertEqual(linux_db._zstd_decompress(_pack(raw)), raw)

    @unittest.skipIf(_stdlib_zstd is None, "stdlib compression.zstd unavailable")
    def test_stdlib_backend_explicit(self):
        raw = b"<msg><emoji desc=\"test\"/></msg>" * 20
        self.assertEqual(linux_db._zstd_decompress(_stdlib_zstd.compress(raw)), raw)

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
