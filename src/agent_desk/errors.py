"""统一错误模型与错误码表（M1 4.11）。

响应体统一为 ``{"code","message","detail","retryable"}``；
``AppError`` 供业务层抛出，``api`` 层统一转成 HTTP 响应。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ErrorSpec:
    message: str
    retryable: bool
    http_status: int


# M1 错误码子集（M1 4.11 表）。
ERROR_SPECS: dict[str, ErrorSpec] = {
    "CLI_NOT_FOUND": ErrorSpec("未找到 Gemini CLI 可执行文件", False, 503),
    "CLI_VERSION_UNSUPPORTED": ErrorSpec("Gemini CLI 版本低于基线 0.72.0", False, 503),
    "ACP_HANDSHAKE_FAILED": ErrorSpec("ACP 握手或建会话失败", True, 502),
    "AUTH_REQUIRED": ErrorSpec("尚未完成 CLI 认证，请先运行 gemini 登录", False, 401),
    "GATEWAY_UNREACHABLE": ErrorSpec("企业网关或网络不可达", True, 502),
    "QUOTA_EXCEEDED": ErrorSpec("配额或限流，请稍后重试", True, 429),
    "CONTEXT_TOO_LONG": ErrorSpec("上下文超限，请压缩或新建会话", True, 400),
    "WORKSPACE_UNTRUSTED": ErrorSpec("工作目录未被信任，请在 CLI 中确认", False, 403),
    "PATH_FORBIDDEN": ErrorSpec("路径非法或越界", False, 400),
    "RUNTIME_EXITED": ErrorSpec("CLI 进程异常退出", True, 502),
    "TOO_MANY_SESSIONS": ErrorSpec("活跃会话达到并发上限，请关闭其它会话", True, 429),
    "TURN_IN_PROGRESS": ErrorSpec("当前会话已有进行中的 Turn", True, 409),
    "TURN_NOT_FOUND": ErrorSpec("Turn 不存在", False, 404),
    "SESSION_NOT_FOUND": ErrorSpec("会话不存在", False, 404),
    "INVALID_STATE": ErrorSpec("非法的会话状态迁移", False, 409),
    "UNAUTHORIZED": ErrorSpec("缺少或无效的访问令牌", False, 401),
    "ORIGIN_FORBIDDEN": ErrorSpec("请求来源不合法", False, 403),
    "HOST_FORBIDDEN": ErrorSpec("请求 Host 不合法", False, 403),
    "PAYLOAD_TOO_LARGE": ErrorSpec("请求内容超出上限", False, 413),
    "INVALID_REQUEST": ErrorSpec("请求参数不合法", False, 400),
    "NOT_IMPLEMENTED": ErrorSpec("该能力在 M1 尚未实现", False, 501),
    "INTERNAL": ErrorSpec("内部错误", False, 500),
    # ---- M2 新增 ----
    "MODE_NOT_ALLOWED": ErrorSpec("审批模式不在允许集合内", False, 400),
    "INVALID_PARAM": ErrorSpec("参数不在允许列表内", False, 400),
    "PERMISSION_NOT_FOUND": ErrorSpec("审批请求不存在", False, 404),
    "PERMISSION_ALREADY_RESOLVED": ErrorSpec("审批请求已被处理", False, 409),
    "PERMISSION_PROTOCOL_ERROR": ErrorSpec("审批协议异常（options 为空）", False, 502),
    "FILE_TOO_LARGE": ErrorSpec("文件超过大小上限", False, 413),
    # ---- M3 新增 ----
    "SEARCH_QUERY_INVALID": ErrorSpec("搜索查询串不合法", False, 400),
    "IMPORT_SCHEMA_MISMATCH": ErrorSpec("导入包格式不符或版本不匹配", False, 400),
    "IMPORT_TOO_LARGE": ErrorSpec("导入包超过大小上限", False, 413),
    "EXTRACT_FAILED": ErrorSpec("文档文本提取失败", False, 422),
    "SSRF_BLOCKED": ErrorSpec("URL 抓取被安全策略拒绝", False, 400),
    "FETCH_TOO_LARGE": ErrorSpec("抓取内容超过大小上限", False, 413),
    "FETCH_TIMEOUT": ErrorSpec("URL 抓取超时", True, 504),
    "MODEL_NOT_ALLOWED": ErrorSpec("模型不在可用列表内", False, 400),
    "DIAGNOSTICS_UNSAFE": ErrorSpec("诊断包含敏感信息，已中止导出", False, 500),
}


class AppError(Exception):
    """业务异常，携带错误码、可读信息与可重试标记。"""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        detail: Any = None,
        *,
        retryable: bool | None = None,
        http_status: int | None = None,
    ) -> None:
        spec = ERROR_SPECS.get(code, ERROR_SPECS["INTERNAL"])
        self.code = code if code in ERROR_SPECS else "INTERNAL"
        self.message = message or spec.message
        self.detail = detail
        self.retryable = spec.retryable if retryable is None else retryable
        self.http_status = spec.http_status if http_status is None else http_status
        super().__init__(f"{self.code}: {self.message}")

    def to_body(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "detail": self.detail,
            "retryable": self.retryable,
        }


@dataclass
class ErrorRecord:
    """诊断页用的最近错误记录（脱敏后）。"""

    ts: float
    code: str
    message: str
    session_id: str | None = None
    detail: dict = field(default_factory=dict)
