// 计划面板：plan entries 全量/增量合并与折叠展示（M2-03 4.3）。无计划时不出现空壳。

const STATUS_LABEL = {
  pending: "待办",
  in_progress: "进行中",
  completed: "已完成",
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

export class PlanPanelView {
  constructor(root) {
    this.root = root;
    this.entries = [];
    this.root.hidden = true;
    this.root.replaceChildren();
    this.list = el("ul", "plan-list");
    this.caption = el("div", "plan-caption muted", "计划");
    this.root.append(this.caption, this.list);
  }

  // 全量替换（后到覆盖）；entries 为 [{content, status, priority}]。
  update(entries) {
    this.entries = Array.isArray(entries) ? entries.slice() : [];
    this.render();
  }

  clear() {
    this.entries = [];
    this.list.replaceChildren();
    this.root.hidden = true;
  }

  render() {
    if (!this.entries.length) {
      this.root.hidden = true;
      this.list.replaceChildren();
      return;
    }
    this.root.hidden = false;
    this.list.replaceChildren(
      ...this.entries.map((entry) => {
        const status = String(entry.status || "pending");
        const li = el("li", `plan-item status-${status}`);
        li.appendChild(el("span", `badge plan-status status-${status}`, STATUS_LABEL[status] || status));
        li.appendChild(el("span", "plan-content", entry.content || ""));
        return li;
      }),
    );
  }
}
