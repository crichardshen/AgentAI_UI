"""安全基线：令牌、Origin/Host 校验、安全响应头（M1 4.12）。"""

from __future__ import annotations

import secrets

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
TOKEN_COOKIE = "agent_desk_token"
TOKEN_HEADER = "x-agent-desk-token"

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


class TokenManager:
    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(32)

    def matches(self, value: str | None) -> bool:
        if not value:
            return False
        return secrets.compare_digest(value, self.token)

    def request_token(self, request: Request) -> str | None:
        header = request.headers.get(TOKEN_HEADER)
        if header:
            return header
        return request.cookies.get(TOKEN_COOKIE)


def parse_host_header(value: str) -> tuple[str, str]:
    value = (value or "").strip()
    if value.startswith("["):
        idx = value.find("]")
        if idx != -1:
            host = value[: idx + 1]
            rest = value[idx + 1:]
            port = rest[1:] if rest.startswith(":") else ""
            return host.lower(), port
    if ":" in value:
        host, port = value.rsplit(":", 1)
        return host.lower(), port
    return value.lower(), ""


def host_allowed(host_header: str, port: int) -> bool:
    host, hport = parse_host_header(host_header)
    if host not in LOOPBACK_HOSTS:
        return False
    return hport in ("", str(port))


def origin_allowed(origin: str, port: int) -> bool:
    if not origin or origin.lower() == "null":
        return False
    rest = origin.split("://", 1)[1] if "://" in origin else origin
    host, hport = parse_host_header(rest)
    if host not in LOOPBACK_HOSTS:
        return False
    return hport in ("", str(port))


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response


class GuardMiddleware(BaseHTTPMiddleware):
    """Host 校验（防 DNS rebinding）与 Origin 校验，作用于全部请求。"""

    def __init__(self, app, port: int) -> None:
        super().__init__(app)
        self._port = port

    async def dispatch(self, request: Request, call_next):
        from agent_desk.errors import AppError

        if not host_allowed(request.headers.get("host", ""), self._port):
            return _error_response(AppError("HOST_FORBIDDEN"))
        origin = request.headers.get("origin")
        if origin and not origin_allowed(origin, self._port):
            return _error_response(AppError("ORIGIN_FORBIDDEN"))
        return await call_next(request)


def _error_response(exc) -> JSONResponse:
    return JSONResponse(exc.to_body(), status_code=exc.http_status)
