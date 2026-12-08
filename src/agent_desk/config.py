"""运行时配置（Settings）。

来源优先级：命令行参数 > 环境变量 > 默认值。
数据目录优先级（M1 4.3）：``--data-dir`` > ``AGENT_DESK_DATA_DIR`` > 平台用户目录。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PORT = 8765
PORT_SCAN_MAX = 8775
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "::1")


@dataclass
class Settings:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    data_dir: Path | None = None
    open_browser: bool = False
    cli_path: str = "gemini"
    max_concurrent_sessions: int = 8
    default_approval_mode: str = "plan"
    approval_timeout_seconds: int = 600
    idle_timeout_seconds: int = 1800
    prompt_char_limit: int = 32000
    cli_version_min: str = "0.72.0"
    # 需要在启动后由 cli 解析出的实际端口；-1 表示尚未绑定。
    resolved_port: int = -1

    @property
    def effective_port(self) -> int:
        return self.resolved_port if self.resolved_port > 0 else self.port

    @classmethod
    def build(cls, *, host=None, port=None, data_dir=None, open_browser=False,
              cli_path=None, max_sessions=None, approval_timeout=None) -> Settings:
        env = os.environ
        s = cls()
        s.host = host or env.get("AGENT_DESK_HOST") or s.host
        port_env = port if port is not None else env.get("AGENT_DESK_PORT")
        if port_env:
            s.port = int(port_env)
        dir_env = data_dir or env.get("AGENT_DESK_DATA_DIR")
        if dir_env:
            s.data_dir = Path(dir_env)
        s.open_browser = bool(open_browser)
        s.cli_path = cli_path or env.get("AGENT_DESK_CLI_PATH") or s.cli_path
        sess_env = max_sessions if max_sessions is not None else env.get("AGENT_DESK_MAX_SESSIONS")
        if sess_env:
            s.max_concurrent_sessions = int(sess_env)
        mode_env = env.get("AGENT_DESK_APPROVAL_MODE")
        if mode_env:
            s.default_approval_mode = mode_env
        timeout_env = approval_timeout if approval_timeout is not None else \
            env.get("AGENT_DESK_APPROVAL_TIMEOUT")
        if timeout_env:
            s.approval_timeout_seconds = int(timeout_env)
        return s

    def validate(self) -> None:
        """启动前的静态校验；不合法直接抛 ValueError。"""
        if self.host not in ALLOWED_HOSTS:
            raise ValueError(
                f"仅允许绑定回环地址 {ALLOWED_HOSTS}，收到 --host {self.host!r}"
                "（M1 不支持远程/移动访问）"
            )
        if self.default_approval_mode not in ("plan", "auto_edit", "default"):
            raise ValueError(f"不支持的审批模式: {self.default_approval_mode!r}")
        if self.max_concurrent_sessions < 1:
            raise ValueError("max_concurrent_sessions 必须 ≥ 1")
        if self.approval_timeout_seconds < 10:
            raise ValueError("approval_timeout_seconds 必须 ≥ 10（秒）")
