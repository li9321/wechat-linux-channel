#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""bridge 的只读自检：窗口/AT-SPI/音频/录音坐标/是否在录音。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from channels.linux_side import LinuxChannel  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--deep", action="store_true", help="点一下录音并取消，验证录音入口")
    a = ap.parse_args()
    r = LinuxChannel().selftest(deep=a.deep)
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
