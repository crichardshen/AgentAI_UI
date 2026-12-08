"""HTTP/SSE 集成测试：以真实 ASGI 装配 + Fake CLI 覆盖 M1 主链路。

覆盖：健康检查、鉴权、Host/Origin 校验、CSP、会话与 Turn、SSE 快照与增量重放、
并发提交拒绝、停止与幂等、未受信/非法路径拒绝（对应 TC-M1-009/011/012/014/016/017/026/028/029）。
"""

from __future__ import annotations

import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_desk.app import create_app
from agent_desk.config import Settings
from agent_desk.paths import DataPaths

FAKE = Path(__file__).resolve().parents[1] / "fake_gemini" / "fake_acp.py"
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"


def _cli(*extra: str) -> str:
    return " ".join([sys.executable, str(FAKE), *extra])


@contextmanager
def running_client(tmp_path: Path, *cli_extra: str):
    settings = Settings(port=PORT, data_dir=tmp_path / "data", cli_path=_cli(*cli_extra))
    app = create_app(settings, paths=DataPaths(tmp_path / "data"))
    with TestClient(app, base_url=BASE) as client:
        yield client


def _hdrs(client: TestClient) -> dict:
    return {"X-Agent-Desk-Token": client.app.state.ctx.security.token}


def _new_session(client: TestClient, tmp_path: Path, *, trusted: bool = True) -> str:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    r = client.post("/api/projects", json={"path": str(ws), "trusted": trusted},
                    headers=_hdrs(client))
    assert r.status_code == 200, r.text
    r = client.post("/api/sessions", json={"cwd": str(ws)}, headers=_hdrs(client))
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _read_sse(client: TestClient, url: str, *, want: str, headers: dict | None = None,
              max_lines: int = 4000) -> list[str]:
    """读取 SSE 直到遇到目标事件；返回已见事件类型列表。"""
    seen: list[str] = []
    with client.stream("GET", url, headers=headers or {}) as resp:
        assert resp.status_code == 200, resp.read()
        for line in resp.iter_lines():
            if line.startswith("event: "):
                seen.append(line[len("event: "):])
                if seen[-1] == want:
                    break
            elif line.startswith(":"):
                continue
            if len(seen) > max_lines:
                break
    return seen


def _wait_assistant(client: TestClient, sid: str, timeout: float = 15.0,
                    *, turn_id: str | None = None) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        items = client.get(f"/api/sessions/{sid}/messages", headers=_hdrs(client)).json()["items"]
        for m in items:
            if (m["role"] == "assistant" and m["content"]
                    and (turn_id is None or m["turn_id"] == turn_id)):
                return m["content"]
        time.sleep(0.05)
    raise AssertionError("助手消息未在超时内落库")


