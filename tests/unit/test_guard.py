"""PolicyGuard 单元测试（M2 4.5 / M2-07）。

覆盖：模式白名单（CLI 返回 ∩ 允许集）、创建/运行时两层模式校验、yolo 三层禁用、
启动参数守门（黑名单与自由参数拒绝）。
"""

from __future__ import annotations

import pytest

from agent_desk.errors import AppError
from agent_desk.policy.guard import (
    ALLOWED_INTERNAL_MODES,
    FORBIDDEN_FLAGS,
    PolicyGuard,
)

# ---- 模式白名单 -----------------------------------------------------------

def test_allowed_modes_default_when_no_catalog():
    guard = PolicyGuard()
    assert guard.allowed_modes() == ["default"]


def test_allowed_modes_intersects_with_catalog():
    guard = PolicyGuard(mode_catalog={
        "availableModes": [{"id": "plan"}, {"id": "default"}, {"id": "autoEdit"}],
    })
    modes = guard.allowed_modes()
    assert set(modes) == {"default", "plan", "auto_edit"}
    # default 若不在 CLI 返回中则补到首位；若已在则保持原序。
    assert "default" in modes


def test_allowed_modes_filters_unknown_cli_modes():
    # CLI 返回了 yolo 等未知模式，必须被过滤掉。
    guard = PolicyGuard(mode_catalog={
        "availableModes": [{"id": "default"}, {"id": "yolo"}, {"id": "godMode"}],
    })
    assert guard.allowed_modes() == ["default"]


def test_allowed_modes_accepts_string_ids():
    guard = PolicyGuard(mode_catalog={"availableModes": ["plan", "default"]})
    assert set(guard.allowed_modes()) == {"default", "plan"}


# ---- 创建会话模式校验（只查内部白名单） -----------------------------------

def test_validate_creation_mode_accepts_all_internal():
    for mode in ALLOWED_INTERNAL_MODES:
        assert PolicyGuard.validate_creation_mode(mode) == mode


def test_validate_creation_mode_none_returns_default():
    assert PolicyGuard.validate_creation_mode(None) == "default"


def test_validate_creation_mode_rejects_unknown():
    with pytest.raises(AppError) as exc:
        PolicyGuard.validate_creation_mode("yolo")
    assert exc.value.code == "MODE_NOT_ALLOWED"
    assert "yolo" in exc.value.detail["requested"]


# ---- 运行时模式校验（内部白名单 ∩ CLI 允许） -------------------------------

def test_validate_mode_requires_cli_agreement():
    guard = PolicyGuard(mode_catalog={"availableModes": [{"id": "default"}]})
    # CLI 只给了 default，请求 auto_edit 应被拒。
    with pytest.raises(AppError) as exc:
        guard.validate_mode("auto_edit")
    assert exc.value.code == "MODE_NOT_ALLOWED"


def test_validate_mode_accepts_when_cli_allows():
    guard = PolicyGuard(mode_catalog={
        "availableModes": [{"id": "default"}, {"id": "autoEdit"}],
    })
    assert guard.validate_mode("auto_edit") == "auto_edit"


def test_validate_mode_none_returns_default():
    guard = PolicyGuard()
    assert guard.validate_mode(None) == "default"


# ---- yolo 三层禁用 -------------------------------------------------------

def test_yolo_always_blocked():
    assert PolicyGuard.yolo_blocked() is True


# ---- 启动参数守门 ---------------------------------------------------------

def test_assert_safe_args_rejects_yolo():
    for flag in FORBIDDEN_FLAGS:
        with pytest.raises(AppError) as exc:
            PolicyGuard.assert_safe_args([flag])
        assert exc.value.code == "INVALID_PARAM"


def test_assert_safe_args_rejects_freeform_flags():
    # 未在模板允许列表内的 --xxx 一律拒绝。
    with pytest.raises(AppError) as exc:
        PolicyGuard.assert_safe_args(["--model", "gemini-pro"])
    assert exc.value.code == "INVALID_PARAM"


def test_assert_safe_args_accepts_template_flags():
    # --acp 是模板允许的参数。
    PolicyGuard.assert_safe_args(["--acp"])


def test_build_argv_returns_copy():
    argv = ["--acp"]
    out = PolicyGuard().build_argv(argv)
    assert out == argv
    assert out is not argv  # 返回副本，不修改原列表


def test_assert_safe_args_handles_equals_form():
    # --yolo=true 形式也应被拦截（按 = 分割取 token）。
    with pytest.raises(AppError):
        PolicyGuard.assert_safe_args(["--yolo=true"])
