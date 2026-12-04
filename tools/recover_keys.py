#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""请求 bridge 尝试恢复 DB/媒体/图片 key；失败返回非 0。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from channels.linux_side import LinuxChannel  # noqa: E402


def main() -> int:
    r = LinuxChannel().recover_keys()
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
