// diff 查看器：unified patch 解析、行号与着色、校验状态与大文件/二进制降级（M2-02 4.3）。
// 全部使用 DOM 节点构造，禁止 innerHTML（4.9 安全基线）。

const KIND_LABEL = { add: "新增", delete: "删除", modify: "修改", rename: "重命名" };

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

// 解析 unified diff，为每行分配新旧行号（hunk 头/meta 行无行号）。
export function parsePatch(patch) {
  const rows = [];
  let oldNo = 0;
  let newNo = 0;
  for (const line of String(patch).split("\n")) {
    if (line.startsWith("@@")) {
      const m = /@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      if (m) {
        oldNo = parseInt(m[1], 10);
        newNo = parseInt(m[2], 10);
      }
      rows.push({ type: "hunk", text: line });
    } else if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff ")) {
      rows.push({ type: "meta", text: line });
    } else if (line.startsWith("+")) {
      rows.push({ type: "add", old: "", nw: newNo++, text: line.slice(1) });
    } else if (line.startsWith("-")) {
      rows.push({ type: "del", old: oldNo++, nw: "", text: line.slice(1) });
    } else if (line.startsWith(" ") || line === "") {
      if (line === "") continue; // 末尾空行
      rows.push({ type: "ctx", old: oldNo++, nw: newNo++, text: line.slice(1) });
    } else {
      rows.push({ type: "ctx", old: oldNo++, nw: newNo++, text: line });
    }
  }
  return rows;
}

export function renderDiff(diff) {
  const root = el("div", "diff");
  const kind = diff.kind || "modify";

  const head = el("div", "diff-head");
  head.appendChild(el("span", `badge kind-${kind}`, KIND_LABEL[kind] || kind));
  head.appendChild(el("span", "diff-path", diff.path || "(未知路径)"));
  if (diff.old_path) head.appendChild(el("span", "muted", `← ${diff.old_path}`));
  const counts = el("span", "diff-counts");
  counts.appendChild(el("span", "plus", `+${diff.added ?? 0}`));
  counts.appendChild(el("span", "minus", `-${diff.deleted ?? 0}`));
  head.appendChild(counts);
  root.appendChild(head);

  const notes = el("div", "diff-notes");
  if (diff.binary) notes.appendChild(el("span", "chip warn", "二进制，不生成 diff"));
  else if (diff.truncated) notes.appendChild(el("span", "chip warn", "大文件：仅显示计数"));
  if (diff.rename_uncertain) notes.appendChild(el("span", "chip warn", "重命名不确定（按删除+新增计）"));
  if (diff.verified === false) notes.appendChild(el("span", "chip danger", "未通过自校验，不计入汇总"));
  else if (diff.verified === true) notes.appendChild(el("span", "chip ok", "已通过自校验"));
  if (notes.childElementCount) root.appendChild(notes);

  if (!diff.binary && diff.patch) {
    const body = el("div", "diff-body");
    for (const row of parsePatch(diff.patch)) {
      const line = el("div", `diff-line ${row.type}`);
      line.appendChild(el("span", "gutter", row.old ?? ""));
      line.appendChild(el("span", "gutter", row.nw ?? ""));
      const sign = row.type === "add" ? "+" : (row.type === "del" ? "-" : "");
      line.appendChild(el("span", "sign", sign));
      line.appendChild(el("span", "text", row.text));
      body.appendChild(line);
    }
    root.appendChild(body);
  }
  return root;
}
