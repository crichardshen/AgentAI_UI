# 决策日志

**状态**：M0 进行中
**说明**：记录 Q-01/Q-03/Q-05/Q-10 的「结论 + 证据 + 影响」。已决策项直接落地；待 IT 确认项按建议执行、不阻塞 M1。

---

## Q-05 fs 代理 —— **已决策**

- **结论**：首版不启用 ACP fs/terminal 代理，保持 Gemini CLI 原生工具行为；diff 从工具事件中获取已足够。
- **证据**：`spike/acp_probe.py turn --mode autoEdit` 实测，编辑工具（`replace`/`write_file`）的 `tool_call`（pending）与 `tool_call_update`（completed）的 `content[]` 均含 `{type:"diff", path, oldText, newText, _meta:{kind}}`，覆盖修改（`modify`）与新增（`add`）。见 [acp-contract.md §5](./acp-contract.md)。
- **影响**：
  - M1 `initialize` 不声明 fs/terminal 能力。
  - M2 的 diff 查看器直接消费 `oldText/newText` 生成行级 unified diff，不再需要本地快照兜底作为主路径。
  - 第二阶段（只读 `fs/read_text_file`）暂不启动。
- **备选方案**：若未来 diff 不足，再分阶段启用只读 fs 代理（单独安全评审）。
- **未解决项**：无。
- **决策人**：待签字。
- **日期**：2026-12-07。

---

## Q-01 托管设置 —— **部分结论，待 IT 确认**

- **结论（已确认部分）**：托管网关已生效，会把模型路由到 `availableModels` 之外（本机 `currentModelId="deepseek-flash"`）。
- **证据**：`session/new` 返回 `models.currentModelId="deepseek-flash"` 且不在 `availableModels` 列表；`session/prompt` 返回 `_meta.quota.model_usage[].model="deepseek-flash"`。`managed_probe.py` 实测：系统级/项目级托管文件均不存在，但用户级 `~/.gemini/settings.json` 存在，键名 `model` 与 `security`——很可能是 deepseek-flash 路由来源（只读键名，不读值）。
- **影响**：模型展示/切换（Q-02）必须以 `currentModelId` 为准，不能只在列表内查找。
- **待 IT 确认**：系统级托管设置文件的 6 类探测（无/覆盖/环境变量改路径/不可读/JSON 损坏/中文路径），见 M0 4.10。
- **未解决项**：托管设置加载路径与优先级、`security.disableYoloMode` 等键名的真实存在性。
- **决策人**：待 IT。
- **日期**：2026-12-07。

---

## Q-03 未受信目录 —— **未验证，待补**

- **结论**：待补。建议基线不变：默认阻断并引导 CLI 信任，不自动 `--skip-trust`。
- **证据**：无（未在真实未受信目录下验证 ACP 与 headless 行为）。
- **影响**：M1 新建会话前的未受信判定逻辑需要此结论。
- **待补**：在未受信目录下分别跑 ACP `session/new` 与 headless，记录错误/提示/副作用。
- **决策人**：待 IT + 后端。
- **日期**：2026-12-07。

---

## Q-10 Gemini CLI 支持周期 —— **未确认，待 IT/产品**

- **结论**：待确认许可类型、支持周期与替代方案（如 Antigravity CLI）。Runtime 已按可替换适配层设计（`spike/common/` 的 rpc/process 与 `acp_probe.py` 的 `_session_*` 即适配层雏形）。
- **证据**：ACP 主通道 + headless 降级的抽象已落地为 `spike/`；官方文档提示免费版可能被替代。
- **影响**：M1 的 `RuntimeAdapter` 抽象保持 ACP 主通道 + headless 降级，不绑定单一 CLI。
- **未解决项**：单位许可类型、支持版本、升级路径。
- **决策人**：待 IT + 产品。
- **日期**：2026-12-07。

---

## 附：M0 期间额外确认的技术结论（非 Q-* 编号，但需记录）

| 结论 | 落点 |
|---|---|
| `session/cancel` 不存在（`-32601`） | FR-07 走终止进程树；acp-contract §7 |
| `session/load` 不回放历史，只注入 `<session_context>` | FR-63 历史以自有 DB/JSONL 为准；acp-contract §8 |
| `session/new` cwd 必须绝对路径 | 适配层传 `realpath`；acp-contract §2.2 |
| `session/set_mode` 参数是 `modeId`（非 `mode`） | acp-contract §2.3 |
| 审批响应形状 `{"outcome":{"outcome":"selected","optionId"}}` | acp-contract §2.5 |
| Windows npm shim 需 `shutil.which` 解析 | 见 `spike/acp_probe.py::_resolve_cmd` / acp-contract §5 |
| 模式 ID 驼峰 `autoEdit` ↔ CLI `auto_edit` | acp-contract 附录 A |
| execute 输出中文乱码（Windows 编码） | M1/M2 编码归一化 |
