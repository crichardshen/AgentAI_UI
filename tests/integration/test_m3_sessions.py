"""M3 会话列表/搜索/操作集成测试（4.3/4.4/4.5，AC-M3-01~03）。

覆盖：keyset 分页、置顶优先与归档隐藏、标题/路径过滤、重命名/置顶/归档、
空标题回退、全文搜索与超长查询拒绝、分叉复制历史、删除级联清理上传目录。
"""

from __future__ import annotations

import time

import pytest

from tests.integration._helpers import (
    hdrs,
    make_workspace,
    messages,
    new_session,
    running_client,
    wait_assistant,
)


def _list(c, **params) -> dict:
    r = c.get("/api/sessions", params=params, headers=hdrs(c))
    assert r.status_code == 200, r.text
    return r.json()


# ---- 列表与分页（AC-M3-01） -----------------------------------------------

def test_list_sessions_keyset_pagination(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        created = {new_session(c, ws) for _ in range(5)}
        seen: list[str] = []
        cursor = None
        for _ in range(10):
            body = _list(c, limit=2, **({"cursor": cursor} if cursor else {}))
            assert len(body["items"]) <= 2
            seen.extend(it["id"] for it in body["items"])
            cursor = body["next_cursor"]
            if not cursor:
                break
        assert len(seen) == len(set(seen)) == 5
        assert set(seen) == created


def test_list_sessions_pinned_first_and_archived_hidden(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        a, b, d = (new_session(c, ws) for _ in range(3))
        assert c.patch(f"/api/sessions/{b}", json={"pinned": True},
                       headers=hdrs(c)).status_code == 200
        assert c.patch(f"/api/sessions/{d}", json={"archived": True},
                       headers=hdrs(c)).status_code == 200
        ids = [it["id"] for it in _list(c)["items"]]
        assert ids[0] == b  # 置顶优先
        assert d not in ids  # 归档默认隐藏
        assert set(ids) == {a, b}
        archived_ids = [it["id"] for it in _list(c, archived=True)["items"]]
        assert d in archived_ids


def test_list_sessions_query_filter(tmp_path):
    with running_client(tmp_path) as c:
        alpha = new_session(c, make_workspace(tmp_path, "projalpha"))
        beta = new_session(c, make_workspace(tmp_path, "projbeta"))
        ids = [it["id"] for it in _list(c, q="alpha")["items"]]
        assert alpha in ids
        assert beta not in ids


# ---- 会话操作（AC-M3-03） -------------------------------------------------

def test_update_session_rename_pin_archive(tmp_path):
    with running_client(tmp_path) as c:
        sid = new_session(c, make_workspace(tmp_path))
        r = c.patch(f"/api/sessions/{sid}",
                    json={"title": "  我的会话\x07  ", "pinned": True},
                    headers=hdrs(c))
        assert r.status_code == 200
        body = r.json()
        assert body["title"] == "我的会话"  # 去控制字符并 strip
        assert body["pinned"] is True
        assert body["pinned_at"] is not None
        # 持久化：重新 GET 一致
        got = c.get(f"/api/sessions/{sid}", headers=hdrs(c)).json()
        assert got["title"] == "我的会话"
        assert got["pinned"] is True
        # 取消置顶
        assert c.patch(f"/api/sessions/{sid}", json={"pinned": False},
                       headers=hdrs(c)).json()["pinned"] is False


def test_update_session_empty_title_falls_back(tmp_path):
    with running_client(tmp_path) as c:
        sid = new_session(c, make_workspace(tmp_path, "fallbackws"))
        body = c.patch(f"/api/sessions/{sid}", json={"title": "   "},
                       headers=hdrs(c)).json()
        # 空标题回退为工作目录名（无消息时）
        assert body["title"] == "fallbackws"


def test_update_session_title_truncated_to_120(tmp_path):
    with running_client(tmp_path) as c:
        sid = new_session(c, make_workspace(tmp_path))
        body = c.patch(f"/api/sessions/{sid}", json={"title": "字" * 200},
                       headers=hdrs(c)).json()
        assert len(body["title"]) == 120


def test_fork_session_copies_history(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        sid = new_session(c, ws)
        r = c.post(f"/api/sessions/{sid}/turns", json={"prompt": "hello fork"},
                   headers=hdrs(c))
        assert r.status_code == 200, r.text
        wait_assistant(c, sid)
        orig = messages(c, sid)
        assert orig
        forked = c.post(f"/api/sessions/{sid}/fork", json={}, headers=hdrs(c)).json()
        assert forked["id"] != sid
        assert forked["forked_from"] == sid
        copied = messages(c, forked["id"])
        assert len(copied) == len(orig)
        assert sorted(m["content"] for m in copied) == sorted(m["content"] for m in orig)
        # 原会话零改动
        assert len(messages(c, sid)) == len(orig)


def test_delete_session_removes_uploads_and_cascades(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        sid = new_session(c, ws)
        uploads = tmp_path / "data" / "uploads" / sid
        uploads.mkdir(parents=True, exist_ok=True)
        (uploads / "a.txt").write_text("x", encoding="utf-8")
        r = c.delete(f"/api/sessions/{sid}", headers=hdrs(c))
        assert r.status_code == 200
        assert not uploads.exists()
        assert c.get(f"/api/sessions/{sid}", headers=hdrs(c)).status_code == 404


# ---- 全文搜索（AC-M3-02） -------------------------------------------------

def test_search_messages_finds_prompt(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        sid = new_session(c, ws)
        assert c.post(f"/api/sessions/{sid}/turns",
                      json={"prompt": "unicorn-zebra-42"},
                      headers=hdrs(c)).status_code == 200
        body = c.get("/api/sessions/search", params={"q": "unicorn-zebra-42"},
                     headers=hdrs(c)).json()
        assert body["mode"] in ("trigram", "like")
        hits = [it for it in body["items"] if it["session_id"] == sid]
        assert hits
        assert hits[0]["message_id"]
        assert "unicorn-zebra-42" in hits[0]["snippet"].replace("<mark>", "").replace(
            "</mark>", ""
        )


def test_search_no_hit_returns_empty(tmp_path):
    with running_client(tmp_path) as c:
        new_session(c, make_workspace(tmp_path))
        body = c.get("/api/sessions/search", params={"q": "nonexistent-token-xyz"},
                     headers=hdrs(c)).json()
        assert body["items"] == []


def test_search_query_too_long_rejected(tmp_path):
    with running_client(tmp_path) as c:
        r = c.get("/api/sessions/search", params={"q": "a" * 201}, headers=hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "SEARCH_QUERY_INVALID"


def test_search_requires_token(tmp_path):
    with running_client(tmp_path) as c:
        assert c.get("/api/sessions/search", params={"q": "x"}).status_code == 401


@pytest.mark.parametrize("bad", ["%%%", '"unclosed'])
def test_search_operators_literal(tmp_path, bad):
    """FTS5 运算符被当字面量处理，不返回 500（4.4 安全）。"""
    with running_client(tmp_path) as c:
        r = c.get("/api/sessions/search", params={"q": bad}, headers=hdrs(c))
        assert r.status_code == 200


# ---- 会话统计（AC-M3-03 删除确认） ----------------------------------------

def test_session_stats_reports_counts_and_bytes(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        sid = new_session(c, ws)
        assert c.post(f"/api/sessions/{sid}/turns", json={"prompt": "stats hello"},
                      headers=hdrs(c)).status_code == 200
        wait_assistant(c, sid)
        # 事件面为批写落库，轮询等待工具事件可见（最多 5s）。
        body = c.get(f"/api/sessions/{sid}/stats", headers=hdrs(c)).json()
        deadline = time.time() + 5
        while body["tool_count"] != 1 and time.time() < deadline:
            time.sleep(0.05)
            body = c.get(f"/api/sessions/{sid}/stats", headers=hdrs(c)).json()
        assert set(body) == {"message_count", "tool_count", "attachment_count", "bytes"}
        assert body["message_count"] >= 2   # 用户 + 助手
        assert body["tool_count"] == 1      # normal 场景一次 read_file 调用
        assert body["attachment_count"] == 0
        assert body["bytes"] >= 0


def test_session_stats_unknown_session_404(tmp_path):
    with running_client(tmp_path) as c:
        r = c.get("/api/sessions/s_missing/stats", headers=hdrs(c))
        assert r.status_code == 404


def test_session_stats_requires_token(tmp_path):
    with running_client(tmp_path) as c:
        sid = new_session(c, make_workspace(tmp_path))
        assert c.get(f"/api/sessions/{sid}/stats").status_code == 401
