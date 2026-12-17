#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Message types shared by the bridge and client.

The data model describes what the bridge and client exchange: inbound
events, outbound text/file/image/voice parts, and send results.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

SENT = "sent"
UNCONFIRMED = "unconfirmed"
MAYBE_SENT = "maybe_sent"
NOT_SENT = "not_sent"
FAILED = "failed"
STATUSES = (SENT, UNCONFIRMED, MAYBE_SENT, NOT_SENT, FAILED)

E_NOT_SENT = "NOT_SENT"
E_MAYBE_SENT = "MAYBE_SENT"
E_UNCONFIRMED = "UNCONFIRMED"
E_OFFLINE = "OFFLINE"
E_LIMIT = "LIMIT"
E_TIMEOUT = "TIMEOUT"
E_UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class Part:
    """One segment of an outbound message."""
    type: str = "text"
    text: str = ""
    path: str = ""
    meta: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        out = {"type": self.type}
        if self.text:
            out["text"] = self.text
        if self.path:
            out["path"] = self.path
        if self.meta:
            out["meta"] = dict(self.meta)
        return out

    @classmethod
    def from_dict(cls, d: dict) -> "Part":
        d = d or {}
        return cls(type=str(d.get("type") or "text"),
                   text=str(d.get("text") or ""),
                   path=str(d.get("path") or ""),
                   meta=dict(d.get("meta") or {}))


@dataclass(frozen=True)
class Event:
    """One inbound message (JSON-serializable)."""
    chat_id: str
    kind: str = "text"
    text: str = ""
    sender_id: str = ""
    sender_name: str = ""
    at: float = 0.0
    is_self: bool = False
    dedupe_key: str = ""
    raw: dict | None = None

    def to_dict(self) -> dict:
        out = {"chat_id": self.chat_id, "kind": self.kind, "text": self.text,
               "sender_id": self.sender_id, "sender_name": self.sender_name,
               "at": self.at, "is_self": self.is_self,
               "dedupe_key": self.dedupe_key}
        if self.raw is not None:
            out["raw"] = self.raw
        return out

    @classmethod
    def from_dict(cls, d: dict) -> "Event":
        d = d or {}
        return cls(chat_id=str(d.get("chat_id") or ""),
                   kind=str(d.get("kind") or "text"),
                   text=str(d.get("text") or ""),
                   sender_id=str(d.get("sender_id") or ""),
                   sender_name=str(d.get("sender_name") or ""),
                   at=float(d.get("at") or 0.0),
                   is_self=bool(d.get("is_self")),
                   dedupe_key=str(d.get("dedupe_key") or ""),
                   raw=d.get("raw"))


@dataclass(frozen=True)
class SendRequest:
    """One outbound request; client_msg_id is the idempotency key."""
    chat_id: str
    parts: tuple[Part, ...] = ()
    client_msg_id: str = ""

    def __post_init__(self) -> None:
        if not self.client_msg_id:
            object.__setattr__(self, "client_msg_id", uuid.uuid4().hex)

    @classmethod
    def text(cls, chat_id: str, text: str, *, client_msg_id: str = "") -> "SendRequest":
        return cls(chat_id=chat_id, parts=(Part(type="text", text=text),),
                   client_msg_id=client_msg_id)

    @classmethod
    def file(cls, chat_id: str, path: str, *, client_msg_id: str = "") -> "SendRequest":
        return cls(chat_id=chat_id, parts=(Part(type="file", path=str(path)),),
                   client_msg_id=client_msg_id)

    @classmethod
    def image(cls, chat_id: str, path: str, *, client_msg_id: str = "") -> "SendRequest":
        return cls(chat_id=chat_id, parts=(Part(type="image", path=str(path)),),
                   client_msg_id=client_msg_id)

    @classmethod
    def voice(cls, chat_id: str, path: str, *, client_msg_id: str = "") -> "SendRequest":
        return cls(chat_id=chat_id, parts=(Part(type="voice", path=str(path)),),
                   client_msg_id=client_msg_id)

    def text_of(self) -> str:
        return "".join(p.text for p in self.parts
                       if p.type == "text" and p.text)

    def to_dict(self) -> dict:
        return {"chat_id": self.chat_id, "client_msg_id": self.client_msg_id,
                "parts": [p.to_dict() for p in self.parts]}

    @classmethod
    def from_dict(cls, d: dict) -> "SendRequest":
        d = d or {}
        return cls(chat_id=str(d.get("chat_id") or ""),
                   parts=tuple(Part.from_dict(p) for p in (d.get("parts") or [])),
                   client_msg_id=str(d.get("client_msg_id") or ""))


@dataclass(frozen=True)
class SendResult:
    """Result of one send attempt; it does not decide retries."""
    status: str = SENT
    may_have_sent: bool = False
    platform_id: str = ""
    retry_after: float = 0.0
    code: str = ""
    why: str = ""
    client_msg_id: str = ""

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError("unknown send status: %r" % (self.status,))

    @property
    def ok(self) -> bool:
        return self.status in (SENT, UNCONFIRMED)

    def to_dict(self) -> dict:
        return {"status": self.status, "may_have_sent": self.may_have_sent,
                "platform_id": self.platform_id, "retry_after": self.retry_after,
                "code": self.code, "why": self.why,
                "client_msg_id": self.client_msg_id}

    @classmethod
    def from_dict(cls, d: dict) -> "SendResult":
        d = d or {}
        return cls(status=str(d.get("status") or SENT),
                   may_have_sent=bool(d.get("may_have_sent")),
                   platform_id=str(d.get("platform_id") or ""),
                   retry_after=float(d.get("retry_after") or 0.0),
                   code=str(d.get("code") or ""), why=str(d.get("why") or ""),
                   client_msg_id=str(d.get("client_msg_id") or ""))


@runtime_checkable
class Channel(Protocol):
    """Minimal interface an upper layer needs."""
    name: str
    caps: dict

    def send(self, req: SendRequest) -> SendResult: ...
    def poll(self, chat_id: str, since: int | None = None,
             limit: int = 50) -> list[Event]: ...
    def health(self) -> dict: ...
