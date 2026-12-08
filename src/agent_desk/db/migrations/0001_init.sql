-- M1 0001_init.sql —— 建表与索引（M1 4.4）。
-- 只含建表与索引，可重复执行（IF NOT EXISTS）。

CREATE TABLE IF NOT EXISTS schema_meta (
    version    INTEGER PRIMARY KEY,
    applied_at REAL NOT NULL,
    checksum   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id             TEXT PRIMARY KEY,
    path           TEXT NOT NULL UNIQUE,   -- realpath 绝对路径
    name           TEXT NOT NULL,
    trusted        INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL,
    last_opened_at REAL
);

CREATE TABLE IF NOT EXISTS sessions (
    id                TEXT PRIMARY KEY,
    project_id        TEXT REFERENCES projects(id) ON DELETE CASCADE,
    title             TEXT,
    cwd               TEXT NOT NULL,        -- realpath
    gemini_session_id TEXT,
    model             TEXT,
    approval_mode     TEXT NOT NULL DEFAULT 'plan',
    status            TEXT NOT NULL,
    created_at        REAL NOT NULL,
    updated_at        REAL NOT NULL,
    last_error        TEXT
);

CREATE TABLE IF NOT EXISTS turns (
    id                TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq               INTEGER NOT NULL,
    prompt            TEXT NOT NULL,
    status            TEXT NOT NULL,
    stop_reason       TEXT,
    client_request_id TEXT,
    started_at        REAL NOT NULL,
    ended_at          REAL
);

CREATE TABLE IF NOT EXISTS messages (
    id         TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id    TEXT REFERENCES turns(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,               -- user / assistant
    kind       TEXT NOT NULL DEFAULT 'text',
    content    TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY,       -- 全局单调递增，SSE id 直接使用
    session_id   TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id      TEXT,
    type         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    ts           REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    action      TEXT NOT NULL,
    session_id  TEXT,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_session    ON events(session_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_session  ON messages(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_turns_session     ON turns(session_id, started_at);
CREATE INDEX IF NOT EXISTS idx_sessions_updated  ON sessions(updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_turns_client_req
    ON turns(client_request_id) WHERE client_request_id IS NOT NULL;
