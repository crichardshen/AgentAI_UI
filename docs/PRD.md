# Gemini CLI 本地 Web 工作台 PRD

**版本**：v0.3（草案）
**日期**：2026-12-07
**状态**：待评审
**内部代号**：Agent Desk（暂定；正式名称待商标与包名检索，不使用 Gemini 作为产品/包/命令名）

## 变更记录

| 版本 | 主要变更 |
|---|---|
| v0.1 | 初稿：以 `gemini -p --output-format stream-json` 为唯一通道，列出基础功能清单 |
| v0.2 | 改为 ACP 主通道 + headless 降级；补充权限审批、运行时状态机、数据/API 契约、安全模型、兼容性矩阵、验收标准、测试与发布；修正认证、架构与版本相关事实；里程碑改为退出标准 |
| v0.3 | 评审修订：统一 M1/M2 会话状态机为单一最终表（补 `idle→running`、`cancelling→idle`、`failed→starting`，`waiting_approval` 标为 M2 启用）；FR-25/FR-26 降为 P2；补图片多模态 M0 门禁；新增并发上限与 `TOO_MANY_SESSIONS`；统一 SSE 事件全集（补 `session.init`/`unknown`）；打包改 src 布局；FR-02/FR-53 口径与 M1/M2 对齐 |

---

## 1. 背景与目标

### 1.1 背景

单位统一为同事配置了 Gemini CLI，但终端交互界面对部分同事不够友好。同事希望有一个可视化工作台，能在浏览器中完成与 Gemini CLI 的交互，同时保留 CLI 原生的工具调用、文件操作、会话管理与管控策略。

现有参考产品 CCW Desk（`claude-web-ui`）是 Claude Code 的本地 Web 界面，工程结构清晰、功能完整。本项目以类似思路，为 Gemini CLI 构建一个**后端纯 Python、前端零构建**的本地 Web 工作台。

### 1.2 产品定位

- **薄包装器**：不实现自己的 Agent 循环，不替换模型调用，不接管工具执行；所有推理、工具、策略、认证均由 `gemini` CLI 完成。
- **协议优先**：通过 Gemini CLI 官方的 ACP（Agent Client Protocol）模式进行结构化通信，而不是解析终端文本或猜测 stdout。
- **本地优先**：默认只监听 `127.0.0.1`，数据留在本机，不引入云端服务。
- **管控兼容**：不绕过单位托管设置、企业网关、策略引擎与登录态；不主动读取、记录或传输任何凭据。

### 1.3 目标

1. 同事无需记忆 CLI 参数，在浏览器内完成新建会话、多轮对话、工具审批、结果查看与会话恢复。
2. 完整呈现 Gemini CLI 的工具调用、计划、思考过程与文件改动，而不是只显示最终文本。
3. 刷新页面、断网、后端重启后，会话历史不丢、运行状态可恢复、待审批请求可继续处理。
4. 与单位现有认证方式、网关、托管策略共存，不要求用户额外配置或迁移凭据。
5. 交付形态为一条命令启动：`uvx agent-desk` 或 `pip install agent-desk-ui` 后执行 `agent-desk`。

### 1.4 非目标

- 不做多用户、团队协作、账号体系与权限后台。
- 不做公网部署；不做 SaaS；不做模型代理或 Token 转发。
- 不替代、不修改 Gemini CLI 的权限模型、策略引擎与沙箱机制。
- 不实现自有 Agent 编排、定时任务、多智能体协作（首版）。
- 不保证与所有历史 Gemini CLI 版本兼容，只承诺兼容性矩阵内的版本。

### 1.5 术语

| 术语 | 含义 |
|---|---|
| Gemini CLI | Google 提供的命令行 Agent，Node.js 程序，本项目的外部依赖 |
| ACP | Agent Client Protocol，基于 stdio 的 JSON-RPC 2.0 协议，Gemini CLI 以 `--acp` 启动 |
| Headless | `gemini -p <prompt>` 非交互模式，可输出 `text/json/stream-json` |
| Turn | 一次用户提交到 Agent 停止的完整回合 |
| Tool Call | Agent 发起的一次工具调用，含读文件、写文件、执行命令、搜索等 |
| Session | 一个独立上下文与工作目录绑定的会话 |
| Runtime | 承载某个会话的后端 CLI 进程及其连接状态 |
| 托管设置 | 由单位通过系统级配置下发的 Gemini CLI 设置与策略 |

---

## 2. 用户与场景

### 2.1 用户画像

| 角色 | 特征 | 核心诉求 |
|---|---|---|
| 业务/分析同事 | 不熟悉终端，偶尔让 AI 改文件、查资料 | 看得懂、点得动，不需要记参数 |
| 研发同事 | 熟悉 CLI，但希望多窗口、可回溯 | 工具调用透明、diff 清楚、会话可恢复 |
| IT/管理员 | 负责网关、认证、策略合规 | 不绕过管控、不泄露凭据、可审计 |

### 2.2 核心场景

1. **首次使用**：启动命令 → 浏览器打开 → 选择工作目录 → 直接提问；无需登录新账号。
2. **代码修改**：让 Agent 修改多个文件 → 在时间线中看到每次读写与 diff → 对危险命令进行审批 → 结束后查看变更汇总。
3. **长任务中断**：Agent 执行中刷新页面或关闭浏览器 → 重新打开后任务仍在运行，输出继续追加。
4. **跨天续聊**：从会话列表找到昨天的会话 → 恢复上下文继续提问 → 可导出为 Markdown。
5. **排查不一致**：终端里能跑、Web 里报错 → 打开诊断页查看 CLI 版本、认证状态、模型、生效配置与最近错误。

### 2.3 成功指标

| 指标 | 目标（首版上线后 1 个月） |
|---|---|
| 激活率 | 拿到安装包的同事中 ≥ 60% 成功完成一轮对话 |
| 周活跃留存 | ≥ 40% |
| 任务完成率 | 发起会话中正常结束（非报错/非放弃）≥ 85% |
| 审批体验 | 审批请求平均等待 < 30s；审批后工具继续执行成功率 ≥ 99% |
| 稳定性 | 无崩溃会话占比 ≥ 99%；断线恢复成功率 ≥ 99% |
| 性能 | 首字渲染 p50 < 1.5s、p95 < 4s（不含模型排队） |

---

## 3. 参考产品与竞品

### 3.1 CCW Desk 架构盘点（已按 2.5.0 实际实现修正）

| 层 | CCW Desk 实际做法 | 对本项目的启示 |
|---|---|---|
| 后端 | FastAPI + uvicorn | 沿用 |
| 数据库 | SQLite，31 张表 | 沿用，但首版只建必要表 |
| 与 Agent 通信 | **主路径为 Claude Agent SDK + Node 常驻进程**；`claude -p --output-format stream-json` 为兼容/普通聊天路径 | 本项目主路径改用 ACP，headless 仅降级 |
| 前端 | 原生 JS + 本地静态资源，无构建 | 沿用，且资源本地化，不依赖 CDN |
| 流式协议 | SSE | 沿用，补事件序号与断线重放 |
| 认证 | 沿用 `~/.claude/` 登录态，不接触凭据 | 沿用思路，但认证类型由 CLI 决定，不假设单一文件 |
| 数据目录 | 默认使用当前工作目录，易污染代码仓库 | **改为独立用户数据目录**，可用环境变量覆盖 |

### 3.2 可借鉴的关键设计

- **薄包装器定位**：不碰模型调用与凭据，降低管控与合规成本。
- **断线续跑**：SSE 断开不终止后端任务，重连后可恢复运行状态与待审批卡片。
- **安全声明前置**：启动时明确提示“可读写本地文件、可执行命令”。
- **事件归档**：每会话独立 JSONL，便于回放、导出与问题定位。

### 3.3 竞品与差异化

| 方案 | 形态 | 局限 |
|---|---|---|
| Gemini CLI 原生终端 | TUI | 工具结果折叠差、长会话检索弱、刷新即丢失 |
| Zed / JetBrains ACP 集成 | 编辑器内 | 依赖特定 IDE，非通用 Web，工作流绑定编辑器 |
| Cline / Roo 等 VS Code 插件 | 插件 | 自带 Agent 循环与独立模型配置，不继承单位 CLI 管控 |
| Open WebUI 等通用聊天前端 | Web | 不面向本地文件与工具审批，无法复用 CLI 登录态 |
| 本项目 | 本地 Web 工作台 | 复用 CLI 认证/网关/策略；审批与工具可视化；断线可恢复；Windows 友好 |

差异化不主打“纯 Python”，而是：**零配置复用单位现有 Gemini CLI 管控体系 + 可审计的工具审批 + 断线可恢复的本地工作台**。

---

## 4. Gemini CLI 能力与约束

### 4.1 两种集成方式对比

