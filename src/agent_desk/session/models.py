"""会话与回合的数据模型。"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any


def new_id(prefix: str = "") -> str:
    """服务端短 UUID（M1 4.15）。"""
    raw = uuid.uuid4().hex[:12]
    return f"{prefix}{raw}" if prefix else raw


def now() -> float:
    return time.time()


@dataclass
class Session:
    id: str
    project_id: str | None
    title: str
    cwd: str
    status: str
    approval_mode: str = "plan"
    gemini_session_id: str | None = None
    model: str | None = None
    created_at: float = field(default_factory=now)
    updated_at: float = field(default_factory=now)
    last_error: str | None = None
    pinned: bool = False
    archived: bool = False
    pinned_at: float | None = None
    archived_at: float | None = None
    forked_from: str | None = None

    @classmethod
    def from_row(cls, row: dict) -> Session:
        return cls(
            id=row["id"],
            project_id=row.get("project_id"),
            title=row.get("title") or "未命名会话",
            cwd=row["cwd"],
            status=row["status"],
            approval_mode=row.get("approval_mode") or "plan",
            gemini_session_id=row.get("gemini_session_id"),
            model=row.get("model"),
            created_at=row.get("created_at") or now(),
            updated_at=row.get("updated_at") or now(),
            last_error=row.get("last_error"),
            pinned=bool(row.get("pinned")),
            archived=bool(row.get("archived")),
            pinned_at=row.get("pinned_at"),
            archived_at=row.get("archived_at"),
            forked_from=row.get("forked_from"),
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "title": self.title,
            "cwd": self.cwd,
            "status": self.status,
            "approval_mode": self.approval_mode,
            "model": self.model,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_error": self.last_error,
            "pinned": self.pinned,
            "archived": self.archived,
            "pinned_at": self.pinned_at,
            "archived_at": self.archived_at,
            "forked_from": self.forked_from,
        }


@dataclass
class Turn:
    id: str
    session_id: str
    seq: int
    prompt: str
    status: str
    client_request_id: str | None = None
    stop_reason: str | None = None
    started_at: float = field(default_factory=now)
    ended_at: float | None = None

    @classmethod
    def from_row(cls, row: dict) -> Turn:
        return cls(
            id=row["id"],
            session_id=row["session_id"],
            seq=int(row["seq"]),
            prompt=row["prompt"],
            status=row["status"],
            client_request_id=row.get("client_request_id"),
            stop_reason=row.get("stop_reason"),
            started_at=row.get("started_at") or now(),
            ended_at=row.get("ended_at"),
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "seq": self.seq,
            "status": self.status,
            "stop_reason": self.stop_reason,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }


@dataclass
class Project:
    id: str
    path: str
    name: str
    trusted: bool = False
    created_at: float = field(default_factory=now)
    last_opened_at: float | None = None

    @classmethod
    def from_row(cls, row: dict) -> Project:
        return cls(
            id=row["id"],
            path=row["path"],
            name=row.get("name") or row["path"],
            trusted=bool(row.get("trusted")),
            created_at=row.get("created_at") or now(),
            last_opened_at=row.get("last_opened_at"),
        )
