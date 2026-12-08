"""数据目录、单实例锁、端口顺延与路径校验单元测试（M1 4.3 / TC-M1-003~005、030）。

覆盖：锁目录与实例信息分离、重复启动识别、陈旧锁恢复、锁释放后可重入、
端口顺延、非法工作目录拒绝、realpath 归一化、越界判定。
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from agent_desk.errors import AppError
from agent_desk.paths import (
    DataPaths,
    InstanceLock,
    find_free_port,
    is_within,
    normalize_workspace,
)


def _bind(host: str = "127.0.0.1") -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, 0))
    sock.listen(1)
    return sock, sock.getsockname()[1]


# ---- 单实例锁 --------------------------------------------------------------

def test_lock_acquire_writes_instance_info(tmp_path):
    paths = DataPaths(tmp_path / "data").ensure()
    lock = InstanceLock(paths.lock_file, paths.instance_file)
    lock.acquire(port=8765, version="0.1.0")
    try:
        info = json.loads(paths.instance_file.read_text(encoding="utf-8"))
        assert info["port"] == 8765
        assert info["version"] == "0.1.0"
        assert isinstance(info["pid"], int)
        # 锁文件与实例信息分离，锁文件本身不承载信息。
        assert paths.lock_file.exists()
        assert paths.lock_file != paths.instance_file
    finally:
        lock.release()


def test_lock_reentrant_rejected_with_existing_address(tmp_path):
    paths = DataPaths(tmp_path / "data").ensure()
    first = InstanceLock(paths.lock_file, paths.instance_file)
    first.acquire(port=8765, version="0.1.0")
    try:
        second = InstanceLock(paths.lock_file, paths.instance_file)
        with pytest.raises(AppError) as exc:
            second.acquire(port=8766, version="0.1.0")
        assert exc.value.code == "INVALID_STATE"
        assert "8765" in exc.value.message  # 回显已有实例地址（TC-M1-003）
    finally:
        first.release()


def test_stale_lock_recovered(tmp_path):
    paths = DataPaths(tmp_path / "data").ensure()
    # 模拟崩溃残留：锁文件与实例信息都在，但无人持有锁。
    paths.lock_file.write_text(" ", encoding="utf-8")
    paths.instance_file.write_text(json.dumps({"pid": 999999, "port": 8700}), encoding="utf-8")
    lock = InstanceLock(paths.lock_file, paths.instance_file)
    lock.acquire(port=8765, version="0.1.0")  # 不应抛错
    try:
        info = json.loads(paths.instance_file.read_text(encoding="utf-8"))
        assert info["port"] == 8765  # 陈旧信息被覆盖
    finally:
        lock.release()


def test_lock_release_allows_reacquire(tmp_path):
    paths = DataPaths(tmp_path / "data").ensure()
    first = InstanceLock(paths.lock_file, paths.instance_file)
    first.acquire(port=8765, version="0.1.0")
    first.release()
    second = InstanceLock(paths.lock_file, paths.instance_file)
    second.acquire(port=8766, version="0.1.0")
    second.release()


def test_read_existing_returns_empty_when_absent(tmp_path):
    paths = DataPaths(tmp_path / "data").ensure()
    assert InstanceLock(paths.lock_file, paths.instance_file).read_existing() == {}


# ---- 端口顺延 --------------------------------------------------------------

def test_find_free_port_skips_occupied():
    sock, busy = _bind()
    try:
        port = find_free_port("127.0.0.1", busy, busy + 10)
        assert port != busy
        assert busy < port <= busy + 10
    finally:
        sock.close()


def test_find_free_port_reports_when_exhausted():
    sock, busy = _bind()
    try:
        with pytest.raises(AppError) as exc:
            find_free_port("127.0.0.1", busy, busy)
        assert exc.value.code == "INTERNAL"
    finally:
        sock.close()


# ---- 路径校验 --------------------------------------------------------------

def test_normalize_workspace_returns_realpath(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    assert normalize_workspace(str(ws)) == ws.resolve()
    assert normalize_workspace(str(ws / ".")) == ws.resolve()


def test_normalize_workspace_rejects_empty():
    with pytest.raises(AppError) as exc:
        normalize_workspace("")
    assert exc.value.code == "PATH_FORBIDDEN"


def test_normalize_workspace_rejects_missing(tmp_path):
    with pytest.raises(AppError) as exc:
        normalize_workspace(str(tmp_path / "nope"))
    assert exc.value.code == "PATH_FORBIDDEN"


def test_normalize_workspace_rejects_file(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(AppError) as exc:
        normalize_workspace(str(f))
    assert exc.value.code == "PATH_FORBIDDEN"


def test_normalize_workspace_rejects_unc_payload(tmp_path):
    # UNC/设备路径形态的载荷：无法解析为本地目录即拒绝（TC-M1-030）。
    payload = r"\\?\C:\agent-desk-no-such-dir-9f3a"
    with pytest.raises(AppError) as exc:
        normalize_workspace(payload)
    assert exc.value.code == "PATH_FORBIDDEN"


def test_is_within(tmp_path):
    root = tmp_path / "root"
    child = root / "a" / "b"
    child.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    assert is_within(root, child) is True
    assert is_within(root, outside) is False
    assert is_within(root, root / "missing") is False


def test_data_paths_layout(tmp_path):
    paths = DataPaths(tmp_path / "data").ensure()
    assert paths.db.parent == paths.root
    assert paths.history_dir.is_dir()
    assert paths.logs_dir.is_dir()
    assert Path(paths.lock_file).name == "agent-desk.lock"
