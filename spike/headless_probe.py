"""headless 事件与退出码采集（M0-11 / AC-M0-10）。

用法：
  uv run python spike/headless_probe.py --cwd .local/ws --prompt "总结当前目录"
  uv run python spike/headless_probe.py --cwd .local/ws --check-exit-codes
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from common.redact import redact_text  # noqa: E402

_CLI = os.environ.get("AGENT_DESK_CLI_PATH", "gemini")


def _resolve_cmd(cli_str: str) -> list[str]:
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


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _run(cmd: list[str], cwd: str, prompt: str | None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        input=(prompt or "").encode("utf-8"),
        capture_output=True,
        timeout=120,
    )


def _dump_stream_events(stdout: str) -> list[str]:
    """解析 stream-json 输出，打印每个事件类型首个完整样例，返回事件出现顺序。"""
    order: list[str] = []
    seen: set[str] = set()
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            print(f"[non-JSON] {line[:200]}")
            continue
        etype = obj.get("type", "?")
        order.append(etype)
        if etype not in seen:
            seen.add(etype)
            print(f"\n[event] {etype}（首个，完整）:")
            print(json.dumps(redact_text(json.dumps(obj, ensure_ascii=False)), ensure_ascii=False, indent=2)[:3000])
    return order


def run_headless(cwd: str, prompt: str, approval_mode: str, output_format: str) -> int:
    # 注意：-p 必须带 prompt 参数值（gemini 0.72.1 的 -p 不接受仅 stdin 传参）
    cmd = _resolve_cmd(_CLI) + [
        "-p", prompt,
        "--output-format", output_format,
        "--approval-mode", approval_mode,
    ]
    print(f"CLI:     {cmd!r}")
    print(f"cwd:     {cwd}")
    print(f"平台:    {sys.platform} / python {sys.version.split()[0]}")
    print()

    try:
        proc = _run(cmd, cwd, None)
    except subprocess.TimeoutExpired:
        print("[error] headless 超时（120s）", file=sys.stderr)
        return 1
    except FileNotFoundError:
        print(f"[error] CLI_NOT_FOUND：{cmd[0]!r}", file=sys.stderr)
        return 1

    stderr = proc.stderr.decode("utf-8", errors="replace").rstrip()
    if stderr:
        print(f"[stderr] {redact_text(stderr)[:2000]}")
    print(f"[exit code] {proc.returncode}")
    print()

    order = _dump_stream_events(proc.stdout.decode("utf-8", errors="replace"))
    print(f"\n--- 汇总 ---")
    print(f"事件出现顺序: {order}")
    print(f"事件类型: {sorted(set(order))}")
    return 0


def check_exit_codes(cwd: str) -> int:
    """探测退出码 42（输入参数错误）与 1（通用错误）。53（回合上限）需专门环境，不在此触发。"""
    base = _resolve_cmd(_CLI)
    cases = [
        ("42-输入参数错误", base + ["--nonexistent-flag-xyz"], None),
        ("1-API/模型错误", base + ["-p", "hi", "--model", "nonexistent-model-xyz", "--output-format", "json"], None),
    ]
    print("=== 退出码探测 ===\n")
    for label, cmd, prompt in cases:
        try:
            proc = _run(cmd, cwd, prompt)
            stderr = proc.stderr.decode("utf-8", errors="replace").rstrip()
            print(f"[{label}] exit code = {proc.returncode}")
            print(f"  stderr: {redact_text(stderr)[:300]}")
        except subprocess.TimeoutExpired:
            print(f"[{label}] 超时")
        print()
    print("说明：退出码 53（回合上限）与稳定的 1（API 错误）需专门环境，未触发；如实标注。")
    return 0


def main(argv=None) -> int:
    _force_utf8()
    parser = argparse.ArgumentParser(description="headless 事件与退出码采集")
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--prompt", default="用一句话总结当前目录里有什么")
    parser.add_argument("--output-format", default="stream-json")
    parser.add_argument("--approval-mode", default="plan")
    parser.add_argument("--check-exit-codes", action="store_true", help="探测退出码")
    args = parser.parse_args(argv)

    if args.check_exit_codes:
        return check_exit_codes(args.cwd)
    return run_headless(args.cwd, args.prompt, args.approval_mode, args.output_format)


if __name__ == "__main__":
    raise SystemExit(main())