| 维度 | ACP 模式（`gemini --acp`） | Headless（`gemini -p`） |
|---|---|---|
| 通信 | stdio 上的 JSON-RPC 2.0 | 一次性进程 + stdout JSONL |
| 多轮 | 长驻进程，多轮 `session/prompt` | 每轮新进程，依赖 `--resume` |
| 工具状态 | `session/update` 结构化推送 | `tool_use/tool_result` 事件 |
| 交互审批 | `session/request_permission` 可对话 | 无 TTY，无法交互审批 |
| 取消 | `session/cancel` 协议取消 | 终止子进程 |
| 会话恢复 | `session/load` / `session/resume`（能力探测） | `--resume <id|latest|index>` |
| 模式/模型切换 | `setSessionMode`、`unstable_setSessionModel` | 启动参数，切换需新进程 |
| 适用场景 | **主通道** | 降级、单轮批处理、协议故障排查 |

**决策：ACP 为主通道；headless 作为降级路径，且降级时仅允许 `plan` 或 `auto_edit` 审批模式，禁止默认启用 `yolo`。**

### 4.2 ACP 能力基线

以下为本项目依赖的协议能力，均在 M0 阶段用真实 CLI 验证并留存脱敏样例：

| 能力 | 方法/事件 | 用途 |
|---|---|---|
| 握手 | `initialize` | 协议版本、`agentCapabilities`、认证方式 |
| 认证 | `authenticate` | 触发/确认 CLI 认证状态 |
| 新建会话 | `session/new` | 绑定 `cwd` 与会话级 MCP 列表 |
| 载入会话 | `session/load` | 重启后回放历史 |
| 恢复会话 | `session/resume`（若支持） | 不重放历史，仅恢复上下文 |
| 发消息 | `session/prompt` | 携带文本、图片、资源等 ContentBlock |
| 取消 | `session/cancel` | 停止当前回合 |
| 流式更新 | `session/update` | `agent_message_chunk`、`agent_thought_chunk`（若支持）、`tool_call`、`tool_call_update`、`plan`、`user_message_chunk`、`available_commands_update` 等 |
| 审批 | `session/request_permission` | 返回 `allow_once/allow_always/reject_once/reject_always` 选项 |
| 模式切换 | `setSessionMode` | 对应 default/auto_edit/yolo/plan |
| 模型切换 | `unstable_setSessionModel` | 标记实验性，需能力探测 |
| 文件代理 | `fs/read_text_file`、`fs/write_text_file` | 可选，首版不启用（见 8.3） |
| 终端代理 | `terminal/*` | 可选，首版不启用 |

**兼容性原则**：只使用 `initialize` 返回能力中声明支持的方法；未声明的能力必须降级，不得猜测。

**命名说明**：Gemini CLI 文档以 `newSession/loadSession/prompt/cancel/setSessionMode` 描述能力，而 ACP 规范使用 `session/new`、`session/load`、`session/prompt`、`session/cancel`、`session/set_mode` 等方法名，两者可能存在版本差异。M0 必须以真实 JSON-RPC 报文为准，并在适配层集中封装，禁止在业务代码中散落硬编码。

### 4.3 Headless 输出契约

- 输出格式：`--output-format text|json|stream-json`。
- `json`：单对象，含 `response`、`stats`、可选 `error`。
- `stream-json`：逐行 JSONL，事件类型 `init`、`message`、`tool_use`、`tool_result`、`error`、`result`。
- 退出码：`0` 成功、`1` 通用/API 错误、`42` 输入参数错误、`53` 回合上限。
- 输入建议通过 stdin 传入，避免命令行长度限制与引号转义问题。

### 4.4 认证与模型

Gemini CLI 支持多种认证方式，本项目**不假设具体文件**：

| 认证方式 | 说明 | 本项目的处理 |
|---|---|---|
| Google 账号 OAuth | 交互式登录，凭据由 CLI 管理 | 只展示状态，不读取凭据文件 |
| Gemini API Key | 通过 CLI 配置或环境变量提供 | 不读取、不记录、不写日志 |
| Vertex AI | 服务账号/ADC | 继承既有环境，不做改写 |
| 企业网关/代理 | 托管设置注入 Base URL 等 | 子进程自然继承，应用不覆盖 |

模型方面：

- 启动时通过 `gemini --list-models` 或 ACP 会话返回值获取可用模型。
- 模型切换优先走 `unstable_setSessionModel`；不支持时提示“需新建会话并传 `-m`”。
- 支持 CLI 的模型路由/降级行为，但界面需显示实际生效模型与来源（若 CLI 事件提供）。
- 认证状态异常时给出可操作提示（运行 `gemini` 完成登录、检查网关连通性），而不是笼统报错。

### 4.5 配置、策略与扩展面

| 配置面 | 本项目策略 |
|---|---|
| `GEMINI.md` 上下文文件 | 只读展示是否被加载，不在 Web 端编辑（首版） |
| `~/.gemini/settings.json` 与工作区设置 | 不写入；展示“生效配置”摘要与来源 |
| 企业托管设置 / 网关 | 不覆盖；诊断页显示是否检测到相关环境变量（值脱敏） |
| 策略引擎（`--policy`、`--admin-policy`） | 不绕过；审批选项只从 CLI 提供项中选择 |
| 沙箱（`--sandbox`） | 启动参数可配；会话内变更需重建 Runtime 并提示 |
| 受信目录（trusted folders） | 检测未受信并引导用户在 CLI 中确认；不默认使用 `--skip-trust` |
| Extensions / Skills / Hooks | 只读列出，首版不支持安装与编辑 |
| MCP 服务器 | 只读展示已有配置；会话级 MCP 透传能力放 P2 |
| Worktree（`-w`） | P2；首版不包装 |

### 4.6 已知限制

1. Gemini CLI 迭代快，ACP 方法与字段可能演进，必须做能力探测与契约测试。
2. `~/.gemini/tmp/<project-hash>/chats` 为内部实现，hash 与文件格式不稳定，不作为数据事实源。
3. Gemini CLI 依赖 Node.js（≥ 20），因此“纯 Python”仅指本项目后端与前端构建方式。
4. Headless 无交互审批能力，降级时功能与安全性均受限。
5. Windows 下进程树终止、编码、长路径、ConPTY 行为与 Unix 不同，需单独适配与测试。
6. 模型输出、上下文长度、配额与限流由 CLI 与上游决定，Web 端只能呈现与提示。

### 4.7 版本基线与探测

- 最低支持：Gemini CLI `0.72.0`（本机验证版本 `0.72.1`，支持 `--acp`、`--approval-mode plan`、`--policy`、`--sandbox`）。
- 启动时执行 `gemini --version`，低于基线则拒绝进入 ACP 主通道并给出升级指引。
- 记录“CLI 版本 + 协议能力 + OS + Node 版本”到诊断页与日志头。
- 对 `0.73+` 建立回归清单；未验证版本允许启动，但标记“未验证”，并默认关闭实验性能力。

---

## 5. 产品范围与优先级

| 优先级 | 范围 |
|---|---|
| P0 | ACP 运行时、多轮对话、流式渲染、工具卡片、diff 与变更汇总、审批闭环、取消、断线恢复、会话持久化、工作区选择、错误提示、本地安全基线 |
| P1 | 会话列表/搜索/导出/导入、文件引用、图片与文档输入、Markdown/Mermaid、模型与模式切换、配置只读展示、诊断页、中英文 |
| P2 | MCP 管理、Extensions/Skills 管理、Worktree/Checkpoint、浏览器扩展、Webhook、移动访问、定时任务、提示词优化 |

---

## 6. 功能需求

> 每条需求给出可测的验收标准（AC）。优先级约定：6.1–6.5 为 P0，表内标注 P2 的除外；6.6–6.11 为 P1，表内标注 P0 的除外；6.12 为 P2。第 5 章为总览，冲突时以本节约定为准。

### 6.1 运行时与会话生命周期

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-01 | 会话状态机 | 状态：`idle`、`starting`、`running`、`waiting_approval`、`cancelling`、`interrupted`、`failed`、`closed` | 任意状态迁移有唯一合法路径；非法迁移被拒绝并记录审计 |
| FR-02 | 单会话单写者 | 同一会话同一时刻只允许一个进行中的 Turn | 重复提交返回 409（不排队），不产生并发 prompt |
| FR-03 | Runtime 归属 | 每个活跃会话对应一个 `gemini --acp` 子进程，记录 PID、启动时间、CLI 版本 | 进程退出后状态在 2s 内变为 `interrupted/failed` 并广播 |
| FR-04 | 断线续跑 | SSE 断开不终止 Turn；重连从最后事件序号继续 | 断网 60s 后重连，事件序号连续、无重复消息、待审批卡片恢复 |
| FR-05 | 事件重放 | 事件持久化后可回放；缓存不足以回放时下发会话快照 | 客户端收到 `snapshot` 后与后端状态一致 |
| FR-06 | 后端重启恢复 | 重启后标记未完成 Turn 为 `interrupted`，提供“重连/重放/新建”选择 | 历史消息完整；不自动重复提交 prompt |
| FR-07 | 停止生成 | 发送 `session/cancel`，等待 `cancelled` stopReason | 3s 内 UI 进入已取消；工具卡片标记取消；进程不残留 |
| FR-08 | 进程清理 | 应用退出、会话删除、异常退出时清理子进程树 | 退出后无孤儿 `gemini` 进程（Windows/macOS/Linux 均验证） |
| FR-09 | 会话级工作目录 | 会话创建时固定 `cwd`，后续不可变 | 越界文件访问被拒绝；界面显示当前工作目录 |
| FR-10 | 会话 ID 映射 | 保存应用会话 ID 与 Gemini 会话 ID 的映射及来源 | 重启后可正确 `session/load` 或提示不支持 |
| FR-11 | 并发能力 | 至少 5 个会话并行，互不串流 | 并发压测下事件不串会话、DB 写不超时 |
| FR-12 | 心跳与超时 | SSE 每 15s 心跳；Turn 无事件超时可配置 | 超时给出明确状态，不误判为完成 |

