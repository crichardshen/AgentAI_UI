"""数据目录解析、单实例锁、端口顺延与路径校验（M1 4.3）。

- 数据目录优先级：``--data-dir`` > ``AGENT_DESK_DATA_DIR`` > 平台用户目录，禁止用当前工作目录。
- 单实例锁：``agent-desk.lock`` 持有独占锁（Windows ``msvcrt`` / POSIX ``fcntl``），实例信息
  （``pid``/``port``）写入独立的 ``agent-desk.instance.json``（Windows 下字节锁会阻止读取被锁文件）。
  锁文件存在但可加锁即视为陈旧锁，直接覆盖。
- 端口：从 8765 起在 8765→8775 依次 bind，全占用则报错。
"""

from __future__ import annotations

import errno
import json
import os
import re
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from agent_desk.errors import AppError

LOCK_FILENAME = "agent-desk.lock"
INSTANCE_FILENAME = "agent-desk.instance.json"


def platform_default_data_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "agent-desk"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "agent-desk"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "agent-desk"


def resolve_data_dir(explicit: Path | None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser()
    env = os.environ.get("AGENT_DESK_DATA_DIR")
    if env:
        return Path(env).expanduser()
    return platform_default_data_dir()


@dataclass
class DataPaths:
    root: Path

    @property
    def db(self) -> Path:
        return self.root / "agent-desk.db"

    @property
    def history_dir(self) -> Path:
        return self.root / "history"

    @property
    def uploads_dir(self) -> Path:
        return self.root / "uploads"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def lock_file(self) -> Path:
        return self.root / LOCK_FILENAME

    @property
    def instance_file(self) -> Path:
        # 与锁文件分离：Windows 下字节锁会阻止读取被锁文件，实例信息单独存放。
        return self.root / INSTANCE_FILENAME

    def ensure(self) -> DataPaths:
        """创建目录并校验可写，不可写直接抛错（启动自检）。"""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.history_dir.mkdir(parents=True, exist_ok=True)
            self.uploads_dir.mkdir(parents=True, exist_ok=True)
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            probe = self.root / ".write-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except OSError as exc:
            raise AppError(
                "INTERNAL",
                f"数据目录不可写: {self.root}",
                detail=str(exc),
                http_status=500,
            ) from exc
        return self


class InstanceLock:
    """基于文件独占锁的单实例控制。

    ``path`` 仅用于加锁（其内容不承载信息，避免 Windows 字节锁阻止读取）；
    实例信息（``pid``/``port`` 等）写入独立的 ``info_path``，供重复启动时回显地址。
    """

    def __init__(self, path: Path, info_path: Path | None = None) -> None:
        self.path = path
        self.info_path = info_path or path.with_name(INSTANCE_FILENAME)
        self._fh = None

    def _try_lock(self) -> bool:
        assert self._fh is not None
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def read_existing(self) -> dict:
        try:
            return json.loads(self.info_path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            return {}

    def acquire(self, *, port: int, version: str) -> None:
        """尝试加锁；已被占用则抛 AppError，内附已有实例地址。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+", encoding="utf-8")  # noqa: SIM115 - 生命周期与实例共存
        # 确保至少有一个字节可加锁。
        self._fh.seek(0, os.SEEK_END)
        if self._fh.tell() == 0:
            self._fh.write(" ")
            self._fh.flush()
        self._fh.seek(0)
        if not self._try_lock():
            info = self.read_existing()
            existing_port = info.get("port")
            addr = f"http://127.0.0.1:{existing_port}" if existing_port else "(未知端口)"
            self._fh.close()
            self._fh = None
            raise AppError(
                "INVALID_STATE",
                f"已有实例运行于 {addr}",
                detail={"existing": info},
                http_status=409,
            )
        # 加锁成功：写入本次实例信息（陈旧锁会被直接覆盖）。
        info = {
            "pid": os.getpid(),
            "port": port,
            "started_at": time.time(),
            "version": version,
        }
        self.info_path.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            finally:
                self._fh = None


def find_free_port(host: str, start: int, end: int) -> int:
    """在 [start, end] 内找到首个可 bind 的端口。

    不使用 ``SO_REUSEADDR``：Windows 上该选项允许重复绑定同一地址，会让探测
    「看起来成功」而实际端口已被占用（M1 4.3 / TC-M1-004）。
    """
    last_err: OSError | None = None
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name == "nt":
                # 独占绑定：避免把被其它进程监听的端口误判为空闲。
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind((host, port))
                return port
            except OSError as exc:
                last_err = exc
    raise AppError(
        "INTERNAL",
        f"端口 {start}-{end} 全部被占用，请用 --port 指定其它端口",
        detail=str(last_err) if last_err else None,
        http_status=500,
    )


# ---------------------------------------------------------------------------
# 路径校验：所有工作目录以 realpath 存储，拒绝越界/符号链接逃逸（M1 4.12）
# ---------------------------------------------------------------------------


def normalize_workspace(path: str | Path) -> Path:
    """校验并返回工作目录的 realpath。

    拒绝：不存在、非目录、不可读、以及 realpath 与输入明显越界的情况。
    """
    if path is None or not str(path).strip():
        raise AppError("PATH_FORBIDDEN", "未提供工作目录")
    raw = Path(path).expanduser()
    try:
        resolved = raw.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AppError("PATH_FORBIDDEN", f"目录不存在: {path}", detail=str(exc)) from exc
    if not resolved.is_dir():
        raise AppError("PATH_FORBIDDEN", f"路径不是目录: {path}")
    if not os.access(resolved, os.R_OK | os.X_OK):
        raise AppError("PATH_FORBIDDEN", f"目录不可读: {path}")
    return resolved


def is_within(root: Path, candidate: Path) -> bool:
    """candidate 的 realpath 是否位于 root 之内。"""
    try:
        root_r = root.resolve(strict=True)
        cand_r = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    try:
        cand_r.relative_to(root_r)
        return True
    except ValueError:
        return False


def _norm_for_compare(path: Path) -> str:
    """规范化用于前缀比较：Windows 折叠大小写与分隔符，POSIX 仅规范化。"""
    value = os.path.normpath(str(path))
    if os.name == "nt":
        value = os.path.normcase(value)
    return value


def _within_root(root: Path, target: Path) -> bool:
    """带分隔符的前缀比较，避免 ``/data/ws-evil`` 命中 ``/data/ws``（M2 4.9）。"""
    root_s = _norm_for_compare(root)
    target_s = _norm_for_compare(target)
    sep = "\\" if os.name == "nt" else "/"
    root_s = root_s.rstrip("\\/") or root_s
    return target_s == root_s or target_s.startswith(root_s + sep)


def resolve_workspace_path(workspace: Path | str, candidate: str | Path, *,
                           extra_roots: tuple[Path, ...] | list[Path] = ()) -> Path:
    """统一路径白名单入口（M2 4.9）。

    拒绝 ``..`` 段、UNC 与设备路径；``realpath`` 后与工作区（及附加目录）做带分隔符的
    前缀比较；越界或不存在抛 403 ``PATH_FORBIDDEN``，错误信息不含宿主绝对路径。
    """
    raw = str(candidate)
    if raw.startswith(("\\\\", "//")):
        raise AppError("PATH_FORBIDDEN", "路径非法（不接受 UNC / 设备路径）")
    if ".." in re.split(r"[\\/]+", raw):
        raise AppError("PATH_FORBIDDEN", "路径非法（不接受 .. 段）")

    base = Path(workspace)
    cand = Path(raw)
    if not cand.is_absolute():
        cand = base / cand
    try:
        resolved = cand.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AppError("PATH_FORBIDDEN", "路径不存在或不可访问", detail=str(exc)) from exc

    roots: list[Path] = [base, *extra_roots]
    for root in roots:
        try:
            root_r = Path(root).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if _within_root(root_r, resolved):
            return resolved
    # 不回显宿主绝对路径，避免信息泄露。
    raise AppError("PATH_FORBIDDEN", "路径越界（不在工作区白名单内）")


def ensure_history_file(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.touch()
    except OSError as exc:  # 归档失败降级，不应阻断主流程
        if exc.errno != errno.EEXIST:
            raise
