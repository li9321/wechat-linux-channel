#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Linux 微信通道：只认 bridge 的 HTTP 契约，不认 UIA、不认 Windows。

bridge 契约：
  GET /messages?chat=<chat>&limit=N
      {"ok":true,"source":"db","messages":[{"id":81,"time":...,"sender_id":1,
                                            "side":"them","text":"..."}]}
      · side 只有 them / me 二值（仅单聊）
      · id = sqlite local_id，同一会话严格递增（撤回会改 content，但不会复用 id）
      · WAL 可能让刚发的消息晚一拍才出现——不是重复
  GET /send?to=<chat>&text=...
      {"ok":true,"status":"unconfirmed","may_have_sent":true,"why":"enter_sent"}
      status 四态：sent / unconfirmed / maybe_sent / not_sent

`send(SendRequest)` 的映射：
  · sent / unconfirmed（Enter 已注入，窗口/库级未确认）→ .ok=True，不重投
  · maybe_sent（粘贴/回车过程中异常）→ .ok=False，不重投
  · not_sent（正文没进输入框）→ .ok=False，可重投
"""
from __future__ import annotations

import functools
import json
import logging
import os
import uuid
import threading
import time
from pathlib import Path
from urllib.parse import quote
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from channels.contract import (E_LIMIT, E_MAYBE_SENT, E_NOT_SENT,
                               E_OFFLINE, E_UNCONFIRMED, Event, SendRequest,
                               SendResult)

#: 默认 bridge 地址；soak/测试可用 WLC_BRIDGE_BASE 指向本地假 bridge（不碰微信/WSL）。
BRIDGE = os.environ.get("WLC_BRIDGE_BASE") or "http://127.0.0.1:8899"
DEFAULT_CHAT = os.environ.get("WLC_DEFAULT_CHAT", "ChatName")


def _records_result(fn):
    """直接调用 send_file/send_image/send_voice 时也更新 last_result。"""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        res = fn(self, *args, **kwargs)
        if isinstance(res, SendResult):
            self.last_result = res
            self.last_status = res.status
        return res
    return wrapper


class LinuxChannel:
    """Linux 微信通道（HTTP → WSL bridge）。

    只实现调用方要用的那几个方法：`send()`、`messages()`、`human_delay()`。
    """

    quiet_gap = 5.0          # 私聊静默 5 秒再开工
    is_linux = True
    name = "linux_wechat"
    #: 平台物理间隔（不是人类化延迟；人类化延迟由调用方决定）
    min_gap = 0.0
    #: 能力声明（True/False/None=未知）。bridge 支持文本/文件/图片/语音；表情发送等不支持
    caps = {"text": True, "file": True, "image": True, "voice": True, "sticker": False,
            "edit": False, "recall": False, "reaction": False, "typing": False,
            "multi_bubble": True, "read_receipt": None, "stream": False,
            "reply": None}

    def __init__(self, base: str = BRIDGE, *, log=None, timeout: float = 20.0,
                 send_timeout: float | None = None):
        self.base = base.rstrip("/")
        self.timeout = float(timeout)
        self.token = (os.environ.get("WLC_BRIDGE_TOKEN") or "").strip()
        self._token_file = (Path(__file__).resolve().parents[1]
                            / "_shots" / "bridge_token")
        #: 发送等待上限（None = 老规则 10–15s）；测试/演练可调小，生产别动
        self.send_timeout = float(send_timeout) if send_timeout else None
        #: unconfirmed 后异步查库核实：bridge 说"回车已注入"不等于消息真的进了库。
        #: 只做判定+日志；是否推进游标由调用方决定。
        self.verify_pending = False
        self.verify_status = ""          # ok / missing / ""
        self.verify_delay = 6.0
        #: 微信 DB 有 WAL 延迟，刚发送的消息可能稍后才查得到 → 多试几次
        self.verify_tries = 3
        self.verify_gap = 4.0
        self._verify_lock = threading.Lock()
        self._verify_gen = 0
        self.last_result = None
        self.last_status = ""          # bridge 原样状态（unconfirmed / maybe_sent / not_sent）
        self.last_read_error = ""      # 最近一次读消息失败原因；成功时清空
        self.last_source = ""          # 最近一次读消息来源：db / ocr / ""
        #: 最多允许 8 个卡住的 bridge 调用线程；超时线程未退出前占着槽位，避免无限累积。
        self._call_slots = threading.BoundedSemaphore(8)
        self._timeouts = 0             # 连续超时次数（≥3 记一条，提示 bridge 可能挂了）
        self.log = log if hasattr(log, "info") else logging.getLogger("wechat-linux-channel")

    def _call(self, path: str, timeout: float):
        """GET → json，**带硬超时**。

        `urlopen` 的 timeout 对某些阻塞写不生效（WSL 侧 accept 了却不读时，
        send 会一直等）。这里把请求丢进线程，`join(timeout)` 到点就走人：
        宁可这一轮当超时，也不让调用卡住。
        """
        box: dict = {}
        if not self._call_slots.acquire(blocking=False):
            raise TimeoutError("bridge 调用线程已满（8 个未退出）")
        released = {"done": False}

        def _release() -> None:
            if not released["done"]:
                released["done"] = True
                self._call_slots.release()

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
            finally:
                _release()

        th = threading.Thread(target=_work, name="bridge-call", daemon=True)
        try:
            th.start()
        except Exception:
            _release()
            raise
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
            # 卡住时宁可这一秒返回空，也别让调用方一次等 20 秒。
            # `since_id`：只取 id > since_id 的，离线 backlog 直接拉到，
            # 不用每次拉 80 条再过滤；不传就是旧的"最新 limit 条"行为。
            _q = "/messages?chat=%s&limit=%d" % (quote(chat), int(limit))
            if since_id is not None:
                _q += "&since_id=%d" % int(since_id)
            data = self._call(_q, min(self.timeout, 5.0))
            self._timeouts = 0
            if data.get("ok") is False:
                self.last_read_error = str(data.get("err") or "bridge_error")
                self.log.warning("读消息失败：%s", self.last_read_error)
                return []
            self.last_read_error = ""
            source = str(data.get("source") or "")
            self.last_source = source
            rows = [dict(m) for m in (data.get("messages") or [])
                    if isinstance(m, dict)]
            if source == "ocr":
                # OCR 行没有 DB local_id；bridge 给的是当前屏幕内的负合成 id。
                # 保留它们，不按 int(id) 丢掉；since_id 是 DB 游标，OCR 明确忽略并提示。
                out = []
                for i, m in enumerate(rows):
                    try:
                        mid = int(m.get("id"))
                    except (TypeError, ValueError):
                        mid = -(len(rows) - i)
                    m["id"] = mid
                    m["source"] = "ocr"
                    out.append(m)
                if since_id is not None and int(since_id) > 0:
                    self.last_read_error = "ocr_fallback_since_id_ignored"
                if limit is not None and int(limit) > 0:
                    out = out[-int(limit):]
                return out
            # §1.4 读语义由通道自己保证：整数 id、id>since、升序、最多 limit；
            # 不能信 bridge 恰好按这个顺序返回，否则调用方会把旧消息再处理一遍。
            out = []
            for m in rows:
                try:
                    mid = int(m.get("id"))
                except (TypeError, ValueError):
                    # silent-ok: 没有整数 id 的 DB 脏行不能进游标；跳过，下一轮 bridge 再给
                    continue
                if since_id is not None and mid <= int(since_id):
                    continue
                m["id"] = mid
                out.append(m)
            out.sort(key=lambda m: m["id"])
            if limit is not None and int(limit) > 0:
                # 有 since：bridge 返回的是“最早 N 条”，只能取前 N，不能取后 N
                # （否则 backlog 会被跳过、游标却推进，消息永久丢）。
                # 无 since：bridge 返回“最新 N 条”，取后 N 等价，仍升序返回。
                out = out[:int(limit)] if since_id is not None else out[-int(limit):]
            return out
        except Exception as e:        # noqa: BLE001
            self.last_read_error = "%s: %s" % (type(e).__name__, e)
            self.log.warning("读消息失败（下一轮再试）：%s", e)
            return []

    # ---------------------------------------------------------------- 发
    @_records_result
    def send_file(self, chat: str, path: str, *, client_msg_id: str = "",
                  timeout: float | None = None) -> SendResult:
        """发本地文件；bridge 用 text/uri-list + Send。返回 unconfirmed 不伪报 sent。"""
        _cid = str(client_msg_id or "").strip() or uuid.uuid4().hex
        _lim = timeout or min(max(self.timeout, 10.0), 30.0)
        try:
            _sent_at = time.time()
            data = self._call("/send_file?to=%s&path=%s&client_msg_id=%s"
                              % (quote(chat), quote(path),
                                 quote(_cid)), _lim)
        except Exception as e:        # noqa: BLE001
            return SendResult(client_msg_id=_cid, status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT,
                              why="%s: %s" % (type(e).__name__, e))
        self.last_status = str(data.get("status") or "")
        if data.get("ok"):
            _why = "already_sent" if data.get("duplicate") else str(
                data.get("why") or "file_sent")
            if str(data.get("status") or "") == "sent":
                return SendResult(client_msg_id=_cid, status="sent", may_have_sent=True, why=_why)
            if not data.get("duplicate"):
                self._start_verify(chat, "", base_id=int(data.get("base_id") or 0),
                                   sent_at=_sent_at, kind="file")
            return SendResult(client_msg_id=_cid, status="unconfirmed", may_have_sent=True,
                              code=E_UNCONFIRMED, why=_why)
        return SendResult(client_msg_id=_cid, status="not_sent", may_have_sent=False,
                          code=E_NOT_SENT,
                          why=str(data.get("why") or "file_not_sent"))

    def send_file_async(self, chat: str, path: str, *,
                        client_msg_id: str = "") -> dict:
        """异步发文件：返回 accepted+job_id，用 job() 查结果。"""
        _cid = str(client_msg_id or "").strip() or uuid.uuid4().hex
        data = self._call("/send_file?async=1&to=%s&path=%s&client_msg_id=%s"
                          % (quote(chat), quote(path), quote(_cid)), 10.0)
        if isinstance(data, dict):
            data["client_msg_id"] = _cid
        return data

    def send_image_async(self, chat: str, path: str, *,
                         client_msg_id: str = "") -> dict:
        """异步发图片：返回 accepted+job_id，用 job() 查结果。"""
        _cid = str(client_msg_id or "").strip() or uuid.uuid4().hex
        data = self._call("/send_image?async=1&to=%s&path=%s&client_msg_id=%s"
                          % (quote(chat), quote(path), quote(_cid)), 10.0)
        if isinstance(data, dict):
            data["client_msg_id"] = _cid
        return data

    def job(self, job_id: str) -> dict:
        """查异步发送任务；任务不存在返回 job:None。"""
        return self._call("/job?id=%s" % quote(job_id), 10.0)

    @_records_result
    def send_image(self, chat: str, path: str, *, client_msg_id: str = "",
                   timeout: float | None = None) -> SendResult:
        """发原生图片；bridge 剪贴板 image/png + 粘贴 + Send。"""
        _cid = str(client_msg_id or "").strip() or uuid.uuid4().hex
        _lim = timeout or min(max(self.timeout, 10.0), 35.0)
        try:
            _sent_at = time.time()
            data = self._call("/send_image?to=%s&path=%s&client_msg_id=%s"
                              % (quote(chat), quote(path),
                                 quote(_cid)), _lim)
        except Exception as e:        # noqa: BLE001
            return SendResult(client_msg_id=_cid, status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT,
                              why="%s: %s" % (type(e).__name__, e))
        self.last_status = str(data.get("status") or "")
        if data.get("ok"):
            _why = "already_sent" if data.get("duplicate") else str(
                data.get("why") or "image_sent")
            if str(data.get("status") or "") == "sent":
                return SendResult(client_msg_id=_cid, status="sent", may_have_sent=True,
                                  why=_why)
            if not data.get("duplicate"):
                self._start_verify(chat, "", base_id=int(data.get("base_id") or 0),
                                   sent_at=_sent_at, kind="image")
            return SendResult(client_msg_id=_cid, status="unconfirmed", may_have_sent=True,
                              code=E_UNCONFIRMED, why=_why)
        return SendResult(client_msg_id=_cid, status="not_sent", may_have_sent=False,
                          code=E_NOT_SENT,
                          why=str(data.get("why") or "image_not_sent"))

    @_records_result
    def send_voice(self, chat: str, path: str, *, client_msg_id: str = "",
                   timeout: float | None = None) -> SendResult:
        """发原生语音：bridge 点录音、灌 TTS、回车。返回 unconfirmed 不伪报 sent。"""
        _cid = str(client_msg_id or "").strip() or uuid.uuid4().hex
        # 长 WAV 会被 bridge 按 50s 分片逐条发，事务必须等完所有分片。
        _lim = timeout or 340.0
        try:
            _sent_at = time.time()
            data = self._call("/send_voice?to=%s&path=%s&client_msg_id=%s"
                              % (quote(chat), quote(path),
                                 quote(_cid)), _lim)
        except Exception as e:        # noqa: BLE001
            return SendResult(client_msg_id=_cid, status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT,
                              why="%s: %s" % (type(e).__name__, e))
        self.last_status = str(data.get("status") or "")
        if data.get("ok"):
            _why = "already_sent" if data.get("duplicate") else str(
                data.get("why") or "voice_sent")
            _st = str(data.get("status") or "unconfirmed")
            if _st == "sent":
                return SendResult(client_msg_id=_cid, status="sent", may_have_sent=True,
                                  code="", why=_why)
            if _st == "maybe_sent":
                return SendResult(client_msg_id=_cid, status="maybe_sent", may_have_sent=True,
                                  code=E_MAYBE_SENT, why=_why)
            if not data.get("duplicate"):
                self._start_verify(chat, "", base_id=int(data.get("base_id") or 0),
                                   sent_at=_sent_at, kind="voice")
            return SendResult(client_msg_id=_cid, status="unconfirmed", may_have_sent=True,
                              code=E_UNCONFIRMED, why=_why)
        return SendResult(client_msg_id=_cid, status="not_sent", may_have_sent=False,
                          code=E_NOT_SENT,
                          why=str(data.get("why") or "voice_not_sent"))

    def _send_once(self, req: SendRequest) -> SendResult:
        """单次平台动作：只尝试一次，不重试、不 sleep。"""
        if len(req.parts) > 1:
            return SendResult(client_msg_id=req.client_msg_id, status="not_sent",
                              may_have_sent=False, code=E_NOT_SENT,
                              why="multi_part_unsupported")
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
            return SendResult(client_msg_id=req.client_msg_id, status="sent", may_have_sent=True, why="empty")
        chat = req.chat_id or DEFAULT_CHAT
        try:
            # 发送最多等 15 秒：超过就当"可能已发"（不重投），别让发送线程挂太久
            _send_lim = (self.send_timeout if self.send_timeout
                         else min(max(self.timeout, 10.0), 15.0))
            _sent_at = time.time()
            data = self._call("/send?to=%s&text=%s&client_msg_id=%s" % (
                quote(chat), quote(txt), quote(req.client_msg_id or "")), _send_lim)
        except Exception as e:      # noqa: BLE001
            self.log.warning("[%s] bridge 发送异常（当作可能已发）：%s", chat, e)
            return SendResult(client_msg_id=req.client_msg_id, status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT, why="%s: %s" % (type(e).__name__, e))
        self.last_status = str(data.get("status") or "")
        _why = ("already_sent" if data.get("duplicate")
                else str(data.get("why") or ""))
        if self.last_status == "sent":
            # bridge 的 sent 也带 may_have_sent=True；先判 sent，
            # 否则会被下面的分支当成 maybe_sent，日志写“发送没成功”。
            return SendResult(client_msg_id=req.client_msg_id, status="sent", may_have_sent=True,
                              platform_id=str(data.get("msg_id") or ""),
                              why=_why)
        if data.get("may_have_sent"):
            status = self.last_status
            if status == "unconfirmed":
                self.log.info("[%s] bridge 说 unconfirmed（回车已注入，**窗口级未确认**；不重投）", chat)
                if not data.get("duplicate"):
                    self._start_verify(chat, txt,
                                       base_id=int(data.get("base_id") or 0),
                                       sent_at=float(data.get("sent_at") or _sent_at))
                return SendResult(client_msg_id=req.client_msg_id, status="unconfirmed", may_have_sent=True,
                                  code=E_UNCONFIRMED, why=_why)
            self.log.warning("[%s] bridge 说 %s（可能已发，不重投）：%s",
                             chat, status or "?", data.get("why") or "")
            return SendResult(client_msg_id=req.client_msg_id, status="maybe_sent", may_have_sent=True,
                              code=E_MAYBE_SENT, why=_why)
        if data.get("ok"):
            return SendResult(client_msg_id=req.client_msg_id, status="sent", may_have_sent=True,
                              platform_id=str(data.get("msg_id") or ""),
                              why=str(data.get("why") or ""))
        self.log.warning("[%s] bridge 说没发出去：%s", chat, data.get("why") or data)
        _why = str(data.get("why") or "")
        _low = _why.lower()
        # 把 bridge 的原因映射成稳定 code（供调用方决定退避）
        if "limit" in _low or "rate" in _low or "too many" in _low:
            _code = E_LIMIT
        elif "offline" in _low or "no_bridge" in _low or "connect" in _low:
            _code = E_OFFLINE
        else:
            _code = E_NOT_SENT
        return SendResult(client_msg_id=req.client_msg_id, status="not_sent", may_have_sent=False,
                          code=_code, why=_why)

    def send(self, req: SendRequest) -> SendResult:
        """标准通道发送：只走一次平台动作，结果一律 `SendResult`。"""
        try:
            res = self._send_once(req)
        except Exception as e:      # noqa: BLE001
            res = SendResult(client_msg_id=req.client_msg_id,
                             status="maybe_sent", may_have_sent=True,
                             code=E_MAYBE_SENT,
                             why="%s: %s" % (type(e).__name__, e))
        self.last_result = res
        self.last_status = res.status
        return res

    @staticmethod
    def _verify_match(rows, base_id: int, sent_at: float, txt: str,
                      kind: str = "text") -> bool:
        """只认发送基线之后、发送时间之后的消息，不靠历史同文猜。"""
        want = (txt or "").strip()
        for m in rows or []:
            if str(m.get("side") or "") != "me":
                continue
            try:
                mid = int(m.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if base_id and mid <= int(base_id):
                continue
            if not base_id and mid <= 0:
                continue
            try:
                at = float(m.get("time") or 0)
            except (TypeError, ValueError):
                at = 0.0
            if at and at < float(sent_at) - 2.0:
                continue
            if kind != "text":
                if str(m.get("kind") or "") != kind:
                    continue
            elif want and str(m.get("text") or "").strip() != want:
                continue
            return True
        return False

    def _start_verify(self, chat: str, txt: str, *, base_id: int = 0,
                      sent_at: float | None = None, kind: str = "text") -> None:
        """unconfirmed 后过 `verify_delay` 秒查库：按发送基线之后的消息确认。

        只做判定（`verify_status`），不重投；调用方根据它决定是否推进游标
        （missing 时游标不推进，重启会重放）。多个核实线程用代次隔离，
        后一次发送不会被前一次线程覆盖。
        """
        sent_at = float(sent_at if sent_at is not None else time.time())
        with self._verify_lock:
            self._verify_gen += 1
            gen = self._verify_gen
            self.verify_pending = True
            self.verify_status = ""

        def _work() -> None:
            found = False
            try:
                for attempt in range(max(1, int(self.verify_tries))):
                    time.sleep(max(0.05, float(self.verify_delay if attempt == 0
                                                else self.verify_gap)))
                    rows = self.messages(chat, 80,
                                         base_id if base_id else None)
                    if self._verify_match(rows, base_id, sent_at, txt, kind):
                        found = True
                        break
                if not found:
                    self.log.warning(
                        "[%s] unconfirmed 且重试%d次库里仍没有这条（按 id/time 核实）",
                        chat, max(1, int(self.verify_tries)))
            except Exception as e:      # noqa: BLE001
                # silent-ok: 核实失败不能影响发送结果（只影响游标决定）
                self.log.debug("unconfirmed 回声核实失败：%s", e)
            finally:
                with self._verify_lock:
                    if self._verify_gen == gen:
                        self.verify_status = "ok" if found else "missing"
                        self.verify_pending = False

        threading.Thread(target=_work, name="bridge-verify", daemon=True).start()

    # ---------------------------------------------------------------- 契约读/健康
    def poll(self, chat_id: str, since: int | None = None,
             limit: int = 50) -> list[Event]:
        rows = self.messages(chat_id, limit, since)
        out: list[Event] = []
        for m in rows or []:
            if not isinstance(m, dict):
                continue
            out.append(Event(chat_id=chat_id,
                             kind=str(m.get("kind") or "text"),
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
        """本对象最近一次发送状态，不是 bridge 健康。

        无副作用、非阻塞；`alive != ready`：上一次发送有 fail 就是 degraded。
        要判断 bridge/WSL 是否活着，用 `bridge_health()`。
        """
        _res = self.last_result
        _bad = bool(_res is not None and not _res.ok)
        if _res is None and self.last_status in ("not_sent", "maybe_sent"):
            _bad = True
        return {"name": self.name,
                "state": "degraded" if _bad else "ready",
                "last_status": self.last_status,
                "last_code": str(getattr(_res, "code", "") or ""),
                "timeouts": int(self._timeouts or 0)}


    def bridge_health(self) -> dict:
        """读取 bridge 的 `/health`；失败不抛异常，返回 ok=False + kind。

        kind: timeout | connect | http | bad_json。请求带当前 token（_call 负责）。
        """
        timeout = min(max(float(self.timeout), 1.0), 5.0)
        try:
            data = self._call("/health", timeout)
        except TimeoutError as e:
            return {"ok": False, "err": str(e), "kind": "timeout"}
        except HTTPError as e:
            return {"ok": False, "err": "HTTP %s: %s" % (e.code, e.reason),
                    "kind": "http"}
        except (URLError, ConnectionError, OSError) as e:
            return {"ok": False, "err": str(e), "kind": "connect"}
        except ValueError as e:
            return {"ok": False, "err": str(e), "kind": "bad_json"}
        except Exception as e:      # noqa: BLE001
            return {"ok": False, "err": "%s: %s" % (type(e).__name__, e),
                    "kind": "connect"}
        if not isinstance(data, dict):
            return {"ok": False, "err": "invalid health response",
                    "kind": "bad_json"}
        return data

    # ---------------------------------------------------------------- 节奏
    def human_delay(self, out: str, incoming_chars: int = 0) -> float:
        """本仓库不绑定具体对话节奏；调用方可覆盖。"""
        return 1.0

    def now(self) -> float:
        return time.time()
