#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""最小客户端示例：发文本、读健康、查自检。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from channels.contract import SendRequest  # noqa: E402
from channels.linux_side import LinuxChannel  # noqa: E402

if __name__ == "__main__":
    c = LinuxChannel()
    print(c.health())
    print(c.bridge_health())
    print(c.send(SendRequest.text("文件传输助手", "hello from wechat-linux-channel")))
    print(c.selftest())
