"""进程辅助：CLI 解析、进程组、进程树终止（M1 4.6 / M0 AC-M0-12）。

Windows 优先 Job Object，不可用时回退 ``taskkill /PID <pid> /T /F``；
POSIX 用 ``start_new_session=True`` + ``killpg``。
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from agent_desk.errors import AppError


def split_cli(cli_path: str) -> list[str]:
    """把 ``cli_path`` 解析为 argv 前缀。

    - 若整体是一个存在的文件路径，直接使用；
    - 否则按空白拆分，支持 ``AGENT_DESK_CLI_PATH="python tests/fake_gemini/fake_acp.py"``。
    """
    if not cli_path:
        raise AppError("CLI_NOT_FOUND", "未配置 CLI 路径")
    if os.path.exists(cli_path):
        return [cli_path]
    return cli_path.split()


def resolve_cli(cli_path: str) -> list[str]:
    """解析可执行文件；找不到抛 ``CLI_NOT_FOUND``。"""
    parts = split_cli(cli_path)
    head = parts[0]
    resolved = shutil.which(head) or (head if Path(head).exists() else None)
    if not resolved:
        raise AppError("CLI_NOT_FOUND", f"未找到可执行文件: {head}", detail={"cli_path": cli_path})
    return [resolved, *parts[1:]]


def popen_kwargs() -> dict:
    """平台相关的进程组参数。"""
    if os.name == "nt":
        # Windows 上没有 start_new_session；用 CREATE_NEW_PROCESS_GROUP 便于 taskkill /T。
        import subprocess

        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


async def terminate_tree(proc: asyncio.subprocess.Process, timeout: float = 5.0) -> None:
    """终止整个进程树，Windows 兜底 taskkill /T /F，POSIX 用 killpg。"""
    if proc.returncode is not None:
        return
    if os.name == "nt":
        await _taskkill(proc.pid)
    else:
        await _killpg(proc, signal_sig=15)
    try:
        await asyncio.wait_for(proc.wait(), timeout)
    except TimeoutError:
        if os.name == "nt":
            await _taskkill(proc.pid)
        else:
            await _killpg(proc, signal_sig=9)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            pass


async def _taskkill(pid: int) -> None:
    try:
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await killer.wait()
    except (OSError, FileNotFoundError):
        pass


async def _killpg(proc: asyncio.subprocess.Process, *, signal_sig: int) -> None:

    try:
        os.killpg(os.getpgid(proc.pid), signal_sig)
    except (ProcessLookupError, PermissionError):
        try:
            if signal_sig == 9:
                proc.kill()
            else:
                proc.terminate()
        except ProcessLookupError:
            pass


def is_alive(proc: asyncio.subprocess.Process | None) -> bool:
    return proc is not None and proc.returncode is None
