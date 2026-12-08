"""健康检查、运行时状态与诊断接口（M1 4.11/4.15）。"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends

from agent_desk import CLI_VERSION_MIN, PRODUCT_NAME
from agent_desk.api.deps import AppContext, get_ctx, require_token
from agent_desk.security import TOKEN_COOKIE

router = APIRouter(tags=["meta"])

# Q-01：托管文件只读展示存在性与键名，绝不输出值。
MANAGED_CANDIDATES = (
    "~/.gemini/settings.json",
    "~/.gemini/trustedFolders.json",
    "~/.gemini/oauth_creds.json",
)


def managed_files_info() -> list[dict]:
    info: list[dict] = []
    for raw in MANAGED_CANDIDATES:
        path = Path(raw).expanduser()
        entry = {"file": raw, "exists": path.exists(), "keys": []}
        if path.exists() and path.is_file():
            try:
                import json

                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    entry["keys"] = sorted(data.keys())
            except (OSError, ValueError):
                entry["keys"] = ["<unreadable>"]
        info.append(entry)
    return info


@router.get("/health")
async def health(ctx: AppContext = Depends(get_ctx)) -> dict:
    return {"status": "ok", "product": PRODUCT_NAME, "version": ctx.version}


@router.get("/runtime/status")
async def runtime_status(ctx: AppContext = Depends(get_ctx)) -> dict:
    return ctx.manager.runtime_status()


@router.get("/diagnostics", dependencies=[Depends(require_token)])
async def diagnostics(ctx: AppContext = Depends(get_ctx)) -> dict:
    from agent_desk.db.migrate import current_version

    db_version = None
    conn = ctx.store._read_conn  # 只读连接，仅用于查询版本
    if conn is not None:
        db_version = current_version(conn)
    return {
        "version": ctx.version,
        "cli_version_min": CLI_VERSION_MIN,
        "cli_path": ctx.settings.cli_path,
        "node_version": ctx.manager.runtime_status().get("node_version"),
        "protocol": ctx.manager.runtime_status(),
        "data_dir": str(ctx.paths.root),
        "db_version": db_version,
        "token_cookie": TOKEN_COOKIE,
        "recent_errors": ctx.manager.recent_errors(),
        "managed_files": managed_files_info(),
        "degraded_archives": ctx.manager.degraded_archives(),
    }
