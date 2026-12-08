"""ACP Runtime：一个会话一个 ``gemini --acp`` 子进程（M1 4.6）。"""

from __future__ import annotations

import asyncio
from typing import Any

from agent_desk.errors import AppError
from agent_desk.runtime.acp_client import AcpClient
from agent_desk.runtime.base import RuntimeAdapter, RuntimeSink
from agent_desk.runtime.process import popen_kwargs, resolve_cli, terminate_tree

# 内部审批模式 → ACP modeId（驼峰，acp-contract §2.2 / 附录 A）
MODE_ID_MAP = {"plan": "plan", "auto_edit": "autoEdit", "default": "default"}

HANDSHAKE_TIMEOUT = 15.0


class AcpRuntime(RuntimeAdapter):
    def __init__(
        self,
        *,
        cli_path: str,
        cwd: str,
        sink: RuntimeSink,
        model: str | None = None,
        approval_mode: str = "plan",
    ) -> None:
        self._cli_path = cli_path
        self._cwd = cwd
        self._sink = sink
        self._model = model
        self._approval_mode = approval_mode

        self._proc: asyncio.subprocess.Process | None = None
        self._client: AcpClient | None = None
        self._supervisor: asyncio.Task | None = None
        self._closing = False
        self._resume_session_id: str | None = None

        self.gemini_session_id: str | None = None
        self.model: str | None = None
        self.modes: dict[str, Any] | None = None
        self.protocol_version: int | None = None
        self.agent_info: dict[str, Any] | None = None
        self.auth_methods: list[dict] | None = None
        self.last_event_at: float = 0.0

    # ---- 生命周期 -------------------------------------------------------
    async def start(self, *, cwd: str | None = None, model: str | None = None,
                    approval_mode: str | None = None,
                    resume_session_id: str | None = None) -> bool:
        """启动并握手。``resume_session_id`` 非空时优先 ``session/load`` 恢复上下文。

        返回 True 表示成功恢复（上下文连续），False 表示新建（上下文可能不连续）。
        """
        self._resume_session_id = resume_session_id
        if cwd:
            self._cwd = cwd
        if model:
            self._model = model
        if approval_mode:
            self._approval_mode = approval_mode

        argv = resolve_cli(self._cli_path)
        argv = [*argv, "--acp"]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._cwd,
                **popen_kwargs(),
            )
        except (OSError, FileNotFoundError) as exc:
            raise AppError("CLI_NOT_FOUND", f"启动 CLI 失败: {argv[0]}", detail=str(exc)) from exc

        self._client = AcpClient(
            self._proc,
            on_notification=self._on_notification,
            on_request=self._on_request,
        )
        await self._client.start()
        self._supervisor = asyncio.create_task(self._watch_exit(), name="acp-supervisor")

        await self._handshake()
        if resume_session_id:
            try:
                await self.load_session(resume_session_id)
                return True
            except AppError:
                # 降级 session/new，标记上下文可能不连续（M1 4.10）。
                await self._new_session()
                return False
        await self._new_session()
        return False

    async def _handshake(self) -> None:
        assert self._client is not None
        params = {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
        }
        resp = await self._client.request("initialize", params, timeout=HANDSHAKE_TIMEOUT)
        if not isinstance(resp, dict):
            raise AppError("ACP_HANDSHAKE_FAILED", "initialize 返回异常", detail=resp)
        self.protocol_version = resp.get("protocolVersion")
        self.agent_info = resp.get("agentInfo")
        self.auth_methods = resp.get("authMethods")

    async def _new_session(self) -> None:
        assert self._client is not None
        params: dict[str, Any] = {"cwd": self._cwd, "mcpServers": []}
        if self._model:
            params["model"] = self._model
        resp = await self._client.request("session/new", params, timeout=HANDSHAKE_TIMEOUT)
        if not isinstance(resp, dict) or not resp.get("sessionId"):
            raise AppError("ACP_HANDSHAKE_FAILED", "session/new 未返回 sessionId", detail=resp)
        self.gemini_session_id = resp["sessionId"]
        self.modes = resp.get("modes")
        models = resp.get("models") or {}
        # 当前模型取 currentModelId，不依赖 availableModels（Q-02 / acp-contract §2.2）。
        self.model = models.get("currentModelId") or self._model
        await self._apply_mode()

    async def _apply_mode(self) -> None:
        assert self._client is not None and self.gemini_session_id
        desired = MODE_ID_MAP.get(self._approval_mode, "plan")
        current = (self.modes or {}).get("currentModeId")
        if current == desired:
            return
        try:
            await self._client.request(
                "session/set_mode",
                {"sessionId": self.gemini_session_id, "modeId": desired},
                timeout=HANDSHAKE_TIMEOUT,
            )
        except AppError:
            # 模式切换失败不阻塞（可能受托管策略限制），仅记录。
            pass

    @property
    def available_mode_ids(self) -> list[str]:
        """CLI ``session/new`` 返回的可选 modeId 列表（可能为空）。"""
        modes = self.modes or {}
        available = modes.get("availableModes")
        if not isinstance(available, list):
            return []
        ids: list[str] = []
        for item in available:
            mode_id = item.get("id") if isinstance(item, dict) else item
            if mode_id:
                ids.append(str(mode_id))
        return ids

    async def set_mode(self, approval_mode: str) -> bool:
        """切换到内部审批模式；返回是否成功下发。"""
        self._approval_mode = approval_mode
        desired = MODE_ID_MAP.get(approval_mode, "plan")
        available = self.available_mode_ids
        if available and desired not in available:
            return False
        await self._apply_mode()
        if isinstance(self.modes, dict):
            self.modes["currentModeId"] = desired
        return True

    async def load_session(self, gemini_session_id: str) -> None:
        """用已有会话 ID 发 ``session/load`` 恢复工作区上下文（M1 4.10）。"""
        assert self._client is not None
        resp = await self._client.request(
            "session/load",
            {"sessionId": gemini_session_id, "cwd": self._cwd, "mcpServers": []},
            timeout=HANDSHAKE_TIMEOUT,
        )
        self.gemini_session_id = gemini_session_id
        if isinstance(resp, dict):
            self.modes = resp.get("modes") or self.modes
            models = resp.get("models") or {}
            self.model = models.get("currentModelId") or self.model

    async def prompt(self, turn_id: str, text: str) -> dict | None:
        assert self._client is not None and self.gemini_session_id
        try:
            result = await self._client.request(
                "session/prompt",
                {
                    "sessionId": self.gemini_session_id,
                    "prompt": [{"type": "text", "text": text}],
                },
                timeout=None,
            )
        except AppError as exc:
            if exc.code == "RUNTIME_EXITED":
                return None
            raise
        return result if isinstance(result, dict) else None

    async def cancel(self) -> None:
        """尝试 ``session/cancel``（0.72.1 无此方法，忽略失败，见 M1 4.10）。"""
        if self._client is None or not self.gemini_session_id:
            return
        try:
            await self._client.request(
                "session/cancel", {"sessionId": self.gemini_session_id}, timeout=3.0
            )
        except AppError:
            pass

    async def kill(self) -> None:
        """仅终止进程树（不设 closing），让 supervisor 正常上报 on_exit（用于 /stop）。"""
        if self._proc is not None:
            await terminate_tree(self._proc)

    async def close(self) -> None:
        self._closing = True
        if self._client is not None:
            await self._client.close()
        if self._proc is not None:
            await terminate_tree(self._proc)
        if self._supervisor is not None and not self._supervisor.done():
            self._supervisor.cancel()
            try:
                await self._supervisor
            except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110
                # 监督任务在关闭阶段的取消/异常属预期，忽略即可。
                pass

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def exit_code(self) -> int | None:
        return self._proc.returncode if self._proc is not None else None

    # ---- 回调路由 -------------------------------------------------------
    async def _on_notification(self, method: str, params: dict) -> None:
        if method == "session/update":
            self.last_event_at = asyncio.get_running_loop().time()
            await self._sink.on_update(params)
        # 其它通知在 M1 忽略。

    async def _on_request(self, method: str, params: dict) -> dict | None:
        if method == "session/request_permission":
            return await self._sink.on_permission(params)
        # 未声明 fs/terminal 能力，理论不会到达；返回空结果兜底。
        return {}

    async def _watch_exit(self) -> None:
        proc = self._proc
        if proc is None:
            return
        code = await proc.wait()
        if self._closing:
            return
        tail = self._client.stderr_tail if self._client else ""
        await self._sink.on_exit(code, tail)
