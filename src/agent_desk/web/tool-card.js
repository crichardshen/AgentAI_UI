// 工具卡片：状态徽标、三栏折叠、diff、失败/未知降级与超长截断（M2-01 4.2/4.3）。
// 渲染全部走 DOM 节点与 textContent，禁止 innerHTML（4.9）。

import { renderDiff } from "./diff-view.js";

const STATUS_LABEL = {
  pending: "待执行",
  in_progress: "执行中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
  unknown: "未知",
};
const KIND_LABEL = {
  read: "读取",
  edit: "编辑",
  execute: "执行",
  search: "检索",
  fetch: "抓取",
  think: "思考",
  other: "其它",
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function pretty(value) {
  if (value === undefined || value === null) return null;
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

export class ToolCardView {
  constructor(payload) {
    this.root = el("div", "tool-card");
    this.payload = {};

    this.statusBadge = el("span", "badge");
    this.kindBadge = el("span", "badge kind-badge");
    this.title = el("span", "tool-title");
    this.duration = el("span", "muted duration");
    this.toggle = el("button", "link-btn", "展开");
    this.toggle.type = "button";
    const head = el("div", "tool-head");
    head.append(this.statusBadge, this.kindBadge, this.title, this.duration, this.toggle);

    this.flags = el("div", "tool-flags");
    this.errorBox = el("div", "tool-error");

    this.sections = {
      input: this._section("输入"),
      output: this._section("输出"),
      changes: this._section("文件变更"),
    };
    this.body = el("div", "tool-body");
    this.body.append(
      this.sections.input.wrap,
      this.sections.output.wrap,
      this.sections.changes.wrap,
    );
    this.body.hidden = true;

    this.root.append(head, this.flags, this.errorBox, this.body);
    this.expanded = false;
    this._failedAutoExpanded = false; // 失败态只自动展开一次，之后尊重用户手动折叠
    this.toggle.addEventListener("click", () => this.setExpanded(!this.expanded));
    this.update(payload);
  }

  _section(label) {
    const wrap = el("div", "tool-section");
    const content = el("div", "section-content");
    wrap.append(el("div", "section-label", label), content);
    return { wrap, content };
  }

  setExpanded(value) {
    this.expanded = value;
    this.body.hidden = !value;
    this.toggle.textContent = value ? "收起" : "展开";
  }

  update(payload) {
    this.payload = payload || {};
    const p = this.payload;
    const status = p.status || "unknown";
    this.statusBadge.textContent = STATUS_LABEL[status] || status;
    this.statusBadge.className = `badge status-${status}`;

    const kind = p.kind || "other";
    this.kindBadge.textContent = KIND_LABEL[kind] || kind;
    this.kindBadge.className = `badge kind-badge kind-${kind}`;

    this.title.textContent = p.title || (KIND_LABEL[kind] || kind);

    if (p.duration_ms !== null && p.duration_ms !== undefined) {
      this.duration.textContent = `${Math.round(p.duration_ms)} ms`;
    } else if (p.flags && p.flags.timing_inferred) {
      this.duration.textContent = "本地计时（推断）";
    } else {
      this.duration.textContent = "";
    }

    this._renderFlags(p.flags || {});

    if (status === "failed" && p.error) {
      this.errorBox.hidden = false;
      this.errorBox.textContent = p.error;
    } else {
      this.errorBox.hidden = true;
      this.errorBox.textContent = "";
    }

    this._renderInput(p.raw_input);
    this._renderOutput(p);
    this._renderChanges(p.diffs || []);

    // 失败态只在首次观察到时自动展开一次；后续更新（含迟到帧）不再覆盖用户的折叠选择。
    if (status === "failed" && !this._failedAutoExpanded) {
      this.setExpanded(true);
      this._failedAutoExpanded = true;
    }
  }

  _renderFlags(flags) {
    const parts = [];
    if (flags.synthetic_id) parts.push("合成 ID");
    if (flags.timing_inferred) parts.push("本地计时");
    if (flags.truncated) parts.push("已截断");
    if (flags.conflict_resolved) parts.push("迟到更新已合并");
    this.flags.replaceChildren(...parts.map((t) => el("span", "chip", t)));
    this.flags.hidden = parts.length === 0;
  }

  _renderInput(raw) {
    const text = pretty(raw);
    const content = raw === undefined || raw === null || text === ""
      ? el("div", "muted", "参数不可用")
      : el("pre", "mono", text);
    this.sections.input.content.replaceChildren(content);
  }

  _renderOutput(p) {
    const nodes = [];
    for (const item of p.content || []) {
      if (!item || typeof item !== "object") continue;
      if (item.type === "text") {
        nodes.push(el("pre", "mono", item.text ?? ""));
      } else if (item.type === "diff") {
        const name = item.path || "";
        const c = `（文件变更 ${name} +${item.added ?? 0}/-${item.deleted ?? 0}）`;
        nodes.push(el("div", "muted", c));
      } else {
        nodes.push(el("pre", "mono", pretty(item.raw) ?? ""));
      }
    }
    if (p.raw_output !== undefined && p.raw_output !== null) {
      nodes.push(el("pre", "mono", pretty(p.raw_output) ?? ""));
    }
    if (!nodes.length) nodes.push(el("div", "muted", "无输出"));
    this.sections.output.content.replaceChildren(...nodes);
  }

  _renderChanges(diffs) {
    if (!diffs.length) {
      this.sections.changes.content.replaceChildren(el("div", "muted", "无文件变更"));
      return;
    }
    this.sections.changes.content.replaceChildren(...diffs.map(renderDiff));
  }
}
