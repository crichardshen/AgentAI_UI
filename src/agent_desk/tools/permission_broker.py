"""审批 Broker：请求落库、决策回传、幂等、超时、多标签与规则记忆（M2 4.4 / M2-04）。

设计要点：
- **先落库后推送**：请求先写 ``permissions`` 表，再广播 ``permission.request``，断线可恢复；
- **单次生效**：以 ``request_id`` 作为 ``decision_id`` 幂等；重复提交同选项返回首次结果，
  不同选项返回 409 语义；
- **绝不静默允许**：超时按拒绝处理（存在 ``reject_once`` 则回传之，否则 ``cancelled``）；
- **规则记忆**：仅记录显式 ``allow_always``/``reject_always``，命中时只预选、不自动回传。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agent_desk.db.store import Store
from agent_desk.errors import AppError
from agent_desk.events.bus import EventBus

DEFAULT_DEADLINE_SECONDS = 600.0
ARGS_DIGEST_LIMIT = 512

# 决策 kind 到记录规则的映射（仅显式 always 记规则）。
_ALWAYS_KINDS = {"allow_always": "allow", "reject_always": "reject"}
_ALLOW_KINDS = {"allow_once", "allow_always"}
_REJECT_KINDS = {"reject_once", "reject_always"}
KNOWN_KINDS = _ALLOW_KINDS | _REJECT_KINDS


@dataclass
class PendingPermission:
    request_id: str
    session_id: str
    turn_id: str | None
    tool_call_id: str | None
    tool_name: str | None
    tool_kind: str | None
    options: list[dict]
    created_at: float
    deadline_at: float
    future: asyncio.Future = field(repr=False, default=None)  # type: ignore[assignment]
    audit_id: str | None = None

    def option_by_id(self, option_id: str) -> dict | None:
        for opt in self.options:
            if opt.get("optionId") == option_id:
                return opt
        return None

    def to_public(self) -> dict:
        return {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "tool_kind": self.tool_kind,
            "options": [
                {"option_id": o.get("optionId"), "kind": o.get("kind"), "name": o.get("name")}
                for o in self.options
            ],
            "created_at": self.created_at,
            "deadline_at": self.deadline_at,
            "status": "pending",
        }


class PermissionBroker:
    def __init__(self, store: Store, bus: EventBus, *,
                 deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
                 publish: Callable[..., Any] | None = None,
                 set_waiting: Callable[[str, bool], Any] | None = None,
                 audit: Callable[..., Any] | None = None,
                 project_of: Callable[[str], Any] | None = None,
                 on_protocol_error: Callable[[str, str | None], Any] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._bus = bus
        self._deadline = deadline_seconds
        self._clock = clock
        # 由 SessionManager 注入的宿主回调（避免与 manager 模块级循环依赖）。
        self._publish = publish
        self._set_waiting = set_waiting
        self._audit = audit
        self._project_of = project_of
        self._on_protocol_error = on_protocol_error
        self._pending: dict[str, PendingPermission] = {}
        self._rules_cache: dict[str, list[dict]] = {}

    # ---- 宿主回调注入 ---------------------------------------------------
    def bind(self, *, publish, set_waiting, audit, project_of, on_protocol_error) -> None:
        self._publish = publish
        self._set_waiting = set_waiting
        self._audit = audit
        self._project_of = project_of
        self._on_protocol_error = on_protocol_error

    # ---- 请求（由 Runtime 反向请求触发） --------------------------------
    async def request(self, session_id: str, turn_id: str | None,
                      request: dict) -> dict:
        options = request.get("options") or []
        tool_call = request.get("toolCall") or {}
        request_id = _new_request_id(session_id, tool_call)

        # options 为空 = 协议异常：不猜意图，回传 cancelled 并让 Turn 失败。
        if not options:
            await self._record_protocol_error(session_id, turn_id, tool_call)
            return {"outcome": {"outcome": "cancelled"}}

        now = self._clock()
        deadline = now + self._deadline
        pending = PendingPermission(
            request_id=request_id,
            session_id=session_id,
            turn_id=turn_id,
            tool_call_id=tool_call.get("toolCallId"),
            tool_name=tool_call.get("title") or tool_call.get("kind"),
            tool_kind=tool_call.get("kind"),
            options=[_sanitize_option(o) for o in options],
            created_at=now,
            deadline_at=deadline,
            future=asyncio.get_running_loop().create_future(),
        )
        pending.audit_id = await self._write_pending(pending, tool_call)
        self._pending[request_id] = pending

        if self._set_waiting is not None:
            await _maybe_await(self._set_waiting(session_id, True))

        public = pending.to_public()
        public["preselect"] = await self._preselect(session_id, pending)
        await self._publish_event(session_id, turn_id, "permission.request", public)
        await self._audit_event("permission.request", session_id, {
            "request_id": request_id, "turn_id": turn_id,
            "tool_name": pending.tool_name, "tool_kind": pending.tool_kind,
            "options": [_option_kind(o) for o in pending.options],
            "args_digest": _args_digest(tool_call),
        })

        try:
            decision = await asyncio.wait_for(pending.future, timeout=self._deadline)
        except TimeoutError:
            decision = await self._timeout(pending)
        finally:
            self._pending.pop(request_id, None)
            if self._set_waiting is not None:
                await _maybe_await(self._set_waiting(session_id, False))

        return decision

    async def _timeout(self, pending: PendingPermission) -> dict:
        chosen = _pick_reject_option(pending.options)
        if chosen is None:
            await self._finalize(pending, decision="cancelled", decision_kind="cancelled",
                                 source="timeout")
            return {"outcome": {"outcome": "cancelled"}}
        option_id, kind = chosen
        await self._finalize(pending, decision=option_id, decision_kind=kind, source="timeout")
        return {"outcome": {"outcome": "selected", "optionId": option_id}}

    # ---- 决策（HTTP 提交） ----------------------------------------------
    async def decide(self, session_id: str, request_id: str, *,
                     option_id: str | None, decision_id: str | None,
                     decided_by: str | None) -> dict:
        row = await self._store.read_one(
            "SELECT * FROM permissions WHERE request_id=?", (request_id,)
        )
        if row is None or row["session_id"] != session_id:
            raise AppError("PERMISSION_NOT_FOUND", detail={"request_id": request_id})

        if row["status"] != "pending":
            # 幂等：同选项重复提交返回首次结果；不同选项 → 409。
            if row.get("decision") == option_id and option_id is not None:
                return {"request_id": request_id, "decision": row["decision"],
                        "decision_kind": row.get("decision_kind"),
                        "decision_source": row.get("decision_source"), "duplicate": True}
            raise AppError("PERMISSION_ALREADY_RESOLVED",
                           detail={"request_id": request_id, "decision": row.get("decision")})

        pending = self._pending.get(request_id)
        if pending is None:
            # 内存态缺失（后端重启等）但 DB 仍 pending：按失效处理，不静默放行。
            await self._store.write(
                "UPDATE permissions SET status='orphaned' WHERE request_id=?", (request_id,)
            )
            raise AppError("PERMISSION_NOT_FOUND", detail={"request_id": request_id,
                                                           "reason": "orphaned"})

        if option_id == "cancelled":
            kind = "cancelled"
        else:
            opt = pending.option_by_id(option_id or "")
            if opt is None:
                raise AppError("INVALID_PARAM", "option_id 不在 CLI 提供的选项内",
                               detail={"option_id": option_id})
            kind = str(opt.get("kind") or "unknown")

        await self._finalize(pending, decision=option_id, decision_kind=kind, source="user",
                             decided_by=decided_by, decision_id=decision_id)
        if not pending.future.done():
            if option_id == "cancelled":
                pending.future.set_result({"outcome": {"outcome": "cancelled"}})
            else:
                pending.future.set_result(
                    {"outcome": {"outcome": "selected", "optionId": option_id}}
                )
        return {"request_id": request_id, "decision": option_id, "decision_kind": kind,
                "decision_source": "user", "duplicate": False}

    # ---- 收口 -----------------------------------------------------------
    async def cancel_pending(self, session_id: str, *, source: str) -> None:
        """用户停止 → ``cancel``；Runtime 退出/会话删除 → 不回传，仅收口并广播。"""
        for request_id, pending in list(self._pending.items()):
            if pending.session_id != session_id:
                continue
            self._pending.pop(request_id, None)
            await self._finalize(pending, decision="cancelled", decision_kind="cancelled",
                                 source=source)
            if source == "cancel" and not pending.future.done():
                pending.future.set_result({"outcome": {"outcome": "cancelled"}})

    async def orphan_on_startup(self) -> int:
        """后端重启：未决审批统一置 ``orphaned``，不自动放行（4.8）。"""
        rows = await self._store.read("SELECT request_id, session_id FROM permissions "
                                      "WHERE status='pending'")
        for row in rows:
            await self._store.write(
                "UPDATE permissions SET status='orphaned' WHERE request_id=?", (row["request_id"],)
            )
            await self._publish_event(row["session_id"], None, "permission.resolved", {
                "request_id": row["request_id"], "decision": "cancelled",
                "decision_kind": "cancelled", "decision_source": "backend_restart",
                "orphaned": True,
            })
        return len(rows)

    # ---- 查询与规则 -----------------------------------------------------
    async def list_permissions(self, session_id: str) -> list[dict]:
        rows = await self._store.read(
            "SELECT * FROM permissions WHERE session_id=? ORDER BY created_at DESC LIMIT 100",
            (session_id,),
        )
        return [self._row_public(r) for r in rows]

    async def list_rules(self, project_id: str | None = None) -> list[dict]:
        if project_id:
            rows = await self._store.read(
                "SELECT * FROM permission_rules WHERE project_id=? ORDER BY created_at DESC",
                (project_id,),
            )
        else:
            rows = await self._store.read(
                "SELECT * FROM permission_rules ORDER BY created_at DESC"
            )
        return [_rule_public(r) for r in rows]

    async def delete_rule(self, rule_id: str) -> bool:
        row = await self._store.read_one("SELECT id FROM permission_rules WHERE id=?", (rule_id,))
        if row is None:
            return False
        await self._store.write("DELETE FROM permission_rules WHERE id=?", (rule_id,))
        self._rules_cache.clear()
        return True

    # ---- 内部 -----------------------------------------------------------
    async def _write_pending(self, pending: PendingPermission, tool_call: dict) -> str | None:
        audit_id = None
        await self._store.write(
            "INSERT INTO permissions(request_id, session_id, turn_id, tool_call_id, tool_name, "
            "tool_kind, options_json, args_digest, status, created_at, deadline_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (pending.request_id, pending.session_id, pending.turn_id, pending.tool_call_id,
             pending.tool_name, pending.tool_kind,
             json.dumps(pending.options, ensure_ascii=False),
             _args_digest(tool_call), "pending", pending.created_at, pending.deadline_at),
        )
        return audit_id

    async def _finalize(self, pending: PendingPermission, *, decision: str | None,
                        decision_kind: str, source: str, decided_by: str | None = None,
                        decision_id: str | None = None) -> None:
        ts = self._clock()
        await self._store.write(
            "UPDATE permissions SET status='resolved', decision=?, decision_kind=?, "
            "decision_source=?, decided_by=?, decided_at=? WHERE request_id=?",
            (decision, decision_kind, source, decided_by, ts, pending.request_id),
        )
        # 规则记忆：仅记录显式 always。
        rule_kind = _ALWAYS_KINDS.get(decision_kind)
        if rule_kind and pending.tool_name is not None:
            await self._remember_rule(pending, rule_kind)
        await self._publish_event(pending.session_id, pending.turn_id, "permission.resolved", {
            "request_id": pending.request_id,
            "decision": decision,
            "decision_kind": decision_kind,
            "decision_source": source,
            "decided_by": decided_by,
        })
        await self._audit_event("permission.decision", pending.session_id, {
            "request_id": pending.request_id, "decision": decision,
            "decision_kind": decision_kind, "decision_source": source,
            "decided_by": decided_by, "decision_id": decision_id,
            "tool_name": pending.tool_name, "tool_kind": pending.tool_kind,
            "elapsed_ms": round((ts - pending.created_at) * 1000.0, 1),
        })

    async def _remember_rule(self, pending: PendingPermission, decision: str) -> None:
        project_id = await self._safe_project(pending.session_id)
        rule = {
            "id": f"pr_{pending.request_id}",
            "project_id": project_id,
            "tool_kind": pending.tool_kind,
            "tool_name": pending.tool_name,
            "pattern": _rule_pattern(pending.options),
            "decision": decision,
            "created_at": self._clock(),
        }
        await self._store.write(
            "INSERT OR REPLACE INTO permission_rules(id, project_id, tool_kind, tool_name, "
            "pattern, decision, created_at) VALUES(?,?,?,?,?,?,?)",
            (rule["id"], rule["project_id"], rule["tool_kind"], rule["tool_name"],
             rule["pattern"], rule["decision"], rule["created_at"]),
        )
        self._rules_cache.clear()
        if self._audit is not None:
            await _maybe_await(self._audit("permission.rule_saved", pending.session_id, rule))

    async def _preselect(self, session_id: str, pending: PendingPermission) -> dict | None:
        """命中规则时只预选并提示"仍需确认"，不自动回传。"""
        project_id = await self._safe_project(session_id)
        rules = await self._rules_for(project_id)
        for rule in rules:
            if rule.get("tool_kind") and rule.get("tool_kind") != pending.tool_kind:
                continue
            if rule.get("tool_name") and rule.get("tool_name") != pending.tool_name:
                continue
            want = "allow" if rule["decision"] == "allow" else "reject"
            for opt in pending.options:
                kind = str(opt.get("kind") or "")
                if (want == "allow" and kind in _ALLOW_KINDS) or \
                        (want == "reject" and kind in _REJECT_KINDS):
                    return {"option_id": opt.get("optionId"), "need_confirm": True,
                            "rule_id": rule["id"]}
        return None

    async def _rules_for(self, project_id: str | None) -> list[dict]:
        key = project_id or ""
        if key in self._rules_cache:
            return self._rules_cache[key]
        rows = await self._store.read(
            "SELECT * FROM permission_rules WHERE project_id IS ? ORDER BY created_at DESC",
            (project_id,),
        )
        self._rules_cache[key] = rows
        return rows

    async def _safe_project(self, session_id: str) -> str | None:
        if self._project_of is None:
            return None
        try:
            return await _maybe_await(self._project_of(session_id))
        except Exception:  # noqa: BLE001 - 规则预选失败不应影响审批主流程
            return None

    async def _record_protocol_error(self, session_id: str, turn_id: str | None,
                                     tool_call: dict) -> None:
        await self._audit_event("permission.protocol_error", session_id, {
            "turn_id": turn_id, "tool_call_id": tool_call.get("toolCallId"),
        })
        await self._publish_event(session_id, turn_id, "permission.resolved", {
            "request_id": None, "decision": "cancelled", "decision_kind": "cancelled",
            "decision_source": "protocol_error",
        })
        if self._on_protocol_error is not None:
            await _maybe_await(self._on_protocol_error(session_id, turn_id))

    async def _publish_event(self, session_id: str, turn_id: str | None, type: str,
                             payload: dict) -> None:
        if self._publish is not None:
            await _maybe_await(self._publish(session_id, type, payload, turn_id))
        else:
            await self._bus.publish(session_id, type, payload, turn_id=turn_id)

    async def _audit_event(self, action: str, session_id: str, detail: dict) -> None:
        if self._audit is not None:
            await _maybe_await(self._audit(action, session_id, detail))

    @staticmethod
    def _row_public(row: dict) -> dict:
        try:
            options = json.loads(row.get("options_json") or "[]")
        except (ValueError, TypeError):
            options = []
        return {
            "request_id": row["request_id"],
            "session_id": row["session_id"],
            "turn_id": row.get("turn_id"),
            "tool_call_id": row.get("tool_call_id"),
            "tool_name": row.get("tool_name"),
            "tool_kind": row.get("tool_kind"),
            "options": [{"option_id": o.get("optionId"), "kind": o.get("kind"),
                         "name": o.get("name")} for o in options],
            "args_digest": row.get("args_digest"),
            "status": row.get("status"),
            "created_at": row.get("created_at"),
            "deadline_at": row.get("deadline_at"),
            "decision": row.get("decision"),
            "decision_kind": row.get("decision_kind"),
            "decision_source": row.get("decision_source"),
            "decided_by": row.get("decided_by"),
            "decided_at": row.get("decided_at"),
        }


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value):
        return await value
    return value


def _new_request_id(session_id: str, tool_call: dict) -> str:
    import uuid

    return f"perm_{uuid.uuid4().hex}"


def _sanitize_option(opt: Any) -> dict:
    if not isinstance(opt, dict):
        return {"optionId": str(opt), "kind": "unknown", "name": str(opt)}
    return {
        "optionId": opt.get("optionId"),
        "kind": opt.get("kind"),
        "name": opt.get("name"),
    }


def _option_kind(opt: dict) -> str:
    return str(opt.get("kind") or "unknown")


def _pick_reject_option(options: list[dict]) -> tuple[str, str] | None:
    for opt in options:
        if str(opt.get("kind")) in _REJECT_KINDS:
            return str(opt.get("optionId")), str(opt.get("kind"))
    return None


def _args_digest(tool_call: dict) -> str:
    raw = tool_call.get("rawInput") if isinstance(tool_call, dict) else None
    if raw is None:
        text = ""
    else:
        try:
            text = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
        except (ValueError, TypeError):
            text = str(raw)
    from agent_desk.redact import redact_text

    return redact_text(text)[:ARGS_DIGEST_LIMIT]


def _rule_pattern(options: list[dict]) -> str | None:
    # 规则 pattern 只允许路径或命令前缀；此处留空由上层从 args 派生（M2 简化）。
    return None


def _rule_public(row: dict) -> dict:
    return {
        "id": row.get("id"),
        "project_id": row.get("project_id"),
        "tool_kind": row.get("tool_kind"),
        "tool_name": row.get("tool_name"),
        "pattern": row.get("pattern"),
        "decision": row.get("decision"),
        "created_at": row.get("created_at"),
    }
