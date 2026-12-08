"""工具事件归一化与状态机（M2 4.2 / 4.3 / M2-03）。

- 状态单向：``pending → in_progress → completed|failed|cancelled``，另有 ``unknown``；
  终态不可回退，迟到更新只合并 ``content``/``rawOutput`` 并记 ``conflict_resolved``；
- 幂等键 ``(session_id, toolCallId, revision)``：字段完全一致的重复帧丢弃；
- 缺字段降级：``toolCallId`` 合成 ``<turn_id>#<序号>`` 并标 ``synthetic_id``；
  ``title``/``kind`` 缺失归 ``other``；首见即终态补 ``started_at=ended_at`` 标 ``timing_inferred``；
- ``content`` 按 ``type`` 分派：``text`` 保留文本、``diff`` 交 :class:`DiffService`、其余保留原始。
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

from agent_desk.events.normalize import normalize_update
from agent_desk.tools.diff_service import DiffService

# ---- 内部工具状态（4.2） ----
PENDING = "pending"
IN_PROGRESS = "in_progress"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
UNKNOWN = "unknown"

TERMINAL_STATUS = frozenset({COMPLETED, FAILED, CANCELLED, UNKNOWN})

# 合法单向迁移（非终态 → 更靠后或补终态）。
_ALLOWED: dict[str, set[str]] = {
    PENDING: {IN_PROGRESS, COMPLETED, FAILED, CANCELLED, UNKNOWN},
    IN_PROGRESS: {COMPLETED, FAILED, CANCELLED, UNKNOWN},
}

_STATUS_MAP = {
    "pending": PENDING,
    "in_progress": IN_PROGRESS,
    "inprogress": IN_PROGRESS,
    "running": IN_PROGRESS,
    "started": IN_PROGRESS,
    "completed": COMPLETED,
    "complete": COMPLETED,
    "success": COMPLETED,
    "succeeded": COMPLETED,
    "failed": FAILED,
    "failure": FAILED,
    "error": FAILED,
    "cancelled": CANCELLED,
    "canceled": CANCELLED,
}

KIND_OTHER = "other"
_KIND_MAP = {
    "read": "read",
    "edit": "edit",
    "write": "edit",
    "execute": "execute",
    "exec": "execute",
    "shell": "execute",
    "search": "search",
    "fetch": "fetch",
    "think": "think",
}

MAX_CONTENT_BYTES = 256 * 1024
ERROR_SUMMARY_LIMIT = 512


def map_status(raw: Any) -> str:
    if not raw:
        return UNKNOWN
    return _STATUS_MAP.get(str(raw).strip().lower(), UNKNOWN)


def map_kind(raw: Any) -> str:
    if not raw:
        return KIND_OTHER
    return _KIND_MAP.get(str(raw).strip().lower(), KIND_OTHER)


def _advance(current: str, incoming: str) -> tuple[str, bool]:
    """返回 (新状态, 是否忽略本次状态变更)。终态不可回退。"""
    if current in TERMINAL_STATUS:
        return current, True
    if incoming == current:
        return current, True
    if incoming in _ALLOWED.get(current, set()):
        return incoming, False
    if incoming in TERMINAL_STATUS:
        return incoming, False
    return current, True


def _fingerprint(update: dict) -> str:
    keys = ("title", "kind", "status", "content", "rawInput", "rawOutput", "locations")
    subset = {k: update.get(k) for k in keys if k in update}
    try:
        blob = json.dumps(subset, ensure_ascii=False, sort_keys=True, default=str)
    except (ValueError, TypeError):
        blob = str(subset)
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()


@dataclass
class ToolCard:
    """单张工具卡片的合并状态。"""

    tool_call_id: str
    title: str = ""
    kind: str = KIND_OTHER
    status: str = PENDING
    raw_input: Any = None
    raw_output: Any = None
    content: list[dict] = field(default_factory=list)
    diffs: list[dict] = field(default_factory=list)
    locations: list = field(default_factory=list)
    extras: dict = field(default_factory=dict)
    error: str | None = None
    started_at: float | None = None
    ended_at: float | None = None
    synthetic_id: bool = False
    timing_inferred: bool = False
    truncated: bool = False
    conflict_resolved: bool = False
    revision: int = 0
    last_fingerprint: str | None = None

    def flag_summary(self) -> dict[str, bool]:
        return {
            "synthetic_id": self.synthetic_id,
            "timing_inferred": self.timing_inferred,
            "truncated": self.truncated,
            "conflict_resolved": self.conflict_resolved,
        }

    def to_payload(self) -> dict[str, Any]:
        duration = None
        if self.started_at is not None and self.ended_at is not None and not self.timing_inferred:
            duration = max(0.0, (self.ended_at - self.started_at) * 1000.0)
        return {
            "tool_call_id": self.tool_call_id,
            "title": self.title,
            "kind": self.kind,
            "status": self.status,
            "raw_input": self.raw_input,
            "raw_output": self.raw_output,
            "content": self.content,
            "diffs": self.diffs,
            "locations": self.locations,
            "extras": self.extras,
            "error": self.error,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": round(duration, 1) if duration is not None else None,
            "flags": self.flag_summary(),
            "revision": self.revision,
        }


class ToolNormalizer:
    """单个会话内的工具状态归并器（有状态、非并发安全，由会话锁串行保证）。"""

    _KNOWN_FIELDS: ClassVar[frozenset[str]] = frozenset({
        "sessionUpdate", "toolCallId", "title", "kind", "status",
        "content", "rawInput", "rawOutput", "locations",
    })

    def __init__(self, session_id: str, *, clock: Callable[[], float] = time.time,
                 diff_service: DiffService | None = None) -> None:
        self.session_id = session_id
        self._cards: dict[str, ToolCard] = {}
        self._seq = 0
        self._order: list[str] = []
        self._clock = clock
        self._diff = diff_service or DiffService()

    # ---- 入口 -----------------------------------------------------------
    def ingest(self, params: dict) -> list[tuple[str, dict[str, Any]]]:
        """处理一条 ``session/update`` params，返回要发布的事件列表（可能为空）。"""
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind not in ("tool_call", "tool_call_update"):
            return normalize_update(params)
        turn_id = params.get("turnId") or params.get("turn_id") or "current"
        return self._ingest_tool(update, turn_id=turn_id, is_start=kind == "tool_call")

    # ---- 工具帧处理 -----------------------------------------------------
    def _ingest_tool(self, update: dict, *, turn_id: str,
                     is_start: bool) -> list[tuple[str, dict[str, Any]]]:
        raw_id = update.get("toolCallId")
        synthetic = not raw_id
        if synthetic:
            self._seq += 1
            tool_call_id = f"{turn_id}#{self._seq}"
        else:
            tool_call_id = str(raw_id)

        card = self._cards.get(tool_call_id)
        first_seen = card is None
        if card is None:
            card = ToolCard(tool_call_id=tool_call_id, synthetic_id=synthetic)
            self._cards[tool_call_id] = card
            self._order.append(tool_call_id)

        fingerprint = _fingerprint(update)
        if fingerprint == card.last_fingerprint:
            return []  # 幂等：字段完全一致的重复帧丢弃
        card.last_fingerprint = fingerprint
        card.revision += 1

        # 状态推进
        incoming_status = map_status(update.get("status"))
        if is_start and incoming_status == UNKNOWN and "status" not in update:
            incoming_status = PENDING
        prev_status = card.status
        card.status, ignored = _advance(card.status, incoming_status)
        if ignored and incoming_status != card.status and prev_status in TERMINAL_STATUS:
            card.conflict_resolved = True

        # 首见即终态：补 startedAt=endedAt
        ts = self._clock()
        if first_seen:
            if card.status in TERMINAL_STATUS:
                card.started_at = ts
                card.ended_at = ts
                card.timing_inferred = True
            else:
                card.started_at = ts
        if card.status in TERMINAL_STATUS and card.ended_at is None:
            card.ended_at = ts

        # 字段合并
        if update.get("title"):
            card.title = str(update["title"])
        if update.get("kind"):
            card.kind = map_kind(update["kind"])
        if "rawInput" in update and update["rawInput"] is not None:
            card.raw_input = update["rawInput"]
        if "rawOutput" in update and update["rawOutput"] is not None:
            card.raw_output = update["rawOutput"]
        if "content" in update and update["content"] is not None:
            self._merge_content(card, update["content"])
        if update.get("locations"):
            self._merge_locations(card, update["locations"])
        for key, value in update.items():
            if key not in self._KNOWN_FIELDS:
                card.extras[key] = value

        # 标题/kind 缺省降级
        if not card.title:
            card.title = card.kind if card.kind != KIND_OTHER else KIND_OTHER

        # diff 兜底（来源 2：rawInput 可解析的写入内容）
        self._maybe_diff_from_input(card)

        # failed：错误摘要
        if card.status == FAILED and card.error is None:
            card.error = self._error_summary(card)

        evt_type = self._event_type(card, is_start=is_start)
        return [(evt_type, card.to_payload())]

    @staticmethod
    def _event_type(card: ToolCard, *, is_start: bool) -> str:
        if card.status in TERMINAL_STATUS:
            return "tool.end"
        if is_start and card.status == PENDING:
            return "tool.start"
        return "tool.update"

    # ---- content / diff -------------------------------------------------
    def _merge_content(self, card: ToolCard, content: Any) -> None:
        items, diffs = self._build_content(content)
        # content 后到覆盖（4.3）
        card.content = items
        if diffs:
            card.diffs = diffs
        if items and any(i.get("truncated") for i in items):
            card.truncated = True

    def _build_content(self, content: Any) -> tuple[list[dict], list[dict]]:
        items: list[dict] = []
        diffs: list[dict] = []
        for entry in self._iter_content(content):
            if not isinstance(entry, dict):
                items.append({"type": "text", "text": str(entry)[:MAX_CONTENT_BYTES]})
                continue
            ctype = entry.get("type")
            if ctype == "diff":
                built = self._diff_from_content(entry)
                diffs.append(built)
                items.append({
                    "type": "diff", "path": built.get("path"),
                    "added": built.get("added"), "deleted": built.get("deleted"),
                    "verified": built.get("verified"), "binary": built.get("binary"),
                    "truncated": built.get("truncated"),
                })
            elif ctype in ("text", None) and "text" in entry:
                items.append({"type": "text", "text": str(entry.get("text") or "")[:MAX_CONTENT_BYTES]})
            elif ctype == "content":
                sub, sub_diff = self._build_content(entry.get("content"))
                items.extend(sub)
                diffs.extend(sub_diff)
            else:
                items.append({"type": "raw", "raw": entry})
        return items, diffs

    def _iter_content(self, content: Any) -> list:
        if isinstance(content, list):
            return list(content)
        if content is None:
            return []
        return [content]

    def _diff_from_content(self, entry: dict) -> dict:
        path = str(entry.get("path") or entry.get("file") or "")
        old_text = entry.get("oldText")
        new_text = entry.get("newText")
        patch = entry.get("patch") or entry.get("diff")
        if old_text is None and new_text is None and patch:
            # 只有 patch，无法在缺 old 文本时自检；标未校验。
            return {"path": path, "kind": "modify", "old_path": None, "added": 0, "deleted": 0,
                    "verified": False, "binary": False, "truncated": False,
                    "rename_uncertain": False, "patch": str(patch),
                    "old_sha256": "", "new_sha256": ""}
        return self._diff.build(
            path=path, old_text=old_text or "", new_text=new_text or "",
            kind=entry.get("kind"), old_path=entry.get("oldPath"),
        )

    def _maybe_diff_from_input(self, card: ToolCard) -> None:
        if card.diffs:
            return
        raw = card.raw_input
        if not isinstance(raw, dict):
            return
        path = raw.get("file_path") or raw.get("path") or raw.get("file")
        if isinstance(raw.get("old_string"), str) or isinstance(raw.get("new_string"), str):
            old = str(raw.get("old_string") or "")
            new = str(raw.get("new_string") or "")
            card.diffs = [self._diff.build(path=str(path or ""), old_text=old, new_text=new)]
        elif path and isinstance(raw.get("content"), str):
            card.diffs = [self._diff.build(path=str(path), old_text="", new_text=raw["content"])]

    # ---- locations / 错误摘要 -------------------------------------------
    def _merge_locations(self, card: ToolCard, locations: Any) -> None:
        if not isinstance(locations, list):
            return
        seen = {self._loc_key(x) for x in card.locations}
        for loc in locations:
            key = self._loc_key(loc)
            if key not in seen:
                card.locations.append(loc)
                seen.add(key)

    @staticmethod
    def _loc_key(loc: Any) -> str:
        if isinstance(loc, dict):
            return str(loc.get("path") or loc.get("uri") or loc)
        return str(loc)

    @staticmethod
    def _error_summary(card: ToolCard) -> str:
        text = ""
        if card.raw_output is not None:
            text = str(card.raw_output)
        elif card.content:
            text = " ".join(str(i.get("text") or i.get("raw") or "") for i in card.content)
        return text[:ERROR_SUMMARY_LIMIT]

    # ---- 收口 -----------------------------------------------------------
    def cancel_active(self, *, reason: str = "cancelled") -> list[tuple[str, dict[str, Any]]]:
        """把非终态工具置 ``cancelled``（用户停止 / Runtime 退出 / 会话删除）。"""
        events: list[tuple[str, dict[str, Any]]] = []
        ts = self._clock()
        for tool_call_id in self._order:
            card = self._cards[tool_call_id]
            if card.status in TERMINAL_STATUS:
                continue
            card.status = CANCELLED
            card.ended_at = ts
            card.error = reason
            card.revision += 1
            card.last_fingerprint = None
            events.append(("tool.end", card.to_payload()))
        return events

    def active_count(self) -> int:
        return sum(1 for c in self._cards.values() if c.status not in TERMINAL_STATUS)
