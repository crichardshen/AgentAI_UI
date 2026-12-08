"""换行分隔 JSON-RPC 2.0 客户端（asyncio）。

对应 M0 4.2 的传输约定：
- 单行上限 8MB，超限视为协议错误；
- 写入 json.dumps(..., ensure_ascii=False) + "\\n"，立即 flush；
- 自增 id -> Future 映射，响应按 id 路由；无 id 的消息按通知分发；
- 非 JSON 行只进日志，不解析为内容。
"""

from __future__ import annotations

import asyncio
import json
import logging

logger = logging.getLogger("acp.rpc")

MAX_LINE_BYTES = 8 * 1024 * 1024  # 8MB


class JsonRpcError(Exception):
    """JSON-RPC 错误响应（响应中含 error 字段）。"""

    def __init__(self, code, message, data=None):
        self.code = code
        self.message = message
        self.data = data
        super().__init__(f"JSON-RPC error {code}: {message}")


class ProtocolError(Exception):
    """协议层错误：非 JSON 行、超长行、stdout EOF、读循环异常。"""


class JsonRpcClient:
    """面向一个子进程 stdin/stdout 的换行分隔 JSON-RPC 客户端。"""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        *,
        on_notification=None,
        on_request=None,
    ):
        self.proc = proc
        self.on_notification = on_notification
        self.on_request = on_request
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: asyncio.Task | None = None

    async def start(self) -> None:
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break  # EOF
                if len(raw) > MAX_LINE_BYTES:
                    self._fail_all(
                        ProtocolError(f"stdout 单行超过 {MAX_LINE_BYTES} 字节")
                    )
                    continue
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning(
                        "非 JSON 行已忽略（%d 字符）：%.200s", len(line), line
                    )
                    continue
                self._dispatch(obj)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 读循环异常统一失败挂起请求
            self._fail_all(exc)
        finally:
            self._fail_all(ProtocolError("stdout EOF（子进程已退出）"))

    def _dispatch(self, obj: object) -> None:
        if not isinstance(obj, dict):
            logger.warning("非对象 JSON-RPC 帧已忽略：%r", obj)
            return
        msg_id = obj.get("id")
        if "id" in obj and msg_id is not None:
            fut = self._pending.pop(msg_id, None)
            if fut is not None and not fut.done():
                if "error" in obj:
                    err = obj["error"] or {}
                    fut.set_exception(
                        JsonRpcError(
                            err.get("code"),
                            err.get("message"),
                            err.get("data"),
                        )
                    )
                else:
                    fut.set_result(obj.get("result"))
            else:
                # Agent 发起的反向请求（session/request_permission、fs/*、terminal/*）。
                if self.on_request is not None:
                    try:
                        self.on_request(obj)
                    except Exception:  # noqa: BLE001
                        logger.exception("Agent 请求处理器异常")
        else:
            # 通知
            if self.on_notification is not None:
                try:
                    self.on_notification(obj)
                except Exception:  # noqa: BLE001
                    logger.exception("通知处理器异常")

    def _fail_all(self, exc: Exception) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def request(
        self,
        method: str,
        params=None,
        *,
        timeout: float | None = None,
    ):
        self._next_id += 1
        msg_id = self._next_id
        frame: dict = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            frame["params"] = params
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        await self._send(frame)
        if timeout is None:
            return await fut
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._pending.pop(msg_id, None)
            raise

    async def notify(self, method: str, params=None) -> None:
        frame: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            frame["params"] = params
        await self._send(frame)

    async def respond(self, request_id, result) -> None:
        """响应 Agent 发起的反向请求（如 session/request_permission）。"""
        frame: dict = {"jsonrpc": "2.0", "id": request_id, "result": result}
        await self._send(frame)

    async def _send(self, frame: dict) -> None:
        assert self.proc.stdin is not None
        data = json.dumps(frame, ensure_ascii=False).encode("utf-8") + b"\n"
        self.proc.stdin.write(data)
        await self.proc.stdin.drain()

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
