"""E2E 核心场景（AC-M1-14 的 10 个场景，M1 7.2）。

以真实子进程 + HTTP 覆盖：冷启动健康检查、新建合法会话、单轮对话、流式时延、
停止、断线增量重连、刷新历史、后端重启恢复、未授权访问、异常退出与未知事件。
"""

from __future__ import annotations

import time

import httpx

from tests.e2e._e2e_helpers import (
    live_server,
    register_and_open,
    sse_events,
    wait_assistant,
    wait_status,
)


def _ws(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ws


# TC-M1-001：冷启动与健康检查
def test_cold_start_health_and_banner(tmp_path):
    with live_server(tmp_path) as srv:
        assert srv.cold_start is not None and srv.cold_start < 30
        with srv.client() as c:
            r = c.get("/api/health")
            assert r.status_code == 200
            assert r.json()["status"] == "ok"
        banner = srv.banner()
        assert "安全声明" in banner
        assert "带令牌" in banner
        assert "数据目录" in banner


# TC-M1-006：新建合法会话（10 个目录）
def test_create_ten_legal_sessions(tmp_path):
    with live_server(tmp_path) as srv, srv.client() as c:
        for i in range(10):
            ws = tmp_path / f"ws{i}"
            ws.mkdir(exist_ok=True)
            sid = register_and_open(c, ws)
            assert c.get(f"/api/sessions/{sid}").json()["cwd"] == str(ws.resolve())


# TC-M1-009：单轮对话
def test_single_turn_streams_full_text(tmp_path):
    with live_server(tmp_path, "--scenario", "normal") as srv, srv.client() as c:
        sid = register_and_open(c, _ws(tmp_path))
        turn = c.post(f"/api/sessions/{sid}/turns", json={"prompt": "hello"}).json()
        assert turn["status"] == "running"
        content = wait_assistant(c, sid)
        assert "[0]" in content
        assert wait_status(c, sid, "idle")["status"] == "idle"
        # 事件序列完整性（重放）
        types = []
        for typ, _data in sse_events(c, f"/api/sessions/{sid}/stream",
                                     headers={"Last-Event-ID": "0"}, stop_type="turn.end"):
            types.append(typ)
        assert types[0] != "snapshot"
        assert "turn.start" in types and "turn.end" in types
        assert "message.delta" in types


# TC-M1-013：流式渲染时延（服务端事件 ts → 客户端接收）
def test_stream_latency_p95_under_100ms(tmp_path):
    with live_server(tmp_path, "--scenario", "burst", "--chunk-size", "2",
                     "--total-chunks", "150", "--delay-ms", "8") as srv, srv.client() as c:
        sid = register_and_open(c, _ws(tmp_path))
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "burst"})
        t0 = time.time()
        lats: list[float] = []
        for typ, data in sse_events(c, f"/api/sessions/{sid}/stream",
                                    headers={"Last-Event-ID": "0"}, stop_type="turn.end"):
            if typ == "message.delta" and data["ts"] > t0:
                lats.append((time.time() - data["ts"]) * 1000)
        assert len(lats) >= 10, f"采样不足: {len(lats)}"
        ordered = sorted(lats)
        p95 = ordered[max(0, int(len(ordered) * 0.95) - 1)]
        print(f"[perf] 流式时延 samples={len(lats)} p95={p95:.1f}ms max={ordered[-1]:.1f}ms")
        assert p95 < 100.0, f"p95={p95:.1f}ms 超阈值"


# TC-M1-014：停止（强杀）
def test_stop_within_three_seconds(tmp_path):
    with live_server(tmp_path, "--scenario", "never_end", "--delay-ms", "200") as srv, \
            srv.client() as c:
        sid = register_and_open(c, _ws(tmp_path))
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"})
        wait_status(c, sid, {"running", "cancelling"})
        start = time.time()
        r = c.post(f"/api/sessions/{sid}/stop")
        assert r.status_code == 200 and r.json()["stopped"] is True
        wait_status(c, sid, "interrupted", timeout=3.0)
        assert time.time() - start < 3.0