### 6.2 对话交互

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-20 | 新建会话 | 选择工作目录、模型、审批模式后创建 | 创建后 3s 内可输入；未受信目录给出引导 |
| FR-21 | 多轮对话 | 同一 Runtime 连续 `session/prompt` | 上下文连续；界面按 Turn 分组 |
| FR-22 | 流式渲染 | 增量消息、思考、计划实时追加 | 首字渲染达标；长文本不闪烁、不重复 |
| FR-23 | 消息角色与内容块 | 支持文本、图片、资源引用、工具结果 | 未知内容块降级为可折叠原始 JSON |
| FR-24 | 草稿保存 | 输入内容按会话存入 localStorage | 刷新后草稿恢复；发送后清空 |
| FR-25（P2） | 重新生成 | 可选：基于最后一条用户消息重开 Turn | 明确提示将创建新 Turn，不覆盖历史 |
| FR-26（P2） | 复制/引用 | 复制消息、引用到输入框 | 引用内容可编辑、可移除 |

### 6.3 流式事件与渲染

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-30 | 统一事件模型 | 将 ACP 更新与 headless 事件归一化为内部事件 | 同一语义在两种通道产生相同 UI 表现 |
| FR-31 | 事件序号 | 全局单调递增 `seq`，SSE `id` 与之对应 | 客户端可按 `Last-Event-ID` 续传 |
| FR-32 | 节流与批处理 | 高频 delta 合并推送（≤ 50ms 一批） | CPU 占用可控，文字不丢 |
| FR-33 | 大输出保护 | 单事件与单工具输出设上限，超出截断并可展开 | 100MB 输出不导致浏览器崩溃 |
| FR-34 | 未知事件兼容 | 未识别事件记录并忽略，不中断流 | 新版本 CLI 的未知事件不影响主流程 |

### 6.4 工具调用可视化

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-40 | 工具卡片 | 展示标题、类型、状态、参数摘要、耗时 | 状态流转 pending→in_progress→completed/failed/cancelled 正确 |
| FR-41 | 参数与结果 | 原始输入/输出可折叠查看 | JSON 格式化、可复制、超长截断 |
| FR-42 | 文件 diff | 对编辑/写入类工具展示 diff | 新增/删除/修改行数正确；大文件按需加载 |
| FR-43 | 文件定位 | 工具关联文件可跳转到内置查看器 | 路径在工作区内可打开；越界拒绝 |
| FR-44 | 工具分类映射 | 将 Gemini 工具名映射为 read/edit/execute/search/fetch 等 | 映射表见附录 B；未知工具归为 `other` |
| FR-45 | 命令安全提示 | 命中高危模式（删除、提权、网络下载执行）时高亮 | 提示不替代审批，仅增强识别 |
| FR-46 | 变更汇总 | 每 Turn 结束展示涉及文件与增删行统计 | 与最终文件状态一致（抽样验证） |

### 6.5 权限与审批

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-50 | 交互审批 | 渲染 `session/request_permission`，按选项类型展示按钮 | 选择结果回传 CLI；工具继续或终止符合选择 |
| FR-51 | 审批模式 | 支持 default/auto_edit/plan；首版不提供 yolo 入口（见 Q-09） | 模式与 CLI 行为一致；切换需确认 |
| FR-52 | 允许一次/始终 | 仅在 CLI 提供的选项中映射，不自行合成 | 不出现 CLI 未提供的授权选项 |
| FR-53 | 规则记忆 | 可选记住“本工作区对该类工具的选择”；仅作为预选提示，仍需逐次确认，绝不自动放行 | 记录可查看、可删除；删除后恢复询问；托管策略下关闭预选 |
| FR-54 | 审批超时 | 超时默认拒绝一次并提示，不自动允许 | 超时后 Turn 状态明确；无静默放行 |
| FR-55 | 多端审批 | 同一会话多个标签页同时打开时，审批只出现一次 | 其他标签页收到 `permission.resolved` 并禁用按钮 |
| FR-56 | 计划模式 | plan 模式下仅只读工具，展示计划清单 | 写操作被 CLI 拒绝；计划项状态同步 |
| FR-57 | yolo 高级开关（P2，首版不提供） | 仅在未来版本评估；如开放需输入确认、常驻红色横幅、审计 | 首版界面不出现该入口；未来开放时刷新后仍显示横幅，关闭需再次确认 |
| FR-58 | 审批审计 | 记录请求、选项、决策人、时间、工具参数摘要 | 可按会话导出；不含凭据与完整敏感内容 |
| FR-59 | 策略继承 | 不修改 CLI 策略；仅呈现 CLI 给出的请求 | 托管策略收紧时，Web 端不提供绕过入口 |

### 6.6 会话管理

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-60 | 会话列表 | 按更新时间排序，显示标题、目录、模型、状态 | 1000 会话下列表加载 < 1s |
| FR-61 | 搜索 | 标题与消息全文搜索 | 中文分词可用；结果可定位到消息 |
| FR-62 | 重命名/置顶/归档/删除 | 本地管理 | 删除级联清理消息、事件、附件；二次确认 |
| FR-63 | 恢复会话 | 优先 `session/load/resume`，不支持则只读历史 | 不支持时明确提示“无法继续，只能查看” |
| FR-64 | 分叉 | 从某条消息创建新会话 | 新会话上下文符合预期；原会话不变 |
| FR-65 | 导出 | 导出 Markdown（含工具摘要）与原始 JSONL | 导出内容可读、路径正确 |
| FR-66 | CLI 会话导入 | 扫描 `~/.gemini/tmp` 导入只读历史 | 失败不影响主流程；标注“实验性” |
| FR-67 | AI 标题 | 首轮后生成短标题，可关闭 | 生成失败回退为首条消息截断 |

### 6.7 文件引用与工作区

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-70 | 工作区选择（P0） | 注册/切换工作目录，记录最近使用 | 路径不存在或不可读时拒绝并提示 |
| FR-71 | 文件树 | 只读浏览工作区文件，遵守忽略规则 | 大目录懒加载；不跟随越界符号链接 |
| FR-72 | `@` 引用 | 搜索文件并插入引用 | 插入的是路径还是内容必须在 UI 明示 |
| FR-73 | 引用内容上限 | 单文件与总引用大小限制 | 超限提示并阻止发送 |
| FR-74 | 附加目录 | 支持 `--include-directories` 的只读展示与配置 | 附加目录同样受路径白名单约束 |
| FR-75 | 文件查看器 | 语法高亮、只读预览、跳转行 | 二进制文件提示不支持 |

### 6.8 多模态与文档

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-80 | 图片上传/粘贴 | 若 M0 确认 ACP `promptCapabilities` 支持图片，则通过 ACP ContentBlock 传入；否则降级为文本提取 + 路径引用 | 图片可预览；超限拒绝；临时文件可清理 |
| FR-81 | 文档文本提取 | PDF/DOCX/XLSX/PPTX/TXT/MD 提取为文本 | 提取失败保留原文件引用并提示 |
| FR-82 | 附件管理 | 附件与消息绑定，删除会话时清理 | 无孤儿文件；路径不可穿越 |
| FR-83 | URL 抓取 | 抓取网页正文注入上下文 | 仅 http/https；阻断私网/元数据地址；限制 10MB/15s |

### 6.9 Slash 命令与扩展

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-90 | 应用命令 | `/new`、`/stop`、`/sessions`、`/export` 等由前端处理 | 不发往模型；有命令面板与帮助 |
| FR-91 | Agent 命令 | 仅展示 Agent 通过 `available_commands_update` 声明的命令 | 未声明的命令不展示、不发送 |
| FR-92 | 命令区分 | UI 明确区分“本地命令”和“发送给 Agent 的命令” | 误操作有确认或可撤销 |
| FR-93 | 扩展只读 | 列出扩展、Skills、Hooks 及其启用状态 | 只读；解析失败显示原始输出 |

### 6.10 模型、认证与配置

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-100 | 模型列表（P0） | 读取 CLI 可用模型并展示 | 空列表时给出诊断建议 |
| FR-101 | 模型切换 | 优先会话内切换，否则新建会话 | 切换后界面显示实际模型 |
| FR-102 | 认证状态 | 显示已认证/未认证/未知，不展示凭据 | 未认证时提供 CLI 登录指引 |
| FR-103 | 生效配置 | 展示工作目录、模型、审批模式、沙箱、策略来源 | 关键项与 CLI 实际行为一致 |
| FR-104 | 版本与能力 | 展示 CLI/Node/协议版本与能力矩阵 | 能力缺失时相关功能禁用并说明 |
| FR-105 | 网关诊断 | 检测常见环境变量是否存在（值脱敏） | 不记录、不回显完整值 |

