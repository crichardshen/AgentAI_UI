"""SSE 流与 Last-Event-ID 重放（M1 4.8）。"""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Query
from starlette.requests import Request
from starlette.responses import StreamingResponse

from agent_desk.api.deps import AppContext, get_ctx
from agent_desk.events.model import Event

router = APIRouter(tags=["stream"])

HEARTBEAT_INTERVAL = 15.0


def _sse(event_type: str, data: dict, event_id: int | None = None) -> str:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_type}")
    lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    lines.append("")
    lines.append("")
    return "\n".join(lines)


def _format_event(event: Event) -> str:
    return _sse(event.type, event.to_sse_data(), event_id=event.id)


@router.get("/sessions/{session_id}/stream")
async def stream(session_id: str, request: Request,
                 last_event_id: int | None = Query(default=None),
                 ctx: AppContext = Depends(get_ctx)) -> StreamingResponse:
    # 会话必须存在（不存在则 404 SESSION_NOT_FOUND）。
    await ctx.manager.get_session(session_id)

    header_id = request.headers.get("last-event-id")
    effective: int | None = last_event_id
    if effective is None and header_id and header_id.isdigit():
        effective = int(header_id)

    sub = ctx.bus.subscribe(session_id)

    async def gen():
        try:
            if effective is None:
                # 1) 无 Last-Event-ID：先发 snapshot
                snap = await ctx.manager.snapshot(session_id)
                yield _sse("snapshot", snap, event_id=snap["max_event_id"])
            else:
                replayed = await ctx.bus.replay(session_id, effective)
                if replayed is None:
                    # 3) 缺口超阈值：snapshot 后从 max_event_id 续流
                    snap = await ctx.manager.snapshot(session_id)
                    yield _sse("snapshot", snap, event_id=snap["max_event_id"])
                else:
                    # 2) 缺口 ≤ 阈值：增量补发
                    for ev in replayed:
                        yield _format_event(ev)

            while True:
                try:
                    event = await asyncio.wait_for(sub.queue.get(), timeout=HEARTBEAT_INTERVAL)
                except TimeoutError:
                    yield ": ping\n\n"
                    yield _sse("heartbeat", {"ts": asyncio.get_running_loop().time()})
                    continue
                if sub.truncated:
                    sub.truncated = False
                    snap = await ctx.manager.snapshot(session_id)
                    yield _sse("snapshot", snap, event_id=snap["max_event_id"])
                    continue
                if await request.is_disconnected():
                    break
                yield _format_event(event)
        finally:
            ctx.bus.unsubscribe(session_id, sub)

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return StreamingResponse(gen(), media_type="text/event-stream; charset=utf-8", headers=headers)
