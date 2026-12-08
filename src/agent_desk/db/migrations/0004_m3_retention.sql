-- M3 0004_m3_retention.sql —— 数据保留期与清理（M3 4.17）。
-- 只前进不后退；由 schema_meta 版本门控。

-- 应用级设置：当前仅保留期 retention_days；其余键（language/theme/notifications）
-- 在后续里程碑追加，值统一以 JSON 文本存储。
CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);

-- 文件删除失败重试队列（归档 JSONL / 上传目录）。
CREATE TABLE IF NOT EXISTS pending_delete (
    id         TEXT PRIMARY KEY,
    path       TEXT NOT NULL,
    kind       TEXT NOT NULL,               -- archive | uploads
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL
);