### 6.11 通知、诊断与设置

| 编号 | 需求 | 说明 | 验收标准 |
|---|---|---|---|
| FR-110 | 浏览器通知 | Turn 完成、失败、待审批时通知 | 需用户授权；页面可见时不重复打扰 |
| FR-111 | 诊断页 | CLI、Node、认证、模型、策略、日志、最近错误 | 一键复制脱敏诊断信息 |
| FR-112 | 日志查看 | 最近 N 条结构化日志，按会话过滤 | 默认脱敏；可下载诊断包 |
| FR-113 | 设置 | 端口、数据目录、默认审批模式、语言、主题 | 保存后生效；敏感项需重启时提示 |
| FR-114 | 单实例 | 同一数据目录只允许一个服务实例 | 重复启动提示已有实例与端口 |
| FR-115 | 安全声明（P0） | 首次启动与“关于”页展示“可读写本地文件、可执行命令，请仅在可信设备使用” | 首次使用必须可见；如未来开放 yolo，文案强化并常驻 |

### 6.12 不纳入首版（P2+）

- MCP 服务器增删改与健康检查
- Extensions/Skills/Hooks 安装、编辑、市场
- Git worktree、事务式 checkpoint 与回滚
- 浏览器扩展（划词提问）
- Webhook/飞书/钉钉/Slack 推送
- 移动端适配与 TOTP 远程访问
- 定时任务、Agent Loop、多智能体圆桌
- 提示词优化器、代码块一键执行
- 内置终端（P1 视需求再评估）

---

## 7. 交互与界面设计

### 7.1 信息架构

```
应用
├── 会话工作区（默认）
│   ├── 左侧：会话列表 / 搜索 / 新建
│   ├── 中部：消息时间线（消息、思考、计划、工具卡片、diff）
│   ├── 右侧：文件树 / 变更汇总 / 会话信息
│   └── 底部：输入框（@引用、附件、模型、审批模式、发送/停止）
├── 设置
│   ├── 通用（语言、主题、端口、数据目录）
│   ├── 运行时（CLI 路径、版本、能力、沙箱）
│   ├── 权限（默认模式、规则记忆、审计）
│   └── 模型与认证（只读状态）
├── 诊断
│   ├── 环境检查
│   ├── 生效配置
│   └── 日志与诊断包
└── 关于 / 安全声明
```

### 7.2 关键流程

1. **新建并提问**：选择目录 → 校验受信 → 创建会话 → `session/new` → 输入 → `session/prompt` → 流式渲染。
2. **工具审批**：收到 `permission.request` → 卡片置顶并高亮 → 用户选择 → 回传 → `tool_call_update` 继续。
3. **停止**：点击停止 → `session/cancel` → 所有未完成工具标记取消 → 收到 `cancelled` → 输入框恢复。
4. **断线恢复**：SSE 断开 → 指数退避重连（1s/2s/5s/10s）→ 携带 `Last-Event-ID` → 补发缺失事件或快照。
5. **异常恢复**：Runtime 退出 → 会话标记 `interrupted` → 提供“重新连接 / 查看历史 / 新建会话”。

### 7.3 关键界面要求

- **审批卡片**：工具名、风险等级、命令/路径、参数摘要、选项按钮、倒计时与“为什么需要审批”说明。
- **工具卡片**：默认折叠结果，展开后分“输入/输出/文件变更”三栏；失败显示错误摘要与原始输出。
- **计划面板**：plan 模式下常驻侧栏，展示 pending/in_progress/completed 与优先级。
- **变更汇总**：按文件聚合，显示新增/删除行数，可跳转 diff。
- **状态条**：显示会话状态、模型、审批模式、Token/上下文使用（若可得）。

### 7.4 空态、加载态与错误态

- 空会话：提供 3 个示例任务与“选择工作目录”入口。
- 加载：骨架屏；超过 2s 显示“正在启动 Gemini CLI”。
- 错误：统一错误卡片，含错误码、可读说明、重试按钮、诊断入口。
- 离线：顶部横幅提示，禁止发送但保留草稿与历史。

### 7.5 国际化、主题与可访问性

- 首版支持简体中文与英文，默认跟随浏览器，可手动切换。
- 明/暗主题，跟随系统。
- 键盘：`Ctrl/Cmd+Enter` 发送，`Esc` 关闭弹层，`Ctrl/Cmd+K` 命令面板。
- 可访问性：焦点可见、按钮有 `aria-label`、颜色对比度满足 WCAG 2.1 AA 基础项。

---

## 8. 系统架构

### 8.1 组件图

```
浏览器（原生 JS，本地静态资源）
   │  HTTP + SSE
   ▼
FastAPI / uvicorn
   ├── API 层（REST + SSE）
   ├── Session Manager（状态机、锁、队列、重放）
   ├── Event Bus（归一化事件、序号、持久化）
   ├── Permission Broker（请求/决策/审计）
   ├── Runtime Manager（进程池、健康检查、清理）
   │      │ stdio JSON-RPC
   │      ▼
   │   gemini --acp（每活跃会话一个进程）
   │
   ├── SQLite（元数据、消息、工具、审批、用量）
   ├── history/*.jsonl（事件归档，便于回放/导出）
   └── uploads/（附件，按会话隔离）
```

### 8.2 进程模型与并发

- **一会话一进程**：启动参数固定包含 `--acp`，工作目录为会话 `cwd`；环境变量继承父进程，不覆盖 `GOOGLE_*`、`GEMINI_*`、代理与证书相关变量。
- **进程生命周期**：创建会话时启动；空闲超时（默认 30 分钟）可回收；会话删除/应用退出时终止整个进程树。
- **并发控制**：`SessionLock` 保证同一会话只有一个进行中的 prompt；不同会话完全并行。
- **并发上限**：活跃 Runtime 数量设上限（默认可配），超过返回 `TOO_MANY_SESSIONS`，避免每会话一个 Node 进程吃满内存。
- **背压**：事件生产速率高于消费时按会话缓冲，超过阈值丢弃增量但保留最终消息，并标记 `truncated`。
- **健康检查**：进程存活、握手完成、最近事件时间；异常时进入 `interrupted` 并保留历史。

### 8.3 ACP 客户端设计

1. **传输**：`asyncio.create_subprocess_exec`，stdin/stdout 使用换行分隔 JSON；单行上限 8MB，超限断开并报错。
2. **请求路由**：自增 `id` → `Future` 映射；通知进入事件总线；Agent 发起的请求（审批、fs、terminal）由对应 Handler 处理。
3. **能力协商**：`initialize` 时声明客户端能力。**首版不声明 fs 与 terminal 代理**，让 Gemini CLI 使用其原生文件/终端工具，避免改变 CLI 行为与安全边界；diff 通过工具内容与 Turn 后文件状态获得。后续若需精确 diff 或 IDE 式跟随，再评估启用 fs 代理。
4. **审批桥接**：`session/request_permission` → 持久化 → SSE 推送 → 等待用户决策或取消 → 回传 `selected/cancelled`。超时按拒绝处理。
5. **取消语义**：先置 `cancelling`，发送 `session/cancel`，对所有待审批请求回 `cancelled`，等待原 `session/prompt` 返回；超时未返回则终止 Runtime 并标记 `interrupted`。
6. **退出处理**：读取退出码与 stderr 尾部（脱敏），归类错误；清理未完成 Turn 与审批。
7. **安全**：stdout 只接受 JSON-RPC 帧；非 JSON 行仅进日志（限长、脱敏），不解析为内容。

### 8.4 事件归一化

| ACP 更新 / headless 事件 | 内部事件 | 前端表现 |
|---|---|---|
| `agent_message_chunk` / `message` | `message.delta` | 助手气泡增量 |
| `agent_thought_chunk`（若支持） | `thought.delta` | 可折叠思考区 |
| `plan` | `plan.update` | 计划清单 |
| `tool_call` / `tool_use` | `tool.start` | 工具卡片创建 |
| `tool_call_update`（in_progress/completed/failed） | `tool.update` / `tool.end` | 状态、输出、diff |
| `tool_result` | `tool.end` | 结果与错误 |
| `session/request_permission` | `permission.request` | 审批卡片 |
| 用户决策回传 | `permission.resolved` | 关闭卡片、广播其他标签页 |
| `session/prompt` 返回 `stopReason` | `turn.end` | 状态条与输入框恢复 |
| `result` 或 usage 更新（若支持） | `usage` | Token/耗时统计 |
| `error` / stderr 归类 | `error` | 错误卡片与诊断入口 |
| `available_commands_update` | `commands.update` | 命令面板 |
| 未知事件 | `unknown` | 折叠原始数据，不报错 |

### 8.5 Headless 降级路径

- 触发条件：ACP 握手失败、CLI 版本不支持 `--acp`、用户手动选择“兼容模式”。
- 调用：`gemini -p` + stdin prompt + `--output-format stream-json` + `--approval-mode` + 可选 `--resume`。
- 限制：无交互审批；仅允许 `plan/auto_edit`；界面常驻“兼容模式”标识；不支持工具内实时审批。
- 降级不静默：必须告知用户能力差异，并提供切换到 ACP 的入口。
- 会话 ID：从 `init` 事件提取并落库；下一轮使用 `--resume`，并发会话时禁止 `--resume latest`。

