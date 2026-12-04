#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Linux 微信线的"通道"：只认 bridge 的 HTTP 契约，不认 UIA、不认 Windows。

为什么要有（2026-11-30）：Linux 线原来是个最小实现——DB 轮询 → 递主体 → 直接发，
于是 Windows 线攒了两年的东西（发送队列的延迟/撤回/去重、连发合并、撤回账本）
在 Linux 上**一个都没有**。而 `channels/sendqueue.py` 只认 `ch.send(t, text) -> bool`
和 `t` 的几个字段，本来就是通道无关的；缺的只是一个"Linux 版通道"。

bridge 契约（#72 在 WSL 侧实现，2026-11-30）：
  GET /messages?chat=<chat>&limit=N
      {"ok":true,"source":"db","messages":[{"id":81,"time":...,"sender_id":1,
                                            "side":"them","text":"..."}]}
      · side 只有 them / me 二值（仅单聊）
      · id = sqlite local_id，同一会话严格递增（撤回会改 content，但不会复用 id）
      · WAL 可能让刚发的消息晚一拍才出现——不是重复
  GET /send?to=<chat>&text=...
      {"ok":true,"status":"unconfirmed","may_have_sent":true,"why":"enter_sent"}
      status 三态：not_sent / maybe_sent / unconfirmed

`send()` 的三态映射（上层只看 bool + `last_fail`）：
  · unconfirmed（**Enter 已注入 X server，但窗口/库级都没确认**）→ True（当作发出去了，
    **别重投**——重复比漏一条糟）。注意：它**不保证**微信真发了；日志里保留 unconfirmed，别写 sent。
  · maybe_sent（粘贴/回车过程中异常）→ False，last_fail="maybe_sent"（不重投）
  · not_sent（正文还没进输入框）→ False，last_fail="switch"（确定没发，可重投）
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from channels.contract import (E_LIMIT, E_MAYBE_SENT, E_NOT_SENT,
                               E_OFFLINE, E_UNCONFIRMED, Event, SendRequest,
                               SendResult)

#: 默认真桥；线级 soak 可用 XK_BRIDGE_BASE 指向本地假桥（不碰微信/WSL）。
BRIDGE = os.environ.get("XK_BRIDGE_BASE") or "http://127.0.0.1:8899"
DEFAULT_CHAT = os.environ.get("XK_DEFAULT_CHAT", "ChatName")


