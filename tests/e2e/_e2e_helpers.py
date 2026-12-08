"""E2E 场景共享工具（不参与 pytest 收集）。

以真实子进程启动 ``python -m agent_desk``，通过 HTTP 访问，验证 AC-M1-14 的端到端链路。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
FAKE = REPO / "tests" / "fake_gemini" / "fake_acp.py"
TOKEN_RE = re.compile(r"\?token=([A-Za-z0-9_\-]+)")


def fake_cmd(*extra: str) -> str:
    return " ".join([sys.executable, str(FAKE), *extra])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveServer:
    """一个在独立进程中运行的真实 agent-desk 实例。"""

    def __init__(self, proc: subprocess.Popen, base: str, port: int, data_dir: Path) -> None:
        self.proc = proc
        self.base = base
        self.port = port
        self.data_dir = data_dir
        self.token: str | None = None
        self.cold_start: float | None = None
        self.lines: list[str] = []

    @property
    def headers(self) -> dict[str, str]:
        return {"X-Agent-Desk-Token": self.token or ""}

    def client(self, **kw) -> httpx.Client:
        return httpx.Client(base_url=self.base, headers=self.headers, timeout=30, **kw)

    def banner(self) -> str:
        return "\n".join(self.lines)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass


def _reader(proc: subprocess.Popen, sink: list[str], box: dict) -> None:
    assert proc.stdout is not None
    for line in proc.stdout:
        sink.append(line.rstrip("\n"))
        if box.get("token") is None:
            match = TOKEN_RE.search(line)
            if match:
                box["token"] = match.group(1)


def _wait_health(base: str, deadline: float) -> float:
    start = time.time()
    last: Exception | None = None
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base}/api/health", timeout=2)
            if r.status_code == 200:
                return time.time() - start
        except Exception as exc:  # noqa: BLE001 - 启动期间连接失败属预期
            last = exc
        time.sleep(0.05)
    raise AssertionError(f"服务未在超时内就绪: {last}")


@contextlib.contextmanager
def live_server(tmp_path: Path, *cli_extra: str, data_dir: Path | None = None,
                port: int | None = None, env: dict | None = None,
                timeout: float = 30.0):
    """启动真实服务并等待健康检查通过；退出时强杀进程。"""
    data = data_dir or (tmp_path / "data")
    chosen = port or free_port()
    cmd = [sys.executable, "-m", "agent_desk", "--port", str(chosen),
           "--data-dir", str(data), "--cli-path", fake_cmd(*cli_extra)]
    run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}
    if env:
        run_env.update(env)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            cwd=str(REPO), env=run_env)
    base = f"http://127.0.0.1:{chosen}"
    srv = LiveServer(proc, base, chosen, data)
    box: dict = {"token": None}
    thread = threading.Thread(target=_reader, args=(proc, srv.lines, box), daemon=True)
    thread.start()
    try:
        srv.cold_start = _wait_health(base, time.time() + timeout)
        deadline = time.time() + timeout
        while box["token"] is None and time.time() < deadline and proc.poll() is None:
            time.sleep(0.02)
        srv.token = box["token"]
        assert srv.token, f"未从输出解析到令牌:\n{srv.banner()}"
        yield srv
    finally:
        srv.stop()


def sse_events(client: httpx.Client, url: str, *, headers: dict | None = None,
               stop_type: str | None = None, stop_code: str | None = None,
               max_events: int = 4000):
    """迭代 SSE 事件 (type, data)，命中 stop_type 或 stop_code 即结束。"""
    with client.stream("GET", url, headers=headers or {}) as resp:
        assert resp.status_code == 200, resp.read()
        cur: str | None = None
        count = 0
        for line in resp.iter_lines():
            if line.startswith("event: "):
                cur = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
                count += 1
                yield cur, data
                if stop_type is not None and cur == stop_type:
                    return
                if stop_code is not None and (data.get("payload") or {}).get("code") == stop_code:
                    return
                if count >= max_events:
                    return


def session_status(client: httpx.Client, sid: str) -> str:
    return client.get(f"/api/sessions/{sid}").json()["status"]


def wait_status(client: httpx.Client, sid: str, want: str | set[str], *,
                timeout: float = 20.0) -> dict:
    wanted = {want} if isinstance(want, str) else want
    deadline = time.time() + timeout
    detail: dict = {}
    while time.time() < deadline:
        detail = client.get(f"/api/sessions/{sid}").json()
        if detail["status"] in wanted:
            return detail
        time.sleep(0.05)
    raise AssertionError(f"会话未在 {timeout}s 内进入 {wanted}，当前 {detail.get('status')}")


def wait_assistant(client: httpx.Client, sid: str, *, timeout: float = 20.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        items = client.get(f"/api/sessions/{sid}/messages").json()["items"]
        text = "".join(m["content"] for m in items if m["role"] == "assistant")
        if text:
            return text
        time.sleep(0.05)
    raise AssertionError("助手消息未在超时内落库")


def register_and_open(client: httpx.Client, cwd: Path) -> str:
    client.post("/api/projects", json={"path": str(cwd), "trusted": True})
    r = client.post("/api/sessions", json={"cwd": str(cwd)})
    assert r.status_code == 200, r.text
    return r.json()["id"]
