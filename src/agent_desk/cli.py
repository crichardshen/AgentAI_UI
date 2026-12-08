"""命令行入口：只解析参数并装配应用，副作用集中在 lifespan（M1 4.1）。"""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser

from agent_desk import PRODUCT_NAME, __version__
from agent_desk.app import create_app
from agent_desk.config import DEFAULT_PORT, PORT_SCAN_MAX, Settings
from agent_desk.errors import AppError
from agent_desk.paths import DataPaths, InstanceLock, find_free_port, resolve_data_dir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-desk",
        description=f"{PRODUCT_NAME} —— Gemini CLI 的本地 Web 工作台（薄包装器）",
    )
    parser.add_argument("--host", default=None, help="监听地址，仅允许 127.0.0.1/localhost/::1")
    parser.add_argument("--port", type=int, default=None, help=f"监听端口，默认 {DEFAULT_PORT}")
    parser.add_argument("--data-dir", default=None, help="数据目录（默认平台用户目录）")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    parser.add_argument("--cli-path", default=None, help="Gemini CLI 可执行文件或命令")
    parser.add_argument("--max-sessions", type=int, default=None, help="活跃会话并发上限，默认 8")
    parser.add_argument("--approval-timeout", type=int, default=None,
                        help="审批请求超时秒数，默认 600（环境变量 AGENT_DESK_APPROVAL_TIMEOUT）")
    parser.add_argument("--version", action="version", version=f"{PRODUCT_NAME} {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings.build(
        host=args.host,
        port=args.port,
        data_dir=args.data_dir,
        open_browser=args.open,
        cli_path=args.cli_path,
        max_sessions=args.max_sessions,
        approval_timeout=args.approval_timeout,
    )
    try:
        settings.validate()
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    try:
        paths = DataPaths(resolve_data_dir(settings.data_dir)).ensure()
    except AppError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return 1

    start = settings.port
    end = PORT_SCAN_MAX if settings.port == DEFAULT_PORT else settings.port
    try:
        port = find_free_port(settings.host, start, end)
    except AppError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return 1
    settings.resolved_port = port

    lock = InstanceLock(paths.lock_file, paths.instance_file)
    try:
        lock.acquire(port=port, version=__version__)
    except AppError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return 1

    app = create_app(settings, paths=paths, lock=lock)
    url = f"http://127.0.0.1:{port}"
    if settings.open_browser:
        threading.Timer(1.0, webbrowser.open,
                        args=(f"{url}/?token={app.state.ctx.security.token}",)).start()

    import uvicorn

    try:
        uvicorn.run(app, host=settings.host, port=port, log_level="info")
    except KeyboardInterrupt:
        pass
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
