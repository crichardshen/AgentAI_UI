-- M2 0002_m2_approvals.sql —— 审批与规则记忆（M2 4.4）。
-- 只含建表与索引，可重复执行（IF NOT EXISTS）。

CREATE TABLE IF NOT EXISTS permissions (
    request_id     TEXT PRIMARY KEY,          -- UUID，同时作为幂等 decision_id
    session_id     TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id        TEXT,
    tool_call_id   TEXT,
    tool_name      TEXT,
    tool_kind      TEXT,
    options_json   TEXT NOT NULL,             -- CLI 原样 options（只读保存）
    args_digest    TEXT,                      -- 脱敏 + 截断 512 的参数摘要
    status         TEXT NOT NULL,             -- pending / resolved / orphaned
    created_at     REAL NOT NULL,
    deadline_at    REAL,
    decision       TEXT,                      -- 选中的 optionId 或 'cancelled'
    decision_kind  TEXT,                      -- allow_once/allow_always/reject_once/reject_always/cancelled
    decision_source TEXT,                     -- user/timeout/cancel/runtime_exit/backend_restart
    decided_by     TEXT,
    decided_at     REAL,
    audit_id       TEXT
);

CREATE TABLE IF NOT EXISTS permission_rules (
    id          TEXT PRIMARY KEY,
    project_id  TEXT,
    tool_kind   TEXT,
    tool_name   TEXT,
    pattern     TEXT,                          -- 路径或命令前缀，不做正则
    decision    TEXT NOT NULL,                 -- allow / reject
    created_at  REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_permissions_session
    ON permissions(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_permissions_status
    ON permissions(status);
CREATE INDEX IF NOT EXISTS idx_permission_rules_scope
    ON permission_rules(project_id, tool_kind, tool_name);
