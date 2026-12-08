"""ACP ``session/update`` → 内部事件归一化（M1 4.7）。

未识别的 ``sessionUpdate`` 一律映射为 ``unknown`` 并携带原始数据，不中断流（FR-34）。
"""

from __future__ import annotations

from typing import Any

# tool_call_update 的终态集合
TERMINAL_TOOL_STATUS = {"completed", "failed", "cancelled"}


def normalize_update(params: dict) -> list[tuple[str, dict[str, Any]]]:
    """输入 ``session/update`` 的 params，返回 [(内部事件类型, payload), ...]。"""
    update = params.get("update") or {}
    kind = update.get("sessionUpdate")
    if not kind:
        return [("unknown", {"raw": params})]

    if kind in ("agent_message_chunk", "agent_thought_chunk"):
        text = _text_of(update.get("content"))
        if kind == "agent_message_chunk":
            return [("message.delta", {"text": text})]
        return [("thought.delta", {"text": text})]

    if kind == "tool_call":
        return [("tool.start", _tool_payload(update))]

    if kind == "tool_call_update":
        status = update.get("status") or ""
        # tool_call_update 可能是部分更新，需合并已有工具状态；M1 直接透传字段。
        evt_type = "tool.end" if status in TERMINAL_TOOL_STATUS else "tool.update"
        return [(evt_type, _tool_payload(update))]

    if kind == "plan":
        # 计划全量/增量（M2-03）：entries 为 [{content, status, priority}]，缺省空列表。
        entries = update.get("entries")
        return [("plan.update", {"entries": entries if isinstance(entries, list) else []})]

    if kind == "usage_update":
        # 上下文窗口用量（非 token）：used/size，供前端展示（4.3 附录）。
        return [("usage", {"used": update.get("used"), "size": update.get("size")})]

    # 其它（user_message_chunk / available_commands_update / 新版本未知事件）
    return [("unknown", {"raw": params})]


def _text_of(content: Any) -> str:
    if isinstance(content, dict):
        return str(content.get("text") or "")
    if isinstance(content, list):
        return "".join(_text_of(c) for c in content)
    if isinstance(content, str):
        return content
    return ""


def _tool_payload(update: dict) -> dict[str, Any]:
    return {
        "tool_call_id": update.get("toolCallId"),
        "title": update.get("title"),
        "kind": update.get("kind"),
        "status": update.get("status"),
        "content": update.get("content"),
        "locations": update.get("locations"),
    }
