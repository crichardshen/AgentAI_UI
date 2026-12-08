"""会话管理器：状态机、锁与幂等、Runtime 生命周期、事件编排（M1 4.5/4.6/4.10）。

每会话一个 ``asyncio.Lock`` 与一个 Runtime；提交 Turn 必须持锁，进行中再次提交返回
409 ``TURN_IN_PROGRESS``（不排队）。``client_request_id`` 唯一索引保证幂等。
"""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any

from agent_desk import __version__
from agent_desk.config import Settings
from agent_desk.db.store import Store
from agent_desk.errors import AppError
from agent_desk.events.bus import EventBus
from agent_desk.paths import normalize_workspace
from agent_desk.policy import ManagedSettingsProbe, PolicyGuard
from agent_desk.redact import redact_obj, redact_text
from agent_desk.runtime.acp_runtime import AcpRuntime
from agent_desk.session import state as st
from agent_desk.session.models import Project, Session, Turn, new_id, now
from agent_desk.session.transfer import (
    BUNDLE_SCHEMA_VERSION,
    build_bundle,
    parse_bundle,
    render_jsonl,
    render_markdown,
    sanitize_filename,
    tools_from_events,
)
from agent_desk.settings_store import load_settings
from agent_desk.tools.normalizer import ToolNormalizer
from agent_desk.tools.permission_broker import PermissionBroker

STOP_TIMEOUT = 3.0
RECENT_MESSAGE_LIMIT = 50
RECONCILE_INTERVAL = 30.0
CLEANUP_INTERVAL = 24 * 3600.0
SESSION_LIST_MAX = 200
SESSION_TITLE_MAX = 120
SEARCH_RESULT_MAX = 200
SUMMARY_MAX_CHARS = 4000


