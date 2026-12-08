# M0 技术验证报告

**版本**：v0.1
**日期**：2026-12-07
**状态**：进行中（协议层已验证，管控/降级/夹具待补）
**关联**：[ACP 契约说明 v0](./acp-contract.md)、[决策日志](./decision-log.md)

---

## 1. 环境与版本

| 项 | 值 |
|---|---|
| Gemini CLI | 0.72.1（npm 全局，`%APPDATA%/npm/gemini`） |
| Node.js | 24.16.0 |
| Python | 3.14.5 |
| OS | Windows 11 Enterprise 10.0.26200 |
| 认证/网关 | 网关生效（见 §4 管控结论） |

> 单个 `gemini --acp` 常驻进程的 RSS（initialize 后空闲态）：**约 380MB**（2 个 node 进程，最大 223MB）。据此 M1 的 `max_concurrent_sessions` 默认值应从 8 下调——8 会话 ≈ 3GB 内存，建议默认 4、上限可配。

## 2. 逐项 AC 结果

| 编号 | 验收项 | 状态 | 说明 |
|---|---|---|---|
| AC-M0-01 | ACP 握手 | ✅ 通过 | Windows 连续多次成功，`protocolVersion=1` |
| AC-M0-02 | 能力矩阵 | ✅ 通过 | 全部计划方法探测完成，见契约 §3 |
| AC-M0-03 | 多轮对话 | ⚠️ 部分 | 单轮、两轮（load 场景）跑通；未做 20 轮压力 |
| AC-M0-04 | 审批决策 | ⚠️ 部分 | `allow_once` 全链路通过；`allow_always`/`reject_once`/`reject_always` 未逐一实测 |
| AC-M0-05 | 取消 | ❌ 负面结论 | `session/cancel`/`cancel` 均不存在，本 AC 无法达成（见 §3） |
| AC-M0-06 | 会话载入 | ⚠️ 部分 | `session/load` 可用但不回放历史（见 §3） |
| AC-M0-07 | 未受信目录 | ❌ 未验证 | 需真实未受信目录 + IT 环境 |
| AC-M0-08 | 认证与网关 | ⚠️ 部分 | 网关生效；OAuth/API Key/Vertex 未逐一实测 |
| AC-M0-09 | 托管设置探测 | ✅ 通过 | 6 类用例 + 真实探测（发现 `~/.gemini/settings.json` 有 model/security 键，见 §4） |
| AC-M0-10 | Headless 降级 | ✅ 通过 | stream-json 事件 + 退出码 0/1；42 未复现（见 §3.4） |
| AC-M0-11 | 夹具脱敏 | ✅ 完成 | 4 份脱敏夹具（initialize/tool_diff/permission/headless）已生成，路径已替换为 `/workspace` 占位 |
| AC-M0-12 | Windows 清理 | ✅ 通过 | `taskkill /T /F` 兜底，重复验证孤儿进程 0 |
| AC-M0-13 | 决策完整度 | ⚠️ 部分 | Q-05 已决策；Q-01/Q-03/Q-10 待 IT 确认 |

> 说明：状态为「❌」的项不是失败，而是**尚未执行**。按 M0 文档「不以未验证替代通过」，如实标注，不伪造证据。

## 3. 审批、取消、恢复结论

### 3.1 审批（✅ 形状已验证）

- `session/request_permission` 是 Agent 反向请求（带 `id`），结构见契约 §2.5。
- 正确响应：`{"outcome":{"outcome":"selected","optionId":<optionId>}}`。
- optionId/kind 映射：`proceed_always`=allow_always、`proceed_once`=allow_once、`cancel`=reject_once。
- **全链路（请求→allow_once→工具 completed→end_turn）已跑通**。
- 待补：allow_always / reject_once / reject_always 逐一行为验证（M0 收尾或 M2 前完成）。

### 3.2 取消（❌ 负面结论）

- `session/cancel` 与 `cancel` 都返回 `-32601 Method not found`。
- **gemini 0.72.1 的 ACP 无取消方法**。FR-07 的实现路径改为「终止进程树 → interrupted」。

### 3.3 载入/恢复（⚠️ 部分，含负面结论）

- `session/load` 方法存在，返回 `{modes, models}`。
- **不回放对话历史**，只通过 `user_message_chunk` 注入 `<session_context>`（日期/OS/tmp/工作区/目录结构）。
- 会话历史必须以应用自有 SQLite/JSONL 为事实源（PRD 9.3 得到印证）。

### 3.4 Headless 降级（✅ 事件与退出码）

