"""M2 模式切换与能力面集成测试（4.5 / 4.9 / AC-M2-09~12）。

覆盖：/capabilities 能力面、模式切换越权拒绝、approval_mode 创建校验、
只读文件 API 路径白名单与 1MB 限制。
"""

from __future__ import annotations

from tests.integration._helpers import (
    hdrs,
    make_workspace,
    new_session,
    running_client,
)

# ---- /capabilities 能力面 -------------------------------------------------

def test_capabilities_returns_allowed_modes(tmp_path):
    with running_client(tmp_path) as c:
        body = c.get("/api/capabilities", headers=hdrs(c)).json()
        assert "allowed_modes" in body
        assert body["yolo_available"] is False
        assert "default" in body["allowed_modes"]
        assert "yolo" not in body["allowed_modes"]


def test_capabilities_requires_token(tmp_path):
    with running_client(tmp_path) as c:
        assert c.get("/api/capabilities").status_code == 401


# ---- approval_mode 创建校验 ------------------------------------------------

def test_create_session_rejects_unknown_approval_mode(tmp_path):
    """创建会话时 approval_mode 必须在白名单内（M2-11 修复）。"""
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        c.post("/api/projects", json={"path": str(ws), "trusted": True}, headers=hdrs(c))
        r = c.post("/api/sessions",
                   json={"cwd": str(ws), "approval_mode": "yolo"},
                   headers=hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "MODE_NOT_ALLOWED"


def test_create_session_accepts_valid_approval_mode(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        c.post("/api/projects", json={"path": str(ws), "trusted": True}, headers=hdrs(c))
        for mode in ("default", "auto_edit", "plan"):
            r = c.post("/api/sessions",
                       json={"cwd": str(ws), "approval_mode": mode},
                       headers=hdrs(c))
            assert r.status_code == 200, r.text
            assert r.json()["approval_mode"] == mode


# ---- 模式切换越权 ---------------------------------------------------------

def test_set_mode_rejects_unknown_mode(tmp_path):
    with running_client(tmp_path, "--scenario", "normal") as c:
        sid = new_session(c, make_workspace(tmp_path))
        r = c.post(f"/api/sessions/{sid}/mode", json={"mode": "yolo"}, headers=hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "MODE_NOT_ALLOWED"


# ---- 只读文件 API 路径白名单 -----------------------------------------------

def test_read_file_within_workspace(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        (ws / "hello.txt").write_text("hi", encoding="utf-8")
        sid = new_session(c, ws)
        r = c.get(f"/api/sessions/{sid}/files", params={"path": "hello.txt"},
                  headers=hdrs(c))
        assert r.status_code == 200
        assert r.json()["content"] == "hi"


def test_read_file_path_traversal_blocked(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        sid = new_session(c, ws)
        r = c.get(f"/api/sessions/{sid}/files",
                  params={"path": "../../etc/passwd"}, headers=hdrs(c))
        assert r.status_code in (400, 403, 404)


def test_read_file_oversize_rejected(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        big = ws / "big.txt"
        big.write_text("x" * (1024 * 1024 + 10), encoding="utf-8")
        sid = new_session(c, ws)
        r = c.get(f"/api/sessions/{sid}/files", params={"path": "big.txt"},
                  headers=hdrs(c))
        assert r.status_code == 413
        assert r.json()["code"] == "FILE_TOO_LARGE"


def test_list_directory_entries(tmp_path):
    with running_client(tmp_path) as c:
        ws = make_workspace(tmp_path)
        (ws / "a.txt").write_text("a", encoding="utf-8")
        (ws / "b.txt").write_text("b", encoding="utf-8")
        sid = new_session(c, ws)
        r = c.get(f"/api/sessions/{sid}/files", params={"path": "."}, headers=hdrs(c))
        assert r.status_code == 200
        assert r.json()["kind"] == "dir"
        assert set(r.json()["entries"]) >= {"a.txt", "b.txt"}
