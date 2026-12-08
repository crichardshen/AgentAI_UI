"""M3 导出/导入集成测试（4.6，AC-M3-04）。

覆盖：md/jsonl/bundle 三种导出格式与下载头净化、bundle 结构（manifest/校验和）、
导出→导入往返一致（消息条数/顺序/角色）、导入拒绝非法包与路径穿越、鉴权与格式校验。
"""

from __future__ import annotations

import io
import json
import zipfile

from tests.integration._helpers import (
    hdrs,
    make_workspace,
    messages,
    new_session,
    running_client,
    wait_assistant,
)


def _seed_session(c, tmp_path, prompt: str = "hello export") -> str:
    sid = new_session(c, make_workspace(tmp_path))
    r = c.post(f"/api/sessions/{sid}/turns", json={"prompt": prompt}, headers=hdrs(c))
    assert r.status_code == 200, r.text
    wait_assistant(c, sid)
    return sid


# ---- 导出格式（AC-M3-04） -------------------------------------------------

def test_export_markdown_shape(tmp_path):
    with running_client(tmp_path) as c:
        sid = _seed_session(c, tmp_path, "导出 markdown 测试")
        r = c.get(f"/api/sessions/{sid}/export", params={"format": "md"}, headers=hdrs(c))
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/markdown")
        assert "filename*=UTF-8''" in r.headers["content-disposition"]
        body = r.text
        assert body.startswith("---")
        assert "## Turn 1" in body
        assert "导出 markdown 测试" in body


def test_export_jsonl_first_line_meta(tmp_path):
    with running_client(tmp_path) as c:
        sid = _seed_session(c, tmp_path)
        r = c.get(f"/api/sessions/{sid}/export", params={"format": "jsonl"}, headers=hdrs(c))
        assert r.status_code == 200, r.text
        lines = [ln for ln in r.text.splitlines() if ln.strip()]
        first = json.loads(lines[0])
        assert "meta" in first
        assert first["meta"]["id"] == sid
        # 后续为事件归档原文
        assert all("seq" in json.loads(ln) for ln in lines[1:])


def test_export_bundle_structure(tmp_path):
    with running_client(tmp_path) as c:
        sid = _seed_session(c, tmp_path)
        r = c.get(f"/api/sessions/{sid}/export", params={"format": "bundle"}, headers=hdrs(c))
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            names = set(zf.namelist())
            assert {"manifest.json", "messages.jsonl", "events.jsonl", "session.md"} <= names
            manifest = json.loads(zf.read("manifest.json"))
            assert manifest["schema_version"] == 1
            assert manifest["session"]["id"] == sid
            listed = {f["name"] for f in manifest["files"]}
            assert listed == {"messages.jsonl", "events.jsonl", "session.md"}


def test_export_unknown_format_rejected(tmp_path):
    with running_client(tmp_path) as c:
        sid = _seed_session(c, tmp_path)
        r = c.get(f"/api/sessions/{sid}/export", params={"format": "pdf"}, headers=hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "INVALID_REQUEST"


def test_export_filename_sanitized(tmp_path):
    with running_client(tmp_path) as c:
        sid = _seed_session(c, tmp_path)
        c.patch(f"/api/sessions/{sid}", json={"title": "evil/../hack\\x"},
                headers=hdrs(c))
        r = c.get(f"/api/sessions/{sid}/export", params={"format": "md"}, headers=hdrs(c))
        assert r.status_code == 200
        disposition = r.headers["content-disposition"]
        assert "/" not in disposition
        assert "\\" not in disposition


# ---- 导出 → 导入往返（AC-M3-04） ------------------------------------------

def test_bundle_export_import_roundtrip(tmp_path):
    with running_client(tmp_path) as c:
        sid = _seed_session(c, tmp_path, "往返一致 roundtrip")
        orig = messages(c, sid)
        bundle = c.get(f"/api/sessions/{sid}/export", params={"format": "bundle"},
                       headers=hdrs(c)).content
        imp = c.post("/api/import", content=bundle, headers=hdrs(c))
        assert imp.status_code == 200, imp.text
        new_sid = imp.json()["id"]
        assert new_sid != sid
        copy = messages(c, new_sid)
        assert [m["content"] for m in copy] == [m["content"] for m in orig]
        assert [m["role"] for m in copy] == [m["role"] for m in orig]
        # 原会话零改动
        assert len(messages(c, sid)) == len(orig)
        # 再导出条数一致
        again = c.get(f"/api/sessions/{new_sid}/export", params={"format": "bundle"},
                      headers=hdrs(c)).content
        with zipfile.ZipFile(io.BytesIO(again)) as zf:
            n_lines = len([ln for ln in zf.read("messages.jsonl").decode().splitlines()
                           if ln.strip()])
        assert n_lines == len(orig)


# ---- 导入校验与鉴权（AC-M3-04） -------------------------------------------

def test_import_rejects_garbage(tmp_path):
    with running_client(tmp_path) as c:
        r = c.post("/api/import", content=b"not-a-zip", headers=hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "IMPORT_SCHEMA_MISMATCH"


def test_import_rejects_path_traversal(tmp_path):
    with running_client(tmp_path) as c:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../evil.txt", "x")
            zf.writestr("manifest.json", json.dumps(
                {"schema_version": 1, "app_version": "0", "session": {}, "files": []}))
        r = c.post("/api/import", content=buf.getvalue(), headers=hdrs(c))
        assert r.status_code == 400
        assert r.json()["code"] == "IMPORT_SCHEMA_MISMATCH"


def test_import_requires_token(tmp_path):
    with running_client(tmp_path) as c:
        assert c.post("/api/import", content=b"x").status_code == 401


def test_export_requires_token(tmp_path):
    with running_client(tmp_path) as c:
        sid = new_session(c, make_workspace(tmp_path))
        assert c.get(f"/api/sessions/{sid}/export", params={"format": "md"}).status_code == 401