# TC-M1-017：断线增量重连（Last-Event-ID）20/20
def test_reconnect_incremental_contiguous(tmp_path):
    with live_server(tmp_path, "--scenario", "burst", "--chunk-size", "2",
                     "--total-chunks", "40", "--delay-ms", "5") as srv, srv.client() as c:
        sid = register_and_open(c, _ws(tmp_path))
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"})
        wait_status(c, sid, "idle")
        for _ in range(20):
            seen: list[int] = []
            types: list[str] = []
            for typ, data in sse_events(c, f"/api/sessions/{sid}/stream",
                                        headers={"Last-Event-ID": "0"}, stop_type="turn.end"):
                types.append(typ)
                seen.append(data["seq"])
            assert "snapshot" not in types  # 缺口小于阈值 → 走增量补发
            # 序号严格递增且连续（无丢无重）。
            assert seen == sorted(seen)
            assert seen == list(range(seen[0], seen[0] + len(seen)))


# TC-M1-020：刷新恢复历史（无重复气泡）
def test_refresh_history_without_duplicates(tmp_path):
    with live_server(tmp_path, "--scenario", "normal") as srv, srv.client() as c:
        sid = register_and_open(c, _ws(tmp_path))
        for i in range(5):
            c.post(f"/api/sessions/{sid}/turns", json={"prompt": f"第 {i} 轮"})
            wait_assistant(c, sid)
            wait_status(c, sid, "idle")
        items = c.get(f"/api/sessions/{sid}/messages").json()["items"]
        user_msgs = [m for m in items if m["role"] == "user"]
        assistant_msgs = [m for m in items if m["role"] == "assistant"]
        assert len(user_msgs) == 5
        assert len(assistant_msgs) == 5
        # 消息 id 唯一，无重复。
        ids = [m["id"] for m in items]
        assert len(ids) == len(set(ids))


# TC-M1-022：后端重启恢复（不自动重发）
def test_backend_restart_marks_interrupted(tmp_path):
    data = tmp_path / "data"
    with live_server(tmp_path, "--scenario", "never_end", "--delay-ms", "300",
                     data_dir=data) as srv:
        with srv.client() as c:
            sid = register_and_open(c, _ws(tmp_path))
            c.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"})
            wait_status(c, sid, {"running", "cancelling"})
        srv.stop()  # 强杀后端

    with live_server(tmp_path, data_dir=data) as srv2, srv2.client() as c2:
        detail = wait_status(c2, sid, "interrupted", timeout=20)
        assert detail["status"] == "interrupted"
        # 不自动重发：仅原始一条用户消息，无新增助手消息。
        items = c2.get(f"/api/sessions/{sid}/messages").json()["items"]
        assert len([m for m in items if m["role"] == "user"]) == 1
        assert len([m for m in items if m["role"] == "assistant"]) == 0


# TC-M1-026：未授权访问
def test_unauthorized_access_401(tmp_path):
    with live_server(tmp_path) as srv:
        with srv.client() as c:
            assert c.get("/api/sessions").status_code == 200
        with httpx.Client(base_url=srv.base, timeout=10) as anon:
            assert anon.get("/api/sessions").status_code == 401
            assert anon.get("/api/diagnostics").status_code == 401
        with httpx.Client(base_url=srv.base,
                          headers={"X-Agent-Desk-Token": "wrong"}, timeout=10) as bad:
            assert bad.get("/api/sessions").status_code == 401


# TC-M1-032：异常退出与未知事件
def test_abnormal_exit_and_unknown_event(tmp_path):
    # 未知 session/update → 落库 unknown，流不中断，Turn 正常完成。
    with live_server(tmp_path, "--scenario", "unknown") as srv, srv.client() as c:
        sid = register_and_open(c, _ws(tmp_path))
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"})
        assert "仍继续" in wait_assistant(c, sid)
        assert wait_status(c, sid, "idle")["status"] == "idle"
        types = []
        for typ, _data in sse_events(c, f"/api/sessions/{sid}/stream",
                                     headers={"Last-Event-ID": "0"}, stop_type="turn.end"):
            types.append(typ)
        assert "unknown" in types

    # 中途退出 → interrupted + error(RUNTIME_EXITED)。
    with live_server(tmp_path / "exit", "--scenario", "exit_mid_turn") as srv2, \
            srv2.client() as c2:
        ws2 = srv2.data_dir.parent / "ws_exit"
        ws2.mkdir(parents=True, exist_ok=True)
        sid = register_and_open(c2, ws2)
        c2.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"})
        assert wait_status(c2, sid, "interrupted", timeout=20)["status"] == "interrupted"
        codes = []
        for typ, data in sse_events(c2, f"/api/sessions/{sid}/stream",
                                    headers={"Last-Event-ID": "0"}, stop_code="RUNTIME_EXITED"):
            if typ == "error":
                codes.append(data["payload"]["code"])
        assert "RUNTIME_EXITED" in codes
