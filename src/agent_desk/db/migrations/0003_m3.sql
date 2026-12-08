-- M3 0003_m3.sql —— 会话管理与检索（M3 4.2）。
-- 只前进不后退；ALTER 语句仅执行一次（由 schema_meta 版本门控）。
--
-- 说明：`messages_fts`（FTS5）不在本脚本创建——分词器（trigram/unicode61）
-- 需在运行时探测可用性后再建表，见 agent_desk/db/search.py。

-- 会话列表/检索所需列：置顶、归档、分叉来源。
-- `pinned`/`archived` 作为查询快路径布尔；`*_at` 用于排序与审计。
ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sessions ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sessions ADD COLUMN pinned_at REAL;
ALTER TABLE sessions ADD COLUMN archived_at REAL;
ALTER TABLE sessions ADD COLUMN forked_from TEXT;

CREATE INDEX IF NOT EXISTS idx_sessions_list
    ON sessions(pinned DESC, archived, updated_at DESC, id DESC);

-- 导入批次记录（M3 4.6）。
CREATE TABLE IF NOT EXISTS imports (
    id              TEXT PRIMARY KEY,
    source_filename TEXT,
    schema_version  INTEGER,
    session_id      TEXT,
    counts_json     TEXT,
    created_at      REAL NOT NULL
);

-- 附件（M3 4.8/4.9）：原文件名仅作元数据，磁盘名为 UUID。
CREATE TABLE IF NOT EXISTS attachments (
    id             TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    filename       TEXT NOT NULL,               -- 净化后的展示名
    stored_name    TEXT NOT NULL,               -- uuid + ext（磁盘名）
    mime           TEXT,
    size           INTEGER NOT NULL,
    sha256         TEXT,
    extract_status TEXT NOT NULL DEFAULT 'pending',  -- pending/ok/failed/skipped
    extract_path   TEXT,
    text_chars     INTEGER,
    created_at     REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attachments_session
    ON attachments(session_id, created_at);