def _encode_cursor(pinned: int, updated_at: float, session_id: str) -> str:
    raw = json.dumps({"p": pinned, "u": updated_at, "i": session_id}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[int, float, str]:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        return int(data["p"]), float(data["u"]), str(data["i"])
    except (ValueError, KeyError, TypeError) as exc:
        raise AppError("INVALID_REQUEST", "分页游标不合法", http_status=400) from exc


def sanitize_title(raw: str, *, fallback: str) -> str:
    """标题净化：去控制字符、限长 1-120，空则回退（M3 4.5）。"""
    text = "".join(ch for ch in (raw or "") if ch >= " " and ch != "\x7f").strip()
    text = text[:SESSION_TITLE_MAX]
    return text or fallback[:SESSION_TITLE_MAX]


def _summarize(messages: list[tuple[str, str]]) -> str:
    """把历史消息压缩为 ≤4,000 字符的上下文前缀（M3-Q3，分叉携带摘要）。"""
    parts: list[str] = []
    total = 0
    for role, content in messages:
        line = f"{role}: {' '.join(str(content).split())}"
        room = SUMMARY_MAX_CHARS - total
        if room <= 0:
            break
        if len(line) > room:
            parts.append(line[:room])
            break
        parts.append(line)
        total += len(line) + 1
    return "\n".join(parts)


class _SessionSink:
    """Runtime → 管理器的回调，绑定单个会话。"""

    def __init__(self, manager: SessionManager, session_id: str) -> None:
        self._m = manager
        self._sid = session_id
        # 按 turn 累积助手文本，用于落 messages 表。
        self.assistant_buffers: dict[str, list[str]] = {}

    def current_turn_id(self) -> str | None:
        turn = self._m._active_turn.get(self._sid)
        return turn.id if turn else None

    async def on_update(self, params: dict) -> None:
        turn_id = self.current_turn_id()
        # session/load may replay existing assistant messages before a new prompt starts.
        if turn_id is None:
            return
        events = self._m._normalizer(self._sid).ingest(params)
        for evt_type, payload in events:
            if evt_type == "message.delta":
                text = payload.get("text", "")
                if text:
                    self.assistant_buffers.setdefault(turn_id, []).append(text)
                self._m._bus.push_delta(self._sid, turn_id, text)
            else:
                await self._m._bus.publish(self._sid, evt_type, payload, turn_id=turn_id)

    async def on_permission(self, request: dict) -> dict:
        # 审批由 Broker 承接（M2 4.4）：先落库后推送、幂等、超时拒绝、规则记忆。
        return await self._m._broker.request(
            self._sid, self.current_turn_id(), request
        )

    async def on_prompt_result(self, turn_id: str, result: dict | None) -> None:
        await self._m._finish_turn(self._sid, turn_id, result)

    async def on_exit(self, exit_code: int | None, stderr_tail: str) -> None:
        await self._m._handle_exit(self._sid, exit_code, stderr_tail)


class SessionManager:
    def __init__(self, settings: Settings, store: Store, bus: EventBus,
                 paths: Any = None) -> None:
        self._settings = settings
        self._store = store
        self._bus = bus
        self._paths = paths
        self._runtimes: dict[str, AcpRuntime] = {}
        self._sinks: dict[str, _SessionSink] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._current_turn: dict[str, Turn | None] = {}
        self._active_turn: dict[str, Turn | None] = {}
        self._stopping: set[str] = set()
        self._reaper: asyncio.Task | None = None
        self._reconciler: asyncio.Task | None = None
        self._cleaner: asyncio.Task | None = None
        self._errors: deque[dict] = deque(maxlen=20)
        self._node_version: str | None = None
        # ---- M2 模块 ----
        self._normalizers: dict[str, ToolNormalizer] = {}
        self._guard = PolicyGuard()
        self._probe = ManagedSettingsProbe()
        self._managed: dict | None = None
        self._broker = PermissionBroker(
            store, bus,
            deadline_seconds=float(settings.approval_timeout_seconds),
        )
        self._broker.bind(
            publish=self._publish,
            set_waiting=self._set_waiting_approval,
            audit=self._audit,
            project_of=self._project_of,
            on_protocol_error=self._on_permission_protocol_error,
        )

    # ---- M2 内部回调 ----------------------------------------------------
    async def _publish(self, session_id: str, type: str, payload: dict,
                       turn_id: str | None = None) -> None:
        await self._bus.publish(session_id, type, payload, turn_id=turn_id)

    async def _set_waiting_approval(self, session_id: str, waiting: bool) -> None:
        session = await self.get_session(session_id)
        if waiting:
            if session.status == st.State.RUNNING.value:
                await self._set_status(session, st.State.WAITING_APPROVAL,
                                       reason="permission_requested")
        elif session.status == st.State.WAITING_APPROVAL.value:
            await self._set_status(session, st.State.RUNNING,
                                   reason="permission_resolved")

    async def _project_of(self, session_id: str) -> str | None:
        try:
            session = await self.get_session(session_id)
        except AppError:
            return None
        return session.project_id

    async def _on_permission_protocol_error(self, session_id: str, turn_id: str | None) -> None:
        """空 options 协议异常：不猜意图，标记 Turn 失败（4.4）。"""
        turn = self._current_turn.get(session_id)
        if turn is not None:
            asyncio.create_task(
                self._fail_turn(session_id, turn,
                                AppError("PERMISSION_PROTOCOL_ERROR"))
            )

    # ---- 生命周期 -------------------------------------------------------
    async def start(self) -> None:
        await self.recover()
        await self._broker.orphan_on_startup()
        # 启动时清理一次（4.17），其后每 24h 一次；失败不阻塞启动。
        try:
            await self.cleanup_expired()
        except Exception as exc:  # noqa: BLE001 - 清理失败降级为错误记录
            self.record_error(None, "INTERNAL", f"启动清理失败: {exc}")
        self._reaper = asyncio.create_task(self._reap_loop(), name="session-reaper")
        self._reconciler = asyncio.create_task(self._reconcile_loop(), name="session-reconciler")
        self._cleaner = asyncio.create_task(self._cleanup_loop(), name="session-cleanup")

    async def close(self) -> None:
        for task in (self._reaper, self._reconciler, self._cleaner):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._reaper = None
        self._reconciler = None
        self._cleaner = None
        for session_id, rt in list(self._runtimes.items()):
            try:
                await rt.close()
            except Exception:  # noqa: BLE001, S110
                # 关闭尽力而为：单个 Runtime 清理失败不应阻塞整体退出。
                pass
        self._runtimes.clear()
        self._sinks.clear()
        self._active_turn.clear()

    async def recover(self) -> None:
        """重启恢复：未完成 Turn 标 interrupted，不自动重发（M1 4.9 / AC-M1-09）。"""
        ts = now()
        await self._store.write(
            "UPDATE turns SET status='interrupted', ended_at=? WHERE status='running'", (ts,)
        )
        rows = await self._store.read(
            "SELECT id FROM sessions WHERE status IN ('running','starting','cancelling')"
        )
        await self._store.write(
            "UPDATE sessions SET status='interrupted', updated_at=?, last_error=? "
            "WHERE status IN ('running','starting','cancelling')",
            (ts, "backend_restart"),
        )
        for row in rows:
            sid = row["id"]
            await self._audit("backend_restart", sid, {"reason": "backend_restart"})
            await self._bus.publish(
                sid, "session.status", {"status": "interrupted", "reason": "backend_restart"}
            )

    # ---- 会话 CRUD ------------------------------------------------------
    def _lock(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    async def _ensure_project(self, cwd: str) -> str:
        row = await self._store.read_one("SELECT * FROM projects WHERE path=?", (cwd,))
        if row and row.get("trusted"):
            await self._store.write(
                "UPDATE projects SET last_opened_at=? WHERE id=?", (now(), row["id"])
            )
            return row["id"]
        # Q-03 结论：未受信目录一律阻断，不自动 skip-trust。
        raise AppError(
            "WORKSPACE_UNTRUSTED",
            f"工作目录未被信任: {cwd}",
            detail={"cwd": cwd, "hint": "请先在 CLI 中运行 gemini 并确认信任该目录"},
        )

    async def register_project(self, cwd: str, *, trusted: bool) -> Project:
        path = normalize_workspace(cwd)
        key = str(path)
        row = await self._store.read_one("SELECT * FROM projects WHERE path=?", (key,))
        if row:
            await self._store.write(
                "UPDATE projects SET trusted=?, last_opened_at=? WHERE id=?",
                (1 if trusted else 0, now(), row["id"]),
            )
            row["trusted"] = 1 if trusted else 0
            return Project.from_row(row)
        project = Project(id=new_id("p_"), path=key, name=path.name or key,
                          trusted=trusted, last_opened_at=now())
        await self._store.write(
            "INSERT INTO projects(id, path, name, trusted, created_at, last_opened_at) "
            "VALUES(?,?,?,?,?,?)",
            (project.id, project.path, project.name, 1 if trusted else 0,
             project.created_at, project.last_opened_at),
        )
        return project

    async def list_projects(self) -> list[dict]:
        return await self._store.read(
            "SELECT * FROM projects ORDER BY last_opened_at DESC NULLS LAST, created_at DESC"
        )

    async def create_session(self, *, cwd: str, model: str | None = None,
                             approval_mode: str | None = None) -> Session:
        path = normalize_workspace(cwd)
        project_id = await self._ensure_project(str(path))
        if self._active_count() >= self._settings.max_concurrent_sessions:
            raise AppError("TOO_MANY_SESSIONS")
        # 创建会话时仅做基本白名单校验（CLI 尚未启动，无法判断其能力面）。
        validated_mode = self._guard.validate_creation_mode(approval_mode)
        session = Session(
            id=new_id("s_"),
            project_id=project_id,
            title=path.name or str(path),
            cwd=str(path),
            status=st.State.IDLE.value,
            approval_mode=validated_mode,
            model=model,
        )
        await self._store.write(
            "INSERT INTO sessions(id, project_id, title, cwd, gemini_session_id, model, "
            "approval_mode, status, created_at, updated_at, last_error) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (session.id, session.project_id, session.title, session.cwd, None, session.model,
             session.approval_mode, session.status, session.created_at, session.updated_at, None),
        )
        self._current_turn.setdefault(session.id, None)
        self._active_turn.setdefault(session.id, None)
        # 新建会话刷新一次托管探测（4.6 缓存 60s）。
        await self.refresh_managed(session.cwd)
        await self._bus.publish(
            session.id, "session.status", {"status": session.status, "reason": "created"}
        )
        return session

    async def list_sessions(self, limit: int = 50, *, cursor: str | None = None,
                            pinned: bool | None = None, archived: bool = False,
                            q: str | None = None) -> dict:
        """会话列表（M3 4.3）：keyset 分页，置顶优先，归档默认隐藏。"""
        size = max(1, min(int(limit), SESSION_LIST_MAX))
        where = ["archived = ?"]
        params: list[Any] = [1 if archived else 0]
        if pinned is not None:
            where.append("pinned = ?")
            params.append(1 if pinned else 0)
        if q:
            where.append("(title LIKE ? OR cwd LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        if cursor:
            c_pin, c_upd, c_id = _decode_cursor(cursor)
            where.append(
                "(pinned < ? OR (pinned = ? AND "
                "(updated_at < ? OR (updated_at = ? AND id < ?))))"
            )
            params.extend([c_pin, c_pin, c_upd, c_upd, c_id])
        sql = (
            "SELECT s.*, "
            "(SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS message_count "
            "FROM sessions s WHERE " + " AND ".join(where) +
            " ORDER BY pinned DESC, updated_at DESC, id DESC LIMIT ?"
        )
        params.append(size + 1)
        rows = await self._store.read(sql, params)
        has_more = len(rows) > size
        rows = rows[:size]
        items = []
        for row in rows:
            pub = Session.from_row(row).to_public()
            pub["message_count"] = int(row.get("message_count") or 0)
            pub["has_error"] = bool(row.get("last_error"))
            items.append(pub)
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = _encode_cursor(
                1 if last.get("pinned") else 0, float(last["updated_at"]), last["id"]
            )
        return {"items": items, "next_cursor": next_cursor}

    async def search_messages(self, query: str, *, limit: int = 50) -> dict:
        """全文搜索（M3 4.4）：返回命中消息与所属会话，按会话更新时间排序。"""
        text = (query or "").strip()
        mode = self._store.search.mode
        if not text:
            return {"items": [], "mode": mode}
        if len(text) > 200:
            raise AppError("SEARCH_QUERY_INVALID", "查询串超过 200 字符", http_status=400)
        hits = await self._store.search_messages(text, limit=SEARCH_RESULT_MAX)
        if not hits:
            return {"items": [], "mode": mode}
        session_ids = {h["session_id"] for h in hits}
        placeholders = ",".join("?" for _ in session_ids)
        srows = await self._store.read(
            f"SELECT id, title, archived, updated_at FROM sessions WHERE id IN ({placeholders})",
            tuple(session_ids),
        )
        sessions = {r["id"]: r for r in srows}
        turn_ids = {h.get("turn_id") for h in hits if h.get("turn_id")}
        seq_map: dict[str, int] = {}
        if turn_ids:
            tph = ",".join("?" for _ in turn_ids)
            for tr in await self._store.read(
                f"SELECT id, seq FROM turns WHERE id IN ({tph})", tuple(turn_ids)
            ):
                seq_map[tr["id"]] = int(tr["seq"])
        items = []
        for h in hits:
            srow = sessions.get(h["session_id"])
            if not srow:
                continue
            items.append({
                "session_id": h["session_id"],
                "title": srow.get("title"),
                "archived": bool(srow.get("archived")),
                "updated_at": srow.get("updated_at"),
                "message_id": h.get("message_id"),
                "turn_id": h.get("turn_id"),
                "role": h.get("role"),
                "seq": seq_map.get(h.get("turn_id")),
                "snippet": h.get("snippet") or "",
            })
        items.sort(key=lambda it: it.get("updated_at") or 0, reverse=True)
        cap = max(1, min(int(limit), SEARCH_RESULT_MAX))
        return {"items": items[:cap], "mode": mode}

    async def get_session(self, session_id: str) -> Session:
        row = await self._store.read_one("SELECT * FROM sessions WHERE id=?", (session_id,))
        if not row:
            raise AppError("SESSION_NOT_FOUND", detail={"session_id": session_id})
        return Session.from_row(row)

    async def _title_fallback(self, session: Session) -> str:
        """空标题回退：首条消息截断，无消息则用工作目录名（M3 4.5）。"""
        row = await self._store.read_one(
            "SELECT content FROM messages WHERE session_id=? ORDER BY created_at LIMIT 1",
            (session.id,),
        )
        if row and row.get("content"):
            return " ".join(str(row["content"]).split())[:SESSION_TITLE_MAX]
        return Path(session.cwd).name or session.cwd

    async def update_session(self, session_id: str, *, title: Any = None,
                             pinned: bool | None = None,
                             archived: bool | None = None) -> dict:
        """重命名 / 置顶 / 归档（M3 4.5）；字段缺省表示不改动。"""
        session = await self.get_session(session_id)
        fields: dict[str, Any] = {}
        if title is not None:
            fields["title"] = sanitize_title(
                str(title), fallback=await self._title_fallback(session)
            )
        if pinned is not None:
            fields["pinned"] = 1 if pinned else 0
            fields["pinned_at"] = now() if pinned else None
        if archived is not None:
            fields["archived"] = 1 if archived else 0
            fields["archived_at"] = now() if archived else None
        if not fields:
            return session.to_public()
        fields["updated_at"] = now()
        assignments = ", ".join(f"{k}=?" for k in fields)
        await self._store.write(
            f"UPDATE sessions SET {assignments} WHERE id=?",
            (*fields.values(), session_id),
        )
        changed = {k: fields[k] for k in ("title", "pinned", "archived") if k in fields}
        await self._audit("session.update", session_id, changed)
        await self._bus.publish(session_id, "session.meta", changed)
        return (await self.get_session(session_id)).to_public()

    async def fork_session(self, session_id: str, *, message_id: str | None = None,
                           carry_summary: bool = False) -> dict:
        """分叉：复制目标消息及之前的 Turn/消息为新会话，原会话零改动（M3 4.5）。"""
        src = await self.get_session(session_id)
        cutoff: float | None = None
        if message_id:
            anchor = await self._store.read_one(
                "SELECT created_at FROM messages WHERE id=? AND session_id=?",
                (message_id, session_id),
            )
            if not anchor:
                raise AppError("SESSION_NOT_FOUND", "目标消息不存在",
                               detail={"message_id": message_id})
            cutoff = float(anchor["created_at"])

        new_sid = new_id("s_")
        ts = now()
        title = f"{src.title}（分叉）"[:SESSION_TITLE_MAX]
        await self._store.write(
            "INSERT INTO sessions(id, project_id, title, cwd, gemini_session_id, model, "
            "approval_mode, status, created_at, updated_at, last_error, pinned, archived, "
            "forked_from) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_sid, src.project_id, title, src.cwd, None, src.model, src.approval_mode,
             st.State.IDLE.value, ts, ts, None, 0, 0, session_id),
        )

        turn_map: dict[str, str] = {}
        if cutoff is None:
            turns = await self._store.read(
                "SELECT * FROM turns WHERE session_id=? ORDER BY seq", (session_id,)
            )
            msgs = await self._store.read(
                "SELECT * FROM messages WHERE session_id=? ORDER BY created_at", (session_id,)
            )
        else:
            turns = await self._store.read(
                "SELECT * FROM turns WHERE session_id=? AND started_at<=? ORDER BY seq",
                (session_id, cutoff),
            )
            msgs = await self._store.read(
                "SELECT * FROM messages WHERE session_id=? AND created_at<=? ORDER BY created_at",
                (session_id, cutoff),
            )
        for t in turns:
            new_tid = new_id("t_")
            turn_map[t["id"]] = new_tid
            await self._store.write(
                "INSERT INTO turns(id, session_id, seq, prompt, status, stop_reason, "
                "client_request_id, started_at, ended_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (new_tid, new_sid, t["seq"], t["prompt"], t["status"], t.get("stop_reason"),
                 None, t["started_at"], t.get("ended_at")),
            )
        # 复制消息（重建 turn_id 映射）并与 FTS 双写。
        message_index: list[tuple] = []
        for m in msgs:
            await self._insert_message(
                new_sid, turn_map.get(m.get("turn_id")), role=m["role"],
                kind=m.get("kind") or "text", content=m["content"], ts=m["created_at"],
                message_id=new_id("m_"),
            )
            message_index.append((m["role"], m["content"]))
        if carry_summary and message_index:
            digest = _summarize(message_index)
            if digest:
                await self._insert_message(new_sid, None, role="user",
                                           kind="context_summary", content=digest, ts=ts)
        await self._audit("session.fork", new_sid,
                          {"from": session_id, "message_id": message_id,
                           "messages": len(message_index)})
        return (await self.get_session(new_sid)).to_public()

    async def session_stats(self, session_id: str) -> dict:
        """会话统计（M3 4.5 删除确认）：消息数、工具数、附件数与占用空间。"""
        await self.get_session(session_id)
        msg = await self._store.read_one(
            "SELECT COUNT(*) AS c FROM messages WHERE session_id=?", (session_id,))
        message_count = int(msg["c"]) if msg else 0
        try:
            tools = await self._store.read_one(
                "SELECT COUNT(DISTINCT json_extract(payload_json,'$.tool_call_id')) AS c "
                "FROM events WHERE session_id=? "
                "AND type IN ('tool.start','tool.update','tool.end')",
                (session_id,))
            tool_count = int(tools["c"]) if tools and tools["c"] is not None else 0
        except Exception:  # noqa: BLE001 - SQLite 无 JSON1 时降级为工具调用事件计数
            fallback = await self._store.read_one(
                "SELECT COUNT(*) AS c FROM events WHERE session_id=? AND type='tool.start'",
                (session_id,))
            tool_count = int(fallback["c"]) if fallback else 0
        att = await self._store.read_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS b FROM attachments "
            "WHERE session_id=?", (session_id,))
        attachment_count = int(att["n"]) if att else 0
        bytes_used = int(att["b"]) if att else 0
        if self._paths is not None:
            archive = Path(self._paths.history_dir) / f"{session_id}.jsonl"
            try:
                if archive.exists():
                    bytes_used += archive.stat().st_size
            except OSError:
                pass
        return {
            "message_count": message_count,
            "tool_count": tool_count,
            "attachment_count": attachment_count,
            "bytes": bytes_used,
        }

    async def delete_session(self, session_id: str) -> None:
        lock = self._lock(session_id)
        async with lock:
            await self.get_session(session_id)
            await self._purge_session(session_id, reason="user")

    async def _purge_session(self, session_id: str, *, reason: str) -> None:
        """删除会话（DB 级联 + 归档 + 上传目录），文件失败进 pending_delete（M3 4.5/4.17）。"""
        # 待审批收口（不回传），级联清理由外键完成。
        await self._broker.cancel_pending(session_id, source="session_deleted")
        rt = self._runtimes.pop(session_id, None)
        if rt is not None:
            try:
                await rt.close()
            except Exception:  # noqa: BLE001, S110 - 关闭尽力而为
                pass
        self._sinks.pop(session_id, None)
        self._normalizers.pop(session_id, None)
        self._current_turn.pop(session_id, None)
        self._active_turn.pop(session_id, None)
        self._locks.pop(session_id, None)
        await self._store.write_many([
            ("DELETE FROM sessions WHERE id=?", (session_id,)),
            *self._store.search.delete_session_statements(session_id),
        ])
        self._bus.drop_session(session_id)
        await self._audit("session_deleted", session_id, {"reason": reason})
        # 归档文件与上传目录清理在事件落库之后进行（M3 4.5）。
        await self._delete_session_files(session_id)

    def _archive_delete(self, session_id: str) -> None:
        archive = getattr(self._bus, "_archive", None)
        if archive is not None:
            archive.delete_session(session_id)

    async def _delete_session_files(self, session_id: str) -> None:
        """删除归档 JSONL 与上传目录；删除失败进 ``pending_delete`` 重试队列。"""
        if self._paths is None:
            return
        self._archive_delete(session_id)
        archive_path = Path(self._paths.history_dir) / f"{session_id}.jsonl"
        if archive_path.exists():
            await self._queue_pending_delete(archive_path, "archive", session_id)
        uploads = Path(self._paths.uploads_dir) / session_id
        if uploads.exists():
            try:
                shutil.rmtree(uploads)
            except OSError as exc:
                await self._queue_pending_delete(uploads, "uploads", session_id, str(exc))

    async def _queue_pending_delete(self, path: Path, kind: str, session_id: str,
                                    error: str = "") -> None:
        await self._store.write(
            "INSERT INTO pending_delete(id, path, kind, attempts, last_error, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (new_id("pd_"), str(path), kind, 0, error or None, now()),
        )
        await self._audit("session.delete", session_id,
                          {"path": str(path), "kind": kind, "error": error, "pending": True})

    # ---- 数据保留期与清理（M3 4.17） -----------------------------------
    async def cleanup_expired(self) -> dict:
        """按保留期清理过期会话、孤儿文件，并重试 pending_delete（启动 + 每 24h）。"""
        days = int((await load_settings(self._store)).get("retention_days", 90))
        counts = {"sessions": 0, "orphan_archives": 0, "orphan_uploads": 0,
                  "pending_retried": 0, "pending_failed": 0, "retention_days": days}
        if days > 0:
            cutoff = now() - days * 86400
            rows = await self._store.read(
                "SELECT id FROM sessions WHERE updated_at < ? ORDER BY updated_at", (cutoff,)
            )
            for row in rows:
                session_id = row["id"]
                async with self._lock(session_id):
                    await self._purge_session(session_id, reason="retention")
                counts["sessions"] += 1
        counts["orphan_archives"], counts["orphan_uploads"] = await self._scan_orphans()
        counts["pending_retried"], counts["pending_failed"] = await self._retry_pending_deletes()
        await self._audit("session.cleanup", None, counts)
        return counts

    async def _scan_orphans(self) -> tuple[int, int]:
        """清理无对应会话行的归档 JSONL 与上传目录（4.17）。"""
        if self._paths is None:
            return 0, 0
        live = {row["id"] for row in await self._store.read("SELECT id FROM sessions")}
        archives = 0
        history_dir = Path(self._paths.history_dir)
        if history_dir.exists():
            for path in history_dir.glob("*.jsonl"):
                if path.stem not in live:
                    try:
                        path.unlink()
                        archives += 1
                    except OSError:
                        pass
        uploads = 0
        uploads_dir = Path(self._paths.uploads_dir)
        if uploads_dir.exists():
            for child in uploads_dir.iterdir():
                if child.is_dir() and child.name not in live:
                    try:
                        shutil.rmtree(child)
                        uploads += 1
                    except OSError:
                        pass
        return archives, uploads

    async def _retry_pending_deletes(self) -> tuple[int, int]:
        retried = failed = 0
        for row in await self._store.read("SELECT id, path FROM pending_delete"):
            path = Path(row["path"])
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                elif path.exists():
                    path.unlink()
                await self._store.write("DELETE FROM pending_delete WHERE id=?", (row["id"],))
                retried += 1
            except OSError as exc:
                await self._store.write(
                    "UPDATE pending_delete SET attempts=attempts+1, last_error=? WHERE id=?",
                    (str(exc), row["id"]),
                )
                failed += 1
        return retried, failed

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(CLEANUP_INTERVAL)
            try:
                await self.cleanup_expired()
            except Exception as exc:  # noqa: BLE001 - 清理失败不阻塞循环
                self.record_error(None, "INTERNAL", f"清理失败: {exc}")

    # ---- 导出与导入（M3 4.6） ------------------------------------------
    def _archive_lines(self, session_id: str) -> list[str]:
        if self._paths is None:
            return []
        path = Path(self._paths.history_dir) / f"{session_id}.jsonl"
        try:
            return path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

    async def _collect_events(self, session_id: str) -> list[dict]:
        """优先取归档原文；缺失则从 events 表重建（seq/type/payload/ts）。"""
        out: list[dict] = []
        for line in self._archive_lines(session_id):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        if out:
            return out
        rows = await self._store.read(
            "SELECT id, type, turn_id, payload_json, ts FROM events "
            "WHERE session_id=? ORDER BY id", (session_id,),
        )
        for row in rows:
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (ValueError, TypeError):
                payload = {}
            out.append({"id": row["id"], "type": row["type"],
                        "turn_id": row.get("turn_id"), "payload": payload, "ts": row.get("ts")})
        return out

    async def export_session(self, session_id: str, fmt: str) -> tuple[bytes, str]:
        """导出会话，返回（内容字节, 净化文件名）。"""
        if fmt not in ("md", "jsonl", "bundle"):
            raise AppError("INVALID_REQUEST", f"不支持的导出格式: {fmt}")
        session = await self.get_session(session_id)
        turns = await self._store.read(
            "SELECT id, seq, prompt, status, stop_reason, started_at, ended_at "
            "FROM turns WHERE session_id=? ORDER BY seq", (session_id,),
        )
        msgs = await self._store.read(
            "SELECT id, turn_id, role, kind, content, created_at FROM messages "
            "WHERE session_id=? ORDER BY created_at, id", (session_id,),
        )
        tool_rows = await self._store.read(
            "SELECT turn_id, type, payload_json FROM events "
            "WHERE session_id=? AND type LIKE 'tool.%' ORDER BY id", (session_id,),
        )
        tools_by_turn = tools_from_events(tool_rows)
        meta = session.to_public()
        meta["message_count"] = len(msgs)
        base = sanitize_filename(session.title or session_id)
        if fmt == "md":
            body = render_markdown(meta, turns, msgs, tools_by_turn)
            return body.encode("utf-8"), f"{base}.md"
        if fmt == "jsonl":
            body = render_jsonl(meta, await self._collect_events(session_id))
            return body.encode("utf-8"), f"{base}.jsonl"
        session_md = render_markdown(meta, turns, msgs, tools_by_turn)
        bundle = build_bundle(
            app_version=__version__, meta=meta, messages=msgs,
            event_lines=self._archive_lines(session_id), session_md=session_md,
        )
        return bundle, f"{base}.zip"

    async def import_bundle(self, data: bytes, *,
                            source_filename: str | None = None) -> dict:
        """导入 bundle（M3 4.6）：新建 ID 不覆盖；失败清理并报 IMPORT_SCHEMA_MISMATCH。"""
        parsed = parse_bundle(data)
        meta = parsed["manifest"].get("session") or {}
        msgs = parsed["messages"]
        events_text = parsed["events"]

        new_sid = new_id("s_")
        ts = now()
        title = sanitize_title(str(meta.get("title") or "导入的会话"),
                               fallback="导入的会话")
        cwd = str(meta.get("cwd") or "")
        try:
            await self._store.write(
                "INSERT INTO sessions(id, project_id, title, cwd, gemini_session_id, model, "
                "approval_mode, status, created_at, updated_at, last_error, pinned, archived, "
                "forked_from) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_sid, None, title, cwd, None, meta.get("model"),
                 meta.get("approval_mode") or "plan", st.State.IDLE.value, ts, ts,
                 None, 0, 0, None),
            )
            order: list[str | None] = []
            grouped: dict[str | None, list[dict]] = {}
            for m in msgs:
                tid = m.get("turn_id")
                if tid not in grouped:
                    order.append(tid)
                    grouped[tid] = []
                grouped[tid].append(m)
            turn_map: dict[str, str] = {}
            seq = 0
            for old_tid in order:
                if old_tid is None:
                    continue
                seq += 1
                new_tid = new_id("t_")
                turn_map[old_tid] = new_tid
                prompt = next(
                    (str(m.get("content") or "") for m in grouped[old_tid]
                     if m.get("role") == "user"), "",
                )
                await self._store.write(
                    "INSERT INTO turns(id, session_id, seq, prompt, status, "
                    "client_request_id, started_at, ended_at) VALUES(?,?,?,?,?,?,?,?)",
                    (new_tid, new_sid, seq, prompt, "completed", None, ts + seq, ts + seq),
                )
            msg_ts = ts
            for old_tid in order:
                for m in grouped[old_tid]:
                    msg_ts += 0.001
                    await self._insert_message(
                        new_sid, turn_map.get(old_tid) if old_tid else None,
                        role=str(m.get("role") or "user"),
                        kind=str(m.get("kind") or "text"),
                        content=str(m.get("content") or ""),
                        ts=msg_ts, message_id=new_id("m_"),
                    )
        except AppError:
            await self._cleanup_partial_import(new_sid)
            raise
        except Exception as exc:
            await self._cleanup_partial_import(new_sid)
            raise AppError("IMPORT_SCHEMA_MISMATCH", f"导入失败：{exc}") from exc

        if events_text and self._paths is not None:
            path = Path(self._paths.history_dir) / f"{new_sid}.jsonl"
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(events_text, encoding="utf-8")
            except OSError:
                pass
        counts = {"messages": len(msgs), "turns": len(turn_map)}
        await self._store.write(
            "INSERT INTO imports(id, source_filename, schema_version, session_id, "
            "counts_json, created_at) VALUES(?,?,?,?,?,?)",
            (new_id("imp_"), source_filename, BUNDLE_SCHEMA_VERSION, new_sid,
             json.dumps(counts, ensure_ascii=False), ts),
        )
        await self._audit("session.import", new_sid, counts)
        await self._bus.publish(new_sid, "session.status",
                                {"status": st.State.IDLE.value, "reason": "imported"})
        return (await self.get_session(new_sid)).to_public()

    async def _cleanup_partial_import(self, session_id: str) -> None:
        try:
            await self._store.write_many([
                ("DELETE FROM sessions WHERE id=?", (session_id,)),
                *self._store.search.delete_session_statements(session_id),
            ])
        except Exception:  # noqa: BLE001, S110 - 清理尽力而为
            pass
        self._archive_delete(session_id)

    # ---- Turn 提交 ------------------------------------------------------
    async def submit_turn(self, session_id: str, prompt: str, *,
                          client_request_id: str | None = None) -> Turn:
        if len(prompt) > self._settings.prompt_char_limit:
            raise AppError("PAYLOAD_TOO_LARGE",
                           f"输入超过 {self._settings.prompt_char_limit} 字符上限",
                           http_status=400)
        if not prompt.strip():
            raise AppError("PATH_FORBIDDEN", "输入不能为空", http_status=400)

        lock = self._lock(session_id)
        async with lock:
            session = await self.get_session(session_id)
            if session.status == st.State.CLOSED.value:
                raise AppError("INVALID_STATE", "会话已关闭")

            # 幂等：同一 client_request_id 返回同一 turn_id。
            if client_request_id:
                row = await self._store.read_one(
                    "SELECT * FROM turns WHERE client_request_id=?", (client_request_id,)
                )
                if row:
                    return Turn.from_row(row)

            if session.status in (st.State.STARTING.value, st.State.RUNNING.value,
                                  st.State.CANCELLING.value, st.State.WAITING_APPROVAL.value):
                raise AppError("TURN_IN_PROGRESS")

            # idle/interrupted/failed → starting（Runtime 未就绪）或 idle → running（已就绪）。
            rt = self._runtimes.get(session_id)
            ready = rt is not None and rt.alive
            target = st.State.RUNNING if ready else st.State.STARTING
            if session.status != target.value:
                await self._set_status(session, target, reason="turn_submitted")

            turn = await self._begin_turn(session, prompt, client_request_id)
            self._current_turn[session_id] = turn

        # 锁外执行：Runtime 启动与 prompt（长耗时）。
        asyncio.create_task(self._run_turn(session_id, turn), name=f"turn-{turn.id}")
        return turn

    async def _insert_message(self, session_id: str, turn_id: str | None, *,
                              role: str, kind: str, content: str, ts: float,
                              message_id: str | None = None) -> str:
        """写入消息并与 FTS 索引同事务双写（M3 4.2）。"""
        mid = message_id or new_id("m_")
        statements = [(
            (
                "INSERT INTO messages"
                "(id, session_id, turn_id, role, kind, content, created_at) "
                "VALUES(?,?,?,?,?,?,?)"
            ),
            (mid, session_id, turn_id, role, kind, content, ts),
        )]
        statements += self._store.search.index_statements(
            message_id=mid, session_id=session_id, turn_id=turn_id, role=role, content=content,
        )
        await self._store.write_many(statements)
        return mid

    async def _begin_turn(self, session: Session, prompt: str,
                          client_request_id: str | None) -> Turn:
        seq_row = await self._store.read_one(
            "SELECT COALESCE(MAX(seq),0) AS s FROM turns WHERE session_id=?", (session.id,)
        )
        seq = int(seq_row["s"]) + 1
        turn = Turn(
            id=new_id("t_"),
            session_id=session.id,
            seq=seq,
            prompt=prompt,
            status="running",
            client_request_id=client_request_id,
        )
        await self._store.write(
            "INSERT INTO turns(id, session_id, seq, prompt, status, client_request_id, "
            "started_at) VALUES(?,?,?,?,?,?,?)",
            (turn.id, turn.session_id, turn.seq, turn.prompt, turn.status,
             turn.client_request_id, turn.started_at),
        )
        await self._insert_message(session.id, turn.id, role="user", kind="text",
                                   content=prompt, ts=turn.started_at)
        return turn

    async def _run_turn(self, session_id: str, turn: Turn) -> None:
        try:
            session = await self.get_session(session_id)
            rt = await self._ensure_runtime(session)
            await self._bus.publish(session_id, "turn.start",
                                    {"turn_id": turn.id, "seq": turn.seq}, turn_id=turn.id)
            self._active_turn[session_id] = turn
            try:
                result = await rt.prompt(turn.id, turn.prompt)
            finally:
                self._active_turn[session_id] = None
            if result is None:
                # 未取到有效结果：唯一可能是 Runtime 已退出（AcpRuntime.prompt 把
                # RUNTIME_EXITED 映射为 None）。交由 supervisor 的 on_exit 统一收敛为
                # interrupted，避免与其竞争把 Turn 误标为 completed/idle（TC-M1-032）。
                return
            await self._finish_turn(session_id, turn.id, result)
        except AppError as exc:
            await self._fail_turn(session_id, turn, exc)
        except Exception as exc:  # noqa: BLE001 - 兜底归类为内部错误
            await self._fail_turn(session_id, turn, AppError("INTERNAL", str(exc)))

    async def _ensure_runtime(self, session: Session) -> AcpRuntime:
        rt = self._runtimes.get(session.id)
        if rt is not None and rt.alive:
            return rt
        if session.status != st.State.STARTING.value:
            await self._set_status(session, st.State.STARTING, reason="runtime_starting")
        rt = AcpRuntime(
            cli_path=self._settings.cli_path,
            cwd=session.cwd,
            sink=self._sink(session.id),
            model=session.model,
            approval_mode=session.approval_mode,
        )
        resumed = await rt.start(resume_session_id=session.gemini_session_id)
        self._runtimes[session.id] = rt
        self._guard.set_mode_catalog(rt.modes)
        session.gemini_session_id = rt.gemini_session_id or session.gemini_session_id
        session.model = rt.model or session.model
        await self._store.write(
            "UPDATE sessions SET gemini_session_id=?, model=?, updated_at=? WHERE id=?",
            (session.gemini_session_id, session.model, now(), session.id),
        )
        await self._set_status(session, st.State.RUNNING,
                               extra={"resumed": resumed, "context_may_be_discontinuous": not resumed},
                               reason="runtime_ready")
        return rt

    # ---- Turn 收尾 ------------------------------------------------------
    async def _finish_turn(self, session_id: str, turn_id: str, result: dict | None) -> None:
        self._active_turn[session_id] = None
        await self._bus._flush_turn_delta(session_id, turn_id)  # 先落未合并增量
        stop_reason = (result or {}).get("stopReason") or "end_turn"
        ts = now()
        await self._store.write(
            "UPDATE turns SET status='completed', stop_reason=?, ended_at=? WHERE id=?",
            (stop_reason, ts, turn_id),
        )
        await self._persist_assistant_message(session_id, turn_id, ts)
        await self._bus.publish(session_id, "turn.end",
                                {"turn_id": turn_id, "stop_reason": stop_reason},
                                turn_id=turn_id)
        session = await self.get_session(session_id)
        if session.status == st.State.RUNNING.value:
            await self._set_status(session, st.State.IDLE)
        self._current_turn[session_id] = None

    async def _fail_turn(self, session_id: str, turn: Turn, exc: AppError) -> None:
        self._active_turn[session_id] = None
        ts = now()
        self.record_error(session_id, exc.code, exc.message, exc.detail)
        await self._store.write(
            "UPDATE turns SET status='failed', stop_reason=?, ended_at=? WHERE id=?",
            (exc.code, ts, turn.id),
        )
        await self._persist_assistant_message(session_id, turn.id, ts)
        await self._bus.publish(session_id, "error",
                                {"code": exc.code, "message": exc.message,
                                 "detail": exc.detail, "retryable": exc.retryable},
                                turn_id=turn.id)
        await self._store.write(
            "UPDATE sessions SET status=?, last_error=?, updated_at=? WHERE id=?",
            (st.State.FAILED.value, exc.code, ts, session_id),
        )
        self._current_turn[session_id] = None

    async def _persist_assistant_message(self, session_id: str, turn_id: str, ts: float) -> None:
        sink = self._sinks.get(session_id)
        text = "".join(sink.assistant_buffers.pop(turn_id, [])) if sink else ""
        if not text:
            return
        await self._insert_message(session_id, turn_id, role="assistant", kind="text",
                                   content=text, ts=ts)

    # ---- 状态迁移 ------------------------------------------------------
    async def _set_status(self, session: Session, new_state: st.State, *,
                          reason: str | None = None, extra: dict | None = None) -> None:
        try:
            st.assert_transition(session.status, new_state)
        except st.InvalidTransition:
            await self._audit("invalid_transition", session.id,
                              {"from": session.status, "to": new_state.value})
            raise AppError("INVALID_STATE",
                           f"{session.status} → {new_state.value} 非法") from None
        session.status = new_state.value
        session.updated_at = now()
        await self._store.write(
            "UPDATE sessions SET status=?, updated_at=? WHERE id=?",
            (session.status, session.updated_at, session.id),
        )
        payload: dict[str, Any] = {"status": session.status}
        if reason:
            payload["reason"] = reason
        if extra:
            payload.update(extra)
        await self._bus.publish(session.id, "session.status", payload)

    # ---- 停止 ----------------------------------------------------------
    async def stop(self, session_id: str) -> dict:
        """停止当前 Turn（幂等）。主路径为强杀进程树（M1 4.10）。"""
        lock = self._lock(session_id)
        async with lock:
            session = await self.get_session(session_id)
            if session.status not in (st.State.RUNNING.value, st.State.WAITING_APPROVAL.value):
                return {"status": session.status, "stopped": False}
            await self._set_status(session, st.State.CANCELLING, reason="stop_requested")
            self._stopping.add(session_id)
            rt = self._runtimes.get(session_id)
            turn = self._current_turn.get(session_id)
            # 待审批收口：置 cancel 并回传 cancelled（绝不静默允许，4.4）。
            await self._broker.cancel_pending(session_id, source="cancel")
            # 未完成工具置 cancelled 并广播。
            await self._cancel_active_tools(session_id, reason="cancelled")
            if rt is not None:
                await rt.cancel()  # 尝试优雅取消（0.72.1 无此方法，忽略）
                try:
                    await asyncio.wait_for(rt.kill(), timeout=STOP_TIMEOUT)
                except TimeoutError:
                    pass
            self._runtimes.pop(session_id, None)
            await self._finalize_interrupted(session_id, turn, reason="cancelled_by_timeout")
            self._stopping.discard(session_id)
            return {"status": st.State.INTERRUPTED.value, "stopped": True}

    async def _finalize_interrupted(self, session_id: str, turn: Turn | None,
                                    *, reason: str) -> None:
        self._active_turn[session_id] = None
        ts = now()
        if turn is not None:
            await self._bus._flush_turn_delta(session_id, turn.id)
            await self._store.write(
                "UPDATE turns SET status='interrupted', stop_reason=?, ended_at=? WHERE id=?",
                (reason, ts, turn.id),
            )
            await self._persist_assistant_message(session_id, turn.id, ts)
        self._current_turn[session_id] = None
        await self._bus.publish(session_id, "error",
                                {"code": "RUNTIME_EXITED", "message": "Turn 已被中断",
                                 "detail": {"reason": reason}, "retryable": True},
                                turn_id=turn.id if turn else None)
        session = await self.get_session(session_id)
        if session.status != st.State.CLOSED.value and st.can_transition(
            session.status, st.State.INTERRUPTED
        ):
            # cancelling → interrupted（或 running → interrupted）
            await self._set_status(session, st.State.INTERRUPTED, reason=reason)

    async def _handle_exit(self, session_id: str, exit_code: int | None,
                           stderr_tail: str) -> None:
        if session_id in self._stopping:
            return  # /stop 已在处理，避免重复
        self._runtimes.pop(session_id, None)
        turn = self._current_turn.get(session_id)
        try:
            await self.get_session(session_id)
        except AppError:
            return
        self.record_error(session_id, "RUNTIME_EXITED",
                          f"CLI 进程退出 (code={exit_code})",
                          {"exit_code": exit_code, "stderr_tail": stderr_tail[-500:]})
        # Runtime 退出：待审批不回传（管道已断），仅收口并广播；未完成工具置 cancelled。
        await self._broker.cancel_pending(session_id, source="runtime_exit")
        await self._cancel_active_tools(session_id, reason="cancelled")
        await self._finalize_interrupted(session_id, turn, reason="runtime_exited")

    # ---- 快照与历史 ----------------------------------------------------
    async def snapshot(self, session_id: str) -> dict:
        session = await self.get_session(session_id)
        turn_row = await self._store.read_one(
            "SELECT * FROM turns WHERE session_id=? ORDER BY started_at DESC LIMIT 1",
            (session_id,),
        )
        messages = await self._store.read(
            "SELECT id, turn_id, role, kind, content, created_at FROM messages "
            "WHERE session_id=? ORDER BY created_at DESC LIMIT ?",
            (session_id, RECENT_MESSAGE_LIMIT),
        )
        messages.reverse()
        max_event_id = await self._bus.latest_id(session_id)
        return {
            "session": session.to_public(),
            "status": session.status,
            "last_turn": Turn.from_row(turn_row).to_public() if turn_row else None,
            "messages": messages,
            "max_event_id": max_event_id,
        }

    async def messages(self, session_id: str, *, after_id: str | None = None,
                       limit: int = 200) -> list[dict]:
        limit = max(1, min(limit, 1000))
        if after_id:
            anchor = await self._store.read_one(
                "SELECT created_at FROM messages WHERE id=?", (after_id,)
            )
            if anchor:
                return await self._store.read(
                    "SELECT id, turn_id, role, kind, content, created_at FROM messages "
                    "WHERE session_id=? AND created_at>? ORDER BY created_at LIMIT ?",
                    (session_id, anchor["created_at"], limit),
                )
        return await self._store.read(
            "SELECT id, turn_id, role, kind, content, created_at FROM messages "
            "WHERE session_id=? ORDER BY created_at DESC LIMIT ?",
            (session_id, limit),
        )

    # ---- 运行时状态与诊断 ---------------------------------------------
    def _active_count(self) -> int:
        return sum(1 for rt in self._runtimes.values() if rt.alive)

    def _sink(self, session_id: str) -> _SessionSink:
        sink = self._sinks.get(session_id)
        if sink is None:
            sink = _SessionSink(self, session_id)
            self._sinks[session_id] = sink
        return sink

    def _normalizer(self, session_id: str) -> ToolNormalizer:
        norm = self._normalizers.get(session_id)
        if norm is None:
            norm = ToolNormalizer(session_id)
            self._normalizers[session_id] = norm
        return norm

    async def _cancel_active_tools(self, session_id: str, *, reason: str) -> None:
        norm = self._normalizers.get(session_id)
        if norm is None:
            return
        for evt_type, payload in norm.cancel_active(reason=reason):
            await self._bus.publish(session_id, evt_type, payload,
                                    turn_id=self._current_turn_id(session_id))

    def _current_turn_id(self, session_id: str) -> str | None:
        turn = self._current_turn.get(session_id) or self._active_turn.get(session_id)
        return turn.id if turn else None

    # ---- M2 能力面与审批 API -------------------------------------------
    def capabilities(self) -> dict:
        """下发可选项（模式 yolo 缺失、允许模式来自 CLI ∩ 白名单）。"""
        return {
            "allowed_modes": self._guard.allowed_modes(),
            "yolo_available": False,
            "managed": self._managed_summary(),
        }

    def _managed_summary(self) -> dict:
        managed = self._managed or {}
        flags = managed.get("flags") or {}
        return {
            "disable_yolo": True,
            "modes_fixed": bool(flags.get("modes_fixed")),
            "include_directories": flags.get("include_directories") or [],
            "has_mcp_servers": bool(flags.get("has_mcp_servers")),
            "probe_failed": bool(managed.get("failed")),
            "hit_keys": managed.get("hit_keys") or [],
        }

    async def refresh_managed(self, cwd: str) -> dict:
        self._managed = await asyncio.to_thread(self._probe.probe, cwd)
        return self._managed_summary()

    async def set_session_mode(self, session_id: str, mode: str) -> dict:
        """审批模式切换（M2-08）：仅 CLI 返回的模式可选，越权 400。"""
        validated = self._guard.validate_mode(mode)
        session = await self.get_session(session_id)
        rt = self._runtimes.get(session_id)
        applied = True
        if rt is not None and rt.alive:
            applied = await rt.set_mode(validated)
        if not applied:
            await self._audit("policy.block", session_id,
                              {"kind": "mode", "mode": mode, "reason": "not_in_cli_modes"})
            raise AppError("MODE_NOT_ALLOWED", f"CLI 未提供模式 {mode!r}",
                           detail={"requested": mode, "allowed": self._guard.allowed_modes()})
        session.approval_mode = validated
        session.updated_at = now()
        await self._store.write(
            "UPDATE sessions SET approval_mode=?, updated_at=? WHERE id=?",
            (validated, session.updated_at, session_id),
        )
        await self._audit("mode_changed", session_id, {"mode": validated})
        await self._bus.publish(session_id, "session.status",
                                {"status": session.status, "mode": validated})
        return {"mode": validated, "allowed": self._guard.allowed_modes(),
                "runtime_rebuilt": False}

    async def list_permissions(self, session_id: str) -> list[dict]:
        await self.get_session(session_id)
        return await self._broker.list_permissions(session_id)

    async def decide_permission(self, session_id: str, request_id: str, *,
                                option_id: str | None, decision_id: str | None,
                                decided_by: str | None) -> dict:
        await self.get_session(session_id)
        return await self._broker.decide(
            session_id, request_id, option_id=option_id,
            decision_id=decision_id, decided_by=decided_by,
        )

    async def list_rules(self, project_id: str | None = None) -> list[dict]:
        return await self._broker.list_rules(project_id)

    async def delete_rule(self, rule_id: str) -> bool:
        return await self._broker.delete_rule(rule_id)

    def record_error(self, session_id: str | None, code: str, message: str,
                     detail: Any = None) -> None:
        # 诊断页会原样回显最近错误，故在此统一脱敏（M1 4.12 / TC-M1-033）。
        self._errors.append(
            {"ts": now(), "code": code, "message": redact_text(message),
             "session_id": session_id, "detail": redact_obj(detail)}
        )

    def recent_errors(self) -> list[dict]:
        return list(self._errors)

    def runtime_status(self) -> dict:
        heads = [rt for rt in self._runtimes.values() if rt.alive]
        return {
            "cli_path": self._settings.cli_path,
            "cli_found": shutil.which(self._settings.cli_path) is not None
            or shutil.which((self._settings.cli_path.split() or [""])[0]) is not None,
            "node_version": self._node_version,
            "active_sessions": len(heads),
            "protocol_version": heads[0].protocol_version if heads else None,
            "capabilities": {"fs": False, "terminal": False},
        }

    async def probe_node(self) -> str | None:
        if self._node_version is not None:
            return self._node_version
        node = shutil.which("node")
        if not node:
            return None
        try:
            out = await asyncio.to_thread(
                subprocess.run, [node, "--version"], capture_output=True, timeout=5, text=True
            )
            self._node_version = (out.stdout or "").strip() or None
        except (OSError, subprocess.SubprocessError):
            self._node_version = None
        return self._node_version

    def degraded_archives(self) -> list[str]:
        archive = getattr(self._bus, "_archive", None)
        return archive.degraded_sessions() if archive is not None else []

    # ---- 审计与空闲回收 ------------------------------------------------
    async def _audit(self, action: str, session_id: str | None, detail: dict) -> None:
        import json

        await self._store.write(
            "INSERT INTO audit_log(ts, action, session_id, detail_json) VALUES(?,?,?,?)",
            (now(), action, session_id, json.dumps(detail, ensure_ascii=False)),
        )

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            cutoff = time.time() - self._settings.idle_timeout_seconds
            for session_id, rt in list(self._runtimes.items()):
                if rt.alive and rt.last_event_at and rt.last_event_at < cutoff:
                    turn = self._current_turn.get(session_id)
                    if turn is None:
                        await rt.close()
                        self._runtimes.pop(session_id, None)

    async def _reconcile_loop(self) -> None:
        """每 30s 比对进程存活与 DB 状态（4.7-5）；进程已死按退出码收敛。"""
        while True:
            await asyncio.sleep(RECONCILE_INTERVAL)
            for session_id, rt in list(self._runtimes.items()):
                if not rt.alive:
                    self._runtimes.pop(session_id, None)
                    try:
                        await self._handle_exit(session_id, rt.exit_code, "")
                    except Exception as exc:  # noqa: BLE001 - 对账失败不阻塞循环
                        self.record_error(session_id, "INTERNAL",
                                          f"reconcile 失败: {exc}")
