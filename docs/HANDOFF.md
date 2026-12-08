# 会话上下文 / 交接文档（Agent Desk）

> 用途：下次开 session 时快速找回上下文。详细内容以各文档为准，这里只做浓缩 + 指针。
> 最后更新：2026-12-08

---

## 1. 项目一句话

做一个 **Gemini CLI 的本地 Web 工作台**（内部代号 Agent Desk）：后端纯 Python（FastAPI）、前端零构建，通过 Gemini CLI 的 **ACP 协议**（主通道）+ **headless**（降级）做「多轮对话 + 工具可视化 + 交互审批 + 断线恢复」。定位是**薄包装器**：不实现 Agent 循环、不碰凭据、不扩大 CLI 授予的权限。

**当前阶段：M0（协议与管控验证）已基本完成，下一步进入 M1（最小可用骨架）编码。**

## 2. 文档地图（都在 `docs/`）

| 文件 | 内容 |
|---|---|
| `PRD.md`（v0.3） | 产品需求，20 章，含功能需求/架构/安全/里程碑 |
| `开发里程碑.md`（v1.0） | M0–M4 的验收标准（AC）与任务分解 |
| `M0-协议与管控验证.md` ~ `M4-发布.md` | 各阶段独立开发文档 |
| `acp-contract.md` | **M0 产出的 ACP 契约**（方法/事件/工具/审批/两个负面结论），M1 唯一引用来源 |
| `m0-report.md` | M0 技术验证报告（AC 逐条状态 + 结论 + 风险） |
| `decision-log.md` | Q-01/Q-03/Q-05/Q-10 决策记录 |
| `HANDOFF.md` | 本文件，会话上下文浓缩 |

## 3. 今天完成的工作（2026-12-07 → 12-08）

1. **文档评审修订**：PRD v0.2→v0.3，修掉状态机 M1/M2 不一致、FR-25/26 孤儿需求、图片链路缺失、src 布局、若干细节矛盾。
2. **目录统一**：`Doc/` → `docs/`。
3. **M0 spike 脚本**（`spike/`）：`acp_probe.py`（handshake/turn/cancel/load）、`headless_probe.py`、`managed_probe.py`、`rss_probe.py` + `common/`（rpc/process/redact）。
4. **对真实 gemini 0.72.1 跑通 ACP 全链路**，产出 `acp-contract.md`。
5. **生成 4 份脱敏夹具**（`spike/fixtures/redacted/`）。
6. **把两个负面结论回填到 M1 文档**（状态机、4.10 停止/重连时序、测试用例、AC-M1-06）。

## 4. M0 协议验证核心结论

> 完整契约见 `acp-contract.md`，这里只列最关键的。

**方法名是 ACP 规范式**（不是 Gemini 文档的驼峰式）：`session/new`、`session/set_mode`、`session/prompt`、`session/load`、`session/request_permission`、`session/update`。

**几个踩过的坑（都是实测结论）**：
- `session/new` 的 `cwd` 必须是**绝对路径**。
- `session/set_mode` 参数是 **`modeId`**（不是 `mode`）；模式 ID 是驼峰 `autoEdit`（CLI 旗标用 `auto_edit`）。
- 审批响应形状：**`{"outcome":{"outcome":"selected","optionId":…}}`**。
- diff **无需 fs 代理**：编辑工具的 `tool_call`/`tool_call_update` 的 `content[]` 里带 `{type:"diff", path, oldText, newText, _meta:{kind}}`。
- 工具 `kind`：`read`/`edit`/`execute`/`search`；状态 read/edit 用 `in_progress`、execute 用 `pending`（待审批）。

**两个负面结论（对 M1 有直接影响）**：

1. **`session/cancel` 不存在**（`-32601`）→ FR-07 停止只能**终止进程树** → 会话进 `interrupted`。M1 4.10 已改写。
2. **`session/load` 不回放历史**，只注入 `<session_context>`（工作区上下文）→ 会话历史以**自有 SQLite/JSONL 为事实源**。M1 4.10 已写「停止后重连时序」。

## 5. 其他需要注意的发现

| 发现 | 落点 |
|---|---|
| execute 输出中文乱码（UTF-8 被按 CP1252 解码） | M1/M2 编码归一化 |
| 退出码 42 未复现（未知旗标返回 1，不是 42） | PRD 4.3 退出码表待更新 |
| 单会话 RSS ≈ 380MB（2 node 进程，最大 223MB） | M1 并发上限从 8 下调到 **4** |
| 思考内容被 CLI 打码 `****` | M2 思考区预期不完整 |
| 模型被网关路由到列表外（`currentModelId="deepseek-flash"`） | 模型展示取 `currentModelId` |
| `~/.gemini/settings.json` 存在，键名 `model`/`security` | deepseek-flash 路由来源（只读键名） |
| headless `-p` 必须带 prompt 值（不接受仅 stdin） | M0 4.9 示例已修正 |
| Windows npm shim 需 `shutil.which` 解析 | `acp_probe.py::_resolve_cmd` |

## 6. 当前状态

**已完成（不依赖 IT）**：ACP 协议全链路验证、headless、托管探测、RSS、4 份夹具、三份交付文档、M1 文档的停止/重连修订。

**待补（依赖 IT 环境，不阻塞 M1）**：
- 未受信目录行为（AC-M0-07）
- 多认证方式逐一实测（AC-M0-08）
- 审批四种决策 + 超时逐一实测（AC-M0-04）
- 20 轮压力、退出码 42/53 复现、夹具回放一致性

## 7. 关键约定

- **只使用 Python 标准库**（spike 脚本；psutil 仅在必要时作 dev 依赖）。
- **包名 `agent-desk-ui`、命令 `agent-desk`、导入名 `agent_desk`**（正式名待商标检索 Q-07）。
- **权限「只减不增」**：只从 CLI 返回的选项里选，不合成；首版不提供 yolo。
- **不读凭据、不写 CLI 配置**；托管探测只读键名不读值。
- 文档里的「关联文档」都指向 `PRD v0.3`。

## 8. 下一步（resume 入口）

**主方向：进入 M1 编码**——按 `acp-contract.md` 起 `src/agent_desk/` 骨架（FastAPI + Runtime 适配层 + 状态机 + SQLite + SSE + Fake CLI）。契约已冻结，M1 的协议依赖已满足。

M1 关键实现点（详见 `M1-最小可用骨架.md`）：
- 状态机最终表在 M1 4.5，`waiting_approval` 相关迁移 M2 启用。
- 停止 = 终止进程树 → `interrupted` → 重连走 `interrupted → starting → session/load`。
- `cwd` 传绝对路径、`session/set_mode` 用 `modeId`、审批响应用 `outcome` 形状。

**次要方向：补齐 M0 依赖 IT 的待补项**（未受信目录、多认证、审批四决策）。

## 9. 关键文件清单

- `spike/acp_probe.py` — ACP 主验证脚本（handshake/turn/cancel/load，含 `--mode/--decision/--session-only`）
- `spike/headless_probe.py` / `managed_probe.py` / `rss_probe.py` — 降级/管控/度量
- `spike/common/{rpc,process,redact}.py` — 公共模块
- `spike/fixtures/redacted/` — 4 份脱敏夹具
- `docs/acp-contract.md` — ACP 契约（M1 唯一引用来源）
- 环境：gemini 0.72.1（npm 全局）/ Python 3.14.5 / Node 24.16.0 / Windows 11 / 网关路由 deepseek-flash