### 8.6 技术选型

| 组件 | 选择 | 理由 |
|---|---|---|
| 语言 | Python 3.11+（推荐 3.12） | 标准库 asyncio/sqlite3 足够；与现有工具链一致 |
| Web 框架 | FastAPI + uvicorn | 异步、SSE 简单 |
| 流式 | `StreamingResponse`（SSE） | 不引入额外依赖 |
| 数据库 | 标准库 `sqlite3` + WAL + 线程池 | 简单可控；写入串行化 |
| 前端 | 原生 JS（ES Modules）+ CSS | 零构建；离线可用 |
| 渲染库 | marked、highlight.js、DOMPurify、mermaid（本地打包） | 不依赖 CDN，满足内网与 CSP |
| 打包 | `pyproject.toml` + console script `agent-desk` | 支持 `uvx`/`pipx`/`pip` |
| 测试 | pytest + pytest-asyncio + Playwright（可选） | 覆盖协议、状态机与端到端 |

> 实施说明：当前脚手架 `pyproject.toml` 为 `requires-python = ">=3.14"`，与本节建议不一致。M1 开始前需下调为 `>=3.11`，并在 CI 中固定 3.11/3.12/3.13 三个版本。

### 8.7 启动、数据目录与端口

- 启动命令：`agent-desk [--port 8765] [--host 127.0.0.1] [--open] [--data-dir PATH]`。
- 数据目录优先级：`--data-dir` > `AGENT_DESK_DATA_DIR` > 平台用户目录（Windows `%LOCALAPPDATA%\agent-desk`，macOS `~/Library/Application Support/agent-desk`，Linux `~/.local/share/agent-desk`）。**不使用当前工作目录作为默认数据目录。**
- 端口占用：自动尝试 `8765→8775`，并输出实际地址；单实例锁防止重复启动。
- 启动自检：CLI 是否存在、版本、Node、认证、数据目录可写；失败时仍可打开诊断页。

---

## 9. 数据设计

### 9.1 目录布局

```
<data-dir>/
├── agent-desk.db          # SQLite（WAL）
├── history/<session>.jsonl # 事件归档（追加写）
├── uploads/<session>/      # 附件
├── logs/                   # 轮转日志（脱敏）
└── backups/                # 可选导出/备份
```

### 9.2 SQLite 主要表

| 表 | 关键字段 | 说明 |
|---|---|---|
| `schema_meta` | `key, value` | 版本与迁移标记 |
| `projects` | `id, path, name, trusted, created_at, last_opened_at` | 工作区 |
| `sessions` | `id, project_id, title, cwd, runtime, gemini_session_id, model, approval_mode, status, pinned, archived, summary, created_at, updated_at, last_error` | 会话主表 |
| `turns` | `id, session_id, seq, prompt, status, stop_reason, started_at, ended_at, usage_json` | 回合 |
| `messages` | `id, session_id, turn_id, seq, role, kind, content_json, created_at` | 归一化消息与事件 |
| `tool_calls` | `id, session_id, turn_id, tool_call_id, title, kind, status, raw_input, raw_output, content_json, locations_json, started_at, ended_at` | 工具调用 |
| `permission_requests` | `id, session_id, turn_id, tool_call_id, options_json, decision, decided_at` | 审批记录 |
| `permission_rules` | `id, project_id, tool_kind, tool_name, pattern, decision, created_at` | 用户记忆规则 |
| `attachments` | `id, session_id, path, mime, size, sha256, created_at` | 附件 |
| `usage` | `id, session_id, turn_id, model, input_tokens, output_tokens, cached_tokens, cost, created_at` | 用量 |
| `settings` | `key, value` | 应用设置 |
| `audit_log` | `id, ts, action, session_id, detail_json` | 审计 |

索引：`sessions(updated_at)`、`messages(session_id, seq)`、`tool_calls(session_id, turn_id)`、`permission_requests(session_id, decision)`、`usage(session_id, created_at)`。外键开启级联删除。

### 9.3 事件归档

- 每会话一个 JSONL，追加写，包含 `seq、type、payload、ts`。
- 作为 SSE 重放与导出的辅助来源；SQLite 为查询与列表的事实源。
- 写入失败不阻塞主流程，但降低对应会话的可恢复等级并在诊断页提示。

### 9.4 数据生命周期

- 删除会话：级联删除消息、工具、审批、用量、附件与 JSONL，需二次确认。
- 默认保留：90 天，可在设置中改为 30/90/180 天或永久；启动时执行一次过期清理（建议见 Q-06）。
- 导出：Markdown + JSONL；导入仅支持本工具导出格式（P1）。
- 备份：复制数据目录即可；写操作使用 WAL checkpoint 保证一致性。

---

## 10. API 与事件契约

### 10.1 REST 端点（首版）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 存活与版本 |
| GET | `/api/runtime/status` | CLI/Node/认证/能力 |
| GET | `/api/projects` | 工作区列表 |
| POST | `/api/projects` | 注册工作区 |
| GET | `/api/sessions` | 会话列表（分页/筛选） |
| POST | `/api/sessions` | 新建会话（cwd、model、mode） |
| GET | `/api/sessions/{id}` | 会话详情 |
| PATCH | `/api/sessions/{id}` | 重命名/置顶/归档 |
| DELETE | `/api/sessions/{id}` | 删除并级联清理 |
| GET | `/api/sessions/{id}/messages` | 历史消息（分页） |
| POST | `/api/sessions/{id}/turns` | 提交 Turn，返回 `turn_id` |
| GET | `/api/sessions/{id}/stream` | SSE，支持 `Last-Event-ID` |
| POST | `/api/sessions/{id}/stop` | 取消当前 Turn |
| GET | `/api/sessions/{id}/permissions` | 待审批列表 |
| POST | `/api/sessions/{id}/permissions/{pid}` | 提交审批决策 |
| GET | `/api/sessions/{id}/tool-calls` | 工具调用列表 |
| POST | `/api/sessions/{id}/fork` | 分叉会话 |
| GET | `/api/sessions/{id}/export` | 导出 |
| POST | `/api/uploads` | 上传附件（限大小/类型） |
| GET | `/api/files` | 只读文件树/内容（路径白名单） |
| GET | `/api/models` | 可用模型 |
| GET | `/api/config/effective` | 生效配置摘要 |
| GET | `/api/config/extensions` | 扩展/Skills/Hooks 只读 |
| GET | `/api/diagnostics` | 诊断信息 |
| POST | `/api/diagnostics/bundle` | 生成脱敏诊断包 |
| GET/PUT | `/api/settings` | 应用设置 |

约定：所有写操作要求同源校验与本地会话令牌；错误统一返回 `{code, message, detail, retryable}`。

### 10.2 SSE 事件格式

```
id: 12345
event: tool.update
data: {"session_id":"s1","turn_id":"t1","seq":12345,"ts":1765000000.0,"payload":{...}}
```

事件类型：`snapshot`、`session.status`、`session.init`、`turn.start`、`message.delta`、`thought.delta`、`plan.update`、`tool.start`、`tool.update`、`tool.end`、`permission.request`、`permission.resolved`、`usage`、`turn.end`、`error`、`commands.update`、`unknown`、`heartbeat`。

其中 `session.init` 仅由 headless 降级通道的 `init` 事件产生（携带 sessionId 与模型）；`unknown` 用于承载无法识别的未知事件，两者均按统一事件模型处理。

要求：

- `seq` 全局单调递增，SSE `id` 与之一致。
- 重连时若缺失事件过多（> 2000 条或超过 10MB），先发 `snapshot` 再续流。
- 每个事件可安全重复投递，前端按 `seq` 去重。

### 10.3 错误码

| 错误码 | 含义 | 可重试 |
|---|---|---|
| `CLI_NOT_FOUND` | 未找到 gemini | 否（需安装） |
| `CLI_VERSION_UNSUPPORTED` | 版本低于基线 | 否 |
| `ACP_HANDSHAKE_FAILED` | ACP 握手失败 | 是（可降级） |
| `AUTH_REQUIRED` | 未认证 | 否（需登录） |
| `MODEL_UNAVAILABLE` | 模型不可用 | 是（切换模型） |
| `GATEWAY_UNREACHABLE` | 网关/网络不可达 | 是 |
| `QUOTA_EXCEEDED` | 配额/限流 | 是（稍后） |
| `CONTEXT_TOO_LONG` | 上下文超限 | 是（压缩/新会话） |
| `TURN_LIMIT_EXCEEDED` | 回合上限（对应退出码 53） | 是 |
| `WORKSPACE_UNTRUSTED` | 目录未受信 | 否（需确认） |
| `PATH_FORBIDDEN` | 路径越界 | 否 |
| `PERMISSION_TIMEOUT` | 审批超时 | 是 |
| `RUNTIME_EXITED` | CLI 异常退出 | 是 |
| `TOO_MANY_SESSIONS` | 活跃会话达到并发上限 | 是（关闭其它会话） |
| `UPLOAD_TOO_LARGE` | 上传超限 | 否 |
| `INTERNAL` | 未归类错误 | 视情况 |

### 10.4 幂等与并发

