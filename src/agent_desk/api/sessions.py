"""会话、项目与 Turn 接口（M1 4.15）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from agent_desk.api.deps import AppContext, get_ctx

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


@router.get("/projects")
async def list_projects(ctx: AppContext = Depends(get_ctx)) -> dict:
    return {"items": await ctx.manager.list_projects()}


@router.post("/projects")
async def create_project(body: ProjectIn, ctx: AppContext = Depends(get_ctx)) -> dict:
    project = await ctx.manager.register_project(body.path, trusted=body.trusted)
    return {"id": project.id, "path": project.path, "name": project.name,
            "trusted": project.trusted}


@router.get("/sessions")
async def list_sessions(ctx: AppContext = Depends(get_ctx)) -> dict:
    return {"items": await ctx.manager.list_sessions(20)}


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
