"""应用上下文与 API 依赖。"""

from __future__ import annotations

from dataclasses import dataclass, field

from starlette.requests import Request

from agent_desk.config import Settings
from agent_desk.db.store import Store
from agent_desk.errors import AppError
from agent_desk.events.archive import EventArchive
from agent_desk.events.bus import EventBus
from agent_desk.paths import DataPaths
from agent_desk.security import TokenManager
from agent_desk.session.manager import SessionManager


@dataclass
class AppContext:
    settings: Settings
    paths: DataPaths
    store: Store
    bus: EventBus
    archive: EventArchive
    manager: SessionManager
    security: TokenManager
    version: str
    started_at: float
    lock_released: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def port(self) -> int:
        return self.settings.effective_port


def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx


async def require_token(request: Request) -> None:
    ctx = get_ctx(request)
    token = ctx.security.request_token(request)
    if not ctx.security.matches(token):
        raise AppError("UNAUTHORIZED")
    # 非 GET 且无 Origin 时必须带令牌头（4.12）；此处已通过令牌校验，额外约束在 Guard 层。
