"""Runtime 适配层抽象（M1 4.6）。

``RuntimeAdapter`` 抽象 ACP 主通道；headless 仅保留占位实现（调用即 ``NOT_IMPLEMENTED``），
避免在 M1 引入第二条未验证通道。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class RuntimeSink(Protocol):
    """Runtime 向会话管理器回传事件的回调集合。"""

    async def on_update(self, update: dict) -> None:
        """收到 ``session/update`` 通知的 params（含 sessionId 与 update）。"""

    async def on_permission(self, request: dict) -> dict:
        """收到 ``session/request_permission`` 反向请求，返回要回传的 result。"""

    async def on_prompt_result(self, turn_id: str, result: dict | None) -> None:
        """``session/prompt`` 返回（可能为 None）。"""

    async def on_exit(self, exit_code: int | None, stderr_tail: str) -> None:
        """CLI 进程退出。"""


class RuntimeAdapter(ABC):
    """一个会话对应一个 Runtime 实例。"""

    gemini_session_id: str | None = None
    model: str | None = None
    modes: dict[str, Any] | None = None

    @abstractmethod
    async def start(self, *, cwd: str, model: str | None = None,
                    approval_mode: str = "plan") -> None:
        """启动进程、握手、建会话。失败抛 AppError。"""

    @abstractmethod
    async def prompt(self, turn_id: str, text: str) -> dict | None:
        """发送 ``session/prompt`` 并等待回合结束，返回结果或 None。"""

    @abstractmethod
    async def cancel(self) -> None:
        """尝试优雅取消（0.72.1 无此方法，实现里忽略失败）。"""

    @abstractmethod
    async def close(self) -> None:
        """终止进程树并清理。"""

    @property
    @abstractmethod
    def alive(self) -> bool:
        """进程是否仍存活。"""


class NotImplementedRuntime(RuntimeAdapter):
    """headless 降级占位：M1 不实现，调用即报 NOT_IMPLEMENTED。"""

    def __init__(self) -> None:
        from agent_desk.errors import AppError

        raise AppError("NOT_IMPLEMENTED", "headless 降级通道在 M1 未实现")
