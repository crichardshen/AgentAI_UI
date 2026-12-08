"""FastAPI 应用装配与启动顺序（M1 4.2）。

``create_app`` 只负责装配；副作用集中在 ``lifespan``，便于测试以纯 ASGI 方式装配。
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.staticfiles import StaticFiles

from agent_desk import __version__
from agent_desk.api import health, m2, sessions, stream
from agent_desk.api import settings as settings_api
from agent_desk.api.deps import AppContext, get_ctx, require_token
from agent_desk.config import Settings
from agent_desk.db.store import Store
from agent_desk.errors import AppError
from agent_desk.events.archive import EventArchive
from agent_desk.events.bus import EventBus
from agent_desk.paths import DataPaths, InstanceLock, resolve_data_dir
from agent_desk.security import (
    TOKEN_COOKIE,
    GuardMiddleware,
    SecurityHeadersMiddleware,
    TokenManager,
)
from agent_desk.session.manager import SessionManager

STATIC_DIR = Path(__file__).parent / "web"
INDEX_FILE = STATIC_DIR / "index.html"


def create_app(settings: Settings, *, paths: DataPaths | None = None,
               lock: InstanceLock | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ctx: AppContext = app.state.ctx
        acquired = lock
        try:
            ctx.paths.ensure()
            if acquired is None:
                acquired = InstanceLock(ctx.paths.lock_file, ctx.paths.instance_file)
                acquired.acquire(port=ctx.port, version=ctx.version)
            app.state.lock = acquired
            await ctx.store.start()
            await ctx.archive.start()
            await ctx.bus.start()
            await ctx.manager.start()
            await ctx.manager.probe_node()
            _print_banner(ctx)
            yield
        finally:
            await ctx.manager.close()
            await ctx.bus.close()
            await ctx.archive.close()
            await ctx.store.close()
            if acquired is not None:
                acquired.release()

    app = FastAPI(lifespan=lifespan, docs_url=None, openapi_url=None)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(GuardMiddleware, port=settings.effective_port)

    data_dir = resolve_data_dir(settings.data_dir)
    paths = paths or DataPaths(data_dir)
    settings.resolved_port = settings.effective_port
    store = Store(paths.db)
    archive = EventArchive(paths.history_dir)
    bus = EventBus(store, archive)
    app.state.ctx = AppContext(
        settings=settings,
        paths=paths,
        store=store,
        bus=bus,
        archive=archive,
        manager=SessionManager(settings, store, bus, paths=paths),
        security=TokenManager(),
        version=__version__,
        started_at=time.time(),
    )

    # ---- 路由 ----
    app.include_router(health.router, prefix="/api")
    app.include_router(sessions.router, prefix="/api", dependencies=[Depends(require_token)])
    app.include_router(stream.router, prefix="/api", dependencies=[Depends(require_token)])
    app.include_router(m2.router, prefix="/api", dependencies=[Depends(require_token)])
    app.include_router(settings_api.router, prefix="/api", dependencies=[Depends(require_token)])

    @app.get("/")
    async def index(token: str | None = None, ctx: AppContext = Depends(get_ctx)):
        if token is not None:
            if not ctx.security.matches(token):
                raise AppError("UNAUTHORIZED")
            resp = RedirectResponse(url="/", status_code=302)
            resp.set_cookie(TOKEN_COOKIE, ctx.security.token, httponly=True,
                            samesite="strict", path="/")
            return resp
        return FileResponse(INDEX_FILE)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ---- 异常处理 ----
    @app.exception_handler(AppError)
    async def _app_error(_request, exc: AppError):
        return JSONResponse(exc.to_body(), status_code=exc.http_status)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request, exc: RequestValidationError):
        body = AppError("INVALID_REQUEST", detail=exc.errors()).to_body()
        return JSONResponse(body, status_code=400)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request, exc: StarletteHTTPException):
        body = {"code": "INTERNAL", "message": str(exc.detail), "detail": None,
                "retryable": False}
        return JSONResponse(body, status_code=exc.status_code)

    return app


def _print_banner(ctx: AppContext) -> None:
    url = f"http://127.0.0.1:{ctx.port}"
    tokenized = f"{url}/?token={ctx.security.token}"
    print("=" * 68)
    print(f"  Agent Desk (M1 骨架)  v{ctx.version}")
    print(f"  访问地址 : {url}")
    print(f"  带令牌   : {tokenized}")
    print(f"  数据目录 : {ctx.paths.root}")
    print("  安全声明 : 本工具可读写本地文件并执行命令，请仅在可信设备上使用；"
          "仅监听回环地址，拒绝远程访问。")
    print("=" * 68, flush=True)
