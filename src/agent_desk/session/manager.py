"""会话管理器：状态机、锁与幂等、Runtime 生命周期、事件编排（M1 4.5/4.6/4.10）。

每会话一个 ``asyncio.Lock`` 与一个 Runtime；提交 Turn 必须持锁，进行中再次提交返回
409 ``TURN_IN_PROGRESS``（不排队）。``client_request_id`` 唯一索引保证幂等。
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from collections import deque
from typing import Any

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
from agent_desk.tools.normalizer import ToolNormalizer
from agent_desk.tools.permission_broker import PermissionBroker

STOP_TIMEOUT = 3.0
RECENT_MESSAGE_LIMIT = 50
RECONCILE_INTERVAL = 30.0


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
    def __init__(self, settings: Settings, store: Store, bus: EventBus) -> None:
        self._settings = settings
        self._store = store
        self._bus = bus
        self._runtimes: dict[str, AcpRuntime] = {}
        self._sinks: dict[str, _SessionSink] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._current_turn: dict[str, Turn | None] = {}
        self._active_turn: dict[str, Turn | None] = {}
        self._stopping: set[str] = set()
        self._reaper: asyncio.Task | None = None
        self._reconciler: asyncio.Task | None = None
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
        self._reaper = asyncio.create_task(self._reap_loop(), name="session-reaper")
        self._reconciler = asyncio.create_task(self._reconcile_loop(), name="session-reconciler")

    async def close(self) -> None:
        for task in (self._reaper, self._reconciler):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._reaper = None
        self._reconciler = None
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

    async def list_sessions(self, limit: int = 20) -> list[dict]:
        rows = await self._store.read(
            "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
        )
        return [Session.from_row(r).to_public() for r in rows]

    async def get_session(self, session_id: str) -> Session:
        row = await self._store.read_one("SELECT * FROM sessions WHERE id=?", (session_id,))
        if not row:
            raise AppError("SESSION_NOT_FOUND", detail={"session_id": session_id})
        return Session.from_row(row)

    async def delete_session(self, session_id: str) -> None:
        lock = self._lock(session_id)
        async with lock:
            session = await self.get_session(session_id)
            # 会话删除：待审批收口（不回传），级联清理由外键完成。
            await self._broker.cancel_pending(session_id, source="session_deleted")
            rt = self._runtimes.pop(session_id, None)
            if rt is not None:
                await rt.close()
            self._sinks.pop(session_id, None)
            self._normalizers.pop(session_id, None)
            self._current_turn.pop(session_id, None)
            self._active_turn.pop(session_id, None)
            self._locks.pop(session_id, None)
            await self._store.write("DELETE FROM sessions WHERE id=?", (session_id,))
            self._bus.drop_session(session_id)
            await self._audit("session_deleted", session_id, {"cwd": session.cwd})
        # 归档文件清理在事件落库之后进行。
        self._archive_delete(session_id)

    def _archive_delete(self, session_id: str) -> None:
        archive = getattr(self._bus, "_archive", None)
        if archive is not None:
            archive.delete_session(session_id)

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
        await self._store.write(
            "INSERT INTO messages(id, session_id, turn_id, role, kind, content, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (new_id("m_"), session.id, turn.id, "user", "text", prompt, turn.started_at),
        )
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
        await self._store.write(
            "INSERT INTO messages(id, session_id, turn_id, role, kind, content, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (new_id("m_"), session_id, turn_id, "assistant", "text", text, ts),
        )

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
