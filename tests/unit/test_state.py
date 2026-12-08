"""状态机单元测试（M1 4.5）。"""

from __future__ import annotations

import pytest

from agent_desk.session.state import (
    ALLOWED,
    InvalidTransition,
    State,
    assert_transition,
    can_transition,
)


def test_m1_valid_transitions():
    assert can_transition(State.IDLE, State.STARTING)
    assert can_transition(State.IDLE, State.RUNNING)  # Runtime 已就绪
    assert can_transition(State.STARTING, State.RUNNING)
    assert can_transition(State.RUNNING, State.CANCELLING)
    assert can_transition(State.CANCELLING, State.INTERRUPTED)
    assert can_transition(State.INTERRUPTED, State.STARTING)


@pytest.mark.parametrize("src,dst", [
    (State.RUNNING, State.STARTING),  # 不允许直接回 starting
    (State.CANCELLING, State.RUNNING),
    (State.IDLE, State.CANCELLING),
    (State.CLOSED, State.IDLE),       # closed→* 一律拒绝
])
def test_m1_invalid_transitions(src, dst):
    assert not can_transition(src, dst)
    with pytest.raises(InvalidTransition):
        assert_transition(src, dst)


def test_waiting_approval_enabled_in_m2():
    # M2 启用 waiting_approval 相关迁移（4.7）。
    assert State.WAITING_APPROVAL in ALLOWED[State.RUNNING]
    assert can_transition(State.RUNNING, State.WAITING_APPROVAL)
    assert can_transition(State.WAITING_APPROVAL, State.RUNNING)
    assert can_transition(State.WAITING_APPROVAL, State.CANCELLING)
    # idle 仍不能直接进入 waiting_approval。
    assert not can_transition(State.IDLE, State.WAITING_APPROVAL)


def test_closed_from_any_state():
    for state in State:
        if state is State.CLOSED:
            continue
        assert can_transition(state, State.CLOSED)
