"""Agent Desk —— Gemini CLI 的本地 Web 工作台（薄包装器）。

包名 ``agent-desk-ui``，命令 ``agent-desk``，导入名 ``agent_desk``。
正式名称待 Q-07 商标与包名检索后确定。
"""

__version__ = "0.1.0"

# 当前 SQLite schema 版本，迁移只前进不后退（见 db/migrate.py）。
SCHEMA_VERSION = 4

# 兼容的 Gemini CLI 最低版本（PRD 4.7）。
CLI_VERSION_MIN = "0.72.0"

# 产品名不使用 “Gemini”（Q-07）。
PRODUCT_NAME = "Agent Desk"
