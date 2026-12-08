"""托管设置只读探测（M0-12 / AC-M0-09）。

探测 Gemini CLI 系统级/用户/项目托管设置文件的存在性、可读性、mtime、SHA-256 与 JSON 键名。
原则：只输出键名与哈希，**不计算合并结果、不输出配置值、不读取凭据**（对应 Q-01）。

用法：
  uv run python spike/managed_probe.py --cwd .local/ws
  uv run python spike/managed_probe.py --cwd .local/ws --self-test   # 6 类用例
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ENV_KEYS = [
    "GEMINI_CLI_SYSTEM_DEFAULTS_PATH",
    "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
    "GEMINI_CLI_HOME",
]


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _standard_paths(cwd: str) -> list[tuple[str, str]]:
    """返回 (层级, 路径) 列表，按 M0 4.10 的平台路径。"""
    home = Path.home()
    if sys.platform == "win32":
        progdata = os.environ.get("ProgramData", r"C:\ProgramData")
        return [
            ("系统默认", str(Path(progdata) / "gemini-cli" / "system-defaults.json")),
            ("用户", str(home / ".gemini" / "settings.json")),
            ("项目", str(Path(cwd) / ".gemini" / "settings.json")),
            ("系统覆盖", str(Path(progdata) / "gemini-cli" / "settings.json")),
        ]
    if sys.platform == "darwin":
        return [
            ("系统默认", "/Library/Application Support/GeminiCli/system-defaults.json"),
            ("用户", str(home / ".gemini" / "settings.json")),
            ("项目", str(Path(cwd) / ".gemini" / "settings.json")),
            ("系统覆盖", "/Library/Application Support/GeminiCli/settings.json"),
        ]
    return [
        ("系统默认", "/etc/gemini-cli/system-defaults.json"),
        ("用户", str(home / ".gemini" / "settings.json")),
        ("项目", str(Path(cwd) / ".gemini" / "settings.json")),
        ("系统覆盖", "/etc/gemini-cli/settings.json"),
    ]


def _probe_path(level: str, path: str) -> dict:
    result: dict = {"level": level, "path": path, "exists": os.path.exists(path)}
    if not result["exists"]:
        result["status"] = "absent"
        return result
    result["is_file"] = os.path.isfile(path)
    result["size"] = os.path.getsize(path)
    result["mtime"] = os.path.getmtime(path)
    try:
        with open(path, "rb") as f:
            data = f.read()
        result["readable"] = True
        result["sha256"] = hashlib.sha256(data).hexdigest()
        try:
            obj = json.loads(data.decode("utf-8"))
            result["json_ok"] = True
            result["keys"] = list(obj.keys()) if isinstance(obj, dict) else ["<non-object>"]
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            result["json_ok"] = False
            result["json_error"] = str(exc)
        result["status"] = "ok" if result.get("json_ok") else "bad_json"
    except OSError as exc:
        result["readable"] = False
        result["status"] = "unreadable"
        result["error"] = str(exc)
    return result


def _print_result(r: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(r, ensure_ascii=False))
        return
    status = r.get("status", "?")
    if status == "absent":
        print(f"[{r['level']}] 不存在: {r['path']}")
    elif status == "unreadable":
        print(f"[{r['level']}] 不可读: {r['path']} ({r.get('error')})")
    elif status == "bad_json":
        print(f"[{r['level']}] JSON 损坏: {r['path']} ({r.get('json_error')})")
    else:
        keys = ",".join(r.get("keys", [])) or "<空对象>"
        print(
            f"[{r['level']}] ok: {r['path']} "
            f"(size={r['size']}, sha256={r['sha256'][:12]}…, keys=[{keys}])"
        )


def probe(cwd: str, as_json: bool) -> int:
    print(f"cwd: {cwd}\n")
    print("--- 托管设置文件探测（只读，不输出配置值）---")
    for level, path in _standard_paths(cwd):
        _print_result(_probe_path(level, path), as_json)

    print("\n--- 覆盖环境变量（只输出键名与是否存在，不输出值）---")
    for key in ENV_KEYS:
        print(f"  {key}: {'存在' if key in os.environ else '未设置'}")
    return 0


def self_test() -> int:
    """6 类用例：无文件/系统覆盖/环境变量改路径/不可读/JSON 损坏/中文与空格路径。"""
    print("=== 6 类用例自测 ===\n")
    with tempfile.TemporaryDirectory(prefix="managed_probe_") as tmp:
        tmp = Path(tmp)
        # 1 无文件
        absent = tmp / "absent.json"
        _print_result(_probe_path("1-无文件", str(absent)), False)
        # 2 系统覆盖（含 disableYoloMode）
        override = tmp / "override.json"
        override.write_text(json.dumps({"security": {"disableYoloMode": True}}), encoding="utf-8")
        _print_result(_probe_path("2-系统覆盖", str(override)), False)
        # 3 环境变量改路径（模拟）
        os.environ["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = str(override)
        print("[3-环境变量改路径] GEMINI_CLI_SYSTEM_SETTINGS_PATH 已指向 override.json")
        _print_result(_probe_path("3-环境变量", str(override)), False)
        # 4 不可读（POSIX chmod 000；Windows 跳过）
        unreadable = tmp / "unreadable.json"
        unreadable.write_text("{}", encoding="utf-8")
        try:
            unreadable.chmod(0)
            _print_result(_probe_path("4-不可读", str(unreadable)), False)
        except OSError:
            print("[4-不可读] Windows 下 chmod 不可靠，跳过（如实标注）")
        # 5 JSON 损坏
        bad = tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        _print_result(_probe_path("5-JSON损坏", str(bad)), False)
        # 6 中文与空格路径
        cn = tmp / "含 空格 路径" / "中文设置.json"
        cn.parent.mkdir(parents=True, exist_ok=True)
        cn.write_text('{"key": "value"}', encoding="utf-8")
        _print_result(_probe_path("6-中文与空格路径", str(cn)), False)
    return 0


def main(argv=None) -> int:
    _force_utf8()
    parser = argparse.ArgumentParser(description="托管设置只读探测")
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--self-test", action="store_true", help="运行 6 类用例自测")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    return probe(args.cwd, args.json)


if __name__ == "__main__":
    raise SystemExit(main())
