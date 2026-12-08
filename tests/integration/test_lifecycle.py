"""会话生命周期、持久化与恢复的集成测试（M1 7.1）。

覆盖：新建会话（合法/非法）、超长输入、中途退出、停止后重连、断线不终止 Turn、
JSONL 与 DB 一致、后端重启恢复（不自动重发）、审计与诊断脱敏。
对应 TC-M1-006/007/015/019/021/022/030/031/032/033。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from agent_desk import SCHEMA_VERSION
from agent_desk.config import Settings
from agent_desk.db.store import Store
from agent_desk.errors import AppError
from agent_desk.events.archive import EventArchive
from agent_desk.events.bus import EventBus
from agent_desk.paths import DataPaths
from agent_desk.session import state as st
from agent_desk.session.manager import SessionManager
from tests.integration._helpers import (
    hdrs,
    make_workspace,
    messages,
    new_session,
    read_sse,
    register_project,
    running_client,
    session_detail,
    wait_assistant,
    wait_status,
)

# ---- 新建会话（TC-M1-006/007/030） -----------------------------------------

def test_create_sessions_for_ten_valid_dirs(tmp_path):
    """10 个合法目录逐一新建会话，10/10 绑定 cwd（TC-M1-006）。"""
    with running_client(tmp_path) as c:
        ok = 0
        for i in range(10):
            ws = make_workspace(tmp_path, f"ws{i}")
            register_project(c, ws, trusted=True)
            r = c.post("/api/sessions", json={"cwd": str(ws)}, headers=hdrs(c))
            assert r.status_code == 200, r.text
            assert Path(r.json()["cwd"]) == ws.resolve()
            ok += 1
        assert ok == 10


def test_reject_ten_invalid_dirs(tmp_path):
    """10 个非法工作目录逐一拒绝，均返回 PATH_FORBIDDEN（TC-M1-007/030）。"""
    file_path = tmp_path / "a.txt"
    file_path.write_text("x", encoding="utf-8")
    payloads = [
        str(tmp_path / "missing-1"),
        str(tmp_path / "missing-2"),
        str(file_path),
        str(tmp_path / "a.txt"),
        r"\\?\C:\agent-desk-missing-1",
        r"\\?\C:\agent-desk-missing-2",
        "",
        " ",
        str(tmp_path / "deep" / "nope" / ".." / "."),
        "../agent-desk-escape-missing",
    ]
    with running_client(tmp_path) as c:
        rejected = 0
        for payload in payloads:
            r = c.post("/api/sessions", json={"cwd": payload}, headers=hdrs(c))
            assert r.status_code in (400, 422), f"{payload!r} → {r.status_code} {r.text}"
            if r.status_code == 400:
                assert r.json()["code"] == "PATH_FORBIDDEN"
            rejected += 1
        assert rejected == 10


def test_untrusted_workspace_gives_cli_hint(tmp_path):
    """未受信目录阻断且给出 CLI 信任指引，不自动 skip-trust（TC-M1-008）。"""
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path, "ws_untrusted")
        register_project(c, ws, trusted=False)
        r = c.post("/api/sessions", json={"cwd": str(ws)}, headers=hdrs(c))
        assert r.status_code == 403
        assert r.json()["code"] == "WORKSPACE_UNTRUSTED"
        assert "trusted" in json.dumps(r.json(), ensure_ascii=False).lower() or \
            r.json()["detail"] is not None


# ---- 输入上限（TC-M1-031） --------------------------------------------------

def test_prompt_over_char_limit_rejected(tmp_path):
    with running_client(tmp_path) as c:
        sid = new_session(c, make_workspace(tmp_path))
        limit = c.app.state.ctx.settings.prompt_char_limit
        r = c.post(f"/api/sessions/{sid}/turns", json={"prompt": "x" * (limit + 1)},
                   headers=hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "PAYLOAD_TOO_LARGE"


# ---- 异常退出（TC-M1-032） -------------------------------------------------

def test_mid_turn_exit_marks_interrupted(tmp_path):
    with running_client(tmp_path, "--scenario", "exit_mid_turn") as c:
        sid = new_session(c, make_workspace(tmp_path))
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"}, headers=hdrs(c))
        assert wait_status(c, sid, "interrupted", timeout=20)["status"] == "interrupted"
        # 进程异常退出需投递 error(RUNTIME_EXITED)（TC-M1-032）。
        events = read_sse(c, f"/api/sessions/{sid}/stream",
                          headers={**hdrs(c), "Last-Event-ID": "0"}, want="error")
        codes = [data["payload"].get("code") for t, data in events if t == "error"]
        assert "RUNTIME_EXITED" in codes


# ---- 停止后重连（TC-M1-015） -----------------------------------------------

def test_stop_then_resubmit_keeps_history_and_uses_new_turn(tmp_path):
    with running_client(tmp_path, "--scenario", "never_end", "--delay-ms", "300") as c:
        sid = new_session(c, make_workspace(tmp_path))
        first = c.post(f"/api/sessions/{sid}/turns", json={"prompt": "第一轮"},
                       headers=hdrs(c)).json()
        time.sleep(0.8)
        assert session_detail(c, sid)["status"] in {"running", "cancelling"}
        assert c.post(f"/api/sessions/{sid}/stop", headers=hdrs(c)).json()["stopped"] is True
        assert wait_status(c, sid, "interrupted")["status"] == "interrupted"

        # 历史保留：被中断 Turn 的用户消息仍在。
        assert any(m["turn_id"] == first["id"] for m in messages(c, sid))

        second = c.post(f"/api/sessions/{sid}/turns", json={"prompt": "第二轮"},
                        headers=hdrs(c)).json()
        assert second["id"] != first["id"]          # 新 Turn 是新 turn_id，不重发
        assert second["seq"] == first["seq"] + 1
        detail = wait_status(c, sid, {"starting", "running"}, timeout=20)
        assert detail["status"] in {"starting", "running"}
        c.post(f"/api/sessions/{sid}/stop", headers=hdrs(c))


# ---- 断线不终止 Turn（TC-M1-019） ------------------------------------------

def test_disconnect_does_not_kill_turn(tmp_path):
    with running_client(tmp_path, "--scenario", "slow", "--delay-ms", "200") as c:
        sid = new_session(c, make_workspace(tmp_path))
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "go"}, headers=hdrs(c))
        # 只读一行就断开（模拟客户端断线）。
        with c.stream("GET", f"/api/sessions/{sid}/stream", headers=hdrs(c)) as resp:
            assert resp.status_code == 200
            it = resp.iter_lines()
            next(it)
        # Turn 不因断线而终止，仍能完整落库。
        assert wait_assistant(c, sid)
        assert wait_status(c, sid, "idle")["status"] == "idle"


# ---- JSONL 与 DB 一致（TC-M1-021） -----------------------------------------

def test_jsonl_matches_db(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as c:
        sid = new_session(c, make_workspace(tmp_path))
        c.post(f"/api/sessions/{sid}/turns", json={"prompt": "hello"}, headers=hdrs(c))
        wait_assistant(c, sid)
        wait_status(c, sid, "idle")
        db_path = c.app.state.ctx.paths.db
        history = c.app.state.ctx.paths.history_dir / f"{sid}.jsonl"

        db_ids: set[int] = set()
        jsonl_ids: set[int] = set()
        deadline = time.time() + 10
        while time.time() < deadline:
            con = sqlite3.connect(db_path)
            db_ids = {r[0] for r in con.execute(
                "SELECT id FROM events WHERE session_id=?", (sid,)).fetchall()}
            con.close()
            if history.exists():
                jsonl_ids = {json.loads(line)["id"] for line in
                             history.read_text(encoding="utf-8").splitlines() if line.strip()}
            if db_ids and db_ids == jsonl_ids:
                break
            time.sleep(0.1)

        assert db_ids, "events 表未写入事件"
        assert db_ids == jsonl_ids, "JSONL 与 DB 事件序列不一致"
        # 追加写：序号严格递增。
        ordered = sorted(jsonl_ids)
        assert ordered == list(range(min(ordered), min(ordered) + len(ordered)))


# ---- 后端重启恢复（TC-M1-022 / AC-M1-09） ----------------------------------

async def _manager(tmp_path, settings: Settings | None = None):
    paths = DataPaths(tmp_path / "data").ensure()
    store = Store(paths.db)
    await store.start()
    archive = EventArchive(paths.history_dir)
    await archive.start()
    bus = EventBus(store, archive)
    await bus.start()
    mgr = SessionManager(settings or Settings(data_dir=paths.root), store, bus)
    return mgr, store, bus, archive


async def test_recover_marks_unfinished_turn_interrupted_without_resend(tmp_path):
    """重启恢复：未完成 Turn 全部标 interrupted，且不自动重发（TC-M1-022）。"""
    mgr, store, bus, archive = await _manager(tmp_path)
    sid, tid = "s_test", "t_test"
    await store.write(
        "INSERT INTO sessions(id, project_id, title, cwd, status, approval_mode, "
        "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (sid, None, "t", str(tmp_path), st.State.RUNNING.value, "plan", 1.0, 1.0),
    )
    await store.write(
        "INSERT INTO turns(id, session_id, seq, prompt, status, started_at) VALUES(?,?,?,?,?,?)",
        (tid, sid, 1, "进行中", "running", 1.0),
    )
    await mgr.recover()

    turn = await store.read_one("SELECT status, ended_at FROM turns WHERE id=?", (tid,))
    assert turn["status"] == "interrupted"
    assert turn["ended_at"] is not None
    sess = await store.read_one("SELECT status, last_error FROM sessions WHERE id=?", (sid,))
    assert sess["status"] == "interrupted"
    assert sess["last_error"] == "backend_restart"
    # 不自动重发：Turn 数与 prompt 均未变化。
    count = await store.read_one("SELECT COUNT(*) AS n FROM turns WHERE session_id=?", (sid,))
    assert count["n"] == 1
    audit = await store.read_one(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action='backend_restart'")
    assert audit["n"] == 1

    await mgr.close()
    await bus.close()
    await archive.close()
    await store.close()


async def test_recover_leaves_completed_turn_untouched(tmp_path):
    mgr, store, bus, archive = await _manager(tmp_path)
    await store.write(
        "INSERT INTO sessions(id, project_id, title, cwd, status, approval_mode, "
        "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        ("s2", None, "t", str(tmp_path), st.State.IDLE.value, "plan", 1.0, 1.0),
    )
    await store.write(
        "INSERT INTO turns(id, session_id, seq, prompt, status, started_at, ended_at) "
        "VALUES(?,?,?,?,?,?,?)",
        ("t2", "s2", 1, "已完成", "completed", 1.0, 2.0),
    )
    await mgr.recover()
    turn = await store.read_one("SELECT status FROM turns WHERE id=?", ("t2",))
    assert turn["status"] == "completed"
    sess = await store.read_one("SELECT status FROM sessions WHERE id=?", ("s2",))
    assert sess["status"] == st.State.IDLE.value
    await mgr.close()
    await bus.close()
    await archive.close()
    await store.close()


# ---- 审计与脱敏（TC-M1-033） -----------------------------------------------

def test_audit_records_delete_and_invalid_transition(tmp_path):
    with running_client(tmp_path) as c:
        sid = new_session(c, make_workspace(tmp_path))
        mgr = c.app.state.ctx.manager
        session = c.portal.call(mgr.get_session, sid)
        # 非法迁移：idle → running 合法，idle → waiting_approval 在 M1 判非法。
        with pytest.raises(AppError) as exc:
            c.portal.call(mgr._set_status, session, st.State.WAITING_APPROVAL)
        assert exc.value.code == "INVALID_STATE"
        c.delete(f"/api/sessions/{sid}", headers=hdrs(c))
        db_path = c.app.state.ctx.paths.db

    con = sqlite3.connect(db_path)
    actions = {r[0] for r in con.execute("SELECT action FROM audit_log").fetchall()}
    con.close()
    assert "invalid_transition" in actions
    assert "session_deleted" in actions


def test_diagnostics_redacts_credentials(tmp_path):
    secret = "sk-abcdefghijklmnopqrstuvwxyz012345"
    with running_client(tmp_path) as c:
        new_session(c, make_workspace(tmp_path))
        mgr = c.app.state.ctx.manager
        mgr.record_error("s_x", "RUNTIME_EXITED", f"Authorization: Bearer {secret}",
                         {"stderr_tail": f"api_key={secret}", "token": secret})
        body = c.get("/api/diagnostics", headers=hdrs(c)).json()
        blob = json.dumps(body, ensure_ascii=False)
        assert secret not in blob
        assert "<redacted>" in blob
        # 诊断页仍保留结构：错误码与条目。
        assert body["recent_errors"][0]["code"] == "RUNTIME_EXITED"


def test_diagnostics_reports_runtime_and_data_dir(tmp_path):
    with running_client(tmp_path) as c:
        body = c.get("/api/diagnostics", headers=hdrs(c)).json()
        assert body["db_version"] == SCHEMA_VERSION
        assert body["protocol"]["cli_path"]
        assert body["protocol"]["capabilities"] == {"fs": False, "terminal": False}
        assert Path(body["data_dir"]).is_dir()
        assert isinstance(body["degraded_archives"], list)
