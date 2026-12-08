"""JSONL 归档：每会话一个 ``history/<session_id>.jsonl``（M1 4.9）。

独立协程串行追加，失败不阻塞主流程，只记一次降级标记。
"""

from __future__ import annotations

import asyncio
from pathlib import Path


class EventArchive:
    def __init__(self, history_dir: Path) -> None:
        self._dir = Path(history_dir)
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._files: dict[str, object] = {}
        self._degraded: set[str] = set()
        self._stop = object()

    async def start(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        self._task = asyncio.create_task(self._loop(), name="event-archive")

    def append(self, session_id: str, line: str) -> None:
        self._queue.put_nowait((session_id, line))

    async def _loop(self) -> None:
        while True:
            item = await self._queue.get()
            if item is self._stop:
                self._close_all()
                return
            session_id, line = item
            self._write(session_id, line)

    def _write(self, session_id: str, line: str) -> None:
        if session_id in self._degraded:
            return
        try:
            fh = self._files.get(session_id)
            if fh is None:
                path = self._dir / f"{session_id}.jsonl"
                fh = open(path, "a", encoding="utf-8")  # noqa: SIM115 - 长生命周期句柄
                self._files[session_id] = fh
            fh.write(line + "\n")  # type: ignore[attr-defined]
            fh.flush()  # type: ignore[attr-defined]
        except OSError:
            # 归档失败降级：诊断页可显示“该会话可恢复等级降低”。
            self._degraded.add(session_id)

    def is_degraded(self, session_id: str) -> bool:
        return session_id in self._degraded

    def degraded_sessions(self) -> list[str]:
        return sorted(self._degraded)

    def delete_session(self, session_id: str) -> None:
        fh = self._files.pop(session_id, None)
        if fh is not None:
            try:
                fh.close()  # type: ignore[attr-defined]
            except OSError:
                pass
        path = self._dir / f"{session_id}.jsonl"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _close_all(self) -> None:
        for fh in self._files.values():
            try:
                fh.close()  # type: ignore[attr-defined]
            except OSError:
                pass
        self._files.clear()

    async def close(self) -> None:
        if self._task is not None:
            await self._queue.put(self._stop)
            await self._task
            self._task = None
