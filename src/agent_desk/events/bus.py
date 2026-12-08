"""事件总线：序号分配、环形缓冲、节流合并、订阅广播（M1 4.7）。

- ``events.id`` 由本模块统一分配（全局单调递增，SSE ``id:`` 直接使用）；
- 每会话 2,000 条环形缓冲与订阅者集合；发布顺序：入缓冲 → 入写队列 → 分发；
- ``message.delta`` 每 50ms 合并为一条，落库按合并后粒度。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque

from agent_desk.db.store import Store
from agent_desk.events.archive import EventArchive
from agent_desk.events.model import Event, Subscriber, truncate_payload


class EventBus:
    RING_SIZE = 2000
    SUB_QUEUE = 2000
    DELTA_INTERVAL = 0.05

    def __init__(self, store: Store, archive: EventArchive) -> None:
        self._store = store
        self._archive = archive
        self._rings: dict[str, deque[Event]] = {}
        self._latest: dict[str, int] = {}
        self._subs: dict[str, list[Subscriber]] = {}
        self._next_id = 0
        self._lock = asyncio.Lock()
        self._delta_pending: dict[tuple[str, str | None], str] = {}
        self._delta_task: asyncio.Task | None = None

    async def start(self) -> None:
        self._next_id = await self._store.max_event_id()
        self._delta_task = asyncio.create_task(self._delta_loop(), name="event-bus-delta")

    async def close(self) -> None:
        if self._delta_task is not None:
            self._delta_task.cancel()
            try:
                await self._delta_task
            except asyncio.CancelledError:
                pass
            self._delta_task = None
        await self._flush_deltas()

    # ---- 发布 -----------------------------------------------------------
    async def publish(self, session_id: str, type: str, payload: dict, *,
                      turn_id: str | None = None) -> Event:
        if type != "message.delta" and turn_id is not None:
            await self._flush_turn_delta(session_id, turn_id)
        async with self._lock:
            self._next_id += 1
            event = Event(
                id=self._next_id,
                session_id=session_id,
                type=type,
                payload=truncate_payload(payload),
                ts=time.time(),
                turn_id=turn_id,
            )
            self._latest[session_id] = event.id
            self._rings.setdefault(session_id, deque(maxlen=self.RING_SIZE)).append(event)
            self._store.enqueue_event(
                "INSERT INTO events(id, session_id, turn_id, type, payload_json, ts) "
                "VALUES(?,?,?,?,?,?)",
                (event.id, session_id, turn_id, type,
                 json.dumps(event.payload, ensure_ascii=False), event.ts),
            )
            self._archive.append(session_id, event.to_jsonl())
            for sub in self._subs.get(session_id, []):
                try:
                    sub.queue.put_nowait(event)
                except asyncio.QueueFull:
                    sub.truncated = True
            return event

    def push_delta(self, session_id: str, turn_id: str | None, text: str) -> None:
        """累积 message.delta 片段，由节流协程合并发布。"""
        if not text:
            return
        key = (session_id, turn_id)
        self._delta_pending[key] = self._delta_pending.get(key, "") + text

    async def _delta_loop(self) -> None:
        while True:
            await asyncio.sleep(self.DELTA_INTERVAL)
            await self._flush_deltas()

    async def _flush_deltas(self) -> None:
        for key in list(self._delta_pending.keys()):
            text = self._delta_pending.pop(key, None)
            if text:
                session_id, turn_id = key
                await self.publish(session_id, "message.delta", {"text": text}, turn_id=turn_id)

    async def _flush_turn_delta(self, session_id: str, turn_id: str | None) -> None:
        text = self._delta_pending.pop((session_id, turn_id), None)
        if text:
            await self.publish(session_id, "message.delta", {"text": text}, turn_id=turn_id)

    # ---- 订阅 -----------------------------------------------------------
    def subscribe(self, session_id: str) -> Subscriber:
        sub = Subscriber(queue=asyncio.Queue(maxsize=self.SUB_QUEUE))
        self._subs.setdefault(session_id, []).append(sub)
        return sub

    def unsubscribe(self, session_id: str, sub: Subscriber) -> None:
        subs = self._subs.get(session_id)
        if not subs:
            return
        try:
            subs.remove(sub)
        except ValueError:
            pass
        if not subs:
            self._subs.pop(session_id, None)

    def subscriber_count(self, session_id: str) -> int:
        return len(self._subs.get(session_id, []))

    # ---- 重放 -----------------------------------------------------------
    async def latest_id(self, session_id: str) -> int:
        if session_id in self._latest:
            return self._latest[session_id]
        latest = await self._store.max_event_id(session_id)
        self._latest.setdefault(session_id, latest)
        return latest

    async def replay(self, session_id: str, after_id: int, *,
                     max_gap: int = RING_SIZE) -> list[Event] | None:
        """返回 ``id > after_id`` 的事件；缺口超阈值返回 None（调用方改走快照）。

        优先使用内存环形缓冲：事件入缓冲后立即可重放，无需等待事件面批写落库，
        避免“刚发布即重连”时因 ``events`` 表尚未提交而漏发（如终端 ``turn.end``）。
        仅在缓冲未覆盖整个缺口（已淘汰，或会话来自旧进程）时回退到 SQLite。
        """
        latest = await self.latest_id(session_id)
        if after_id >= latest:
            return []
        if (latest - after_id) > max_gap:
            return None
        ring = self._rings.get(session_id)
        if ring:
            events = [e for e in ring if e.id > after_id]
            # 缓冲首条正好接续 after_id，说明缺口被完整覆盖，可直接回放。
            if events and events[0].id == after_id + 1:
                return events
        rows = await self._store.read(
            "SELECT id, session_id, turn_id, type, payload_json, ts FROM events "
            "WHERE session_id=? AND id>? ORDER BY id LIMIT ?",
            (session_id, after_id, max_gap),
        )
        return [Event.from_row(r) for r in rows]

    def drop_session(self, session_id: str) -> None:
        self._rings.pop(session_id, None)
        self._latest.pop(session_id, None)