def _wait_session_idle(client: TestClient, sid: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = client.get(f"/api/sessions/{sid}", headers=_hdrs(client)).json()
        if session["status"] == "idle":
            return
        time.sleep(0.05)
    raise AssertionError("会话未在超时内回到 idle")


# ---- 安全基线 --------------------------------------------------------------

def test_health_without_token(tmp_path):
    with running_client(tmp_path) as c:
        r = c.get("/api/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"


def test_api_requires_token(tmp_path):
    with running_client(tmp_path) as c:
        assert c.get("/api/sessions").status_code == 401
        assert c.get("/api/sessions", headers={"X-Agent-Desk-Token": "wrong"}).status_code == 401
        # 诊断信息含路径/错误，必须鉴权。
        assert c.get("/api/diagnostics").status_code == 401
        assert c.get("/api/runtime/status").status_code == 200  # 存活探测免令牌（4.15）


def test_host_forbidden(tmp_path):
    with running_client(tmp_path) as c:
        r = c.get("/api/health", headers={"Host": "evil.test"})
        assert r.status_code == 403
        assert r.json()["code"] == "HOST_FORBIDDEN"


def test_origin_forbidden(tmp_path):
    with running_client(tmp_path) as c:
        r = c.get("/api/health", headers={"Origin": "http://evil.test"})
        assert r.status_code == 403
        assert r.json()["code"] == "ORIGIN_FORBIDDEN"


def test_csp_header(tmp_path):
    with running_client(tmp_path) as c:
        r = c.get("/")
        assert r.status_code == 200
        assert "default-src 'self'" in r.headers["content-security-policy"]
        assert r.headers["x-frame-options"] == "DENY"


def test_token_cookie_exchange(tmp_path):
    with running_client(tmp_path) as c:
        token = c.app.state.ctx.security.token
        r = c.get(f"/?token={token}", follow_redirects=False)
        assert r.status_code == 302
        assert "agent_desk_token" in r.headers.get("set-cookie", "")


# ---- 会话 / 路径校验 -------------------------------------------------------

def test_nonexistent_dir_rejected(tmp_path):
    with running_client(tmp_path) as c:
        r = c.post("/api/sessions", json={"cwd": str(tmp_path / "nope")}, headers=_hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "PATH_FORBIDDEN"


def test_untrusted_workspace_blocked(tmp_path):
    with running_client(tmp_path) as c:
        ws = tmp_path / "ws_u"
        ws.mkdir()
        c.post("/api/projects", json={"path": str(ws), "trusted": False}, headers=_hdrs(c))
        r = c.post("/api/sessions", json={"cwd": str(ws)}, headers=_hdrs(c))
        assert r.status_code == 403
        assert r.json()["code"] == "WORKSPACE_UNTRUSTED"


# ---- 对话主链路 ------------------------------------------------------------

def test_single_turn_flow(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as c:
        sid = _new_session(c, tmp_path)
        r = c.post(f"/api/sessions/{sid}/turns", json={"prompt": "hello"}, headers=_hdrs(c))
        assert r.status_code == 200, r.text
        turn = r.json()
        assert turn["status"] == "running"
        content = _wait_assistant(c, sid)
        assert "[0]" in content
        sess = c.get(f"/api/sessions/{sid}", headers=_hdrs(c)).json()
        assert sess["status"] == "idle"


def test_session_load_replay_is_not_saved_as_new_answer(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as first:
        sid = _new_session(first, tmp_path)
        first_turn = first.post(
            f"/api/sessions/{sid}/turns", json={"prompt": "first"},
            headers=_hdrs(first),
        ).json()
        first_answer = _wait_assistant(first, sid, turn_id=first_turn["id"])
        _wait_session_idle(first, sid)
        assert "[0]" in first_answer

    stale_history = "STALE_HISTORY_SENTINEL"
    with running_client(tmp_path, "--scenario", "normal", "--load-replay-text",
                        stale_history) as resumed:
        second_turn = resumed.post(
            f"/api/sessions/{sid}/turns", json={"prompt": "second"},
            headers=_hdrs(resumed),
        ).json()
        second_answer = _wait_assistant(resumed, sid, turn_id=second_turn["id"])
        _wait_session_idle(resumed, sid)
        assert "[0]" in second_answer
        assert stale_history not in second_answer


def test_idempotent_client_request_id(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as c:
        sid = _new_session(c, tmp_path)
        body = {"prompt": "hi", "client_request_id": "req-1"}
        first = c.post(f"/api/sessions/{sid}/turns", json=body, headers=_hdrs(c)).json()
        second = c.post(f"/api/sessions/{sid}/turns", json=body, headers=_hdrs(c)).json()
        assert first["id"] == second["id"]


def test_turn_in_progress_rejected(tmp_path):
    with running_client(tmp_path, "--scenario", "never_end", "--delay-ms", "400") as c:
        sid = _new_session(c, tmp_path)
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"}, headers=_hdrs(c))
        r = c.post(f"/api/sessions/{sid}/turns", json={"prompt": "again"}, headers=_hdrs(c))
        assert r.status_code == 409
        assert r.json()["code"] == "TURN_IN_PROGRESS"


def test_stop_interrupts_and_idempotent(tmp_path):
    with running_client(tmp_path, "--scenario", "never_end", "--delay-ms", "400") as c:
        sid = _new_session(c, tmp_path)
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"}, headers=_hdrs(c))
        time.sleep(0.6)  # 让 Runtime 起来并进入 running
        r = c.post(f"/api/sessions/{sid}/stop", headers=_hdrs(c))
        assert r.status_code == 200, r.text
        assert r.json()["stopped"] is True
        assert r.json()["status"] == "interrupted"
        r2 = c.post(f"/api/sessions/{sid}/stop", headers=_hdrs(c))
        assert r2.status_code == 200
        assert r2.json()["stopped"] is False
        assert c.get(f"/api/sessions/{sid}", headers=_hdrs(c)).json()["status"] == "interrupted"


# ---- SSE 语义 --------------------------------------------------------------

def test_sse_snapshot_first(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as c:
        sid = _new_session(c, tmp_path)
        seen = _read_sse(c, f"/api/sessions/{sid}/stream", want="snapshot", headers=_hdrs(c))
        assert seen[0] == "snapshot"


def test_sse_incremental_replay(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as c:
        sid = _new_session(c, tmp_path)
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "hello"}, headers=_hdrs(c))
        _wait_assistant(c, sid)
        headers = {**_hdrs(c), "Last-Event-ID": "0"}
        seen = _read_sse(c, f"/api/sessions/{sid}/stream", want="turn.end", headers=headers)
        assert "snapshot" not in seen  # 缺口小于阈值走增量补发
        assert "turn.start" in seen
        assert "turn.end" in seen


def test_sse_snapshot_fallback_on_large_gap(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as c:
        sid = _new_session(c, tmp_path)
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "hello"}, headers=_hdrs(c))
        _wait_assistant(c, sid)
        # 伪造一个远小于现有 id 的 last_event_id（查询参数优先），模拟缺口超阈值/缓冲淘汰。
        url = f"/api/sessions/{sid}/stream?last_event_id=-999999"
        for _ in range(5):  # TC-M1-018：快照回退 5/5
            seen = _read_sse(c, url, want="snapshot", headers=_hdrs(c))
            assert seen[0] == "snapshot"


def test_delete_session(tmp_path):
    with running_client(tmp_path) as c:
        sid = _new_session(c, tmp_path)
        r = c.delete(f"/api/sessions/{sid}", headers=_hdrs(c))
        assert r.status_code == 200
        assert c.get(f"/api/sessions/{sid}", headers=_hdrs(c)).status_code == 404


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
