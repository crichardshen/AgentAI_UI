"""SQLite FTS5 全文检索（M3 4.4）。

写入点与 ``messages`` 同事务（双写）；查询优先使用 FTS5：
- 运行时探测 SQLite 是否支持 FTS5 及 ``trigram`` 分词器；
- ``trigram`` 可用 → 子串匹配，天然适配中文，无需预分词；
- 不可用 → 降级为 ``LIKE`` 子串匹配（仍保证可用，仅放弃 bm25 排序）。

查询串先剥离 FTS5 运算符后整体作为**字面量短语**参数化绑定，避免语法注入；
短于 3 字的查询在 trigram 下改走 ``LIKE``（trigram 需 ≥ 3 字符）。
"""

from __future__ import annotations

import sqlite3

FTS_TABLE = "messages_fts"
MAX_QUERY_CHARS = 200
_LIKE_ESCAPE = "\\"


class SearchIndex:
    """FTS5/降级检索的建表、写入语句与查询封装。"""

    def __init__(self) -> None:
        self.mode = "like"  # trigram | like
        self.available = False

    # ---- 建表与探测 -----------------------------------------------------
    def setup(self, conn: sqlite3.Connection) -> str:
        """探测并按需创建 FTS 表，返回当前检索模式（trigram / like）。"""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (FTS_TABLE,)
        ).fetchone()
        if row:
            sql = row[0] or ""
            if "trigram" in sql or "fts5" in sql:
                self.mode, self.available = "trigram", True
            return self.mode
        try:
            conn.execute(
                f"CREATE VIRTUAL TABLE {FTS_TABLE} USING fts5("
                "text, session_id UNINDEXED, message_id UNINDEXED, "
                "turn_id UNINDEXED, role UNINDEXED, tokenize='trigram')"
            )
            conn.commit()
            self.mode, self.available = "trigram", True
        except sqlite3.OperationalError:
            # FTS5 或 trigram 不可用：整体降级为 LIKE。
            self.mode, self.available = "like", False
        return self.mode

    # ---- 写入 -----------------------------------------------------------
    def index_statements(
        self, *, message_id: str, session_id: str, turn_id: str | None,
        role: str, content: str,
    ) -> list[tuple[str, tuple]]:
        """返回与 ``messages`` 同事务写入的 FTS 语句（不可用时为空）。"""
        if not self.available:
            return []
        return [(
            (
                f"INSERT INTO {FTS_TABLE}(text, session_id, message_id, turn_id, role) "
                "VALUES(?,?,?,?,?)"
            ),
            (content, session_id, message_id, turn_id or "", role),
        )]

    def delete_session_statements(self, session_id: str) -> list[tuple[str, tuple]]:
        if not self.available:
            return []
        return [(f"DELETE FROM {FTS_TABLE} WHERE session_id=?", (session_id,))]

    # ---- 查询 -----------------------------------------------------------
    def search(self, conn: sqlite3.Connection, query: str, *, limit: int) -> list[dict]:
        text = (query or "").strip()
        if not text:
            return []
        if self.available and self.mode == "trigram" and len(text) >= 3:
            try:
                return self._fts_search(conn, text, limit)
            except sqlite3.OperationalError:
                pass  # 语法异常兜底走 LIKE
        return self._like_search(conn, text, limit)

    def _fts_search(self, conn: sqlite3.Connection, text: str, limit: int) -> list[dict]:
        # 整体加引号作为字面量短语；内部双引号翻倍转义，杜绝运算符注入。
        phrase = '"' + text.replace('"', '""') + '"'
        rows = conn.execute(
            "SELECT message_id, session_id, turn_id, role, "
            "snippet(messages_fts, 0, '<mark>', '</mark>', '…', 16) AS snippet, "
            "bm25(messages_fts) AS score "
            f"FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH ? ORDER BY score LIMIT ?",
            (phrase, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def _like_search(self, conn: sqlite3.Connection, text: str, limit: int) -> list[dict]:
        pattern = f"%{_escape_like(text)}%"
        rows = conn.execute(
            "SELECT id AS message_id, session_id, turn_id, role, content "
            "FROM messages WHERE content LIKE ? ESCAPE ? "
            "ORDER BY created_at DESC LIMIT ?",
            (pattern, _LIKE_ESCAPE, limit),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["snippet"] = _snippet(item.pop("content", ""), text)
            item["score"] = None
            out.append(item)
        return out


def _escape_like(text: str) -> str:
    for ch in (_LIKE_ESCAPE, "%", "_"):
        text = text.replace(ch, _LIKE_ESCAPE + ch)
    return text


def _snippet(content: str, needle: str, *, radius: int = 40) -> str:
    idx = content.find(needle)
    if idx < 0:
        return content[: radius * 2]
    start = max(0, idx - radius)
    end = min(len(content), idx + len(needle) + radius)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    head = content[start:idx]
    tail = content[idx + len(needle):end]
    return f"{prefix}{head}<mark>{needle}</mark>{tail}{suffix}"