- 提交 Turn 支持 `client_request_id`，重复提交返回同一 `turn_id`。
- 审批提交支持 `decision_id`，重复提交不改变结果。
- 会话级写操作使用数据库事务；跨会话操作互不阻塞。

---

## 11. 权限与安全

### 11.1 权限模型

1. **三层权限，优先级从高到低**：企业托管策略 → CLI 自身策略/审批模式 → Web 端用户选择。
2. Web 端永远不能扩大 CLI 授予的范围：只从 `session/request_permission` 提供的选项中选，不合成选项。
3. 审批模式与 CLI 一致：`default`、`auto_edit`、`yolo`、`plan`；默认 `default`。
4. 首版不提供 yolo 入口（见 Q-09）；如未来开放，启用需输入确认，界面常驻风险横幅，并在每次启动时重新确认（可配置记住，但不推荐）。
5. 审批超时：按“拒绝一次”处理并提示；绝不静默允许。
6. 规则记忆：仅记录用户明确选择的“始终允许/始终拒绝”，可随时删除；规则命中仍需受 CLI 策略约束。
7. 审计：记录时间、会话、工具、参数摘要、选项、决策来源（用户/超时/取消）。

### 11.2 威胁模型（简版 STRIDE）

| 威胁 | 场景 | 对策 |
|---|---|---|
| 欺骗 | 恶意网页通过 DNS rebinding 访问本地 API | 校验 `Host` 与 `Origin`；启动随机令牌；仅监听回环 |
| 篡改 | 恶意脚本篡改 SSE/消息 | 同源、CSP、令牌、输入校验 |
| 抵赖 | 用户否认执行过高危操作 | 审计日志与审批记录 |
| 信息泄露 | 凭据/对话进入日志或诊断包 | 脱敏、白名单字段、导出前预览 |
| 拒绝服务 | 超大上传/超长输出/事件洪泛 | 大小上限、截断、背压、超时 |
| 提权 | 路径穿越、符号链接逃逸、命令注入 | realpath 白名单、禁止拼接 shell、参数数组调用 |

### 11.3 本地 Web 安全

- 默认绑定 `127.0.0.1`；非回环绑定需显式参数并显示警告（首版不支持远程访问）。
- 启动时生成随机访问令牌，写入首个页面 URL 或 HttpOnly Cookie；所有 `/api/*` 校验令牌。
- 校验 `Origin`/`Referer` 必须为同源；拒绝跨站请求；不启用 CORS。
- 校验 `Host` 为 `127.0.0.1`/`localhost`/`[::1]`，防止 DNS rebinding。
- CSP：`default-src 'self'`，禁止内联脚本与远程资源（渲染库本地打包）。
- Markdown 渲染先经 DOMPurify；禁止原始 HTML；链接协议白名单；外链 `rel="noopener noreferrer"`。
- Mermaid 使用严格安全级别；禁用点击回调与外链加载。
- 静态资源不缓存敏感数据；日志与诊断包不含 Cookie/令牌/API Key。

### 11.4 文件与工具边界

- 所有文件 API 以 `realpath` 解析后必须位于已授权工作区根目录内；拒绝 `..`、符号链接逃逸与 UNC 越界。
- 上传：单文件 ≤ 25MB、每会话 ≤ 200MB；扩展名与 MIME 双重校验；图片重新编码前不解析元数据。
- 代码块一键执行首版不提供（P2），如提供需独立开关、二次确认、工作目录约束。
- 内置终端（如后续提供）需单独鉴权、默认关闭，并使用受限 shell。
- URL 抓取：仅 http/https；解析后拒绝回环、私网、链路本地、云元数据地址；每次重定向重新校验；限制大小与超时。

### 11.5 凭据与日志

- 不主动读取 `~/.gemini/` 下的凭据文件；不展示、不复制、不写入应用数据库。
- 子进程继承父进程环境变量是既有行为；应用不得打印或持久化环境变量值。
- 日志脱敏规则覆盖：`*_API_KEY`、`Authorization`、`Cookie`、`token`、`secret`、`password`、OAuth 凭据片段。
- 诊断包仅包含版本、能力、配置键名、错误摘要与截断日志；导出前可预览。

### 11.6 企业管控兼容

- 不写入 `~/.gemini/settings.json`、系统级配置与策略文件。
- 不覆盖 `GOOGLE_*`、`GEMINI_*`、`HTTPS_PROXY`、`NODE_EXTRA_CA_CERTS` 等变量。
- 会话级参数（模型、审批模式、沙箱）通过 CLI 参数或 ACP 方法传递，不落盘到 CLI 配置。
- M0 阶段与 IT 确认：托管设置加载顺序、网关变量名、证书注入方式、受信目录策略。
- 若检测到托管策略与 Web 端选择冲突，以 CLI 实际行为为准，并在界面说明原因。

---

## 12. 非功能需求

| 编号 | 需求 | 指标 |
|---|---|---|
| NFR-01 | 启动时间 | 服务就绪 < 3s（不含 CLI 登录与首次模型请求） |
| NFR-02 | 首字延迟 | 从 Turn 提交到首个 delta 渲染 p50 < 1.5s、p95 < 4s（不含上游排队） |
| NFR-03 | 事件延迟 | 后端收到事件到 SSE 推送 p95 < 100ms |
| NFR-04 | 并发会话 | 5 个并行会话稳定运行 30 分钟，无串流、无丢失 |
| NFR-05 | 消息规模 | 单会话 20,000 条事件/1,000 条消息仍可流畅滚动（虚拟列表） |
| NFR-06 | 内存 | 后端空闲 < 200MB；每活跃会话增量 < 100MB |
| NFR-07 | 数据库写入 | 事件批量写入 p95 < 50ms；WAL checkpoint 不阻塞 API |
| NFR-08 | 断线恢复 | 60s 断网重连成功率 ≥ 99%；事件不丢不重 |
| NFR-09 | 取消延迟 | 停止操作 3s 内 UI 确认，5s 内进程进入可清理状态 |
| NFR-10 | 优雅退出 | 收到退出信号 5s 内完成落库与进程清理 |
| NFR-11 | 平台 | Windows 10/11、macOS 13+、Ubuntu 22.04+ |
| NFR-12 | 运行时依赖 | Python ≥ 3.11；Node ≥ 20；Gemini CLI ≥ 0.72.0 |
| NFR-13 | 浏览器 | Chrome/Edge 120+、Firefox 120+、Safari 17+ |
| NFR-14 | 可访问性 | 键盘可完成核心流程；对比度满足 WCAG 2.1 AA 基础项 |
| NFR-15 | 可观测性 | 结构化日志、会话级错误率、Turn 耗时、审批耗时 |
| NFR-16 | 隐私 | 无遥测上报；默认不联网（除用户请求的 URL 抓取与 CLI 自身请求） |

---

## 13. 兼容性矩阵

| 维度 | 支持范围 | 验证方式 |
|---|---|---|
| Gemini CLI | 0.72.x（基线）；0.73+ 标记未验证 | M0 契约测试 + 每次升级回归 |
| Node.js | 20 / 22 / 24 | CI 矩阵 + 启动自检 |
| Python | 3.11 / 3.12 / 3.13 | CI 矩阵 |
| 认证 | OAuth / API Key / Vertex / 企业网关 | 手工矩阵（每类至少一台机器） |
| 模型 | CLI `--list-models` 返回项 + 路由模型 | 启动探测；不可用给出诊断 |
| 审批模式 | default / auto_edit / yolo / plan | 自动化 + 手工 |
| 操作系统 | Windows 10/11、macOS 13+、Ubuntu 22.04+ | CI + 真机 |
| 工作区 | 本地磁盘；UNC/网络盘标记实验性 | 手工验证 |

---

## 14. 里程碑与退出标准

> 不使用时间预估，以可验证的退出标准（DoD）推进；未满足 DoD 不进入下一阶段。

### M0 协议与管控验证（最高优先级）

产出：可复现的 ACP 调用脚本、脱敏事件样例、风险结论。

DoD：

- [ ] `gemini --acp` 握手成功，记录协议版本与能力矩阵。
- [ ] `session/new` → `session/prompt` → 流式 `session/update` → `stopReason` 全链路跑通。
- [ ] `session/request_permission` 可弹出并回传四种决策，工具行为符合预期。
- [ ] `session/cancel` 能中断执行并返回 `cancelled`。
- [ ] `session/load` 或 `session/resume` 行为明确；不支持时有降级方案。
- [ ] 未受信工作区的真实行为明确（报错/提示/自动信任），形成处理方案。
- [ ] 认证方式（OAuth/API Key/Vertex/网关）至少各验证一种；确认不需要读取凭据文件。
- [ ] `--list-models`、`--version`、`--sandbox`、`--policy` 行为与文档一致。
- [ ] headless `stream-json` 事件样例与退出码（0/1/42/53）验证完成。
- [ ] Windows 下进程树清理方案验证通过。

### M1 最小可用骨架

DoD：

- [ ] 一条命令启动，浏览器可访问；数据目录与单实例锁生效。
- [ ] 新建会话、单轮对话、流式渲染、停止生成可用。
- [ ] 事件落库与 JSONL 归档；刷新后可恢复历史。
- [ ] SSE 断线重连与 `Last-Event-ID` 续传通过测试。
- [ ] 错误码与诊断页雏形可用。

