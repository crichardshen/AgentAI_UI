"""DiffService 单元测试（M2 4.3 / M2-02 后端）。

覆盖：diff 生成与自校验（verified）、kind 推断（add/modify/delete）、
二进制降级、超大文件降级、apply_unified 自校验逻辑。
"""

from __future__ import annotations

import pytest

from agent_desk.tools.diff_service import DiffService, apply_unified


@pytest.fixture
def svc() -> DiffService:
    return DiffService()


# ---- 基本生成与自校验 -----------------------------------------------------

def test_modify_diff_verified(svc: DiffService):
    old = "line1\nline2\nline3\n"
    new = "line1\nline2-modified\nline3\n"
    result = svc.build(path="a.txt", old_text=old, new_text=new)
    assert result["kind"] == "modify"
    assert result["verified"] is True
    assert result["added"] >= 1
    assert result["deleted"] >= 1
    assert result["patch"]  # 有 patch 内容


def test_add_diff_kind(svc: DiffService):
    result = svc.build(path="new.txt", old_text="", new_text="hello\n")
    assert result["kind"] == "add"
    assert result["verified"] is True
    assert result["added"] == 1
    assert result["deleted"] == 0


def test_delete_diff_kind(svc: DiffService):
    result = svc.build(path="gone.txt", old_text="bye\n", new_text="")
    assert result["kind"] == "delete"
    assert result["verified"] is True
    assert result["added"] == 0
    assert result["deleted"] == 1


def test_sha256_present(svc: DiffService):
    result = svc.build(path="a.txt", old_text="x", new_text="y")
    assert len(result["old_sha256"]) == 64
    assert len(result["new_sha256"]) == 64


# ---- apply_unified 自校验 -------------------------------------------------

def test_apply_unified_reconstructs_new_text():
    old = "a\nb\nc\n"
    new = "a\nB\nc\n"
    import difflib
    patch = "\n".join(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile="a/x", tofile="b/x", n=3, lineterm="",
    ))
    applied = apply_unified(patch, old)
    assert applied is not None
    assert applied.splitlines() == new.splitlines()


def test_apply_unified_returns_none_on_bad_hunk():
    # hunk 起始行号越界 → 返回 None。
    bad_patch = "--- a/x\n+++ b/x\n@@ -999,1 +999,1 @@\n-x\n+y\n"
    assert apply_unified(bad_patch, "only one line\n") is None


# ---- 二进制降级 -----------------------------------------------------------

def test_binary_extension_marked_binary(svc: DiffService):
    result = svc.build(path="img.png", old_text="\x00\x01", new_text="\x00\x02")
    assert result["binary"] is True
    assert result["verified"] is True  # 二进制不做行级校验
    assert result["patch"] == ""


def test_binary_by_nul_content(svc: DiffService):
    # 扩展名不在列表但内容含 NUL → 二进制。
    result = svc.build(path="data.bin", old_text="hello\x00world", new_text="hello\x00")
    assert result["binary"] is True


# ---- 超大文件降级 ---------------------------------------------------------

def test_oversize_bytes_truncated(svc: DiffService):
    # 每行 200 字符，约 6000 行 = 1.2MB，触发字节上限。
    line = "x" * 198 + "\n"
    big = line * 6000  # ~1.19MB
    result = svc.build(path="big.txt", old_text=big, new_text=big + "y\n")
    assert result["truncated"] is True
    assert result["patch"] == ""


def test_oversize_lines_truncated(svc: DiffService):
    many = "x\n" * 6000  # 6000 行 > 5000
    result = svc.build(path="many.txt", old_text=many, new_text=many)
    assert result["truncated"] is True


# ---- from_content 抽取 ----------------------------------------------------

def test_from_content_extracts_diffs():
    content = [
        {"type": "text", "text": "hi"},
        {"type": "diff", "path": "a.py", "oldText": "x", "newText": "y"},
        {"type": "raw", "raw": {}},
    ]
    diffs = DiffService.from_content(content)
    assert len(diffs) == 1
    assert diffs[0]["path"] == "a.py"


def test_from_content_ignores_non_list():
    assert DiffService.from_content(None) == []
    assert DiffService.from_content("not a list") == []
