"""性能与规模采样（M1 7.1）。

覆盖 TC-M1-001 冷启动、TC-M1-010 50 轮无丢无重、TC-M1-014 停止 10/10、
TC-M1-023 5 会话并发、TC-M1-024 1 万事件写入、TC-M1-025 2 万事件回放。
所有用例把实测样本打印到 stdout，供《M1-测试报告》引用。
"""

from __future__ import annotations

import asyncio
import json
import time

from agent_desk.config import Settings
from agent_desk.db.store import Store
from agent_desk.events.archive import EventArchive
from agent_desk.events.bus import EventBus
from agent_desk.paths import DataPaths
from agent_desk.session.manager import SessionManager
from tests.e2e._e2e_helpers import live_server
from tests.integration._helpers import (
    hdrs,
    make_workspace,
    messages,
    new_session,
    running_client,
    wait_status,
)

_INSERT_EVENT = (
    "INSERT INTO events(id, session_id, turn_id, type, payload_json, ts) "
    "VALUES(?,?,?,?,?,?)"
)


def _p95(vals: list[float]) -> float:
    if not vals:
        return 0.0
    ordered = sorted(vals)
    idx = min(len(ordered) - 1, max(0, round(0.95 * (len(ordered) - 1))))
    return ordered[idx]


def _wait_turn_assistant(c, sid: str, turn_id: str, *, timeout: float = 20.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for m in messages(c, sid):
            if m["role"] == "assistant" and m["turn_id"] == turn_id and m["content"]:
                return m["content"]
        time.sleep(0.03)
    raise AssertionError(f"turn {turn_id} 的助手消息未落库")


# TC-M1-001：冷启动 5 次采样
def test_cold_start_five_times_p95(tmp_path):
    samples: list[float] = []
    for i in range(5):
        run = tmp_path / f"run{i}"
        run.mkdir(exist_ok=True)
        with live_server(run) as srv:
            assert srv.cold_start is not None
            with srv.client() as c:
                assert c.get("/api/health").status_code == 200
            samples.append(srv.cold_start)
    p95 = _p95(samples)
    print(f"[perf] 冷启动 samples={[round(s, 3) for s in samples]} p95={p95:.3f}s")
    assert len(samples) == 5
    assert p95 < 3.0, f"冷启动 p95={p95:.3f}s 超 3s"


# TC-M1-010：连续 50 轮，事件丢失 0、重复 0
def test_fifty_turns_no_loss_no_dup(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as c:
        sid = new_session(c, make_workspace(tmp_path))
        for i in range(50):
            turn = c.post(f"/api/sessions/{sid}/turns", json={"prompt": f"第 {i} 轮"},
                          headers=hdrs(c)).json()
            _wait_turn_assistant(c, sid, turn["id"])
            wait_status(c, sid, "idle")
        items = messages(c, sid)
        assert len([m for m in items if m["role"] == "user"]) == 50
        assert len([m for m in items if m["role"] == "assistant"]) == 50

        history = c.app.state.ctx.paths.history_dir / f"{sid}.jsonl"
        ids: list[int] = []
        for _ in range(100):
            if history.exists():
                ids = [json.loads(x)["id"] for x in
                       history.read_text(encoding="utf-8").splitlines() if x.strip()]
                if len(ids) >= 200:
                    break
            time.sleep(0.05)
        assert len(ids) == len(set(ids)), "存在重复事件 id"
        assert ids == sorted(ids), "事件 id 非单调"
        assert ids == list(range(ids[0], ids[0] + len(ids))), "事件 id 不连续（存在丢失）"
        print(f"[perf] 50 轮 events={len(ids)} 丢失=0 重复=0")


# TC-M1-014：停止 10 次均在 3s 内进入 interrupted
def test_stop_ten_times_within_three_seconds(tmp_path):
    with running_client(tmp_path, "--scenario", "never_end", "--delay-ms", "300") as c:
        sid = new_session(c, make_workspace(tmp_path))
        durations: list[float] = []
        for i in range(10):
            c.post(f"/api/sessions/{sid}/turns", json={"prompt": f"s{i}"}, headers=hdrs(c))
            wait_status(c, sid, {"running", "cancelling"}, timeout=15)
            start = time.time()
            r = c.post(f"/api/sessions/{sid}/stop", headers=hdrs(c))
            assert r.json()["stopped"] is True
            wait_status(c, sid, "interrupted", timeout=3.0)
            durations.append(time.time() - start)
        p95 = _p95(durations)
        print(f"[perf] 停止 10/10 samples={[round(d, 3) for d in durations]} p95={p95:.3f}s")
        assert max(durations) < 3.0
        assert len(durations) == 10


# TC-M1-023：5 会话并发（压缩时长），串流 0
def test_five_sessions_concurrent_no_crosstalk(tmp_path):
    with running_client(tmp_path, "--scenario", "normal", "--delay-ms", "50",
                        "--total-chunks", "20") as c:
        sids: list[str] = []
        own_turns: dict[str, set[str]] = {}
        start = time.time()
        for i in range(5):
            sid = new_session(c, make_workspace(tmp_path, f"ws{i}"))
            turn = c.post(f"/api/sessions/{sid}/turns", json={"prompt": f"并发 {i}"},
                          headers=hdrs(c)).json()
            sids.append(sid)
            own_turns[sid] = {turn["id"]}
        for sid in sids:
            wait_status(c, sid, "idle", timeout=60)
            items = messages(c, sid)
            # 串流 0：会话内消息只归属自身 turn。
            assert all(m["turn_id"] in own_turns[sid] for m in items)
            assert any(m["role"] == "assistant" and m["content"] for m in items)
        elapsed = time.time() - start
        print(f"[perf] 5 会话并发 wall={elapsed:.2f}s 串流=0")


# ---- 存储层采样 ------------------------------------------------------------

async def _stack(tmp_path, session_ids: list[str]) -> tuple:
    paths = DataPaths(tmp_path / "data").ensure()
    store = Store(paths.db)
    await store.start()
    archive = EventArchive(paths.history_dir)
    await archive.start()
    bus = EventBus(store, archive)
    await bus.start()
    mgr = SessionManager(Settings(data_dir=paths.root), store, bus)
    for sid in session_ids:
        await store.write(
            "INSERT INTO sessions(id, project_id, title, cwd, status, approval_mode, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (sid, None, "bench", str(tmp_path), "idle", "plan", 1.0, 1.0),
        )
    return store, bus, archive, mgr


# TC-M1-024：1 万事件写入，p95 < 50ms，无锁等待
async def test_event_write_ten_thousand_p95(tmp_path):
    store, bus, archive, _mgr = await _stack(tmp_path, ["s_w"])
    durs: list[float] = []
    try:
        for i in range(10000):
            t = time.perf_counter()
            await bus.publish("s_w", "unknown", {"i": i})
            durs.append((time.perf_counter() - t) * 1000)
        drain_start = time.time()
        count = 0
        deadline = time.time() + 30
        while time.time() < deadline:
            row = await store.read_one(
                "SELECT COUNT(*) AS n FROM events WHERE session_id=?", ("s_w",))
            count = int(row["n"])
            if count >= 10000:
                break
            await asyncio.sleep(0.05)
        drain = time.time() - drain_start
    finally:
        await bus.close()
        await archive.close()
        await store.close()
    p95 = _p95(durs)
    print(f"[perf] 1 万事件 enqueue p95={p95:.3f}ms max={max(durs):.3f}ms "
          f"落库={count} drain={drain:.3f}s（无锁超时）")
    assert count == 10000
    assert p95 < 50.0


# TC-M1-025：2 万事件回放（快照/重放）p95 < 2s
async def test_replay_twenty_thousand_under_two_seconds(tmp_path):
    store, bus, archive, mgr = await _stack(tmp_path, ["s_r"])
    try:
        for base in range(0, 20000, 1000):
            batch = [
                (_INSERT_EVENT, (base + k + 1, "s_r", None, "message.delta",
                                 json.dumps({"text": "x"}, ensure_ascii=False), 1.0))
                for k in range(1000)
            ]
            await store.write_many(batch)

        t = time.perf_counter()
        snap = await mgr.snapshot("s_r")
        snap_ms = (time.perf_counter() - t) * 1000

        t = time.perf_counter()
        gap = await bus.replay("s_r", 0)  # 缺口 20000 > 2000 → None（走快照）
        gap_ms = (time.perf_counter() - t) * 1000

        t = time.perf_counter()
        tail = await bus.replay("s_r", 18000)  # 尾部 2000 条增量
        tail_ms = (time.perf_counter() - t) * 1000
    finally:
        await bus.close()
        await archive.close()
        await store.close()

    assert gap is None
    assert tail is not None and len(tail) == 2000
    assert snap is not None
    print(f"[perf] 2 万事件 回放 snapshot={snap_ms:.1f}ms gap_check={gap_ms:.1f}ms "
          f"tail2000={tail_ms:.1f}ms")
    assert snap_ms < 2000.0
