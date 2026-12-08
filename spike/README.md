# spike/ — M0 协议与管控验证脚本

本目录是 M0 阶段的验证脚本，**不是产品代码**。用于确认 Gemini CLI 的 ACP / headless
真实行为，产出脱敏夹具与《ACP 契约说明》，为 M1 的 Runtime 与 Fake CLI 提供依据。

M0 结论已固化在 [`docs/acp-contract.md`](../../docs/acp-contract.md)、
[`docs/m0-report.md`](../../docs/m0-report.md)、[`docs/decision-log.md`](../../docs/decision-log.md)。

## 环境要求

- Python ≥ 3.11
- Node.js ≥ 20
- Gemini CLI 0.72.x（`gemini --version` 确认）

## 目录

| 路径 | 说明 |
|---|---|
| `acp_probe.py` | ACP 主验证脚本（子命令 handshake / turn / cancel / load） |
| `headless_probe.py` | headless `stream-json` 事件与退出码采集 |
| `managed_probe.py` | 托管设置只读探测（6 类用例 + 真实探测） |
| `rss_probe.py` | 单个 `gemini --acp` 进程树 RSS 测量 |
| `common/rpc.py` | 换行分隔 JSON-RPC 读写、id 路由、超时、Agent 反向请求 |
| `common/process.py` | 进程树启动与终止（Windows Job Object + taskkill / POSIX killpg） |
| `common/redact.py` | 脱敏与稳定映射 |
| `fixtures/raw/` | 原始报文（不提交，`.gitignore`） |
| `fixtures/redacted/` | 脱敏夹具（提交，供 M1 契约测试） |
| `reports/` | 运行产物与证据（不入库） |

## 运行

```powershell
# --- ACP 主通道 ---

# 握手与能力矩阵
python spike/acp_probe.py handshake --cwd .local/ws
python spike/acp_probe.py handshake --cwd .local/ws --declare-fs-readonly  # 对照：声明 fs 只读

# 建会话（不触发模型）
python spike/acp_probe.py turn --cwd .local/ws --session-only

# 单轮对话（流式 session/update）
python spike/acp_probe.py turn --cwd .local/ws --prompt "总结当前目录"

# 写操作 + 自动审批（验证 diff / 审批闭环）
python spike/acp_probe.py turn --cwd .local/ws --mode autoEdit --prompt "改文件"
python spike/acp_probe.py turn --cwd .local/ws --decision allow_once --prompt "追加一行"

# 取消（负面结论：session/cancel 不存在，见契约 §7）
python spike/acp_probe.py cancel --cwd .local/ws --cancel-after 5

# 会话载入（负面结论：不回放历史，见契约 §8）
python spike/acp_probe.py load --cwd .local/ws

# --- 降级 / 管控 / 度量 ---

# headless 事件与退出码
python spike/headless_probe.py --cwd .local/ws --prompt "总结当前目录"
python spike/headless_probe.py --cwd . --check-exit-codes

# 托管设置只读探测
python spike/managed_probe.py --cwd .
python spike/managed_probe.py --self-test   # 6 类用例

# 单会话 RSS 测量
python spike/rss_probe.py .local/ws

# 用 Fake CLI 或其它可执行文件覆盖 gemini 路径（用于确定性测试）
$env:AGENT_DESK_CLI_PATH = "python tests/fake_gemini/fake_acp.py"
python spike/acp_probe.py handshake --cwd .local/ws
```

## 约定（来自 M0 4.1）

- 只使用 Python 标准库；进程树如需 psutil 再作为 dev 依赖引入。
- stdout 专用于 JSON-RPC；stderr 单独采集，按行限长并脱敏。
- 所有脚本强制 UTF-8 输出（Windows 控制台默认 cp1252，脚本内已 `reconfigure`）。
- 原始报文默认不落库；脱敏夹具在 `fixtures/redacted/`，路径已替换为 `/workspace` 占位。

## 关键实测结论速查

| 结论 | 落点 |
|---|---|
| 方法名是 ACP 规范式 `session/new` 等（非 `newSession`） | 契约 §2 |
| `session/new` 的 `cwd` 必须是绝对路径 | 契约 §2.2 |
| `session/set_mode` 参数是 `modeId`（非 `mode`）；模式 ID `autoEdit` 驼峰 | 契约 §2.3 / 附录 A |
| 审批响应 `{"outcome":{"outcome":"selected","optionId":…}}` | 契约 §2.5 |
| diff 随 `tool_call_update.content` 下发，无需 fs 代理 | 契约 §5 |
| **`session/cancel` 不存在** → FR-07 走终止进程树 | 契约 §7 |
| **`session/load` 不回放历史** → 历史以自有 DB/JSONL 为准 | 契约 §8 |
| Windows npm shim 需 `shutil.which` 解析 | `acp_probe.py::_resolve_cmd` |
| execute 输出中文乱码（Windows 编码） | 契约 §5.3 |
| 单会话 RSS ≈ 380MB → 并发上限建议 4 | `docs/m0-report.md` §1 |
