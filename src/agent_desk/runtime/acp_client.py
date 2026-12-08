"""ACP JSON-RPC 客户端：stdio 换行分隔 JSON 帧（M1 4.6 / acp-contract §1）。

帧路由：
1. 带 ``id`` 且命中本地 pending → 完成对应 Future；
2. 带 ``id`` 但未命中 → Agent 反向请求（如 ``session/request_permission``），交给 ``on_request``；
3. 无 ``id`` → 通知，交给 ``on_notification``。
stderr 独立读协程，按行限长脱敏后只进日志。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

from agent_desk.errors import AppError
from agent_desk.redact import redact_text

MAX_LINE = 8 * 1024 * 1024
STDERR_LINE_MAX = 4096

NotificationHandler = Callable[[str, dict], Awaitable[None]]
RequestHandler = Callable[[str, dict], Awaitable[dict | None]]
StderrHandler = Callable[[str], Awaitable[None]]


def _rpc_error(err: dict) -> AppError:
    code = err.get("code")
    if code == -32601:
        return AppError("NOT_IMPLEMENTED", err.get("message", "Method not found"), detail=err)
    return AppError("INTERNAL", err.get("message", "JSON-RPC error"), detail=err, http_status=502)


class AcpClient:
    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        *,
        on_notification: NotificationHandler,
        on_request: RequestHandler,
        on_stderr_line: StderrHandler | None = None,
    ) -> None:
        self._proc = proc
        self._on_notification = on_notification
        self._on_request = on_request
        self._on_stderr_line = on_stderr_line
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 1
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._stderr_tail: list[str] = []

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_tail[-20:])

    async def start(self) -> None:
        self._reader_task = asyncio.create_task(self._read_loop(), name="acp-reader")
        if self._proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._stderr_loop(), name="acp-stderr")

    # ---- 请求 / 通知 / 回执 ---------------------------------------------
    async def request(self, method: str, params: dict, *, timeout: float | None = None) -> dict | None:
        rid = self._next_id
        self._next_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            if timeout is not None:
                return await asyncio.wait_for(fut, timeout)
            return await fut
        except TimeoutError as exc:
            raise AppError("ACP_HANDSHAKE_FAILED", f"请求 {method} 超时", detail={"timeout": timeout}) from exc
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: dict) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def respond(self, rid, result: dict | None) -> None:
        await self._write({"jsonrpc": "2.0", "id": rid, "result": result if result is not None else {}})

    async def _write(self, msg: dict) -> None:
        if self._proc.stdin is None:
            raise AppError("RUNTIME_EXITED", "CLI stdin 不可用")
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self._proc.stdin.write(data)
                await self._proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise AppError("RUNTIME_EXITED", "CLI 进程已退出，写入失败") from exc

    # ---- 读循环 ---------------------------------------------------------
    async def _read_loop(self) -> None:
        stdout = self._proc.stdout
        assert stdout is not None
        try:
            while True:
                line = await stdout.readline()
                if not line:
                    break
                if len(line) > MAX_LINE:
                    continue  # 超限行丢弃（只可能进日志）
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue  # 非 JSON 行不进内容流
                await self._route(msg)
        finally:
            err = AppError("RUNTIME_EXITED", "CLI 进程输出流结束")
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    async def _route(self, msg: dict) -> None:
        rid = msg.get("id")
        if rid is not None:
            fut = self._pending.get(rid)
            if fut is not None:
                if not fut.done():
                    if "error" in msg:
                        fut.set_exception(_rpc_error(msg["error"]))
                    else:
                        fut.set_result(msg.get("result"))
                return
            # 未命中 → Agent 反向请求
            method = msg.get("method", "")
            params = msg.get("params") or {}
            result = await self._on_request(method, params)
            await self.respond(rid, result)
            return
        # 通知
        await self._on_notification(msg.get("method", ""), msg.get("params") or {})

    async def _stderr_loop(self) -> None:
        stderr = self._proc.stderr
        assert stderr is not None
        while True:
            line = await stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip("\r\n")[:STDERR_LINE_MAX]
            if not text:
                continue
            # 脱敏后再入尾部缓冲：stderr 常含凭据，尾部会进错误详情与诊断页。
            text = redact_text(text)
            self._stderr_tail.append(text)
            if len(self._stderr_tail) > 50:
                self._stderr_tail.pop(0)
            if self._on_stderr_line is not None:
                await self._on_stderr_line(text)

    async def close(self) -> None:
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110
                    # 关闭阶段的任务取消/异常属预期，忽略即可。
                    pass
