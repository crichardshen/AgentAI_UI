"""应用级设置读写（M3 4.17/4.18）。

当前仅暴露保留期 ``retention_days ∈ {0, 30, 90, 180}``（默认 90，0 表示永久）；
其余键（language/theme/notifications）在后续里程碑扩展，值统一以 JSON 文本存储。
"""

from __future__ import annotations

import json
from typing import Any

from agent_desk.errors import AppError

RETENTION_ALLOWED = (0, 30, 90, 180)
DEFAULTS: dict[str, Any] = {"retention_days": 90}


async def load_settings(store: Any) -> dict[str, Any]:
    """读取全部设置，缺失键回退默认值。"""
    settings = dict(DEFAULTS)
    for row in await store.read("SELECT key, value FROM app_settings"):
        try:
            settings[row["key"]] = json.loads(row["value"])
        except (ValueError, TypeError):
            settings[row["key"]] = row["value"]
    return settings


async def save_settings(store: Any, updates: dict[str, Any], *, now: float) -> dict[str, Any]:
    """写入设置；非法值抛 ``INVALID_REQUEST``，返回写入后的全量设置。"""
    if "retention_days" in updates:
        value = updates["retention_days"]
        if isinstance(value, bool) or not isinstance(value, int) or value not in RETENTION_ALLOWED:
            raise AppError(
                "INVALID_REQUEST",
                f"retention_days 需为 {list(RETENTION_ALLOWED)} 之一",
                detail={"retention_days": value},
            )
    for key, value in updates.items():
        await store.write(
            "INSERT INTO app_settings(key, value, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), now),
        )
    return await load_settings(store)
