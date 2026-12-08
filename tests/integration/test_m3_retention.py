"""M3 数据保留期与清理集成测试（4.17，AC-M3-14）。

覆盖：设置读写与非法值拒绝、过期会话清理（含归档/上传目录级联）、retention=0 永久保留、
孤儿文件清理、pending_delete 重试。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from agent_desk.config import Settings
from agent_desk.db.store import Store
from agent_desk.events.archive import EventArchive
from agent_desk.events.bus import EventBus
from agent_desk.paths import DataPaths
from agent_desk.session.manager import SessionManager
from tests.integration._helpers import hdrs, running_client


async def _env(tmp_path):
    paths = DataPaths(tmp_path / "data").ensure()
    store = Store(paths.db)
    await store.start()
    archive = EventArchive(paths.history_dir)
    await archive.start()
    bus = EventBus(store, archive)
    await bus.start()
    mgr = SessionManager(Settings(data_dir=paths.root), store, bus, paths=paths)
    return mgr, store, bus, archive, paths


async def _teardown(mgr, bus, archive, store):
    await mgr.close()
    await bus.close()
    await archive.close()
    await store.close()


# ---- 设置读写（AC-M3-14） -------------------------------------------------

def test_settings_default_and_update(tmp_path):
    with running_client(tmp_path) as c:
        assert c.get("/api/settings", headers=hdrs(c)).json()["retention_days"] == 90
        r = c.put("/api/settings", json={"retention_days": 30}, headers=hdrs(c))
        assert r.status_code == 200, r.text
        assert r.json()["retention_days"] == 30
        assert c.get("/api/settings", headers=hdrs(c)).json()["retention_days"] == 30


def test_settings_reject_invalid_retention(tmp_path):
    with running_client(tmp_path) as c:
        r = c.put("/api/settings", json={"retention_days": 45}, headers=hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "INVALID_REQUEST"


def test_settings_requires_token(tmp_path):
    with running_client(tmp_path) as c:
        assert c.get("/api/settings").status_code == 401


# ---- 过期清理（AC-M3-14） -------------------------------------------------

async def test_cleanup_expires_old_sessions(tmp_path):
    mgr, store, bus, archive, paths = await _env(tmp_path)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        await mgr.register_project(str(ws), trusted=True)
        sid = (await mgr.create_session(cwd=str(ws))).id
        # 归档 + 上传目录
        (Path(paths.history_dir) / f"{sid}.jsonl").write_text("{}\n", encoding="utf-8")
        uploads = Path(paths.uploads_dir) / sid
        uploads.mkdir(parents=True, exist_ok=True)
        (uploads / "a.txt").write_text("x", encoding="utf-8")
        # 置为过期
        await store.write("UPDATE sessions SET updated_at=? WHERE id=?",
                          (time.time() - 200 * 86400, sid))

        counts = await mgr.cleanup_expired()
        assert counts["sessions"] == 1
        assert await store.read_one("SELECT id FROM sessions WHERE id=?", (sid,)) is None
        assert not (Path(paths.history_dir) / f"{sid}.jsonl").exists()
        assert not uploads.exists()
        audit = await store.read_one(
            "SELECT detail_json FROM audit_log WHERE action='session.cleanup'")
        assert audit is not None and json.loads(audit["detail_json"])["sessions"] == 1
    finally:
        await _teardown(mgr, bus, archive, store)


async def test_cleanup_retention_zero_keeps_sessions(tmp_path):
    mgr, store, bus, archive, _paths = await _env(tmp_path)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        await mgr.register_project(str(ws), trusted=True)
        sid = (await mgr.create_session(cwd=str(ws))).id
        await store.write(
            "INSERT INTO app_settings(key, value, updated_at) VALUES('retention_days','0',?)",
            (time.time(),),
        )
        await store.write("UPDATE sessions SET updated_at=? WHERE id=?",
                          (time.time() - 400 * 86400, sid))
        counts = await mgr.cleanup_expired()
        assert counts["sessions"] == 0
        assert await store.read_one("SELECT id FROM sessions WHERE id=?", (sid,)) is not None
    finally:
        await _teardown(mgr, bus, archive, store)


async def test_cleanup_removes_orphan_files(tmp_path):
    mgr, store, bus, archive, paths = await _env(tmp_path)
    try:
        (Path(paths.history_dir) / "s_orphan.jsonl").write_text("{}\n", encoding="utf-8")
        orphan_uploads = Path(paths.uploads_dir) / "s_orphan"
        orphan_uploads.mkdir(parents=True, exist_ok=True)
        (orphan_uploads / "x.txt").write_text("x", encoding="utf-8")

        counts = await mgr.cleanup_expired()
        assert counts["orphan_archives"] == 1
        assert counts["orphan_uploads"] == 1
        assert not (Path(paths.history_dir) / "s_orphan.jsonl").exists()
        assert not orphan_uploads.exists()
    finally:
        await _teardown(mgr, bus, archive, store)


async def test_cleanup_retries_pending_delete(tmp_path):
    mgr, store, bus, archive, paths = await _env(tmp_path)
    try:
        leftover = Path(paths.uploads_dir) / "s_left"
        leftover.mkdir(parents=True, exist_ok=True)
        (leftover / "y.txt").write_text("y", encoding="utf-8")
        await store.write(
            "INSERT INTO pending_delete(id, path, kind, attempts, last_error, created_at) "
            "VALUES(?,?,?,?,?,?)",
            ("pd_1", str(leftover), "uploads", 0, None, time.time()),
        )
        counts = await mgr.cleanup_expired()
        assert counts["pending_retried"] == 1
        assert not leftover.exists()
        assert await store.read_one("SELECT id FROM pending_delete WHERE id='pd_1'") is None
    finally:
        await _teardown(mgr, bus, archive, store)
