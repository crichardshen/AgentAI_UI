"""SQLite 存储层（M1 4.4）。

写模型分两类：
- **控制面写**（sessions / turns / messages / audit）：``write()`` 立即在写线程提交，
  保证“写后即可读”，代码简单且频率低。
- **事件面写**（events）：``enqueue_event()`` 进入单一队列，由写协程每 50ms 或累计 200 条批提交，
  覆盖高频事件（AC-M1-11）。读走独立只读连接。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from agent_desk.db.migrate import connect as _connect
from agent_desk.db.migrate import migrate as _run_migrations
from agent_desk.db.search import SearchIndex


class Store:
    BATCH_MAX = 200
    FLUSH_INTERVAL = 0.05

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._write_conn: sqlite3.Connection | None = None
        self._read_conn: sqlite3.Connection | None = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._writer_task: asyncio.Task | None = None
        self._thread_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._stop = object()
        self.search = SearchIndex()

    # ---- 生命周期 -------------------------------------------------------
    async def start(self) -> None:
        self._write_conn = await asyncio.to_thread(_connect, self.db_path)
        await asyncio.to_thread(_run_migrations, self._write_conn)
        await asyncio.to_thread(self.search.setup, self._write_conn)
        self._read_conn = await asyncio.to_thread(_connect, self.db_path)
        self._queue = asyncio.Queue()
        self._writer_task = asyncio.create_task(self._writer_loop(), name="store-writer")

    async def close(self) -> None:
        if self._writer_task is not None:
            await self._queue.put(self._stop)
            await self._writer_task
            self._writer_task = None
        for conn in (self._write_conn, self._read_conn):
            if conn is not None:
                await asyncio.to_thread(conn.close)
        self._write_conn = None
        self._read_conn = None

    # ---- 写：控制面（同步提交） -----------------------------------------
    async def write(self, sql: str, params: Iterable[Any] = ()) -> None:
        await asyncio.to_thread(self._exec_one, sql, tuple(params))

    def _exec_one(self, sql: str, params: tuple) -> None:
        assert self._write_conn is not None
        with self._thread_lock:
            try:
                self._write_conn.execute(sql, params)
                self._write_conn.commit()
            except sqlite3.Error:
                self._write_conn.rollback()
                raise

    async def write_many(self, items: list[tuple[str, tuple]]) -> None:
        await asyncio.to_thread(self._exec_batch, items)

    # ---- 写：事件面（批队列） -------------------------------------------
    def enqueue_event(self, sql: str, params: Iterable[Any]) -> None:
        self._queue.put_nowait((sql, tuple(params)))

    async def _writer_loop(self) -> None:
        batch: list[tuple[str, tuple]] = []
        while True:
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=self.FLUSH_INTERVAL)
            except TimeoutError:
                if batch:
                    await self._flush(batch)
                    batch = []
                continue
            if item is self._stop:
                if batch:
                    await self._flush(batch)
                return
            batch.append(item)
            if len(batch) >= self.BATCH_MAX:
                await self._flush(batch)
                batch = []

    async def _flush(self, batch: list[tuple[str, tuple]]) -> None:
        await asyncio.to_thread(self._exec_batch, batch, True)

    def _exec_batch(self, batch: list[tuple[str, tuple]], tolerant: bool = False) -> None:
        assert self._write_conn is not None
        with self._thread_lock:
            try:
                self._write_conn.execute("BEGIN")
                for sql, params in batch:
                    try:
                        self._write_conn.execute(sql, params)
                    except sqlite3.IntegrityError:
                        # 事件为尽力而为：会话已删除等竞态下丢弃该条，不阻塞其余事件。
                        if not tolerant:
                            raise
                self._write_conn.commit()
            except sqlite3.Error:
                self._write_conn.rollback()
                raise

    # ---- 读 -------------------------------------------------------------
    async def read(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        return await asyncio.to_thread(self._read_all, sql, tuple(params))

    async def read_one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        rows = await self.read(sql, params)
        return rows[0] if rows else None

    def _read_all(self, sql: str, params: tuple) -> list[dict]:
        assert self._read_conn is not None
        # 只读连接被 to_thread 的多个工作线程共享，必须串行化：
        # 同一 sqlite3.Connection 跨线程并发使用会触发 InterfaceError。
        with self._read_lock:
            cur = self._read_conn.execute(sql, params)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    async def max_event_id(self, session_id: str | None = None) -> int:
        if session_id is None:
            row = await self.read_one("SELECT COALESCE(MAX(id),0) AS v FROM events")
        else:
            row = await self.read_one(
                "SELECT COALESCE(MAX(id),0) AS v FROM events WHERE session_id=?", (session_id,)
            )
        return int(row["v"]) if row else 0

    # ---- 全文检索 -------------------------------------------------------
    async def search_messages(self, query: str, *, limit: int = 200) -> list[dict]:
        return await asyncio.to_thread(self._search_messages, query, limit)

    def _search_messages(self, query: str, limit: int) -> list[dict]:
        assert self._read_conn is not None
        with self._read_lock:
            return self.search.search(self._read_conn, query, limit=limit)
