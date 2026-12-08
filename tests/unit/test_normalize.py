"""事件归一化单元测试（M1 4.7 / FR-34；M2 4.2/4.3 工具状态机）。"""

from __future__ import annotations

from agent_desk.events.normalize import normalize_update
from agent_desk.tools.normalizer import (
    CANCELLED,
    COMPLETED,
    IN_PROGRESS,
    PENDING,
    UNKNOWN,
    ToolNormalizer,
    map_kind,
    map_status,
)


def _params(update: dict) -> dict:
    return {"sessionId": "s1", "update": update}


# ---- 消息/思考/未知 -------------------------------------------------------

def test_message_chunk():
    out = normalize_update(_params({"sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": "hi"}}))
    assert out == [("message.delta", {"text": "hi"})]


def test_thought_chunk():
    out = normalize_update(_params({"sessionUpdate": "agent_thought_chunk",
                                    "content": {"type": "text", "text": "think"}}))
    assert out[0][0] == "thought.delta"


def test_tool_call_and_terminal_update():
    start = normalize_update(_params({"sessionUpdate": "tool_call", "toolCallId": "tc-1",
                                      "title": "read", "status": "in_progress"}))
    assert start[0][0] == "tool.start"
    end = normalize_update(_params({"sessionUpdate": "tool_call_update", "toolCallId": "tc-1",
                                    "status": "completed"}))
    assert end[0][0] == "tool.end"


def test_usage_update_maps_to_usage():
    # usage_update（上下文窗口 used/size）归一到 usage（契约 §4，M2）。
    out = normalize_update(_params({"sessionUpdate": "usage_update", "used": 1, "size": 100}))
    assert out[0][0] == "usage"
    assert out[0][1] == {"used": 1, "size": 100}


def test_plan_update():
    entries = [{"content": "读取文件", "status": "in_progress"}]
    out = normalize_update(_params({"sessionUpdate": "plan", "entries": entries}))
    assert out[0][0] == "plan.update"
    assert out[0][1]["entries"] == entries


def test_unknown_update_does_not_break():
    out = normalize_update(_params({"sessionUpdate": "totally_unknown", "foo": "bar"}))
    assert out[0][0] == "unknown"
    assert "raw" in out[0][1]


def test_missing_kind():
    assert normalize_update({"sessionId": "s1"})[0][0] == "unknown"


# ---- 状态/kind 映射 -------------------------------------------------------

def test_map_status_normalizes_aliases():
    assert map_status("in_progress") == IN_PROGRESS
    assert map_status("inprogress") == IN_PROGRESS
    assert map_status("running") == IN_PROGRESS
    assert map_status("success") == COMPLETED
    assert map_status("succeeded") == COMPLETED
    assert map_status("canceled") == CANCELLED
    assert map_status(None) == UNKNOWN
    assert map_status("weird") == UNKNOWN


def test_map_kind_normalizes_aliases():
    assert map_kind("write") == "edit"
    assert map_kind("exec") == "execute"
    assert map_kind("shell") == "execute"
    assert map_kind(None) == "other"
    assert map_kind("weird") == "other"


# ---- ToolNormalizer 状态机 -------------------------------------------------

def _norm(session_id="s1"):
    return ToolNormalizer(session_id)


def test_tool_start_emits_tool_start():
    n = _norm()
    events = n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "title": "read_file", "kind": "read",  # 不传 status → 默认 pending → tool.start
    }))
    assert events[0][0] == "tool.start"
    payload = events[0][1]
    assert payload["tool_call_id"] == "tc-1"
    assert payload["kind"] == "read"
    assert payload["status"] == PENDING
    assert payload["started_at"] is not None


def test_terminal_status_emits_tool_end():
    n = _norm()
    n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "title": "read", "kind": "read", "status": "in_progress",
    }))
    events = n.ingest(_params({
        "sessionUpdate": "tool_call_update", "toolCallId": "tc-1",
        "status": "completed",
    }))
    assert events[0][0] == "tool.end"
    assert events[0][1]["status"] == COMPLETED


def test_terminal_status_cannot_roll_back():
    n = _norm()
    n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "status": "completed",
    }))
    # 已 completed，再发 in_progress 应被忽略且标 conflict_resolved。
    events = n.ingest(_params({
        "sessionUpdate": "tool_call_update", "toolCallId": "tc-1",
        "status": "in_progress",
    }))
    assert events[0][1]["status"] == COMPLETED
    assert events[0][1]["flags"]["conflict_resolved"] is True


def test_synthetic_id_when_tool_call_id_missing():
    n = _norm()
    events = n.ingest(_params({
        "sessionUpdate": "tool_call", "title": "read", "status": "in_progress",
    }))
    payload = events[0][1]
    assert payload["tool_call_id"].startswith("current#")  # turn_id#seq
    assert payload["flags"]["synthetic_id"] is True


def test_timing_inferred_when_first_seen_terminal():
    n = _norm()
    events = n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "status": "failed",
    }))
    payload = events[0][1]
    assert payload["flags"]["timing_inferred"] is True
    assert payload["duration_ms"] is None  # inferred 不计 duration


def test_failed_sets_error_summary():
    n = _norm()
    events = n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "status": "failed", "rawOutput": "File not found: /tmp/x",
    }))
    assert events[0][1]["error"] == "File not found: /tmp/x"


def test_idempotent_duplicate_frames_dropped():
    n = _norm()
    n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "status": "in_progress",
    }))
    # 完全相同的帧 → 返回空列表。
    events = n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "status": "in_progress",
    }))
    assert events == []


def test_cancel_active_marks_pending_cancelled():
    n = _norm()
    n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "status": "in_progress",
    }))
    events = n.cancel_active(reason="user stopped")
    assert events[0][0] == "tool.end"
    assert events[0][1]["status"] == CANCELLED
    assert events[0][1]["error"] == "user stopped"


def test_active_count():
    n = _norm()
    n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-1",
        "status": "in_progress",
    }))
    n.ingest(_params({
        "sessionUpdate": "tool_call", "toolCallId": "tc-2",
        "status": "completed",
    }))
    assert n.active_count() == 1  # 只有 tc-1 仍活跃


def test_diff_from_content():
    n = _norm()
    events = n.ingest(_params({
        "sessionUpdate": "tool_call_update", "toolCallId": "tc-1",
        "status": "completed",
        "content": [{"type": "diff", "path": "a.py",
                     "oldText": "x\n", "newText": "y\n"}],
    }))
    payload = events[0][1]
    assert len(payload["diffs"]) == 1
    assert payload["diffs"][0]["path"] == "a.py"
    assert payload["diffs"][0]["verified"] is True

