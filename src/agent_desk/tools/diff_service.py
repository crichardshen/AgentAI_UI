"""Diff 生成与自校验（M2 4.3 / M2-02 后端）。

优先使用 CLI 在 ``content`` 中给出的 ``oldText``/``newText`` 生成 unified diff，
再在内存中把生成的 patch 应用到 ``oldText`` 上，用结果与 ``newText`` 比对做自校验；
不一致时标 ``unverified`` 且不计入变更行数汇总。二进制、超大文件走降级。
"""

from __future__ import annotations

import difflib
import hashlib
import re
from pathlib import Path
from typing import Any

CONTEXT_LINES = 3
MAX_DIFF_BYTES = 1024 * 1024
MAX_DIFF_LINES = 5000

BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf", ".zip", ".gz",
    ".tar", ".7z", ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".jar", ".woff",
    ".woff2", ".ttf", ".otf", ".mp3", ".mp4", ".mov", ".avi", ".sqlite", ".db", ".pyc",
}

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# NUL 噪音：仅用于二进制探测，不使用 raw 字节（避免 ruff RUF001 误报）。
_NUL = "\x00"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _is_binary(*texts: str) -> bool:
    return any(_NUL in t for t in texts)


def apply_unified(patch: str, old_text: str) -> str | None:
    """把 unified diff 应用到 ``old_text``，失败返回 None（供自校验）。"""
    old_lines = old_text.splitlines()
    out: list[str] = []
    idx = 0
    lines = patch.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.startswith("@@"):
            i += 1
            continue
        m = _HUNK_RE.match(line)
        if not m:
            return None
        old_start = int(m.group(1)) or 1
        while idx < old_start - 1:
            if idx >= len(old_lines):
                return None
            out.append(old_lines[idx])
            idx += 1
        i += 1
        while i < len(lines) and not lines[i].startswith("@@"):
            hl = lines[i]
            if hl.startswith("\\"):
                i += 1
                continue
            if hl == "":
                i += 1
                continue
            tag, content = hl[0], hl[1:]
            if tag == " ":
                if idx >= len(old_lines):
                    return None
                out.append(content)
                idx += 1
            elif tag == "-":
                idx += 1
            elif tag == "+":
                out.append(content)
            else:
                break
            i += 1
    while idx < len(old_lines):
        out.append(old_lines[idx])
        idx += 1
    return "\n".join(out)


class DiffService:
    """单个文件变更的 diff 生成 + 自校验。"""

    def build(self, *, path: str, old_text: str = "", new_text: str = "",
              kind: str | None = None, old_path: str | None = None,
              patch: str | None = None) -> dict[str, Any]:
        old_text = old_text or ""
        new_text = new_text or ""
        name = Path(path).name or path
        result: dict[str, Any] = {
            "path": path,
            "kind": kind or self._infer_kind(old_text, new_text),
            "old_path": old_path,
            "added": 0,
            "deleted": 0,
            "verified": False,
            "binary": False,
            "truncated": False,
            "rename_uncertain": False,
            "patch": "",
            "old_sha256": _sha(old_text),
            "new_sha256": _sha(new_text),
        }
        ext = Path(path).suffix.lower()
        if ext in BINARY_EXT or _is_binary(old_text, new_text):
            result["binary"] = True
            result["verified"] = True  # 二进制不做行级校验，视为无需校验
            return result

        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()
        added, deleted = self._counts(old_lines, new_lines)
        result["added"] = added
        result["deleted"] = deleted

        if (len(old_text) + len(new_text)) > MAX_DIFF_BYTES or \
                max(len(old_lines), len(new_lines)) > MAX_DIFF_LINES:
            result["truncated"] = True
            return result

        gen = patch
        if gen is None:
            gen = "\n".join(
                difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{name}",
                                     tofile=f"b/{name}", n=CONTEXT_LINES, lineterm="")
            )
        result["patch"] = gen
        applied = apply_unified(gen, old_text)
        result["verified"] = applied is not None and applied.splitlines() == new_lines
        return result

    @staticmethod
    def _counts(old_lines: list[str], new_lines: list[str]) -> tuple[int, int]:
        sm = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
        added = deleted = 0
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag in ("replace", "delete"):
                deleted += i2 - i1
            if tag in ("replace", "insert"):
                added += j2 - j1
        return added, deleted

    @staticmethod
    def _infer_kind(old_text: str, new_text: str) -> str:
        if not old_text and new_text:
            return "add"
        if old_text and not new_text:
            return "delete"
        return "modify"

    @staticmethod
    def from_content(content: Any) -> list[dict[str, Any]]:
        """从 CLI 工具事件 ``content`` 中抽取 diff 条目（type == 'diff'）。"""
        items: list[dict[str, Any]] = []
        if not isinstance(content, list):
            return items
        for entry in content:
            if isinstance(entry, dict) and entry.get("type") == "diff":
                items.append(entry)
        return items
