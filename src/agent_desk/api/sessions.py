"""会话、项目与 Turn 接口（M1 4.15）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from agent_desk.api.deps import AppContext, get_ctx
from agent_desk.errors import AppError
from agent_desk.session.transfer import content_disposition

_EXPORT_MEDIA = {
    "md": "text/markdown; charset=utf-8",
    "jsonl": "application/x-ndjson; charset=utf-8",
    "bundle": "application/zip",
}

router = APIRouter(tags=["sessions"])


class ProjectIn(BaseModel):
    path: str
    trusted: bool = False


class SessionIn(BaseModel):
    cwd: str
    model: str | None = None
    approval_mode: str | None = None


class TurnIn(BaseModel):
    prompt: str = Field(min_length=1)
    client_request_id: str | None = None


class SessionPatch(BaseModel):
    title: str | None = None
    pinned: bool | None = None
    archived: bool | None = None


class ForkIn(BaseModel):
    message_id: str | None = None
    carry_summary: bool = False


@router.get("/projects")
async def list_projects(ctx: AppContext = Depends(get_ctx)) -> dict:
    return {"items": await ctx.manager.list_projects()}


@router.post("/projects")
async def create_project(body: ProjectIn, ctx: AppContext = Depends(get_ctx)) -> dict:
    project = await ctx.manager.register_project(body.path, trusted=body.trusted)
    return {"id": project.id, "path": project.path, "name": project.name,
            "trusted": project.trusted}


@router.get("/sessions")
async def list_sessions(
    q: str | None = Query(default=None),
    pinned: bool | None = Query(default=None),
    archived: bool = Query(default=False),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50),
    ctx: AppContext = Depends(get_ctx),
) -> dict:
    """会话列表（M3 4.3）：q 标题/路径过滤，pinned/archived 过滤，keyset 分页。"""
    return await ctx.manager.list_sessions(
        limit, cursor=cursor, pinned=pinned, archived=archived, q=q
    )


@router.get("/sessions/search")
async def search_sessions(
    q: str = Query(...),
    limit: int = Query(default=50),
    ctx: AppContext = Depends(get_ctx),
) -> dict:
    """全文搜索（M3 4.4）：命中消息 + 所属会话 + 高亮片段与定位信息。"""
    return await ctx.manager.search_messages(q, limit=limit)


@router.post("/sessions")
async def create_session(body: SessionIn, ctx: AppContext = Depends(get_ctx)) -> dict:
    session = await ctx.manager.create_session(
        cwd=body.cwd, model=body.model, approval_mode=body.approval_mode
    )
    return session.to_public()


@router.get("/sessions/{session_id}")
async def get_session(session_id: str, ctx: AppContext = Depends(get_ctx)) -> dict:
    session = await ctx.manager.get_session(session_id)
    return session.to_public()


@router.get("/sessions/{session_id}/stats")
async def session_stats(session_id: str, ctx: AppContext = Depends(get_ctx)) -> dict:
    """会话统计（M3 4.5）：删除确认展示消息数/工具数/附件数与占用空间。"""
    return await ctx.manager.session_stats(session_id)


@router.patch("/sessions/{session_id}")
async def update_session(session_id: str, body: SessionPatch,
                         ctx: AppContext = Depends(get_ctx)) -> dict:
    """重命名 / 置顶 / 归档（M3 4.5）：缺省字段不改动。"""
    return await ctx.manager.update_session(
        session_id, title=body.title, pinned=body.pinned, archived=body.archived
    )


@router.post("/sessions/{session_id}/fork")
async def fork_session(session_id: str, body: ForkIn,
                       ctx: AppContext = Depends(get_ctx)) -> dict:
    """分叉（M3 4.5）：以目标消息为界复制历史为新会话，原会话不变。"""
    return await ctx.manager.fork_session(
        session_id, message_id=body.message_id, carry_summary=body.carry_summary
    )


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, ctx: AppContext = Depends(get_ctx)) -> dict:
    await ctx.manager.delete_session(session_id)
    return {"deleted": session_id}


@router.get("/sessions/{session_id}/messages")
async def get_messages(session_id: str,
                       after_id: str | None = Query(default=None),
                       limit: int = Query(default=200),
                       ctx: AppContext = Depends(get_ctx)) -> dict:
    await ctx.manager.get_session(session_id)
    return {"items": await ctx.manager.messages(session_id, after_id=after_id, limit=limit)}


@router.post("/sessions/{session_id}/turns")
async def create_turn(session_id: str, body: TurnIn,
                      ctx: AppContext = Depends(get_ctx)) -> dict:
    turn = await ctx.manager.submit_turn(
        session_id, body.prompt, client_request_id=body.client_request_id
    )
    return turn.to_public()


@router.post("/sessions/{session_id}/stop")
async def stop_turn(session_id: str, ctx: AppContext = Depends(get_ctx)) -> dict:
    return await ctx.manager.stop(session_id)


@router.get("/sessions/{session_id}/export")
async def export_session(
    session_id: str,
    format: str = Query(default="md"),
    ctx: AppContext = Depends(get_ctx),
) -> Response:
    """导出会话（M3 4.6）：``md``/``jsonl``/``bundle``，走 ``filename*=UTF-8''``。"""
    data, filename = await ctx.manager.export_session(session_id, format)
    return Response(
        content=data,
        media_type=_EXPORT_MEDIA.get(format, "application/octet-stream"),
        headers={"Content-Disposition": content_disposition(filename)},
    )


@router.post("/import")
async def import_session(request: Request, ctx: AppContext = Depends(get_ctx)) -> dict:
    """导入 bundle（M3 4.6）：仅接受本工具 bundle，新建 ID 不覆盖既有会话。"""
    data = await request.body()
    if not data:
        raise AppError("IMPORT_SCHEMA_MISMATCH", "请求体为空")
    return await ctx.manager.import_bundle(data)