class LinuxChannel:
    """Linux 微信通道（HTTP → WSL bridge）。

    只实现上层要用的那几个方法：`send()`、`messages()`、`human_delay()`。
    """

    quiet_gap = 5.0          # 跟 Windows 线一致：私聊静默 5 秒再开工
    is_linux = True
    name = "linux_wechat"
    #: 平台物理间隔（不是人类化延迟；人类化延迟归上层）
    min_gap = 0.0
    #: 能力声明（True/False/None=未知）。bridge 只吃文本，别的一律说清楚
    caps = {"text": True, "file": True, "image": True, "voice": True, "sticker": False,
            "edit": False, "recall": False, "reaction": False, "typing": False,
            "multi_bubble": True, "read_receipt": None, "stream": False,
            "reply": None}

    def __init__(self, base: str = BRIDGE, *, log=None, timeout: float = 20.0,
                 send_timeout: float | None = None):
        self.base = base.rstrip("/")
        self.timeout = float(timeout)
        self.token = (os.environ.get("XK_BRIDGE_TOKEN") or "").strip()
        self._token_file = (Path(__file__).resolve().parents[1]
                            / "_shots" / "bridge_token")
        #: 发送等待上限（None = 老规则 10–15s）；测试/演练可调小，生产别动
        self.send_timeout = float(send_timeout) if send_timeout else None
        #: unconfirmed 后的数据库回声核实（2026-12-01）：桥说"回车注入了"不等于
        #: 微信里真有这条（22:30 现场：unconfirmed 但聊天里没有）。异步查库，只做
        #: 判定+日志；是否推进水位由线决定。
        self.verify_pending = False
        self.verify_status = ""          # ok / missing / ""
        self.verify_delay = 6.0
        #: 微信 DB 有 WAL 延迟（00:09 现场：6s 时库里还没有，其实已发出）→ 多试几次
        self.verify_tries = 3
        self.verify_gap = 4.0
        self.last_fail = ""
        self.last_status = ""          # bridge 原样状态（unconfirmed / maybe_sent / not_sent）
        self._timeouts = 0             # 连续超时次数（≥3 记一条，提示 bridge 可能挂了）
        self.log = log if hasattr(log, "info") else logging.getLogger("xike")

    def _call(self, path: str, timeout: float):
        """GET → json，**带硬超时**。

        2026-12-01 线上：Linux 线卡死 6 分钟，faulthandler 栈是
        `http/client.py:1057 send`——`urlopen` 的 timeout 对某些阻塞写不生效
        （WSL 侧 accept 了却不读时，send 会一直等）。这里把请求丢进线程，
        `join(timeout)` 到点就走人：宁可这一轮当超时，也不让线卡住。
        """
        box: dict = {}

        def _work() -> None:
            try:
                token = self.token
                if not token:
                    try:
                        token = self._token_file.read_text(encoding="utf-8").strip()
                    except OSError:
                        # silent-ok: bridge 还没生成 token 时先不带；bridge 起来后会读到
                        token = ""
                headers = {"X-Bridge-Token": token} if token else {}
                req = Request(self.base + path, headers=headers)
                with urlopen(req, timeout=timeout) as r:
                    box["data"] = json.loads(r.read().decode("utf-8"))
            except Exception as e:      # noqa: BLE001
                box["err"] = e

        th = threading.Thread(target=_work, name="bridge-call", daemon=True)
        th.start()
        th.join(max(1.0, float(timeout)))
        if th.is_alive():
            self._timeouts += 1
            if self._timeouts >= 3:
                self.log.warning("bridge 连续 %d 次超时——WSL 那边可能挂了（重启 bridge 再试）",
                                 self._timeouts)
                self._timeouts = 0
            raise TimeoutError("bridge %.1fs 没回话（线程留在后台）" % timeout)
        if "err" in box:
            raise box["err"]
        return box.get("data") or {}

    # ---------------------------------------------------------------- 读
    def messages(self, chat: str, limit: int = 50,
                 since_id: int | None = None) -> list[dict]:
        """读最近的消息（`side` 有 them / me）。读失败返回空列表——调用方下一轮再试。"""
        try:
            # 轮询是每秒一次：单次最多等 5 秒（本地 bridge 正常 <1s）。
            # 卡住时宁可这一秒空手，也别让主循环一步 20 秒。
            # `since_id`（2026-12-01 #72）：只取 id > watermark 的，离线 backlog 直接拉到，
            # 不用每次拉 80 条再过滤；不传就是旧的"最新 limit 条"行为。
            _q = "/messages?chat=%s&limit=%d" % (quote(chat), int(limit))
            if since_id is not None:
                _q += "&since_id=%d" % int(since_id)
            data = self._call(_q, min(self.timeout, 5.0))
            self._timeouts = 0
            rows = [dict(m) for m in (data.get("messages") or [])
                    if isinstance(m, dict)]
            # §1.4 读语义由通道自己保证：整数 id、id>since、升序、最多 limit；
            # 不能信 bridge 恰好按这个顺序返回，否则线会把旧消息再喂一遍。
            out = []
            for m in rows:
                try:
                    mid = int(m.get("id"))
                except (TypeError, ValueError):
                    # silent-ok: 没有整数 id 的脏行不能进水位；跳过，下一轮 bridge 再给
                    continue
                if since_id is not None and mid <= int(since_id):
                    continue
                m["id"] = mid
                out.append(m)
            out.sort(key=lambda m: m["id"])
            if limit is not None and int(limit) > 0:
                # 有 since：bridge 返回的是“最早 N 条”，只能取前 N，不能取后 N
                # （否则 backlog 会被跳过、水位却推进，消息永久丢）。
                # 无 since：bridge 返回“最新 N 条”，取后 N 等价，仍升序返回。
                out = out[:int(limit)] if since_id is not None else out[-int(limit):]
            return out
        except Exception as e:        # noqa: BLE001
            # silent-ok: bridge 没起 / WSL 在重启时读不到消息，下一轮轮询会补上
            self.log.debug("读消息失败（下一轮再试）：%s", e)
            return []

    # ---------------------------------------------------------------- 发
    def send_file(self, chat: str, path: str, *, client_msg_id: str = "",
                  timeout: float | None = None) -> SendResult:
        """发本地文件；bridge 用 text/uri-list + Send。返回 unconfirmed 不伪报 sent。"""
        _lim = timeout or min(max(self.timeout, 10.0), 30.0)
        try:
            data = self._call("/send_file?to=%s&path=%s&client_msg_id=%s"
                              % (quote(chat), quote(path),
                                 quote(client_msg_id or "")), _lim)
        except Exception as e:        # noqa: BLE001
            self.last_fail = "maybe_sent"
            return SendResult(status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT,
                              why="%s: %s" % (type(e).__name__, e))
        self.last_status = str(data.get("status") or "")
        if data.get("ok"):
            self.last_fail = ""
            _why = "already_sent" if data.get("duplicate") else str(
                data.get("why") or "file_sent")
            if str(data.get("status") or "") == "sent":
                return SendResult(status="sent", may_have_sent=True, why=_why)
            return SendResult(status="unconfirmed", may_have_sent=True,
                              code=E_UNCONFIRMED, why=_why)
        self.last_fail = "switch"
        return SendResult(status="not_sent", may_have_sent=False,
                          code=E_NOT_SENT,
                          why=str(data.get("why") or "file_not_sent"))

    def send_file_async(self, chat: str, path: str, *,
                        client_msg_id: str = "") -> dict:
        """异步发文件：返回 accepted+job_id，用 job() 查结果。"""
        return self._call("/send_file?async=1&to=%s&path=%s&client_msg_id=%s"
                          % (quote(chat), quote(path), quote(client_msg_id or "")), 10.0)

    def send_image_async(self, chat: str, path: str, *,
                         client_msg_id: str = "") -> dict:
        """异步发图片：返回 accepted+job_id，用 job() 查结果。"""
        return self._call("/send_image?async=1&to=%s&path=%s&client_msg_id=%s"
                          % (quote(chat), quote(path), quote(client_msg_id or "")), 10.0)

    def job(self, job_id: str) -> dict:
        """查异步发送任务；任务不存在返回 job:None。"""
        return self._call("/job?id=%s" % quote(job_id), 10.0)

    def send_image(self, chat: str, path: str, *, client_msg_id: str = "",
                   timeout: float | None = None) -> SendResult:
        """发原生图片；bridge 剪贴板 image/png + 粘贴 + Send。"""
        _lim = timeout or min(max(self.timeout, 10.0), 35.0)
        try:
            data = self._call("/send_image?to=%s&path=%s&client_msg_id=%s"
                              % (quote(chat), quote(path),
                                 quote(client_msg_id or "")), _lim)
        except Exception as e:        # noqa: BLE001
            self.last_fail = "maybe_sent"
            return SendResult(status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT,
                              why="%s: %s" % (type(e).__name__, e))
        self.last_status = str(data.get("status") or "")
        if data.get("ok"):
            self.last_fail = ""
            _why = "already_sent" if data.get("duplicate") else str(
                data.get("why") or "image_sent")
            if str(data.get("status") or "") == "sent":
                return SendResult(status="sent", may_have_sent=True,
                                  why=_why)
            return SendResult(status="unconfirmed", may_have_sent=True,
                              code=E_UNCONFIRMED, why=_why)
        self.last_fail = "switch"
        return SendResult(status="not_sent", may_have_sent=False,
                          code=E_NOT_SENT,
                          why=str(data.get("why") or "image_not_sent"))

    def send_voice(self, chat: str, path: str, *, client_msg_id: str = "",
                   timeout: float | None = None) -> SendResult:
        """发原生语音：bridge 点录音、灌 TTS、回车。返回 unconfirmed 不伪报 sent。"""
        # 长 WAV 会被 bridge 按 50s 分片逐条发，事务必须等完所有分片。
        _lim = timeout or 340.0
        try:
            data = self._call("/send_voice?to=%s&path=%s&client_msg_id=%s"
                              % (quote(chat), quote(path),
                                 quote(client_msg_id or "")), _lim)
        except Exception as e:        # noqa: BLE001
            self.last_fail = "maybe_sent"
            return SendResult(status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT,
                              why="%s: %s" % (type(e).__name__, e))
        self.last_status = str(data.get("status") or "")
        if data.get("ok"):
            self.last_fail = ""
            _why = "already_sent" if data.get("duplicate") else str(
                data.get("why") or "voice_sent")
            _st = str(data.get("status") or "unconfirmed")
            if _st == "sent":
                return SendResult(status="sent", may_have_sent=True,
                                  code="", why=_why)
            if _st == "maybe_sent":
                return SendResult(status="maybe_sent", may_have_sent=True,
                                  code=E_MAYBE_SENT, why=_why)
            return SendResult(status="unconfirmed", may_have_sent=True,
                              code=E_UNCONFIRMED, why=_why)
        self.last_fail = "switch"
        return SendResult(status="not_sent", may_have_sent=False,
                          code=E_NOT_SENT,
                          why=str(data.get("why") or "voice_not_sent"))

    def send_request(self, req: SendRequest) -> SendResult:
        """契约发送：**只尝试一次**，不重试、不 sleep（边界见 PROTOCOL §11）。"""
        _images = [p.path for p in req.parts if p.type == "image" and p.path]
        if _images:
            return self.send_image(req.chat_id or DEFAULT_CHAT, _images[0],
                                   client_msg_id=req.client_msg_id)
        _voices = [p.path for p in req.parts if p.type == "voice" and p.path]
        if _voices:
            return self.send_voice(req.chat_id or DEFAULT_CHAT, _voices[0],
                                   client_msg_id=req.client_msg_id)
        _files = [p.path for p in req.parts if p.type == "file" and p.path]
        if _files:
            return self.send_file(req.chat_id or DEFAULT_CHAT, _files[0],
                                  client_msg_id=req.client_msg_id)
        txt = (req.text_of() or "").strip()
        if not txt:
            return SendResult(status="sent", may_have_sent=True, why="empty")
        chat = req.chat_id or DEFAULT_CHAT
        try:
            # 发送最多等 15 秒：超过就当"可能已发"（不重投），别让发送线程挂太久
            _send_lim = (self.send_timeout if self.send_timeout
                         else min(max(self.timeout, 10.0), 15.0))
            data = self._call("/send?to=%s&text=%s" % (quote(chat), quote(txt)),
                              _send_lim)
        except Exception as e:      # noqa: BLE001
            self.last_fail = "maybe_sent"
            self.log.warning("[%s] bridge 发送异常（当作可能已发）：%s", chat, e)
            return SendResult(status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT, why="%s: %s" % (type(e).__name__, e))
        self.last_status = str(data.get("status") or "")
        if self.last_status == "sent":
            # 桥的 sent 也带 may_have_sent=True（2026-12-02：先判 sent，
            # 否则会被下面的分支当成 maybe_sent，日志写“发送没成功”）。
            return SendResult(status="sent", may_have_sent=True,
                              platform_id=str(data.get("msg_id") or ""),
                              why=str(data.get("why") or ""))
        if data.get("may_have_sent"):
            status = self.last_status
            if status == "unconfirmed":
                self.log.info("[%s] bridge 说 unconfirmed（回车已注入，**窗口级未确认**；不重投）", chat)
                self._start_verify(chat, txt)
                return SendResult(status="unconfirmed", may_have_sent=True,
                                  code=E_UNCONFIRMED, why=str(data.get("why") or ""))
            self.last_fail = "maybe_sent"
            self.log.warning("[%s] bridge 说 %s（可能已发，不重投）：%s",
                             chat, status or "?", data.get("why") or "")
            return SendResult(status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT, why=str(data.get("why") or ""))
        if data.get("ok"):
            return SendResult(status="sent", may_have_sent=True,
                              platform_id=str(data.get("msg_id") or ""),
                              why=str(data.get("why") or ""))
        self.last_fail = "switch"          # 确定没发（正文没进输入框）
        self.log.warning("[%s] bridge 说没发出去：%s", chat, data.get("why") or data)
        _why = str(data.get("why") or "")
        _low = _why.lower()
        # 2026-12-01：把桥的"原因"映射成稳定 code（重试策略表靠它决定退避）
        if "limit" in _low or "rate" in _low or "too many" in _low:
            _code = E_LIMIT
        elif "offline" in _low or "no_bridge" in _low or "connect" in _low:
            _code = E_OFFLINE
        else:
            _code = E_NOT_SENT
        return SendResult(status="not_sent", may_have_sent=False,
                          code=_code, why=_why)

    def _start_verify(self, chat: str, txt: str) -> None:
        """unconfirmed 后过 `verify_delay` 秒查库：她这句话到底在不在。

        只做判定（`verify_status`），不重投——重复比漏一句更糟；线根据它决定
        推不推水位（missing 时水位不推进，重启会重放）。
        """
        self.verify_pending = True
        self.verify_status = ""

        def _work() -> None:
            try:
                want = (txt or "").strip()[:30]
                for attempt in range(max(1, int(self.verify_tries))):
                    time.sleep(max(0.05, float(self.verify_delay if attempt == 0
                                                else self.verify_gap)))
                    rows = self.messages(chat, 30, None)
                    for m in rows or []:
                        if str(m.get("side") or "") != "me":
                            continue
                        got = str(m.get("text") or "")
                        if want and (want in got or got.strip() in (txt or "")):
                            self.verify_status = "ok"
                            self.verify_pending = False
                            return
                self.verify_status = "missing"
                self.log.warning("[%s] unconfirmed 且重试%d次库里仍没有这句（可能没真发出去）",
                                 chat, max(1, int(self.verify_tries)))
            except Exception as e:      # noqa: BLE001
                # silent-ok: 核实失败不能影响发送结果（只影响水位决定）
                self.log.debug("unconfirmed 回声核实失败：%s", e)
            finally:
                self.verify_pending = False

        threading.Thread(target=_work, name="bridge-verify", daemon=True).start()

    def send(self, t, text: str) -> bool:
        """兼容老签名（上层还在用）。语义不变：True = 当发出去了，不重投。"""
        chat = getattr(t, "display", "") or getattr(t, "username", "") or DEFAULT_CHAT
        try:
            res = self.send_request(SendRequest.text(chat, text))
        except Exception:               # noqa: BLE001
            # 老路径自己兜住：返回 False + last_fail，别让队列线程吃异常
            self.last_fail = "maybe_sent"
            return False
        self.last_fail = ""
        if not res.ok:
            self.last_fail = "maybe_sent" if res.status == "maybe_sent" else "switch"
        return bool(res.ok)

    # ---------------------------------------------------------------- 契约读/健康
    def poll(self, chat_id: str, since: int | None = None,
             limit: int = 50) -> list[Event]:
        rows = self.messages(chat_id, limit, since)
        out: list[Event] = []
        for m in rows or []:
            if not isinstance(m, dict):
                continue
            out.append(Event(chat_id=chat_id, kind="text",
                             text=str(m.get("text") or ""),
                             sender_id=str(m.get("sender_id") or ""),
                             at=float(m.get("time") or 0.0),
                             is_self=(str(m.get("side") or "") == "me"),
                             dedupe_key=str(m.get("id") or ""), raw=m))
        return out

    def selftest(self, *, deep: bool = False) -> dict:
        """只读自检；deep=True 点一下录音并取消。"""
        try:
            return self._call("/selftest?deep=%d" % (1 if deep else 0),
                              min(max(self.timeout, 5.0), 15.0))
        except Exception as e:      # noqa: BLE001
            return {"ok": False, "err": "%s: %s" % (type(e).__name__, e)}

    def recover_keys(self) -> dict:
        try:
            return self._call("/recover_keys", min(max(self.timeout, 5.0), 15.0))
        except Exception as e:      # noqa: BLE001
            return {"ok": False, "err": "%s: %s" % (type(e).__name__, e)}

    def health(self) -> dict:
        """无副作用、非阻塞。`alive != ready`：有 fail 就算 degraded。"""
        return {"name": self.name,
                "state": "degraded" if self.last_fail else "ready",
                "last_fail": self.last_fail, "last_status": self.last_status,
                "timeouts": int(self._timeouts or 0)}

    # ---------------------------------------------------------------- 节奏
    def human_delay(self, out: str, incoming_chars: int = 0) -> float:
        """独立参考实现不绑定任何 persona/群聊节奏；上层可覆盖。"""
        return 1.0

    def now(self) -> float:
        return time.time()


class _Shim:
    """`reply_delay` 只读 target 的 `last_in_at`；群聊这里用不上，给个壳。"""

    last_in_at = 0.0
