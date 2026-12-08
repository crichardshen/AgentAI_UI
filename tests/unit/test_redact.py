"""日志与诊断脱敏单元测试（M1 4.12 / TC-M1-033）。"""

from __future__ import annotations

from agent_desk.redact import redact_obj, redact_text


def test_redact_key_value_pairs():
    out = redact_text("Authorization: Bearer abc123 api_key=sk-abcdefghijklmnopqrstuvwxyz password=hunter2")
    assert "abc123" not in out
    assert "hunter2" not in out
    assert "<redacted>" in out


def test_redact_key_shapes_and_email():
    out = redact_text("key AIzaSyD-1234567890abcdefghijklmn user bob@example.com")
    assert "AIzaSyD" not in out
    assert "bob@example.com" not in out


def test_redact_plain_text_untouched():
    assert redact_text("CLI 进程退出 (code=1)") == "CLI 进程退出 (code=1)"


def test_redact_obj_recurses():
    out = redact_obj({"stderr_tail": "token: secret-value", "nested": [{"cookie": "a=b"}]})
    assert "secret-value" not in str(out)
    assert out["nested"][0]["cookie"].endswith("<redacted>")


def test_redact_obj_passes_through_non_strings():
    assert redact_obj({"exit_code": 1, "none": None}) == {"exit_code": 1, "none": None}