### M2 P0 完整

DoD：

- [ ] 工具卡片、diff、计划、思考过程可视化完整。
- [ ] 审批闭环（含超时、多标签页、审计）通过场景测试。
- [ ] 会话状态机全部合法/非法迁移有测试覆盖。
- [ ] 本地安全基线（令牌、Origin/Host、CSP、XSS、路径白名单）通过检查。
- [ ] Windows/macOS/Linux 冒烟测试通过。

### M3 P1 体验完善

DoD：

- [ ] 会话列表/搜索/导出、文件引用、图片与文档输入可用。
- [ ] Markdown/Mermaid/代码高亮渲染通过样例集。
- [ ] 模型与模式切换、生效配置、扩展只读展示可用。
- [ ] 中英文、主题、快捷键、空/错/加载态完成。
- [ ] 诊断包脱敏检查通过。

### M4 发布

DoD：

- [ ] `uvx` 与 `pip install` 两种方式安装成功。
- [ ] README、使用说明、安全声明、故障排查文档完成。
- [ ] CI 矩阵（OS × Python × Node）全绿。
- [ ] 升级/回滚流程演练通过；已知问题清单公开。
- [ ] 许可与第三方 NOTICE 合规。

---

## 15. 测试与发布

### 15.1 测试层次

| 层次 | 范围 | 工具 |
|---|---|---|
| 单元测试 | 解析器、状态机、路径校验、脱敏、错误归类 | pytest |
| 契约测试 | ACP 请求/响应/通知、headless 事件、退出码 | pytest + 脱敏录制的 JSON 夹具 |
| 集成测试 | Fake Gemini CLI（脚本模拟 ACP）覆盖正常/异常/取消/超时 | pytest-asyncio |
| 端到端 | 新建→对话→审批→停止→重连→导出 | Playwright（可选） |
| 安全测试 | 路径穿越、XSS、SSRF、Origin/Host、超大输入 | 专用用例集 |
| 性能测试 | 5 并发、2 万事件、断线重连、长会话滚动 | 压测脚本 |
| 升级测试 | 0.72.x → 新版本回归 | CI 定时任务 |

### 15.2 契约夹具与 Mock

- 所有真实 CLI 录制数据必须脱敏（去除路径中的用户名、Token、企业域名）。
- `Fake Gemini CLI` 实现最小 ACP：握手、new/load/prompt、update、permission、cancel，可注入延迟与错误。
- 契约测试对字段做“宽松解析”：未知字段忽略，缺失必需字段报错并归类。

### 15.3 CI 矩阵

- OS：Windows Server 2022、macOS 14、Ubuntu 22.04。
- Python：3.11、3.12、3.13。
- Node：20、22、24（仅安装 Gemini CLI 与运行契约冒烟）。
- 静态检查：ruff、mypy（可选）、前端 eslint（无构建也可用）。
- 安全扫描：依赖漏洞、密钥泄漏扫描。

### 15.4 发布与回滚

- 版本遵循 SemVer；补丁版本可自动升级，次版本需阅读变更说明。
- 数据迁移只前进不后退；回滚需从备份恢复，文档写明步骤。
- 启动时检查数据库版本，高于当前程序则拒绝启动并提示升级程序。
- 发布渠道：内部 PyPI/镜像源优先；同时支持本地 wheel 安装。

---

## 16. 风险与对策

| 风险 | 影响 | 概率 | 对策 |
|---|---|---|---|
| ACP 协议演进/字段变更 | 解析失效、功能不可用 | 中 | 能力探测、宽松解析、契约测试、版本基线 |
| Gemini CLI 版本快速迭代 | 参数或行为变化 | 高 | 锁定验证版本；启动自检；未验证版本降级提示 |
| Headless 审批受限 | 降级模式功能残缺 | 高 | 仅允许 plan/auto_edit；明确标识；优先修复 ACP |
| 未受信工作区阻塞 | 无法开始对话 | 中 | M0 验证；引导 CLI 信任；不默认 skip-trust |
| 企业网关/证书差异 | 请求失败 | 中 | 不覆盖环境；诊断页展示键名；IT 联调 |
| Windows 进程与编码问题 | 孤儿进程、乱码 | 中 | 进程树终止、UTF-8 强制、真机测试 |
| 大输出/长会话 | 浏览器卡顿、内存上涨 | 中 | 截断、虚拟列表、背压、上限 |
| 会话导入格式变化 | 导入失败 | 高 | 标注实验性；自有 DB 为事实源 |
| 复制参考项目代码的许可风险 | 合规问题 | 低 | 仅借鉴设计；如复制需保留 Apache-2.0 NOTICE |
| 用户误用 yolo | 数据被误改 | 中 | 二次确认、红色横幅、审计、默认关闭 |
| 内网无法访问 CDN | 页面样式/渲染失败 | 中 | 所有前端资源本地打包 |

---

## 17. 开放问题与建议

> 说明：“建议结论”是技术与产品侧推荐，括号内为仍需确认的角色。未获确认前按建议执行，避免阻塞 M0/M1；确认后把状态改为“已决策”并记录结论。

### 17.1 建议结论汇总

| 编号 | 问题 | 建议结论 | 状态 |
|---|---|---|---|
| Q-01 | 企业托管设置的加载路径与优先级 | 采用官方 7 层优先级；应用只读探测、不合并、不写回；以 CLI/ACP 实际能力为准 | 建议采纳（待 IT 确认实际路径） |
| Q-02 | Web 端是否展示/切换非默认模型 | P0 只读展示；P1 仅允许在 CLI 返回的模型列表中切换；禁止自由输入 | 建议采纳 |
| Q-03 | 未受信目录如何处理 | 默认阻断并引导，不自动使用 `--skip-trust`；企业受信目录由 IT 维护 | 建议采纳（待 M0 实测） |
| Q-04 | 首版是否需要内置终端 | 首版不做，列入 P2；优先用工具卡片加外部终端满足需求 | 建议采纳 |
| Q-05 | 是否启用 ACP fs/terminal 代理 | 首版不启用；先验证工具事件中的 diff 是否足够；不足时再分阶段启用只读 fs | 建议采纳（待 M0 验证） |
| Q-06 | 数据保留期与备份责任 | Web 自有数据默认保留 90 天且可配置；附件随会话清理；备份由用户/IT 负责 | 建议采纳（待 IT 确认合规要求） |
| Q-07 | 正式产品名与商标合规 | 不使用 “Gemini” 作为产品/包/命令名；采用中性名并加非官方声明 | 建议采纳 |
| Q-08 | 是否支持远程/移动访问 | 首版不做；未来作为独立高风险模式，需 TOTP、指定网卡、TLS 与安全评审 | 建议暂缓 |
| Q-09（新增） | 首版是否提供 yolo 入口 | 不提供；仅保留 default/auto_edit/plan，且以 CLI 返回模式为准 | 建议采纳 |
| Q-10（新增） | Gemini CLI 支持周期与替代产品 | M0 确认许可类型与支持周期；Runtime 抽象为适配层，避免绑定单一 CLI | 建议采纳（待 IT/产品确认） |

### 17.2 逐项建议

#### Q-01 企业托管设置的加载路径与优先级

- **建议**：直接采用 Gemini CLI 官方 7 层优先级，应用不实现合并逻辑。
- **官方顺序（低到高）**：硬编码默认值 → `system-defaults.json` → `~/.gemini/settings.json` → `<项目>/.gemini/settings.json` → 系统覆盖 `settings.json` → 环境变量/`.env` → 命令行参数。
- **路径**：
  - Windows：`C:\ProgramData\gemini-cli\system-defaults.json` 与 `C:\ProgramData\gemini-cli\settings.json`
  - macOS：`/Library/Application Support/GeminiCli/system-defaults.json` 与 `/Library/Application Support/GeminiCli/settings.json`
  - Linux：`/etc/gemini-cli/system-defaults.json` 与 `/etc/gemini-cli/settings.json`
  - 覆盖变量：`GEMINI_CLI_SYSTEM_DEFAULTS_PATH`、`GEMINI_CLI_SYSTEM_SETTINGS_PATH`；`GEMINI_CLI_HOME` 可改变用户目录。
- **落地**：新增只读 `ManagedSettingsProbe`，记录文件存在性、可读性、mtime、SHA-256 与命中的配置键名；不计算最终值，不展示配置值，不读取凭据。审批模式/模型/MCP 等能力以 ACP `initialize`、`session/new` 与 `gemini --list-models` 返回为准。
- **注意**：文件之间系统覆盖最高，但环境变量和 CLI 参数整体优先级更高；因此应用必须禁止透传高危参数（见 Q-09）。
- **验证**：无托管文件、有系统覆盖、环境变量改路径、文件不可读、JSON 损坏、路径含中文/空格六类用例。

#### Q-02 模型展示与切换

