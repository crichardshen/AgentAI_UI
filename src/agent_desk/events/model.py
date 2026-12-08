"""内部统一事件模型（M1 4.7）。

M1 事件子集：``snapshot``、``session.status``、``turn.start``、``message.delta``、
``thought.delta``、``tool.start``、``tool.update``、``tool.end``、``permission.request``、
``turn.end``、``error``、``heartbeat``、``unknown``。
事件 ``id`` 全局单调递增，SSE ``id:`` 直接使用该值（FR-31）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

EVENT_TYPES: frozenset[str] = frozenset({
    "snapshot",
    "session.status",
    "turn.start",
    "message.delta",
    "thought.delta",
    "tool.start",
    "tool.update",
    "tool.end",
    "permission.request",
    "permission.resolved",
    "plan.update",
    "usage",
    "turn.summary",
    "turn.end",
    "error",
    "heartbeat",
    "unknown",
})

# 单事件 payload 上限 256KB（M1 4.7 / FR-33 的 M1 子集）。
PAYLOAD_LIMIT = 256 * 1024


@dataclass
class Event:
    id: int
    session_id: str
    type: str
    payload: dict[str, Any]
    ts: float
    turn_id: str | None = None

    def to_sse_data(self) -> dict:
        return {
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "seq": self.id,
            "ts": self.ts,
            "payload": self.payload,
        }

    def to_jsonl(self) -> str:
        return json.dumps(
            {"id": self.id, "ts": self.ts, "type": self.type, "turn_id": self.turn_id,
             "payload": self.payload},
            ensure_ascii=False,
        )

    @classmethod
    def from_row(cls, row: dict) -> Event:
        try:
            payload = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            payload = {"raw": row.get("payload_json")}
        return cls(
            id=int(row["id"]),
            session_id=row["session_id"],
            type=row["type"],
            payload=payload,
            ts=row.get("ts") or 0.0,
            turn_id=row.get("turn_id"),
        )


def truncate_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """超过上限则截断并置 ``truncated: true``。"""
    try:
        encoded = json.dumps(payload, ensure_ascii=False)
    except (ValueError, TypeError):
        return {"raw": str(payload)[:1024], "truncated": True}
    if len(encoded.encode("utf-8")) <= PAYLOAD_LIMIT:
        return payload
    return {"data": encoded[: PAYLOAD_LIMIT // 4], "truncated": True}


@dataclass
class Subscriber:
    """SSE 订阅者：队列 + 截断标记（慢消费者丢增量保留最终态）。"""

    queue: Any
    truncated: bool = field(default=False)
