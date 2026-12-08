"""SQLite 迁移：版本只前进不后退（M1 4.4）。

- 启动时比较 ``schema_meta`` 的最高版本与代码内 ``SCHEMA_VERSION``；
- 低于则按文件名顺序升级并记录 checksum；
- 高于则拒绝启动并提示升级程序；
- 迁移失败整体回滚，保留原库。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from pathlib import Path

from agent_desk import SCHEMA_VERSION

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_NAME_RE = re.compile(r"^(\d+)_.+\.sql$")


class MigrationError(RuntimeError):
    pass


def migrations_dir() -> Path:
    return MIGRATIONS_DIR


def _discover(migrations: Path) -> list[tuple[int, Path]]:
    items: list[tuple[int, Path]] = []
    for path in sorted(migrations.glob("*.sql")):
        m = _NAME_RE.match(path.name)
        if not m:
            continue
        items.append((int(m.group(1)), path))
    items.sort(key=lambda x: x[0])
    return items


def connect(db_path: Path) -> sqlite3.Connection:
    """按 4.4 约定打开连接（WAL / NORMAL / 外键 / busy_timeout）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def current_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT MAX(version) AS v FROM schema_meta").fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row["v"]) if row and row["v"] is not None else 0


def migrate(conn: sqlite3.Connection, migrations: Path | None = None,
            target: int = SCHEMA_VERSION) -> int:
    migrations = migrations or migrations_dir()
    found = _discover(migrations)
    applied_version = current_version(conn)

    if applied_version > target:
        raise MigrationError(
            f"数据库版本 {applied_version} 高于程序支持的 {target}，"
            "请升级 agent-desk 程序而不是降级数据库"
        )

    for version, path in found:
        if version <= applied_version:
            continue
        sql = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        try:
            conn.executescript(sql)
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(version, applied_at, checksum) VALUES(?,?,?)",
                (version, time.time(), checksum),
            )
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            raise MigrationError(f"迁移 {path.name} 失败: {exc}") from exc
        applied_version = version

    if applied_version != target:
        raise MigrationError(
            f"迁移后版本 {applied_version} 与期望 {target} 不一致（缺少迁移文件？）"
        )
    return applied_version
