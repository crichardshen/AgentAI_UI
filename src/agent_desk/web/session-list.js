// 会话侧栏：列表（4.3）、全文搜索与定位（4.4）、会话操作（4.5）、导出导入（4.6）。
// 一律使用 textContent / createElement 构建 DOM（CSP 禁内联，防 XSS）。

const LIST_LIMIT = 50;
const SEARCH_DEBOUNCE = 250;

// 服务端 snippet 仅放行 <mark>，其余按纯文本渲染。
function renderSnippet(node, raw) {
  node.replaceChildren();
  const parts = String(raw || "").split(/(<mark>|<\/mark>)/g);
  let inside = false;
  for (const part of parts) {
    if (part === "<mark>") { inside = true; continue; }
    if (part === "</mark>") { inside = false; continue; }
    if (!part) continue;
    if (inside) {
      const mark = document.createElement("mark");
      mark.textContent = part;
      node.appendChild(mark);
    } else {
      node.appendChild(document.createTextNode(part));
    }
  }
}

function fmtTime(ts) {
  if (!ts) return "";
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch {
    return "";
  }
}

function fmtBytes(n) {
  const v = Number(n) || 0;
  if (v < 1024) return `${v} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let val = v / 1024;
  let i = 0;
  while (val >= 1024 && i < units.length - 1) { val /= 1024; i++; }
  return `${val.toFixed(val >= 10 ? 0 : 1)} ${units[i]}`;
}

export class SessionList {
  constructor({ api, onOpen, onLocate, onError }) {
    this.api = api;
    this.onOpen = onOpen;
    this.onLocate = onLocate || (() => {});
    this.onError = onError || (() => {});

    this.items = [];
    this.cursor = null;
    this.loading = false;
    this.searchMode = false;
    this.searchToken = 0;
    this.activeId = null;
    this.timer = null;

    const byId = (id) => document.getElementById(id);
    this.el = {
      list: byId("session-list"),
      search: byId("session-search"),
      showArchived: byId("show-archived"),
      loadMore: byId("load-more-btn"),
      status: byId("sidebar-status"),
      newBtn: byId("new-session-btn"),
      importBtn: byId("import-btn"),
      settingsBtn: byId("settings-btn"),
      importFile: byId("import-file"),
      // 重命名
      renameDlg: byId("rename-dialog"),
      renameInput: byId("rename-input"),
      renameErr: byId("rename-error"),
      renameSave: byId("rename-save"),
      renameCancel: byId("rename-cancel"),
      // 确认
      confirmDlg: byId("confirm-dialog"),
      confirmTitle: byId("confirm-title"),
      confirmBody: byId("confirm-body"),
      confirmErr: byId("confirm-error"),
      confirmOk: byId("confirm-ok"),
      confirmCancel: byId("confirm-cancel"),
      // 设置
      settingsDlg: byId("settings-dialog"),
      retention: byId("retention-select"),
      settingsErr: byId("settings-error"),
      settingsSave: byId("settings-save"),
      settingsClose: byId("settings-close"),
    };
    this.bind();
  }

  // ---- 事件绑定 -------------------------------------------------------
  bind() {
    const e = this.el;
    e.newBtn?.addEventListener("click", () => document.getElementById("setup-dialog")?.showModal());
    e.importBtn?.addEventListener("click", () => e.importFile?.click());
    e.importFile?.addEventListener("change", () => this.handleImportFile());
    e.settingsBtn?.addEventListener("click", () => this.openSettings());
    e.showArchived?.addEventListener("change", () => this.refresh());
    e.loadMore?.addEventListener("click", () => this.loadMore());
    e.search?.addEventListener("input", () => {
      clearTimeout(this.timer);
      this.timer = setTimeout(() => this.runSearch(), SEARCH_DEBOUNCE);
    });
    // 对话框按钮为 type=button，避免默认提交关闭；回车统一走保存逻辑。
    e.renameDlg?.querySelector("form")?.addEventListener("submit", (ev) => {
      ev.preventDefault();
      this.submitRename();
    });
    e.confirmDlg?.querySelector("form")?.addEventListener("submit", (ev) => {
      ev.preventDefault();
      this.resolveConfirm(true);
    });
    e.settingsDlg?.querySelector("form")?.addEventListener("submit", (ev) => {
      ev.preventDefault();
      this.saveSettings();
    });
    e.renameCancel?.addEventListener("click", () => e.renameDlg.close());
    e.renameSave?.addEventListener("click", () => this.submitRename());
    e.confirmCancel?.addEventListener("click", () => this.resolveConfirm(false));
    e.confirmOk?.addEventListener("click", () => this.resolveConfirm(true));
    e.settingsClose?.addEventListener("click", () => e.settingsDlg.close());
    e.settingsSave?.addEventListener("click", () => this.saveSettings());
  }

  // ---- 列表加载 -------------------------------------------------------
  async refresh() {
    if (this.searchMode) { await this.runSearch(); return; }
    this.cursor = null;
    this.loading = true;
    this.showSkeleton();
    try {
      const archived = this.el.showArchived?.checked ? "true" : "false";
      const data = await this.api(
        `/sessions?archived=${archived}&limit=${LIST_LIMIT}`,
      );
      this.items = data.items || [];
      this.cursor = data.next_cursor || null;
    } catch (err) {
      this.items = [];
      this.cursor = null;
      this.onError(err);
    } finally {
      this.loading = false;
    }
    this.renderList();
  }

  async loadMore() {
    if (this.loading || !this.cursor) return;
    this.loading = true;
    this.el.loadMore.textContent = "加载中…";
    try {
      const archived = this.el.showArchived?.checked ? "true" : "false";
      const data = await this.api(
        `/sessions?archived=${archived}&limit=${LIST_LIMIT}` +
        `&cursor=${encodeURIComponent(this.cursor)}`,
      );
      this.items = this.items.concat(data.items || []);
      this.cursor = data.next_cursor || null;
    } catch (err) {
      this.onError(err);
    } finally {
      this.loading = false;
    }
    this.renderList();
  }

  // ---- 搜索 -----------------------------------------------------------
  async runSearch() {
    const q = (this.el.search?.value || "").trim();
    if (!q) {
      this.searchMode = false;
      this.items = [];
      await this.refresh();
      return;
    }
    this.searchMode = true;
    const token = ++this.searchToken;
    this.showSkeleton();
    let data;
    try {
      data = await this.api(`/sessions/search?q=${encodeURIComponent(q)}&limit=${LIST_LIMIT}`);
    } catch (err) {
      if (token === this.searchToken) {
        this.renderResults([]);
        this.onError(err);
      }
      return;
    }
    if (token !== this.searchToken) return; // 过期响应丢弃
    this.renderResults(data.items || []);
  }

  // ---- 渲染 -----------------------------------------------------------
  showSkeleton() {
    if (!this.el.list) return;
    const li = document.createElement("li");
    li.className = "skeleton";
    for (let i = 0; i < 5; i++) {
      const line = document.createElement("div");
      line.className = i % 2 ? "sk-line short" : "sk-line";
      li.appendChild(line);
    }
    this.el.list.replaceChildren(li);
    this.el.loadMore.hidden = true;
    this.setStatus("");
  }

  setStatus(text) {
    if (!this.el.status) return;
    this.el.status.textContent = text || "";
    this.el.status.hidden = !text;
  }

  renderList() {
    const list = this.el.list;
    if (!list) return;
    if (!this.items.length) {
      list.replaceChildren(this.emptyState(
        this.el.showArchived?.checked ? "没有归档会话" : "还没有会话",
        "新建会话",
        () => document.getElementById("setup-dialog")?.showModal(),
      ));
      this.el.loadMore.hidden = true;
      this.setStatus("");
      return;
    }
    list.replaceChildren(...this.items.map((it) => this.renderItem(it)));
    this.el.loadMore.hidden = !this.cursor;
    this.el.loadMore.textContent = "加载更多";
    this.setStatus(`共 ${this.items.length} 个会话`);
    this.setActive(this.activeId);
  }

  renderResults(items) {
    const list = this.el.list;
    if (!list) return;
    if (!items.length) {
      list.replaceChildren(this.emptyState(
        "没有匹配的历史消息", "清除搜索", () => {
          if (this.el.search) this.el.search.value = "";
          this.runSearch();
        },
      ));
      this.setStatus("");
      return;
    }
    list.replaceChildren(...items.map((it) => this.renderResult(it)));
    this.setStatus(`命中 ${items.length} 条消息`);
  }

  emptyState(text, btnLabel, onClick) {
    const li = document.createElement("li");
    li.className = "session-empty";
    const p = document.createElement("div");
    p.textContent = text;
    li.appendChild(p);
    if (btnLabel) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "link-btn";
      btn.textContent = btnLabel;
      btn.addEventListener("click", onClick);
      li.appendChild(btn);
    }
    return li;
  }

  renderItem(item) {
    const li = document.createElement("li");
    li.className = "session-item" + (item.archived ? " archived" : "");
    li.dataset.id = item.id;

    const head = document.createElement("div");
    head.className = "item-head";
    if (item.pinned) {
      const pin = document.createElement("span");
      pin.className = "pin-mark";
      pin.textContent = "置顶";
      head.appendChild(pin);
    }
    const title = document.createElement("span");
    title.className = "item-title";
    title.textContent = item.title || item.id;
    head.appendChild(title);
    if (item.has_error) {
      const badge = document.createElement("span");
      badge.className = "badge status-failed";
      badge.textContent = "异常";
      head.appendChild(badge);
    }
    li.appendChild(head);

    const sub = document.createElement("div");
    sub.className = "item-sub";
    const parts = [];
    if (item.status) parts.push(item.status);
    parts.push(`${item.message_count ?? 0} 条消息`);
    const when = fmtTime(item.updated_at);
    if (when) parts.push(when);
    sub.textContent = parts.join(" · ");
    li.appendChild(sub);

    li.addEventListener("click", (ev) => {
      if (ev.target.closest(".actions")) return; // 操作按钮不触发打开
      this.onOpen(item.id);
    });

    li.appendChild(this.buildActions(item));
    return li;
  }

  buildActions(item) {
    const actions = document.createElement("div");
    actions.className = "actions";
    const mkBtn = (label, handler, danger = false) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = label;
      if (danger) btn.className = "danger";
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        handler();
      });
      return btn;
    };
    actions.appendChild(mkBtn("重命名", () => this.openRename(item)));
    actions.appendChild(mkBtn(item.pinned ? "取消置顶" : "置顶",
      () => this.patch(item.id, { pinned: !item.pinned })));
    actions.appendChild(mkBtn(item.archived ? "恢复" : "归档",
      () => this.patch(item.id, { archived: !item.archived })));
    actions.appendChild(mkBtn("分叉", () => this.fork(item)));
    actions.appendChild(mkBtn("导出 MD", () => this.exportSession(item.id, "md")));
    actions.appendChild(mkBtn("导出 JSONL", () => this.exportSession(item.id, "jsonl")));
    actions.appendChild(mkBtn("导出 ZIP", () => this.exportSession(item.id, "bundle")));
    actions.appendChild(mkBtn("删除", () => this.confirmDelete(item), true));
    return actions;
  }

  renderResult(item) {
    const li = document.createElement("li");
    li.className = "search-result";
    const title = document.createElement("div");
    title.className = "sr-title";
    title.textContent = item.title || item.session_id;
    li.appendChild(title);
    const snippet = document.createElement("div");
    snippet.className = "sr-snippet";
    renderSnippet(snippet, item.snippet);
    li.appendChild(snippet);
    const meta = document.createElement("div");
    meta.className = "sr-meta";
    meta.textContent = `${item.role || ""}${item.archived ? " · 已归档" : ""}`;
    li.appendChild(meta);
    li.addEventListener("click", () => this.onLocate(item.session_id, item.message_id));
    return li;
  }

  setActive(id) {
    this.activeId = id;
    if (!this.el.list) return;
    for (const node of this.el.list.querySelectorAll(".session-item")) {
      node.classList.toggle("active", node.dataset.id === id);
    }
  }

  // ---- 操作：重命名 / 置顶 / 归档 -------------------------------------
  openRename(item) {
    if (!this.el.renameDlg) return;
    this._renameTarget = item.id;
    this.el.renameErr.textContent = "";
    this.el.renameInput.value = item.title || "";
    this.el.renameDlg.showModal();
    this.el.renameInput.focus();
    this.el.renameInput.select();
  }

  async submitRename() {
    const id = this._renameTarget;
    const title = this.el.renameInput.value.trim();
    if (!id) return;
    if (!title) {
      this.el.renameErr.textContent = "标题不能为空";
      return;
    }
    try {
      await this.api(`/sessions/${id}`, { method: "PATCH", body: { title } });
      this.el.renameDlg.close();
      await this.refresh();
    } catch (err) {
      this.el.renameErr.textContent = `${err.code || "ERROR"}: ${err.message}`;
    }
  }

  async patch(id, body) {
    try {
      await this.api(`/sessions/${id}`, { method: "PATCH", body });
      await this.refresh();
    } catch (err) {
      this.onError(err);
    }
  }

  // ---- 分叉 -----------------------------------------------------------
  async fork(item) {
    try {
      const created = await this.api(`/sessions/${item.id}/fork`, {
        method: "POST",
        body: { carry_summary: false },
      });
      await this.refresh();
      this.onOpen(created.id);
    } catch (err) {
      this.onError(err);
    }
  }

  // ---- 删除（二次确认，展示消息数/工具数/附件数/占用空间）-------------
  async confirmDelete(item) {
    if (!this.el.confirmDlg) return;
    this.el.confirmTitle.textContent = "删除会话";
    this.el.confirmErr.textContent = "";
    const body = this.el.confirmBody;
    body.replaceChildren();
    const addKv = (text) => {
      const d = document.createElement("div");
      d.className = "kv";
      d.textContent = text;
      body.appendChild(d);
      return d;
    };
    addKv(`标题：${item.title || item.id}`);
    addKv(`工作目录：${item.cwd || "—"}`);
    const msgLine = addKv(`消息数：${item.message_count ?? 0}`);
    const toolLine = addKv("工具数：…");
    const attLine = addKv("附件数：…");
    const spaceLine = addKv("占用空间：…");
    const warn = document.createElement("div");
    warn.className = "warn";
    warn.textContent = "删除将移除该会话及其消息、工具记录与附件，且不可恢复。";
    body.appendChild(warn);
    this._confirmResolve = async (ok) => {
      if (!ok) return;
      try {
        await this.api(`/sessions/${item.id}`, { method: "DELETE" });
        this._confirmResolve = null;
        this.el.confirmDlg.close();
        if (this.activeId === item.id) this.activeId = null;
        await this.refresh();
      } catch (err) {
        this.el.confirmErr.textContent = `${err.code || "ERROR"}: ${err.message}`;
      }
    };
    this.el.confirmDlg.showModal();
    try {
      const s = await this.api(`/sessions/${item.id}/stats`);
      msgLine.textContent = `消息数：${s.message_count ?? 0}`;
      toolLine.textContent = `工具数：${s.tool_count ?? 0}`;
      attLine.textContent = `附件数：${s.attachment_count ?? 0}`;
      spaceLine.textContent = `占用空间：${fmtBytes(s.bytes)}`;
    } catch {
      // 统计不可用时仅保留消息数与告警。
      toolLine.remove();
      attLine.remove();
      spaceLine.remove();
    }
  }

  resolveConfirm(ok) {
    if (!ok) {
      this._confirmResolve = null;
      this.el.confirmDlg?.close();
      return;
    }
    const fn = this._confirmResolve;
    if (fn) fn(true);
    else this.el.confirmDlg?.close();
  }

  // ---- 导出 / 导入 ----------------------------------------------------
  exportSession(id, format) {
    const a = document.createElement("a");
    a.href = `/api/sessions/${encodeURIComponent(id)}/export?format=${format}`;
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  async handleImportFile() {
    const file = this.el.importFile?.files?.[0];
    if (!this.el.importFile) return;
    this.el.importFile.value = "";
    if (!file) return;
    if (file.size > 50 * 1024 * 1024) {
      this.onError(new Error("导入包超过 50MB 上限"));
      return;
    }
    try {
      const buf = await file.arrayBuffer();
      const res = await fetch("/api/import", {
        method: "POST",
        headers: { "Content-Type": "application/zip" },
        body: buf,
        credentials: "same-origin",
      });
      let data = {};
      try { data = await res.json(); } catch { /* 空响应 */ }
      if (!res.ok) {
        const err = new Error(data.message || res.statusText);
        err.code = data.code;
        throw err;
      }
      await this.refresh();
      if (data.id) this.onOpen(data.id);
    } catch (err) {
      this.onError(err);
    }
  }

  // ---- 设置（保留期）--------------------------------------------------
  async openSettings() {
    if (!this.el.settingsDlg) return;
    this.el.settingsErr.textContent = "";
    try {
      const s = await this.api("/settings");
      this.el.retention.value = String(s.retention_days ?? 90);
    } catch (err) {
      this.el.settingsErr.textContent = `${err.code || "ERROR"}: ${err.message}`;
    }
    this.el.settingsDlg.showModal();
  }

  async saveSettings() {
    const value = Number(this.el.retention.value);
    try {
      await this.api("/settings", { method: "PUT", body: { retention_days: value } });
      this.el.settingsDlg.close();
    } catch (err) {
      this.el.settingsErr.textContent = `${err.code || "ERROR"}: ${err.message}`;
    }
  }
}
