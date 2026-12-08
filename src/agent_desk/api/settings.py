"""应用设置接口（M3 4.18）：当前仅保留期 retention_days。"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from agent_desk.api.deps import AppContext, get_ctx
from agent_desk.settings_store import load_settings, save_settings

router = APIRouter(tags=["settings"])


class SettingsPatch(BaseModel):
    retention_days: int | None = None


@router.get("/settings")
async def get_settings(ctx: AppContext = Depends(get_ctx)) -> dict:
    return await load_settings(ctx.store)


@router.put("/settings")
async def update_settings(body: SettingsPatch,
                          ctx: AppContext = Depends(get_ctx)) -> dict:
    updates = body.model_dump(exclude_none=True)
    return await save_settings(ctx.store, updates, now=time.time())