- `gemini -p "<prompt>" --output-format stream-json --approval-mode plan` 跑通，事件类型：`init`、`message`（user/assistant）、`tool_use`、`tool_result`、`result`。
- `init` 事件含 `session_id` 与 `model`（本机 `deepseek-flash`）；`result` 事件含 `stats`（token/耗时/工具次数/模型明细）。
- 退出码：`0` 正常；`1` 通用/API 错误。
- **`-p` 必须带 prompt 参数值**（gemini 0.72.1 不接受仅 stdin 传参）——M0 文档 4.9 的 stdin 示例需修正。
- **退出码 42（输入参数错误）未复现**：`--nonexistent-flag` 返回的是退出码 1，不是 42。PRD 4.3 的退出码表需以 0.72.1 实测更新。

## 4. 管控结论（Q-01 / Q-02 / 认证）

- **网关已生效**：`session/new` 返回的 `models.currentModelId = "deepseek-flash"`，且不在 `availableModels` 列表内——说明托管网关把模型路由到列表外模型。
- **托管探测发现**：系统级文件（`system-defaults.json`/`settings.json`）与项目级文件均不存在，但**用户级 `~/.gemini/settings.json` 存在，键名为 `model` 与 `security`**——很可能是 deepseek-flash 路由的来源（按 Q-01 只读键名，不读值）。
- **对 Q-02 的影响**：「当前生效模型」必须取 `currentModelId`，不能只在 `availableModels` 里查找；模型切换要以网关/托管策略为准。
- 系统级托管设置文件探测（6 类用例）、未受信目录、多认证方式实测：**待 IT 环境**，见决策日志 Q-01/Q-03。

## 5. Windows 适配结论

| 现象 | 结论 |
|---|---|
| npm 全局命令 `gemini` 无法被 `create_subprocess_exec` 找到 | 需 `shutil.which` 解析出 `gemini.CMD`（见契约 §0） |
| `.cmd` shim 残留 `cmd.exe` 孤儿进程 | `taskkill /PID <pid> /T /F` 始终兜底后，孤儿进程 0 |
| execute 工具输出中文乱码 | UTF-8 被按 CP1252 解码，M1/M2 需编码归一化 |
| node-pty `AttachConsole failed` | 非致命，命令仍正常执行 |
| `proc.wait()` 在外部 taskkill 后检测延迟 | Windows Proactor 现象，非真实泄漏 |

## 6. 对 M1 的影响与未解决问题

### 直接影响（必须按此实现）

1. **取消**：FR-07 无 ACP 取消，主路径 = 终止进程树 → `interrupted` → 重建会话。
2. **会话恢复**：历史以自有 DB/JSONL 为准；`session/load` 仅恢复工作区上下文。
3. **cwd 绝对路径**：`session/new`/`session/load` 必须传 `realpath` 绝对路径。
4. **模式 ID 驼峰**：适配层映射 `autoEdit` ↔ CLI `--approval-mode auto_edit`。
5. **当前模型**：取 `currentModelId`，不依赖 `availableModels`。
6. **进程树清理**：复用 `shutil.which` 解析 + `taskkill /T /F` 兜底（已在 `spike/common/process.py`）。
7. **编码归一化**：execute 输出需处理 Windows 乱码。
8. **事件模型补项**：`usage_update`（上下文窗口）、`user_message_chunk` 纳入内部事件。

### 未解决问题（待补，依赖 IT 环境，不阻塞 M1）

- 未受信目录行为（ACP + headless）。
- 审批四种决策（allow_always/reject_once/reject_always）逐一实测 + 超时行为。
- 多轮对话 20 轮压力测试。
- 退出码 42/53 的稳定复现。
- 多认证方式（OAuth/API Key/Vertex）逐一实测。
- 夹具回放一致性（10 次回放序列一致）。

## 7. 风险清单

| 风险 | 当前状态 | 应对 |
|---|---|---|
| ACP 无取消方法 | 已确认 | FR-07 走进程树终止，状态机保留 `cancelling→interrupted` 兜底 |
| `session/load` 不回放历史 | 已确认 | 自有 DB 为事实源，`session/load` 仅恢复上下文 |
| 网关路由到列表外模型 | 已确认 | `currentModelId` 为准，切换受托管约束 |
| Windows 编码乱码 | 已确认 | M1/M2 编码归一化 + 真机测试 |
| 未受信目录/托管探测/headless 未验证 | 未验证 | M0 收尾补齐，不阻塞 M1（见决策日志） |
| 审批决策仅验证 allow_once | 部分 | M2 前补齐四种决策 + 超时用例 |

---

**结论**：ACP 主通道的**核心协议假设已验证成立**（握手/建会话/发消息/流式/审批/载入全链路可用），且 diff 无需 fs 代理；两个负面结论（无取消、load 不回放历史）已明确并落到 M1 实现路径。headless 降级、托管探测、RSS、脱敏夹具已补齐；未受信目录、多认证、审批四种决策、退出码 42/53 复现**依赖 IT 环境，待补但不阻塞 M1**（M1 依赖的契约已在 acp-contract.md 冻结）。
