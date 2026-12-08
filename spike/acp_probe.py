"""Gemini CLI ACP 主验证脚本（M0）。

子命令：handshake / turn / permission / cancel / load / all
已实现：handshake（握手与能力矩阵）、turn（session/new → session/prompt → 流式 session/update）。
其余子命令为骨架，M0 逐步补齐。

用法：
  uv run python spike/acp_probe.py handshake --cwd .local/ws
  uv run python spike/acp_probe.py handshake --cwd .local/ws --declare-fs-readonly
  uv run python spike/acp_probe.py turn --cwd .local/ws --session-only   # 只建会话，不触发模型
  uv run python spike/acp_probe.py turn --cwd .local/ws --prompt "总结当前目录"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shlex
import shutil
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from common import process, rpc  # noqa: E402
from common.redact import redact_text  # noqa: E402

logger = logging.getLogger("acp.probe")

# 可被 AGENT_DESK_CLI_PATH 覆盖，用于 Fake CLI 或多版本测试（M1 4.6）。
_CLI = os.environ.get("AGENT_DESK_CLI_PATH", "gemini")


def _resolve_cmd(cli_str: str) -> list[str]:
    """把 CLI 字符串解析为可执行的 argv，并把裸命令名解析到完整路径。

    Windows 上 npm 全局命令是 .cmd/.ps1 shim，CreateProcess 无法直接执行裸名，
    需用 shutil.which 解析出带扩展名的完整路径（返回 gemini.CMD）。
    """
    parts = shlex.split(cli_str)
    if not parts:
        return parts
    prog = parts[0]
    has_sep = os.path.sep in prog or (os.path.altsep and os.path.altsep in prog)
    if not has_sep:
        resolved = shutil.which(prog)
        if resolved:
            parts[0] = resolved
    return parts


CLI_CMD = _resolve_cmd(_CLI) + ["--acp"]

INIT_TIMEOUT = 15.0
SESSION_TIMEOUT = 15.0
PROMPT_TIMEOUT = 120.0


def _client_capabilities(declare_fs_readonly: bool) -> dict:
    """初始化时声明的客户端能力。基线：不声明 fs 写入、不声明 terminal。"""
    return {
        "fs": {
            "readTextFile": declare_fs_readonly,
            "writeTextFile": False,
        },
        "terminal": False,
    }


def _on_notification(obj: dict) -> None:
    method = obj.get("method", "<no method>")
    print(f"[agent -> client] notification: {method}")
    params = obj.get("params")
    if params:
        print(json.dumps(params, ensure_ascii=False, indent=2)[:4000])


def _on_request(obj: dict) -> None:
    """Agent 发起的反向请求（如 session/request_permission）。M0 只打印结构，不回应。"""
    method = obj.get("method", "<no method>")
    msg_id = obj.get("id")
    print(f"\n[agent -> client] request (id={msg_id}): {method}")
    params = obj.get("params")
    if params:
        print(json.dumps(params, ensure_ascii=False, indent=2)[:4000])


_KIND_MAP = {
    "allow_once": "allow_once",
    "allow_always": "allow_always",
    "reject_once": "reject_once",
    "reject_always": "reject_always",
}


async def _respond_permission(client, request_obj: dict, decision: str) -> None:
    """按 decision 的 kind 匹配 optionId，并回传审批结果（第一猜测响应形状）。"""
    msg_id = request_obj.get("id")
    params = request_obj.get("params", {})
    options = params.get("options", [])
    target_kind = _KIND_MAP[decision]
    option_id = next(
        (o.get("optionId") for o in options if o.get("kind") == target_kind), None
    )
    if option_id is None:
        print(
            f"[permission] 未找到 kind={target_kind} 的选项，可用："
            f"{json.dumps(options, ensure_ascii=False)}",
            file=sys.stderr,
        )
        if options:
            option_id = options[0].get("optionId")
        else:
            print("[permission] 空 options，协议异常，无法响应", file=sys.stderr)
            return
    print(f"[permission] 决策 {decision} → optionId={option_id}（响应 request id={msg_id}）")
    await client.respond(
        msg_id, {"outcome": {"outcome": "selected", "optionId": option_id}}
    )


def _make_permission_handler(client, decision: str):
    def handler(obj: dict) -> None:
        if obj.get("method") == "session/request_permission":
            asyncio.create_task(_respond_permission(client, obj, decision))
        else:
            _on_request(obj)

    return handler


async def _pump_stderr(proc: asyncio.subprocess.Process) -> None:
    assert proc.stderr is not None
    while True:
        line = await proc.stderr.readline()
        if not line:
            break
        text = line.decode("utf-8", errors="replace").rstrip()
        print(f"[stderr] {redact_text(text)[:4000]}", file=sys.stderr)


async def _start(cwd: str, on_notification):
    """启动 gemini --acp 子进程并建立 JSON-RPC 客户端。失败返回 (None, None, None)。"""
    env = os.environ.copy()  # 继承，不覆盖 GEMINI_*/GOOGLE_*/代理/证书变量
    try:
        proc = await process.start_process(CLI_CMD, cwd=cwd, env=env)
    except FileNotFoundError:
        print(
            f"[error] CLI_NOT_FOUND：找不到可执行文件 {CLI_CMD[0]!r}"
            "（可用 AGENT_DESK_CLI_PATH 覆盖）",
            file=sys.stderr,
        )
        return None, None, None

    stderr_task = asyncio.create_task(_pump_stderr(proc))
    client = rpc.JsonRpcClient(proc, on_notification=on_notification, on_request=_on_request)
    await client.start()
    return proc, client, stderr_task


async def _cleanup(proc, stderr_task) -> None:
    if proc is None:
        return
    # 先关 stdin（EOF）让 CLI 有机会优雅退出，再强杀进程树兜底。
    if proc.stdin is not None:
        try:
            proc.stdin.close()
        except Exception:
            pass
    await process.terminate_tree(proc)
    # 显式关闭子进程 transport，避免 Windows Proactor 的 unclosed transport 告警
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        try:
            transport.close()
        except Exception:
            pass
    if stderr_task is not None:
        stderr_task.cancel()
        try:
            await stderr_task
        except (asyncio.CancelledError, Exception):
            pass


async def _initialize(client: rpc.JsonRpcClient, declare_fs_readonly: bool) -> dict:
    params = {
        "protocolVersion": 1,
        "clientCapabilities": _client_capabilities(declare_fs_readonly),
    }
    print("[client -> agent] initialize")
    result = await client.request("initialize", params, timeout=INIT_TIMEOUT)
    return result


def _is_method_not_found(exc: rpc.JsonRpcError) -> bool:
    if exc.code == -32601:  # JSON-RPC 标准 method not found
        return True
    msg = str(exc.message or "").lower()
    return "method" in msg and ("not found" in msg or "unknown" in msg)


def _extract_session_id(result) -> str | None:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("sessionId", "id", "session_id"):
            if key in result:
                return result[key]
    return None


async def _session_new(
    client: rpc.JsonRpcClient, cwd: str, timeout: float
) -> str | None:
    """尝试 session/new，失败则尝试 newSession（回答 M0-Q1 方法名问题）。"""
    params = {"cwd": cwd, "mcpServers": []}
    for method in ("session/new", "newSession"):
        print(f"\n[client -> agent] {method}")
        print(json.dumps(params, ensure_ascii=False, indent=2))
        try:
            result = await client.request(method, params, timeout=timeout)
        except rpc.JsonRpcError as exc:
            if _is_method_not_found(exc):
                print(f"[{method}] 返回 method not found，尝试下一个名称")
                continue
            raise
        print(f"[agent -> client] {method} 响应（原始）：")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sid = _extract_session_id(result)
        print(f"[{method}] sessionId = {sid!r}")
        return sid
    return None


async def _session_set_mode(
    client: rpc.JsonRpcClient, session_id: str, mode: str, timeout: float = SESSION_TIMEOUT
):
    """尝试 session/set_mode，失败则尝试 setSessionMode（验证模式切换方法名）。"""
    params = {"sessionId": session_id, "modeId": mode}
    for method in ("session/set_mode", "setSessionMode"):
        print(f"\n[client -> agent] {method}")
        print(json.dumps(params, ensure_ascii=False, indent=2))
        try:
            result = await client.request(method, params, timeout=timeout)
        except rpc.JsonRpcError as exc:
            if _is_method_not_found(exc):
                print(f"[{method}] 返回 method not found，尝试下一个名称")
                continue
            raise
        print(f"[agent -> client] {method} 响应（原始）：")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result
    return None


async def _session_prompt(
    client: rpc.JsonRpcClient, session_id: str, text: str, timeout: float
):
    """尝试 session/prompt，失败则尝试 prompt；返回 stopReason 或原始结果。"""
    params = {
        "sessionId": session_id,
        "prompt": [{"type": "text", "text": text}],
    }
    for method in ("session/prompt", "prompt"):
        print(f"\n[client -> agent] {method}")
        print(json.dumps(params, ensure_ascii=False, indent=2)[:2000])
        try:
            result = await client.request(method, params, timeout=timeout)
        except rpc.JsonRpcError as exc:
            if _is_method_not_found(exc):
                print(f"[{method}] 返回 method not found，尝试下一个名称")
                continue
            raise
        print(f"[agent -> client] {method} 响应（原始）：")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if isinstance(result, dict):
            return result.get("stopReason", result)
        return result
    return None


async def _session_cancel(
    client: rpc.JsonRpcClient, session_id: str, timeout: float = SESSION_TIMEOUT
):
    """尝试 session/cancel，失败则尝试 cancel（验证取消方法名）。"""
    params = {"sessionId": session_id}
    for method in ("session/cancel", "cancel"):
        print(f"\n[client -> agent] {method}")
        print(json.dumps(params, ensure_ascii=False, indent=2))
        try:
            result = await client.request(method, params, timeout=timeout)
        except rpc.JsonRpcError as exc:
            if _is_method_not_found(exc):
                print(f"[{method}] 返回 method not found，尝试下一个名称")
                continue
            raise
        print(f"[agent -> client] {method} 响应（原始）：")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result
    return None


async def _session_load(
    client: rpc.JsonRpcClient, session_id: str, cwd: str, timeout: float = SESSION_TIMEOUT
):
    """尝试 session/load，失败则尝试 loadSession（验证载入方法名）。"""
    params = {"sessionId": session_id, "cwd": cwd, "mcpServers": []}
    for method in ("session/load", "loadSession"):
        print(f"\n[client -> agent] {method}")
        print(json.dumps(params, ensure_ascii=False, indent=2))
        try:
            result = await client.request(method, params, timeout=timeout)
        except rpc.JsonRpcError as exc:
            if _is_method_not_found(exc):
                print(f"[{method}] 返回 method not found，尝试下一个名称")
                continue
            raise
        print(f"[agent -> client] {method} 响应（原始）：")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result
    return None


def _make_update_handler(updates: list):
    """session/update 通知处理器：tool_call/tool_call_update 始终打印完整，其余首见打印完整。"""
    seen: set[str] = set()
    always_dump = {"tool_call", "tool_call_update"}

    def handler(obj: dict) -> None:
        method = obj.get("method", "")
        if method != "session/update":
            _on_notification(obj)
            return
        params = obj.get("params", {})
        update = params.get("update", params) if isinstance(params, dict) else {}
        utype = (
            update.get("sessionUpdate", update.get("type", "?"))
            if isinstance(update, dict)
            else "?"
        )
        updates.append((utype, params))
        if utype in always_dump or utype not in seen:
            seen.add(utype)
            print(f"\n[session/update] {utype}  （完整原始）:")
            print(json.dumps(params, ensure_ascii=False, indent=2)[:3000])
        else:
            print(f"[session/update] {utype}")

    return handler


def _summarize(result: dict) -> None:
    print("\n--- 摘要（宽松提取，缺省字段跳过）---")
    keys = (
        "protocolVersion",
        "agentCapabilities",
        "sessionCapabilities",
        "promptCapabilities",
        "mcpCapabilities",
        "auth",
        "authentication",
        "authMethods",
        "loadSession",
        "modes",
        "models",
        "commands",
    )
    for key in keys:
        if key in result:
            val = result[key]
            rendered = (
                json.dumps(val, ensure_ascii=False, indent=2)[:2000]
                if isinstance(val, (dict, list))
                else str(val)
            )
            print(f"  {key}: {rendered}")


async def run_handshake(cwd: str, declare_fs_readonly: bool) -> int:
    print(f"CLI:     {CLI_CMD!r}")
    print(f"cwd:     {cwd}")
    print(f"平台:    {sys.platform} / python {sys.version.split()[0]}")
    print()

    proc, client, stderr_task = await _start(cwd, _on_notification)
    if client is None:
        return 1

    try:
        result = await _initialize(client, declare_fs_readonly)
        print("[agent -> client] initialize 响应（原始）：")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if isinstance(result, dict):
            _summarize(result)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await _cleanup(proc, stderr_task)


async def run_turn(
    cwd: str,
    prompt: str,
    rounds: int,
    session_only: bool,
    declare_fs_readonly: bool,
    mode: str | None = None,
    decision: str | None = None,
) -> int:
    print(f"CLI:     {CLI_CMD!r}")
    print(f"cwd:     {cwd}")
    print(f"平台:    {sys.platform} / python {sys.version.split()[0]}")
    print()

    updates: list = []
    proc, client, stderr_task = await _start(cwd, _make_update_handler(updates))
    if client is None:
        return 1
    if decision:
        client.on_request = _make_permission_handler(client, decision)

    try:
        result = await _initialize(client, declare_fs_readonly)
        print("[initialize] OK (protocolVersion=%s)" % result.get("protocolVersion"))

        session_id = await _session_new(client, cwd, SESSION_TIMEOUT)
        if session_id is None:
            print("[error] session/new 与 newSession 均失败（见上方 method not found）", file=sys.stderr)
            return 1

        if mode:
            await _session_set_mode(client, session_id, mode)

        if session_only:
            print("\n[session-only] 只建会话，不触发模型调用")
            return 0

        for i in range(rounds):
            stop = await _session_prompt(client, session_id, prompt, PROMPT_TIMEOUT)
            print(f"\n[prompt #{i + 1}] stopReason = {stop!r}")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await _cleanup(proc, stderr_task)


async def run_cancel(cwd: str, prompt: str, cancel_after: float, declare_fs_readonly: bool) -> int:
    updates: list = []
    proc, client, stderr_task = await _start(cwd, _make_update_handler(updates))
    if client is None:
        return 1
    try:
        result = await _initialize(client, declare_fs_readonly)
        print("[initialize] OK")
        session_id = await _session_new(client, cwd, SESSION_TIMEOUT)
        if session_id is None:
            return 1

        prompt_task = asyncio.create_task(
            _session_prompt(client, session_id, prompt, timeout=None)
        )
        print(f"[cancel] 等待 {cancel_after}s 后发送取消…")
        await asyncio.sleep(cancel_after)

        await _session_cancel(client, session_id)

        try:
            stop = await asyncio.wait_for(prompt_task, timeout=30)
        except asyncio.TimeoutError:
            print("[cancel] prompt 未在取消后 30s 内返回", file=sys.stderr)
            return 1
        print(f"\n[cancel] stopReason = {stop!r}")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await _cleanup(proc, stderr_task)


async def run_load(cwd: str, declare_fs_readonly: bool) -> int:
    # 阶段 1：建会话并对话
    proc, client, stderr_task = await _start(cwd, _make_update_handler([]))
    if client is None:
        return 1
    session_id = None
    try:
        await _initialize(client, declare_fs_readonly)
        session_id = await _session_new(client, cwd, SESSION_TIMEOUT)
        if session_id is None:
            return 1
        await _session_prompt(
            client, session_id, "本次对话的测试约定：secret 的值是 12345。", PROMPT_TIMEOUT
        )
        print(f"\n[load] 阶段1完成，sessionId={session_id}")
    except Exception as exc:  # noqa: BLE001
        print(f"[error] 阶段1：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await _cleanup(proc, stderr_task)

    # 阶段 2：新进程 session/load
    proc2, client2, stderr_task2 = await _start(cwd, _make_update_handler([]))
    if client2 is None:
        return 1
    try:
        await _initialize(client2, declare_fs_readonly)
        await _session_load(client2, session_id, cwd)
        await _session_prompt(
            client2, session_id, "secret 的值是多少？", PROMPT_TIMEOUT
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[error] 阶段2：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await _cleanup(proc2, stderr_task2)


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None) -> int:
    _force_utf8()

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--cwd", required=True, help="测试工作区路径")
    common.add_argument("--log-level", default="INFO")

    parser = argparse.ArgumentParser(
        prog="acp_probe", description="Gemini CLI ACP 验证脚本（M0）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_hs = sub.add_parser("handshake", help="握手与能力矩阵", parents=[common])
    p_hs.add_argument(
        "--declare-fs-readonly",
        action="store_true",
        help="对照：声明 fs 只读能力，观察与基线的行为差异",
    )

    p_turn = sub.add_parser(
        "turn", help="session/new → session/prompt → 流式 session/update", parents=[common]
    )
    p_turn.add_argument("--prompt", default="用一句话总结当前目录里有什么（只读，不要修改任何文件）")
    p_turn.add_argument("--rounds", type=int, default=1)
    p_turn.add_argument(
        "--session-only",
        action="store_true",
        help="只建会话（session/new），不触发模型调用",
    )
    p_turn.add_argument(
        "--declare-fs-readonly",
        action="store_true",
        help="对照：声明 fs 只读能力",
    )
    p_turn.add_argument(
        "--mode",
        default=None,
        help="会话模式（如 autoEdit），触发 session/set_mode 验证",
    )
    p_turn.add_argument(
        "--decision",
        default=None,
        choices=["allow_once", "allow_always", "reject_once", "reject_always"],
        help="收到 session/request_permission 时自动回传的决策",
    )

    p_cancel = sub.add_parser("cancel", help="session/cancel 取消验证", parents=[common])
    p_cancel.add_argument("--prompt", default="从 1 数到 300，每个数字占一行，不要跳过任何数字")
    p_cancel.add_argument("--cancel-after", type=float, default=5.0)
    p_cancel.add_argument("--declare-fs-readonly", action="store_true")

    p_load = sub.add_parser("load", help="session/load 会话恢复验证", parents=[common])
    p_load.add_argument("--declare-fs-readonly", action="store_true")

    for name in ("permission", "all"):
        sub.add_parser(name, help="TODO：M0 逐步补齐", parents=[common])

    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO))

    # session/new 的 cwd 必须是绝对路径（相对路径会相对子进程 cwd 二次拼接）
    args.cwd = os.path.abspath(args.cwd)
    if not os.path.isdir(args.cwd):
        print(f"[error] cwd 不存在或不是目录：{args.cwd}", file=sys.stderr)
        return 2

    if args.command == "handshake":
        return asyncio.run(run_handshake(args.cwd, args.declare_fs_readonly))

    if args.command == "turn":
        return asyncio.run(
            run_turn(
                args.cwd,
                args.prompt,
                args.rounds,
                args.session_only,
                args.declare_fs_readonly,
                args.mode,
                args.decision,
            )
        )

    if args.command == "cancel":
        return asyncio.run(
            run_cancel(args.cwd, args.prompt, args.cancel_after, args.declare_fs_readonly)
        )

    if args.command == "load":
        return asyncio.run(run_load(args.cwd, args.declare_fs_readonly))

    print(f"[TODO] 子命令 {args.command} 尚未实现（M0 逐步补齐）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
