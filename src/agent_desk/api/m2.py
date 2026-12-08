"""M2 接口：能力面、审批、规则记忆、模式切换与只读文件（M2-04/07/08/10）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from agent_desk.api.deps import AppContext, get_ctx
from agent_desk.errors import AppError
from agent_desk.paths import resolve_workspace_path

router = APIRouter(tags=["m2"])

FILE_READ_LIMIT = 1024 * 1024  # 单文件 ≤ 1MB（4.9）


class DecisionIn(BaseModel):
    option_id: str | None = None
    decision_id: str | None = None
    decided_by: str | None = None


class ModeIn(BaseModel):
    mode: str = Field(min_length=1)


@router.get("/capabilities")
async def capabilities(ctx: AppContext = Depends(get_ctx)) -> dict:
    """下发可选模式与 yolo 缺失状态（前端不硬编码）。"""
    return ctx.manager.capabilities()


@router.get("/sessions/{session_id}/permissions")
async def list_permissions(session_id: str, ctx: AppContext = Depends(get_ctx)) -> dict:
    return {"items": await ctx.manager.list_permissions(session_id)}


@router.post("/sessions/{session_id}/permissions/{request_id}")
async def decide_permission(session_id: str, request_id: str, body: DecisionIn,
                            ctx: AppContext = Depends(get_ctx)) -> dict:
    return await ctx.manager.decide_permission(
        session_id, request_id, option_id=body.option_id,
        decision_id=body.decision_id or request_id, decided_by=body.decided_by,
    )


@router.get("/permissions/rules")
async def list_rules(project_id: str | None = Query(default=None),
                     ctx: AppContext = Depends(get_ctx)) -> dict:
    return {"items": await ctx.manager.list_rules(project_id)}


@router.delete("/permissions/rules/{rule_id}")
async def delete_rule(rule_id: str, ctx: AppContext = Depends(get_ctx)) -> dict:
    removed = await ctx.manager.delete_rule(rule_id)
    if not removed:
        raise AppError("PERMISSION_NOT_FOUND", "规则不存在", detail={"rule_id": rule_id})
    return {"deleted": rule_id}


@router.post("/sessions/{session_id}/mode")
async def set_mode(session_id: str, body: ModeIn,
                   ctx: AppContext = Depends(get_ctx)) -> dict:
    return await ctx.manager.set_session_mode(session_id, body.mode)


@router.get("/sessions/{session_id}/files")
async def read_file(session_id: str, path: str = Query(...),
                    ctx: AppContext = Depends(get_ctx)) -> dict:
    """只读读取工作区内文件（统一走白名单，≤1MB）。"""
    session = await ctx.manager.get_session(session_id)
    resolved = resolve_workspace_path(session.cwd, path)
    if resolved.is_dir():
        names = sorted(p.name for p in resolved.iterdir())
        return {"path": path, "kind": "dir", "entries": names[:500]}
    if not resolved.is_file():
        raise AppError("PATH_FORBIDDEN", "文件不存在", detail={"path": path})
    size = resolved.stat().st_size
    if size > FILE_READ_LIMIT:
        raise AppError("FILE_TOO_LARGE", detail={"size": size, "limit": FILE_READ_LIMIT})
    try:
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise AppError("PATH_FORBIDDEN", "文件不可读", detail={"error": str(exc)}) from exc
    return {"path": path, "kind": "file", "size": size, "content": text,
            "truncated": False}