- **建议**：P0 只展示“当前实际模型 + 来源”，不做切换；P1 允许切换，但只能从 CLI 返回的模型列表中选择，禁止自由输入模型名。
- **理由**：CLI 参数优先级最高，任意 `-m` 会越过托管默认模型；模型可用性还受网关、项目与配额约束。
- **落地**：`/api/models` 只返回 CLI 探测结果；切换优先 `unstable_setSessionModel`，失败则提示新建会话；检测到托管层固定模型时禁用切换并说明原因；记录切换审计。
- **验证**：托管固定模型、模型列表为空、切换失败、第三方路由模型。

#### Q-03 未受信目录

- **建议**：默认阻断，不自动 `--skip-trust`；给出可复制的 CLI 信任指引，并允许用户改选其他目录。
- **可选降级**：若 M0 验证 ACP 在未受信目录下支持只读运行，则提供“以 plan 模式只读继续”；不提供写操作。
- **边界**：企业 `trustedFolders` 由 IT 或用户在 CLI 中维护，应用只读展示，不写入。
- **验证**：ACP 与 headless 在未受信目录的真实行为、Windows ACL、网络盘。

#### Q-04 内置终端

- **建议**：首版不做，列入 P2。
- **理由**：需要处理 PTY/ConPTY、跨平台、会话隔离、命令审计与权限边界；工具卡片已能展示命令、退出码与输出，外部终端可满足交互式需求。
- **若后续启用**：独立开关、WebSocket、每会话受限 shell、默认关闭、命令审计、与审批模式联动。

#### Q-05 ACP fs/terminal 代理

- **建议**：首版 `initialize` 不声明 fs 与 terminal 能力，保持 Gemini CLI 原生工具行为，避免应用变成第二套权限边界。
- **分阶段**：
  1. M0 采集真实工具事件，确认 `tool_call_update` 是否包含 diff、路径与状态；
  2. 若 diff 足够，维持不启用；
  3. 若不足，第二阶段只启用 `fs/read_text_file`（只读，白名单）；
  4. 写入代理与 terminal 代理需单独安全评审后再议。
- **验证**：大文件、二进制、重命名、删除、工作区外路径、符号链接。

#### Q-06 数据保留与备份

- **建议**：Web 自有数据默认保留 90 天，可在设置中改为 30/90/180 天或永久；附件默认随会话删除；审计日志保留 180 天。
- **责任**：应用提供导出与数据目录说明；备份由用户或 IT 负责，不做自动云备份。
- **注意**：Gemini CLI 自身的 `general.sessionRetention`（默认 30 天）是 CLI 侧策略，应用不修改、不假设；两者分别计算。
- **落地**：启动时执行一次清理任务；删除会话级联清理 DB、JSONL 与附件；清理前可导出。

#### Q-07 命名与商标

- **建议**：产品名、Python 包名、命令名都不使用 “Gemini”，改用中性名称（如 Agent Desk 一类，最终名需检索）；描述中可写 “local web UI for Gemini CLI”。
- **配套**：关于页声明“非 Google 官方产品”；发布前做商标与 PyPI 名称检索；若复用 CCW Desk 代码，保留 Apache-2.0 许可与 NOTICE。
- **验证**：名称可用性检索、法务确认、安装包与命令不冲突。

#### Q-08 远程/移动访问

- **建议**：首版不做，保持仅监听回环地址。
- **若未来启用**：独立高风险开关；绑定指定单一内网 IP，禁止 `0.0.0.0`；TOTP + 短期会话；TLS 或反代；速率限制、登录失败锁定、设备撤销、审计；移动端只做响应式，不做原生 App。
- **验证**：安全评审与渗透测试通过后再开放。

#### Q-09（新增）yolo 入口

- **建议**：首版 UI 不提供 yolo，只提供 default/auto_edit/plan，并以 CLI 实际返回的模式列表为准。
- **理由**：CLI 参数优先级最高，Web 端传 `--yolo` 会绕过托管层的 `security.disableYoloMode`；企业场景应以最小权限为默认。
- **若后续保留**：仅作为隐藏的高级开关；需输入确认、常驻红色横幅、每次启动重新确认、完整审计；托管环境强制禁用。

#### Q-10（新增）Gemini CLI 支持周期与替代产品

- **建议**：M0 与 IT 确认单位使用的许可类型、Gemini CLI 支持周期与升级路径；同时把 Runtime 设计为可替换适配层（ACP 主通道、headless 降级），避免业务代码绑定单一 CLI。
- **背景**：官方文档已提示免费版与 Google One 用户被 Antigravity CLI 替代；企业/付费许可的实际支持范围需单独确认。
- **落地**：适配层暴露统一事件模型与能力探测；未来新增 CLI 只需实现新的 Adapter，不影响会话、存储与前端。
- **验证**：M0 输出“许可类型 + 支持周期 + 替代方案”结论，纳入技术路线决策。

---

## 18. 附录

### 附录 A：Gemini CLI 参数基线（本机 0.72.1 实测）

| 参数 | 说明 |
|---|---|
| `--acp` | ACP 模式（`--experimental-acp` 已弃用） |
| `-p, --prompt` | 非交互模式；stdin 内容会追加到 prompt |
| `-i, --prompt-interactive` | 执行后继续交互 |
| `-m, --model` | 指定模型 |
| `-o, --output-format` | `text` / `json` / `stream-json` |
| `--approval-mode` | `default` / `auto_edit` / `yolo` / `plan` |
| `-y, --yolo` | 自动批准所有工具（高风险） |
| `-s, --sandbox` | 沙箱运行 |
| `--policy` / `--admin-policy` | 策略文件/目录 |
| `--allowed-mcp-server-names` | 限制可用 MCP |
| `-e, --extensions` | 指定扩展 |
| `-r, --resume` | 恢复会话（`latest` 或序号） |
| `--session-id` / `--session-file` | 指定会话 ID / 从文件载入 |
| `--list-sessions` / `--delete-session` | 会话管理 |
| `--include-directories` | 附加目录 |
| `-w, --worktree` | 在 Git worktree 中启动 |
| `--skip-trust` | 跳过目录信任（默认不使用） |
| `--raw-output` | 关闭输出净化（高风险） |
| `--list-models` | 列出模型 |
| `gemini mcp / extensions / skills / hooks / models / gemma` | 管理子命令 |

### 附录 B：工具名映射（初版，M0 校准）

| Gemini 工具（示例） | 内部类型 | UI 图标/颜色 | 备注 |
|---|---|---|---|
| `read_file` / `read_many_files` | read | 蓝 | 展示路径与行范围 |
| `write_file` / `replace` | edit | 橙 | 生成 diff |
| `run_shell_command` | execute | 红 | 展示命令、退出码、stdout/stderr |
| `glob` / `list_directory` | search | 青 | 展示匹配数 |
| `grep_search` / `search_file_content` | search | 青 | 展示命中片段 |
| `web_fetch` | fetch | 紫 | 展示 URL 与状态码 |
| `google_web_search` | fetch | 紫 | 展示查询与来源 |
| `memory` / `save_memory` | other | 灰 | 展示写入内容摘要 |
| `todo_write` | other | 灰 | 转为计划清单 |
| `mcp__<server>__<tool>` | other/mcp | 灰 | 展示服务器与工具名 |
| 未知 | other | 灰 | 折叠原始 JSON |

### 附录 C：CCW Desk 功能对照

| CCW Desk 功能 | 本项目 | 说明 |
|---|---|---|
| 多轮对话 / 流式输出 | 纳入 P0 | ACP 主通道 |
| 工具调用可视化 | 纳入 P0 | 含 diff 与计划 |
| 交互审批 | 纳入 P0 | 本项目重点补齐 |
| `@` 文件引用 | 纳入 P1 | 明确路径/内容模式 |
| Slash 命令 | 纳入 P1 | 区分本地命令与 Agent 命令 |
| 会话列表/恢复/导出 | 纳入 P1 | 自有 DB 为事实源 |
| 文档上传/URL 抓取 | 纳入 P1 | 含 SSRF 与大小限制 |
| Markdown/高亮/Mermaid | 纳入 P1 | 本地资源 |
| 思考过程 | 纳入 P1 | 依赖 CLI 是否推送 |
| Git worktree/回滚 | 不纳入 | P2 |
| Agent Loop | 不纳入 | P2 |
| MCP 管理面板 | 不纳入 | P2（只读展示纳入 P1） |
| 移动访问/Webhook | 不纳入 | P2 |
| 内置终端 | 不纳入 | 视需求评估 |

### 附录 D：M0 验证清单

- [ ] ACP 握手与能力矩阵
- [ ] 正常对话与多轮上下文
- [ ] 工具调用与结果事件完整性
- [ ] 审批四种决策与超时
- [ ] 取消与进程清理
- [ ] 会话恢复/载入
- [ ] 未受信目录行为
- [ ] 认证方式与网关继承
- [ ] 模型列表与切换
- [ ] headless 降级事件与退出码
- [ ] Windows 编码与进程树
- [ ] 大输出与异常恢复
- [ ] 托管设置路径、优先级与不可读/损坏文件的探测（Q-01）
- [ ] 许可类型、Gemini CLI 支持周期与替代方案结论（Q-10）

---

**下一步**：按 M0 清单完成 ACP 实测，把真实事件样例与结论回填到第 4、8、10 章；确认 Q-01/Q-03/Q-05 后再进入 M1 编码。
