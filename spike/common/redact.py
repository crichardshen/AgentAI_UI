"""脱敏与稳定映射（M0 简化版）。

对应 M0 4.13 的脱敏规则：密钥、Token、Cookie、Authorization、邮箱等一律替换为占位符。
完整稳定映射（同一原值在同一夹具中映射一致）在 M0-14 补齐。
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(
            r"(?i)\b(api[_-]?key|authorization|bearer|cookie|token|secret|password|credential|private[_-]?key)\b\s*[:=]\s*\S+"
        ),
        r"\1=<redacted>",
    ),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "<redacted>"),
    (re.compile(r"\bsk-[0-9A-Za-z]{20,}\b"), "<redacted>"),
    (re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}"), "<email>"),
]


def redact_text(text: str) -> str:
    out = text
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_obj(obj):
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj
