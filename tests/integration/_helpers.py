"""集成测试共享夹具与工具（不参与 pytest 收集）。"""

from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from agent_desk.app import create_app
from agent_desk.config import Settings
from agent_desk.paths import DataPaths

FAKE = Path(__file__).resolve().parents[1] / "fake_gemini" / "fake_acp.py"
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"


def cli_cmd(*extra: str) -> str:
    return " ".join([sys.executable, str(FAKE), *extra])


@contextmanager
def running_client(tmp_path: Path, *cli_extra: str):
    settings = Settings(port=PORT, data_dir=tmp_path / "data", cli_path=cli_cmd(*cli_extra))
    app = create_app(settings, paths=DataPaths(tmp_path / "data"))
    with TestClient(app, base_url=BASE) as client:
        yield client


def hdrs(client: TestClient) -> dict:
    return {"X-Agent-Desk-Token": client.app.state.ctx.security.token}


def register_project(client: TestClient, path: Path, *, trusted: bool = True) -> dict:
    return client.post("/api/projects", json={"path": str(path), "trusted": trusted},
                       headers=hdrs(client)).json()


def new_session(client: TestClient, cwd: Path, *, trusted: bool = True) -> str:
    register_project(client, cwd, trusted=trusted)
    r = client.post("/api/sessions", json={"cwd": str(cwd)}, headers=hdrs(client))
    assert r.status_code == 200, r.text
    return r.json()["id"]


def make_workspace(tmp_path: Path, name: str = "ws") -> Path:
    ws = tmp_path / name
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def session_status(client: TestClient, sid: str) -> str:
    return client.get(f"/api/sessions/{sid}", headers=hdrs(client)).json()["status"]


def session_detail(client: TestClient, sid: str) -> dict:
    return client.get(f"/api/sessions/{sid}", headers=hdrs(client)).json()


def wait_status(client: TestClient, sid: str, want: str | set[str], *,
                timeout: float = 20.0) -> dict:
    wanted = {want} if isinstance(want, str) else want
    deadline = time.time() + timeout
    detail: dict = {}
    while time.time() < deadline:
        detail = session_detail(client, sid)
        if detail["status"] in wanted:
            return detail
        time.sleep(0.05)
    raise AssertionError(f"会话未在 {timeout}s 内进入 {wanted}，当前 {detail.get('status')}")


def assistant_text(client: TestClient, sid: str) -> str:
    items = client.get(f"/api/sessions/{sid}/messages", headers=hdrs(client)).json()["items"]
    return "".join(m["content"] for m in items if m["role"] == "assistant")


def wait_assistant(client: TestClient, sid: str, *, timeout: float = 20.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = assistant_text(client, sid)
        if text:
            return text
        time.sleep(0.05)
    raise AssertionError("助手消息未在超时内落库")


def messages(client: TestClient, sid: str) -> list[dict]:
    return client.get(f"/api/sessions/{sid}/messages", headers=hdrs(client)).json()["items"]


def read_sse(client: TestClient, url: str, *, want: str | None = None,
             headers: dict | None = None, max_events: int = 4000) -> list[tuple[str, dict]]:
    """读取 SSE 事件（type, data）直到命中 ``want`` 或达到上限。

    若服务端先下发 snapshot（无 Last-Event-ID 时），以 Last-Event-ID=0 重连
    重放全部历史，避免错过连接前已发布的事件。
    """
    events: list[tuple[str, dict]] = []
    hdrs = dict(headers or {})

    def _consume(resp) -> bool:
        nonlocal events
        cur_type: str | None = None
        for line in resp.iter_lines():
            if line.startswith("event: "):
                cur_type = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
                events.append((cur_type, data))
                if cur_type == "snapshot" and "Last-Event-ID" not in hdrs:
                    hdrs["Last-Event-ID"] = "0"
                    return True  # 需要重连
                if len(events) >= max_events or (want is not None and cur_type == want):
                    return False
        return False

    while True:
        with client.stream("GET", url, headers=hdrs) as resp:
            assert resp.status_code == 200, resp.read()
            need_reconnect = _consume(resp)
        if not need_reconnect:
            break
    return events
