"""日志与诊断脱敏（M1 4.12 / TC-M1-033）。

命中即替换为占位符：``*_API_KEY``、``Authorization``、``Cookie``、``token``、``secret``、
``password`` 等键值，以及常见密钥形态（``AIza…``、``sk-…``）。
所有进入 stderr 尾部与诊断 ``recent_errors`` 的文本都必须先过这里。
"""

from __future__ import annotations

import re
from typing import Any

_SENSITIVE_KEY = re.compile(
    r"(?i)(api[_-]?key|authorization|cookie|token|secret|password|credential|private[_-]?key)"
)
_PLACEHOLDER = "<redacted>"

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?i)\b(api[_-]?key|authorization|bearer|cookie|token|secret|password|"
            r"credential|private[_-]?key)\b\s*[:=]?\s*(?:bearer\s+)?\S+"
        ),
        r"\1=" + _PLACEHOLDER,
    ),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), _PLACEHOLDER),
    (re.compile(r"\bsk-[0-9A-Za-z]{20,}\b"), _PLACEHOLDER),
    (re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}"), "<email>"),
]


def redact_text(text: str) -> str:
    out = text
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            # 键名本身是敏感项时整体遮蔽，避免非字符串或自由格式值漏出。
            if isinstance(key, str) and _SENSITIVE_KEY.search(key):
                out[key] = _PLACEHOLDER
            else:
                out[key] = redact_obj(value)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj
