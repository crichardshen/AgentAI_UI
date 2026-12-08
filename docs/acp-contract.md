# ACP 契约说明 v0

**版本**：v0
**日期**：2026-12-07
**状态**：M0 已实测（本机 gemini CLI 0.72.1）
**用途**：M1 适配层（`RuntimeAdapter` / `AcpRuntime`）的**唯一引用来源**，禁止在业务代码中散落硬编码方法名。

---

## 0. 环境与验证方式

| 项 | 值 |
|---|---|
| Gemini CLI | 0.72.1（npm 全局，`%APPDATA%/npm/gemini`） |
| Node.js | 24.16.0 |
| Python | 3.14.5 |
| OS | Windows 11 |
| 验证方式 | `spike/acp_probe.py` 的 `handshake`/`turn`/`cancel`/`load` 子命令，对真实 CLI 逐方法探测 |

> 说明：本契约只覆盖 `initialize` 返回能力中声明的方法；未声明或未实测的方法一律按「不支持」处理，不得猜测。

---

## 1. 传输层

- stdio 上的 **JSON-RPC 2.0**，换行分隔 JSON 帧。
- 写入：`json.dumps(..., ensure_ascii=False) + "\n"`，立即 flush。
- 读取：按行 `json.loads`，单行上限 8MB；非 JSON 行只进日志（限长、脱敏），不解析为内容。
- 三类帧路由：
  1. **响应**：带 `id` 且命中本地 pending 请求 → 完成对应 Future。
  2. **Agent 反向请求**：带 `id` 但不命中本地 pending（如 `session/request_permission`）→ 交给审批/文件/终端 Handler。
  3. **通知**：无 `id`（如 `session/update`）→ 进事件总线。
- stderr 单独采集，按行限长、脱敏，只进日志不进内容流。

---

## 2. 方法表（实测）

### 2.1 initialize

请求：

```json
{
  "jsonrpc": "2.0", "id": 1, "method": "initialize",
  "params": {
    "protocolVersion": 1,
    "clientCapabilities": {
      "fs": { "readTextFile": false, "writeTextFile": false },
      "terminal": false
    }
  }
}
```

响应（关键字段）：

```json
{
  "protocolVersion": 1,
  "agentInfo": { "name": "gemini-cli", "title": "Gemini CLI", "version": "0.72.1" },
  "authMethods": [
    { "id": "oauth-personal", "name": "Log in with Google", "description": "..." },
    { "id": "gemini-api-key", "name": "Gemini API key", "description": "..." },
    { "id": "vertex-ai", "name": "Vertex AI", "description": "..." },
    { "id": "gateway", "name": "AI API Gateway", "description": "..." }
  ],
  "agentCapabilities": {
    "loadSession": true,
    "promptCapabilities": { "image": true, "audio": true, "embeddedContext": true },
    "mcpCapabilities": { "http": true, "sse": true }
  }
}
```

要点：
- `authMethods` 四种：OAuth / API Key / Vertex / 网关（与 PRD 4.4 一致）。
- **首版不声明 fs/terminal 能力**（Q-05 结论：diff 已足够，见 §5）。
- 响应**不含方法名清单**，方法名以本契约 §2 实测为准。

### 2.2 session/new

请求：

```json
{ "jsonrpc": "2.0", "id": 2, "method": "session/new",
  "params": { "cwd": "<绝对路径>", "mcpServers": [] } }
```

响应：

```json
{
  "sessionId": "<uuid>",
  "modes": {
    "availableModes": [
      { "id": "default", "name": "Default", "description": "Prompts for approval" },
      { "id": "autoEdit", "name": "Auto Edit", "description": "Auto-approves edit tools" },
      { "id": "yolo", "name": "YOLO", "description": "Auto-approves all tools" },
      { "id": "plan", "name": "Plan", "description": "Read-only mode" }
    ],
    "currentModeId": "default"
  },
  "models": {
    "availableModels": [ { "modelId": "...", "name": "...", "description": "..." }, ... ],
    "currentModelId": "<当前生效模型>"
  }
}
```

要点：
- **`cwd` 必须是绝对路径**。相对路径会相对子进程 cwd 二次拼接，报 `Directory does not exist`。
- **模式 ID 是驼峰 `autoEdit`**（不是 `auto_edit`）。CLI `--approval-mode` 旗标用下划线 `auto_edit`，两套命名，适配层要映射。
- `currentModelId` 可能与 `availableModels` **不一致**：本机 `availableModels` 只列 gemini 系列，但 `currentModelId = "deepseek-flash"`——托管网关把模型路由到了列表外模型。**「当前生效模型」必须取 `currentModelId`，不能只在列表里找**（Q-02 关键）。

### 2.3 session/set_mode

请求：

```json
{ "jsonrpc": "2.0", "id": 3, "method": "session/set_mode",
  "params": { "sessionId": "...", "modeId": "autoEdit" } }
```

响应：`{}`（空对象），并推一条 `session/update`：

```json
{ "sessionId": "...", "update": { "content": { "type": "text", "text": "[MODE_UPDATE] autoEdit" } } }
```

要点：参数名是 **`modeId`**，不是 `mode`（传 `mode` 会报 Zod `invalid_type`）。

### 2.4 session/prompt

请求：

```json
{ "jsonrpc": "2.0", "id": 4, "method": "session/prompt",
  "params": { "sessionId": "...", "prompt": [ { "type": "text", "text": "..." } ] } }
```

响应（正常结束）：

```json
{
  "stopReason": "end_turn",
  "usage": {
    "inputTokens": 23734, "outputTokens": 212,
    "cachedReadTokens": 16896, "thoughtTokens": 95, "totalTokens": 23946
  },
  "_meta": { "quota": { "token_count": {...}, "model_usage": [ { "model": "...", "token_count": {...} } ] } }
}
```

要点：
- `stopReason` 已观察到 `"end_turn"`；取消/超时等值因无取消方法未观察到（见 §7）。
- **回合失败时响应可能为 `null`**（无 `stopReason`），M1 需容忍 null 响应。
- `usage` 为 token 用量；另有 `usage_update` 通知携带上下文窗口用量（见 §4）。
- `_meta.quota.model_usage[].model` 给出**实际生效模型**（本机为 deepseek-flash）。

### 2.5 session/request_permission（Agent → 客户端反向请求）

请求（带 `id`，客户端必须回应）：

```json
{
  "jsonrpc": "2.0", "id": 0, "method": "session/request_permission",
  "params": {
    "sessionId": "...",
    "options": [
      { "optionId": "proceed_always", "kind": "allow_always" },
      { "optionId": "proceed_once", "kind": "allow_once" },
      { "optionId": "cancel", "kind": "reject_once" }
    ],
    "toolCall": { "toolCallId": "...", "status": "pending", "title": "...", "content": [...], "locations": [...], "kind": "execute" }
  }
}
```

**正确响应形状**：

```json
{ "jsonrpc": "2.0", "id": 0, "result": { "outcome": { "outcome": "selected", "optionId": "proceed_once" } } }
```

要点：
- 响应必须是 `{"outcome": {"outcome": "selected", "optionId": <optionId>}}`。传 `{"optionId": ...}` 会报 Zod 错误（`outcome` 必填）。
- **只从 `options` 里按 `kind` 匹配 `optionId`，不合成 CLI 未提供的选项**。
- 观察到的 optionId/kind 映射：`proceed_always`=allow_always、`proceed_once`=allow_once、`cancel`=reject_once（本次无 reject_always 选项）。
- 审批请求携带完整 `toolCall`（含 pending 状态、diff 等）。

### 2.6 session/load

请求：

```json
{ "jsonrpc": "2.0", "id": 5, "method": "session/load",
  "params": { "sessionId": "...", "cwd": "<绝对路径>", "mcpServers": [] } }
```

响应：`{ "modes": {...}, "models": {...} }`（不含 `sessionId`），并推一条 `user_message_chunk` 注入会话上下文（见 §8）。

### 2.7 session/cancel —— **不支持**

`session/cancel` 与 `cancel` 均返回 `-32601 Method not found`。见 §7。

---

## 3. 能力矩阵

| 能力 | 状态 | 依据 |
|---|---|---|
| `initialize` | ✅ 支持 | 实测 |
| `session/new` | ✅ 支持 | 实测 |
| `session/set_mode` | ✅ 支持 | 实测 |
| `session/prompt` | ✅ 支持 | 实测 |
| `session/update`（通知） | ✅ 支持 | 实测 |
| `session/request_permission` | ✅ 支持 | 实测 |
| `session/load` | ✅ 支持 | 实测（`agentCapabilities.loadSession=true`） |
| `session/cancel` | ❌ 不支持 | 实测 `-32601` |
| `session/resume` | ⚠️ 未验证 | 未见该能力声明 |
| `unstable_setSessionModel` | ⚠️ 未验证 | 需 M0 后续探测 |
| fs 代理（`fs/read_text_file` 等） | ⚠️ 首版不启用 | Q-05：diff 已足够（§5） |
| terminal 代理 | ⚠️ 首版不启用 | — |
| 图片/音频 ContentBlock | ✅ prompt 能力声明 image/audio=true | 组装链路待 M3 实现 |
| MCP（http/sse） | ✅ 能力声明 | 会话级透传 P2 |

---

## 4. session/update 事件表

信封固定为：

```json
{ "sessionId": "...", "update": { "sessionUpdate": "<事件类型>", ...其他字段... } }
```

| 事件类型（`sessionUpdate`） | 关键字段 | 归一化到内部事件 |
|---|---|---|
| `agent_message_chunk` | `update.content = {type:"text", text}` | `message.delta` |
| `agent_thought_chunk` | `update.content = {type:"text", text}`；**首段被 CLI 掩码为 `****`** | `thought.delta` |
| `tool_call` | `toolCallId, status, title, content, locations[{path}], kind` | `tool.start` |
| `tool_call_update` | 同上 + 终态 status | `tool.update` / `tool.end` |
| `usage_update` | `update.used, update.size`（**上下文窗口用量**，非 token） | `usage`（上下文窗口维度） |
| `available_commands_update` | `update.availableCommands[{name, description}]` | `commands.update` |
| `user_message_chunk` | `update.content`；`session/load` 时携带 `<session_context>` | 用户消息回显 |
| 未知事件 | — | `unknown`（折叠原始数据，不断流） |

注意：
- `agent_thought_chunk` 内容带 `****` 掩码前缀，M2「思考折叠区」要预期内容不完整。
- `usage_update`（上下文窗口 used/size）是 PRD 事件表里**没有**的一项，M1 事件模型需补。
- `agent_thought_chunk`/`agent_message_chunk` 高频碎片，M1 按 50ms 节流合并。

---

## 5. 工具调用与 diff

### 5.1 kind 与状态

| kind | 示例工具 | 状态流转 |
|---|---|---|
| `read` | read_file | `in_progress` → `completed`/`failed` |
| `edit` | write_file / replace | `pending`（待审批）→ `completed`/`failed`；autoEdit 模式 `in_progress` → `completed` |
| `execute` | run_shell_command | `pending`（待审批）→ `completed`/`failed` |
| `search` | glob | `in_progress` → `completed` |

### 5.2 diff 结构（Q-05 结论：无需 fs 代理）

编辑工具的 diff 在 `content[]` 里：

```json
"content": [
  { "type": "diff",
    "path": "<绝对路径>",
    "oldText": "...", "newText": "...",
    "_meta": { "kind": "modify" } }
]
```

- `_meta.kind` 已观察到 `modify`（修改）与 `add`（新增）。
- **审批模式（default）下，edit 工具的 `tool_call`（status=pending）就带 diff**，用户可在审批前看到改什么；autoEdit 模式下 diff 出现在 `tool_call_update`（completed）。
- diff 是**整文件 oldText/newText**，M2 需自行生成行级 unified diff。

### 5.3 其他 content 类型

| 场景 | content 结构 |
|---|---|
| execute 工具声明（tool_call） | `{type:"content", content:{type:"text", text:"<命令/说明>"}}` |
| execute 工具输出（tool_call_update completed） | `{type:"content", content:{type:"text", text:"<命令 stdout>"}}` |
| 工具失败（tool_call_update failed） | `{type:"content", content:{type:"text", text:"<错误信息>"}}` |
| read 工具结果 | `content: []`（**文件内容不下发**，只能拿到 `locations.path` + 事后读文件） |

> ⚠️ **Windows 编码**：execute 工具输出的中文是乱码（UTF-8 内容被按 CP1252 解码），M1/M2 需做编码归一化。

---

## 6. 审批

- 触发：default 模式下 edit/execute 工具发 `session/request_permission`；read/search 不触发。
- 请求结构、optionId/kind 映射、响应形状见 §2.5。
- 超时语义、取消、多标签页、审计等在 M2 实现（M0 只验证协议形状）。
- 审批请求是 Agent 反向请求，客户端必须回应，否则回合挂起直到超时。

---

## 7. 取消（负面结论）

- **`session/cancel` 与 `cancel` 均不存在**（`-32601 Method not found`）。
- **对 M1 的影响**：FR-07「停止生成」没有优雅取消，只能：
  1. 置 `cancelling` → 尝试 `session/cancel`（未来版本可能支持）→ 3s 未返回；
  2. **终止 Runtime 进程树** → 置 `interrupted`，保留历史，下次提交重建会话。
- M1 状态机的 `cancelling→interrupted`（3s 兜底）成为实际主路径。

---

## 8. 载入/恢复（负面结论）

- `session/load` 方法存在，但**不回放对话历史**，只通过 `user_message_chunk` 注入 `<session_context>`：

```text
<session_context>
This is the Gemini CLI. We are setting up the context for our chat.
Today's date is ...  Operating system: win32
Temporary directory: C:\Users\<user>\.gemini\tmp\ws
Workspace Directories: <cwd>
Directory Structure: <目录树，最多 200 项>
</session_context>
```

- **对 M1 的影响**：FR-63「恢复会话/跨天续聊」**不能靠 `session/load` 拿历史**。会话历史以应用自己的 SQLite/JSONL 为唯一事实源（印证 PRD 9.3）。`session/load` 只用于恢复「工作区上下文」，用于「重连/重建 Runtime」场景。

---

## 9. 错误码、退出码与 stderr

### 9.1 JSON-RPC 错误

| code | 含义 | 实例 |
|---|---|---|
| `-32601` | Method not found | `session/cancel`、`cancel` |
| `-32603` | Internal error（参数校验失败等） | `session/set_mode` 传 `mode`、审批响应缺 `outcome`、`session/new` cwd 相对路径 |

错误 `data` 常为 Zod 校验信息，含 `path`（字段名）与 `message`，可用于归类。

### 9.2 已知 stderr 噪声（非致命）

- `Ripgrep is not available. Falling back to GrepTool.` —— 启动时。
- `[STARTUP] Phase 'cli_startup' was started but never ended.` —— 指标跳过。
- `node-pty ... AttachConsole failed` —— Windows 上 shell 工具的 ConPTY 无法 attach console，但命令仍正常执行。

---

## 10. M1 可直接使用的接口清单

| 用途 | 方法 | 参数 | 返回 |
|---|---|---|---|
| 握手 | `initialize` | `{protocolVersion:1, clientCapabilities:{fs:{readTextFile:false,writeTextFile:false},terminal:false}}` | `{protocolVersion, agentCapabilities, authMethods, agentInfo}` |
| 建会话 | `session/new` | `{cwd:<绝对路径>, mcpServers:[]}` | `{sessionId, modes, models}` |
| 切模式 | `session/set_mode` | `{sessionId, modeId}` | `{}` |
| 发消息 | `session/prompt` | `{sessionId, prompt:[{type:"text",text}]}` | `{stopReason, usage, _meta}` 或 `null` |
| 载入会话 | `session/load` | `{sessionId, cwd, mcpServers:[]}` | `{modes, models}` |
| 审批响应 | `session/request_permission` 的回执 | `{outcome:{outcome:"selected", optionId}}` | — |
| 停止 | ❌ 无 ACP 方法 | 终止进程树 | — |
| 事件流 | `session/update`（通知） | 见 §4 | — |

---

## 附录 A：命名差异汇总

| 概念 | ACP 实际值 | 文档/CLI 其他写法 |
|---|---|---|
| 建会话方法 | `session/new` | Gemini 文档写作 `newSession` |
| 载入方法 | `session/load` | 文档写作 `loadSession` |
| 模式 ID | `autoEdit`（驼峰） | CLI `--approval-mode auto_edit`（下划线） |
| 取消方法 | ❌ 不存在 | ACP 规范写作 `session/cancel` |

> 落地原则：适配层集中维护上述映射，业务代码零硬编码；`initialize` 返回能力中未声明的，一律降级不猜测。

---

## 附录 B：Headless 降级通道（stream-json）

`gemini -p "<prompt>" --output-format stream-json --approval-mode <mode>`，逐行 JSONL。

| 事件类型 | 关键字段 |
|---|---|
| `init` | `session_id`, `model`（本机 deepseek-flash） |
| `message` | `role`（user/assistant）, `content`（assistant 为流式 chunk） |
| `tool_use` | `tool_name`（如 `list_directory`，snake_case）, `tool_id`, `parameters` |
| `tool_result` | `tool_id`, `status`（success/error） |
| `result` | `status`, `stats`（total/input/output tokens、duration_ms、tool_calls、models 明细） |

退出码：`0` 成功；`1` 通用/API 错误。**`42`（输入参数错误）未复现**——`--nonexistent-flag` 实测返回 1。**`-p` 必须带 prompt 参数值**（不接受仅 stdin 传参）。

与 ACP 的语义映射见 PRD 8.4；注意 headless 工具名是 snake_case（`list_directory`），ACP `kind` 是 camelCase（`search`）。

---

**下一步**：本契约在 M0 完成后随 `docs/m0-report.md`、`docs/decision-log.md` 一并评审；Gemini CLI 升级（0.73+）时按此结构回归更新。
