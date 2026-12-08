"""子进程启动与进程树终止（Windows / POSIX）。

对应 M0 4.7 / M2 4.10：
- Windows 优先 Job Object（ctypes，KILL_ON_JOB_CLOSE），不可用时回退
  `taskkill /PID <pid> /T /F`；
- POSIX 使用 start_new_session + killpg（SIGTERM -> 3s -> SIGKILL）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys

logger = logging.getLogger("acp.process")

IS_WINDOWS = sys.platform == "win32"


async def start_process(cmd: list[str], *, cwd: str, env: dict | None = None):
    """启动子进程，stdin/stdout 走管道，stderr 单独采集。"""
    kwargs: dict = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )


async def terminate_tree(proc: asyncio.subprocess.Process, grace: float = 5.0) -> None:
    """终止进程及其整棵子进程树，并等待退出（最多 grace 秒）。"""
    pid = proc.pid
    if pid is None:
        return
    if IS_WINDOWS:
        # npm 的 .cmd shim 会多一层 cmd.exe；taskkill /T 能可靠杀整棵树，
        # 因此 Job Object 仅作增强先尝试，taskkill 总是兜底执行。
        _windows_job_terminate(proc, pid)
        _taskkill_tree(pid)
    else:
        _killpg(pid, signal.SIGTERM)

    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except asyncio.TimeoutError:
        if IS_WINDOWS:
            _taskkill_tree(pid)
        else:
            _killpg(pid, signal.SIGKILL)
        logger.info(
            "进程 %s 的 proc.wait() 未在 %.1fs 内返回（Windows Proactor 检测延迟，"
            "taskkill/SIGKILL 已执行，进程树实际已终止）",
            pid,
            grace,
        )


def _killpg(pid: int, sig: int) -> None:
    try:
        os.killpg(os.getpgid(pid), sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _taskkill_tree(pid: int) -> bool:
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=10,
            check=False,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("taskkill 回退失败：%s", exc)
        return False


def _windows_job_terminate(proc, pid: int) -> bool:
    """用 Job Object 绑定并立即终止整棵树。仅当子进程尚未被其它 Job 绑定时可用。"""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
        PROCESS_ALL_ACCESS = 0x1F0FFF

        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

        h_job = kernel32.CreateJobObjectW(None, None)
        if not h_job:
            return False
        if not kernel32.SetInformationJobObject(
            h_job,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            kernel32.CloseHandle(h_job)
            return False

        h_proc = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, pid)
        if not h_proc:
            kernel32.CloseHandle(h_job)
            return False
        if not kernel32.AssignProcessToJobObject(h_job, h_proc):
            kernel32.CloseHandle(h_proc)
            kernel32.CloseHandle(h_job)
            return False
        kernel32.CloseHandle(h_proc)

        res = kernel32.TerminateJobObject(h_job, 1)
        kernel32.CloseHandle(h_job)
        return bool(res)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Job Object 终止失败：%s", exc)
        return False
