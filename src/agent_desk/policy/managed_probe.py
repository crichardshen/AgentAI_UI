"""ManagedSettingsProbe：托管设置只读探测产品化（M2 4.6 / M2-07）。

只读：输出存在性/可读性/mtime/SHA-256/命中键名；**不合并、不写回、不展示配置值**。
时机：启动一次 + 新建会话刷新一次（缓存 60s）。探测只用于**少给能力**。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

CACHE_TTL = 60.0

ENV_KEYS = (
    "GEMINI_CLI_SYSTEM_DEFAULTS_PATH",
    "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
    "GEMINI_CLI_HOME",
)

# 关注键（只读取键名/结构，不输出值）。
YOLO_KEYS = ("disableYoloMode",)
MODE_KEYS = ("mode", "approvalMode", "defaultApprovalMode", "autoEdit")
INCLUDE_DIR_KEYS = ("includeDirectories", "includedDirectories")
MCP_KEYS = ("mcpServers",)


class ManagedSettingsProbe:
    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._cache: dict[str, Any] | None = None
        self._cache_at: float = 0.0
        self._cache_key: str | None = None

    # ---- 路径 -----------------------------------------------------------
    @staticmethod
    def standard_paths(cwd: str) -> list[tuple[str, str]]:
        home = Path.home()
        if os.name == "nt":
            progdata = os.environ.get("ProgramData", r"C:\ProgramData")
            return [
                ("system-defaults", str(Path(progdata) / "gemini-cli" / "system-defaults.json")),
                ("user", str(home / ".gemini" / "settings.json")),
                ("project", str(Path(cwd) / ".gemini" / "settings.json")),
                ("system-override", str(Path(progdata) / "gemini-cli" / "settings.json")),
            ]
        if os.uname().sysname == "Darwin":  # type: ignore[attr-defined]
            return [
                ("system-defaults",
                 "/Library/Application Support/GeminiCli/system-defaults.json"),
                ("user", str(home / ".gemini" / "settings.json")),
                ("project", str(Path(cwd) / ".gemini" / "settings.json")),
                ("system-override", "/Library/Application Support/GeminiCli/settings.json"),
            ]
        return [
            ("system-defaults", "/etc/gemini-cli/system-defaults.json"),
            ("user", str(home / ".gemini" / "settings.json")),
            ("project", str(Path(cwd) / ".gemini" / "settings.json")),
            ("system-override", "/etc/gemini-cli/settings.json"),
        ]

    # ---- 探测 -----------------------------------------------------------
    def probe(self, cwd: str, *, force: bool = False) -> dict[str, Any]:
        now = self._clock()
        if not force and self._cache is not None and self._cache_key == cwd \
                and (now - self._cache_at) < CACHE_TTL:
            cached = dict(self._cache)
            cached["cache_age"] = round(now - self._cache_at, 1)
            return cached
        result = self._probe_uncached(cwd)
        self._cache = result
        self._cache_at = now
        self._cache_key = cwd
        result = dict(result)
        result["cache_age"] = 0.0
        return result

    def _probe_uncached(self, cwd: str) -> dict[str, Any]:
        files = [self._probe_path(level, path) for level, path in self.standard_paths(cwd)]
        flags: dict[str, Any] = {
            "disable_yolo": False,
            "modes_fixed": False,
            "include_directories": [],
            "has_mcp_servers": False,
        }
        hit_keys: list[str] = []
        failed = False
        for entry in files:
            if entry.get("status") in ("unreadable", "bad_json"):
                failed = True
            if entry.get("status") != "ok":
                continue
            keys = entry.get("keys") or []
            hit_keys.extend(keys)
            if _contains(keys, YOLO_KEYS):
                flags["disable_yolo"] = True
            if _contains(keys, MODE_KEYS):
                flags["modes_fixed"] = True
            if _contains(keys, MCP_KEYS):
                flags["has_mcp_servers"] = True
            for dirs in _values_for(entry, INCLUDE_DIR_KEYS):
                for item in dirs:
                    if item not in flags["include_directories"]:
                        flags["include_directories"].append(item)
        return {
            "files": files,
            "flags": flags,
            "hit_keys": sorted(set(hit_keys)),
            "failed": failed,
            "env": {k: (k in os.environ) for k in ENV_KEYS},
            "probed_at": self._clock(),
        }

    @staticmethod
    def _probe_path(level: str, path: str) -> dict[str, Any]:
        result: dict[str, Any] = {"level": level, "path": path, "exists": os.path.exists(path)}
        if not result["exists"]:
            result["status"] = "absent"
            return result
        try:
            result["is_file"] = os.path.isfile(path)
            result["size"] = os.path.getsize(path)
            result["mtime"] = os.path.getmtime(path)
            with open(path, "rb") as fh:
                data = fh.read()
            result["readable"] = True
            result["sha256"] = hashlib.sha256(data).hexdigest()
            try:
                obj = json.loads(data.decode("utf-8"))
                result["json_ok"] = True
                result["keys"] = sorted(obj.keys()) if isinstance(obj, dict) else ["<non-object>"]
                result["_nested"] = _nested_dirs(obj) if isinstance(obj, dict) else {}
                result["status"] = "ok"
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                result["json_ok"] = False
                result["json_error"] = str(exc)
                result["status"] = "bad_json"
        except OSError as exc:
            result["readable"] = False
            result["status"] = "unreadable"
            result["error"] = str(exc)
        return result


def _contains(keys: list[str], wanted: tuple[str, ...]) -> bool:
    return any(k in keys for k in wanted)


def _nested_dirs(obj: dict) -> dict:
    """收集嵌套的 includeDirectories（顶层/context/security/general）。"""
    found: list[str] = []
    for container in (obj, obj.get("context"), obj.get("general"), obj.get("security")):
        if isinstance(container, dict):
            for key in INCLUDE_DIR_KEYS:
                value = container.get(key)
                if isinstance(value, list):
                    found.extend(str(v) for v in value)
    return {"include_directories": found}


def _values_for(entry: dict, keys: tuple[str, ...]) -> list[list]:
    out: list[list] = []
    nested = entry.get("_nested") or {}
    if keys == INCLUDE_DIR_KEYS:
        value = nested.get("include_directories")
        if isinstance(value, list):
            out.append(value)
    return out
