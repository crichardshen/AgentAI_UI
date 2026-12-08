"""会话状态机（M1 4.5，最终表 M1/M2 共用）。

M1 产生除 ``waiting_approval`` 外的七种状态；``waiting_approval`` 相关迁移在
``M2_WAITING_APPROVAL_ENABLED = False`` 时一律判非法（M2 启用后置 True 即可）。
"""

from __future__ import annotations

from enum import Enum


class State(str, Enum):
    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    CANCELLING = "cancelling"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    CLOSED = "closed"


# M2 启用 waiting_approval 的迁移（M2 4.7）。
M2_WAITING_APPROVAL_ENABLED = True


# M1 合法迁移（M1 4.5 表）。
_M1_EDGES: set[tuple[State, State]] = {
    (State.IDLE, State.STARTING),
    (State.IDLE, State.RUNNING),
    (State.STARTING, State.RUNNING),
    (State.STARTING, State.FAILED),
    (State.RUNNING, State.IDLE),
    (State.RUNNING, State.CANCELLING),
    (State.RUNNING, State.INTERRUPTED),
    (State.RUNNING, State.FAILED),
    (State.CANCELLING, State.IDLE),
    (State.CANCELLING, State.INTERRUPTED),
    (State.INTERRUPTED, State.STARTING),
    (State.FAILED, State.STARTING),
}

# M2 启用：waiting_approval 相关迁移。
_M2_EDGES: set[tuple[State, State]] = {
    (State.RUNNING, State.WAITING_APPROVAL),
    (State.WAITING_APPROVAL, State.RUNNING),
    (State.WAITING_APPROVAL, State.CANCELLING),
    (State.WAITING_APPROVAL, State.INTERRUPTED),
    (State.WAITING_APPROVAL, State.FAILED),
}


def _build_allowed() -> dict[State, set[State]]:
    allowed: dict[State, set[State]] = {s: set() for s in State}
    edges = set(_M1_EDGES)
    if M2_WAITING_APPROVAL_ENABLED:
        edges |= _M2_EDGES
    for src, dst in edges:
        allowed[src].add(dst)
    # *→closed（closed 自身除外）。
    for s in State:
        if s is not State.CLOSED:
            allowed[s].add(State.CLOSED)
    return allowed


ALLOWED: dict[State, set[State]] = _build_allowed()


class InvalidTransition(Exception):
    def __init__(self, src: str, dst: str) -> None:
        self.src = src
        self.dst = dst
        super().__init__(f"非法状态迁移: {src} → {dst}")


def can_transition(src: State | str, dst: State | str) -> bool:
    try:
        s = State(src) if not isinstance(src, State) else src
        d = State(dst) if not isinstance(dst, State) else dst
    except ValueError:
        return False
    return d in ALLOWED.get(s, set())


def assert_transition(src: State | str, dst: State | str) -> None:
    if not can_transition(src, dst):
        raise InvalidTransition(str(src), str(dst))
