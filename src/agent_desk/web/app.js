// 对话页骨架：建会话 → 提交 Turn → 消费 SSE → 工具卡片/审批/diff/计划（M2 4.2-4.4）。
import { SseClient } from "./sse.js";
import { ToolCardView } from "./tool-card.js";
import { ApprovalCardView } from "./approval-card.js";
import { PlanPanelView } from "./plan-panel.js";
import { SessionList } from "./session-list.js";

const CHAR_LIMIT = 32000;
const STORAGE_KEY = "agentDeskSessionId";

const MODE_LABEL = {
  default: "默认（逐次询问）",
  auto_edit: "自动编辑",
  plan: "计划（只读）",
};

const el = {
  title: document.getElementById("session-title"),
  cwd: document.getElementById("session-cwd"),
  status: document.getElementById("status-label"),
  light: document.getElementById("conn-light"),
  connBar: document.getElementById("conn-bar"),
  modeSelect: document.getElementById("mode-select"),
  modeNote: document.getElementById("mode-note"),
  planPanel: document.getElementById("plan-panel"),
  messages: document.getElementById("messages"),
  prompt: document.getElementById("prompt"),
  send: document.getElementById("send-btn"),
  stop: document.getElementById("stop-btn"),
  hint: document.getElementById("char-hint"),
  setup: document.getElementById("setup-dialog"),
  setupCwd: document.getElementById("setup-cwd"),
  setupTrust: document.getElementById("setup-trust"),
  setupErr: document.getElementById("setup-error"),
  setupCreate: document.getElementById("setup-create"),
  diag: document.getElementById("diag-dialog"),
  diagLink: document.getElementById("diag-link"),
  diagContent: document.getElementById("diag-content"),
  diagCopy: document.getElementById("diag-copy"),
  diagClose: document.getElementById("diag-close"),
};

const state = {
  sessionId: null,
  busy: false,
  connected: false,
  connText: "offline",
  turnGroups: new Map(),      // turn_id -> 容器元素
  assistantBubbles: new Map(), // turn_id -> 助手气泡元素
  thoughtBlocks: new Map(),    // turn_id -> { wrap, pre }
  toolCards: new Map(),        // tool_call_id -> ToolCardView
  approvalCards: new Map(),    // request_id -> ApprovalCardView
  allowedModes: [],
  usage: null,
  pendingLocate: null,        // { sessionId, messageId } 待定位高亮的搜索命中
};

const plan = el.planPanel ? new PlanPanelView(el.planPanel) : null;

// 会话侧栏（4.3-4.6）：打开会话、搜索结果定位、错误上屏。
const sidebar = new SessionList({
  api,
  onOpen: (id) => openSessionById(id),
  onLocate: (sessionId, messageId) => locateMessage(sessionId, messageId),
  onError: (err) => addError(`${err.code || "ERROR"}: ${err.message}`),
});

let sse = null;

// ---------- 流式时延埋点（AC-M1-05） ----------
const metrics = { samples: [], last: 0 };

function recordLatency(data) {
  if (!data || !data.ts) return;
  const ms = Date.now() - data.ts * 1000;
  if (ms < 0 || ms > 60000) return;
  metrics.last = ms;
  metrics.samples.push(ms);
  if (metrics.samples.length > 500) metrics.samples.shift();
}

function percentile(list, p) {
  if (!list.length) return 0;
  const sorted = [...list].sort((a, b) => a - b);
  return sorted[Math.min(sorted.length - 1, Math.max(0, Math.round(p * (sorted.length - 1))))];
}

function perfSnapshot() {
  return {
    count: metrics.samples.length,
    last: Math.round(metrics.last),
    p95: Math.round(percentile(metrics.samples, 0.95)),
  };
}

window.__agentDeskMetrics = () => ({ ...perfSnapshot(), samples: metrics.samples.slice() });

// ---------- 通用工具 ----------
function setText(node, text) {
  if (node) node.textContent = text; // 一律 textContent，禁用 innerHTML（4.9）
}

function setStatus(status) {
  setText(el.status, status || "unknown");
}

function setConn(status) {
  state.connected = status === "connected";
  state.connText = status;
  el.light.className = `light ${status}`;
  renderConn();
  updateComposer();
}

function renderConn() {
  const perf = perfSnapshot();
  const parts = [state.connText];
  if (state.usage && state.usage.size) {
    parts.push(`ctx ${fmtTokens(state.usage.used)}/${fmtTokens(state.usage.size)}`);
  }
  if (perf.count) parts.push(`时延 p95 ${perf.p95}ms`);
  setText(el.connBar, parts.join(" · "));
}

function fmtTokens(n) {
  if (n === null || n === undefined) return "?";
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

function updateComposer() {
  const len = el.prompt.value.length;
  setText(el.hint, `${len} / ${CHAR_LIMIT}`);
  const canSend = state.connected && !state.busy && len > 0 && len <= CHAR_LIMIT;
  el.send.disabled = !canSend;
  el.stop.disabled = !(state.connected && state.busy);
}

async function api(path, { method = "GET", body } = {}) {
  const res = await fetch(`/api${path}`, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
    credentials: "same-origin",
  });
  let data = {};
  try { data = await res.json(); } catch { /* 空响应 */ }
  if (!res.ok) {
    const err = new Error(data.message || res.statusText);
    err.code = data.code;
    err.status = res.status;
    err.detail = data.detail;
    throw err;
  }
  return data;
}

// ---------- 渲染 ----------
function clearMessages() {
  el.messages.replaceChildren();
  state.turnGroups.clear();
  state.assistantBubbles.clear();
  state.thoughtBlocks.clear();
  for (const view of state.approvalCards.values()) view.dispose();
  state.toolCards.clear();
  state.approvalCards.clear();
}

function turnGroup(turnId) {
  const key = turnId || "current";
  let group = state.turnGroups.get(key);
  if (!group) {
    group = document.createElement("div");
    group.className = "turn";
    el.messages.appendChild(group);
    state.turnGroups.set(key, group);
  }
  return group;
}

function addUserBubble(turnId, text, messageId) {
  const bubble = document.createElement("div");
  bubble.className = "bubble user";
  setText(bubble, text);
  if (messageId) bubble.dataset.messageId = messageId;
  turnGroup(turnId).appendChild(bubble);
}

function addAssistantBubble(turnId, text, messageId) {
  const bubble = document.createElement("div");
  bubble.className = "bubble assistant";
  setText(bubble, text);
  if (messageId) bubble.dataset.messageId = messageId;
  turnGroup(turnId).appendChild(bubble);
  state.assistantBubbles.set(turnId || "current", bubble);
  return bubble;
}

function appendAssistantDelta(turnId, text) {
  const key = turnId || "current";
  let bubble = state.assistantBubbles.get(key);
  if (!bubble) bubble = addAssistantBubble(turnId, "");
  bubble.textContent += text;
  scrollToBottom();
}

// 思考折叠区：同 Turn 内聚合，默认折叠。
function appendThought(turnId, text) {
  const key = turnId || "current";
  let block = state.thoughtBlocks.get(key);
  if (!block) {
    const wrap = document.createElement("details");
    wrap.className = "thought";
    const summary = document.createElement("summary");
    summary.textContent = "思考过程";
    const pre = document.createElement("pre");
    pre.className = "mono";
    wrap.append(summary, pre);
    turnGroup(turnId).appendChild(wrap);
    block = { wrap, pre };
    state.thoughtBlocks.set(key, block);
  }
  block.pre.textContent += text;
}

function addNote(turnId, text) {
  const note = document.createElement("div");
  note.className = "note";
  setText(note, text);
  turnGroup(turnId).appendChild(note);
  scrollToBottom();
}

function addError(text) {
  const bubble = document.createElement("div");
  bubble.className = "bubble error";
  setText(bubble, text);
  el.messages.appendChild(bubble);
  scrollToBottom();
}

function scrollToBottom() {
  el.messages.scrollTop = el.messages.scrollHeight;
}

function renderSnapshot(snap) {
  clearMessages();
  for (const msg of snap.messages || []) {
    if (msg.role === "user") addUserBubble(msg.turn_id, msg.content, msg.id);
    else addAssistantBubble(msg.turn_id, msg.content, msg.id);
  }
  setStatus(snap.status);
  state.busy = snap.status === "running" || snap.status === "cancelling";
  updateComposer();
  scrollToBottom();
  applyPendingLocate();
}

// 搜索命中定位：滚动到目标消息并短暂高亮（4.4）。
function applyPendingLocate() {
  const target = state.pendingLocate;
  if (!target || target.sessionId !== state.sessionId) return;
  state.pendingLocate = null;
  const bubble = el.messages.querySelector(
    `.bubble[data-message-id="${CSS.escape(target.messageId)}"]`,
  );
  if (!bubble) return;
  bubble.scrollIntoView({ block: "center" });
  bubble.classList.add("located");
  setTimeout(() => bubble.classList.remove("located"), 2500);
}

// ---------- 工具卡片 ----------
function upsertToolCard(turnId, payload) {
  if (!payload || !payload.tool_call_id) return;
  let view = state.toolCards.get(payload.tool_call_id);
  if (!view) {
    view = new ToolCardView(payload);
    state.toolCards.set(payload.tool_call_id, view);
    turnGroup(turnId).appendChild(view.root);
  } else {
    view.update(payload);
  }
  scrollToBottom();
}

// ---------- 审批卡片 ----------
function upsertApprovalCard(payload, serverTs) {
  if (!payload || !payload.request_id) return;
  let view = state.approvalCards.get(payload.request_id);
  if (!view) {
    view = new ApprovalCardView({
      payload,
      serverTs,
      api,
      onResolved: (rid) => { state.approvalCards.delete(rid); },
    });
    state.approvalCards.set(payload.request_id, view);
    turnGroup(payload.turn_id).appendChild(view.root);
    scrollToBottom();
  }
}

function resolveApproval(requestId, info) {
  const view = state.approvalCards.get(requestId);
  if (view) view.markResolved(info);
}

async function restorePendingPermissions(sessionId) {
  try {
    const data = await api(`/sessions/${sessionId}/permissions`);
    for (const item of data.items || []) {
      if (item.status === "pending") {
        upsertApprovalCard(item, Date.now() / 1000);
      }
    }
  } catch { /* 恢复失败不阻塞 */ }
}

// ---------- 模式与能力面 ----------
function renderModes(modes, current) {
  state.allowedModes = modes || [];
  const keep = current || (state.allowedModes.includes(el.modeSelect.value)
    ? el.modeSelect.value : state.allowedModes[0]);
  el.modeSelect.replaceChildren(
    ...state.allowedModes.map((mode) => {
      const opt = document.createElement("option");
      opt.value = mode;
      opt.textContent = MODE_LABEL[mode] || mode;
      if (mode === keep) opt.selected = true;
      return opt;
    }),
  );
  el.modeSelect.disabled = state.allowedModes.length <= 1;
}

async function loadCapabilities() {
  try {
    const caps = await api("/capabilities");
    renderModes(caps.allowed_modes || [], null);
    if (caps.managed && caps.managed.probe_failed) {
      setText(el.modeNote, "托管设置不可读，能力面可能被保守限制");
      el.modeNote.hidden = false;
    } else {
      el.modeNote.hidden = true;
    }
  } catch { /* 能力面不可用时不阻塞对话 */ }
}

async function changeMode(mode) {
  if (!state.sessionId) return;
  try {
    const res = await api(`/sessions/${state.sessionId}/mode`, { method: "POST", body: { mode } });
    renderModes(res.allowed || state.allowedModes, res.mode);
    addNote(null, `· 已切换审批模式：${MODE_LABEL[res.mode] || res.mode}`);
  } catch (err) {
    addError(`${err.code || "ERROR"}: ${err.message}`);
    if (state.allowedModes.length) {
      el.modeSelect.value = state.allowedModes.includes(el.modeSelect.value)
        ? el.modeSelect.value : state.allowedModes[0];
    }
  }
}

// ---------- SSE 事件 ----------
function onEvent(type, data) {
  dispatch(type, data);
  recordLatency(data);
  renderConn();
}

function dispatch(type, data) {
  const turnId = data.turn_id;
  const payload = data.payload || {};
  switch (type) {
    case "snapshot":
      renderSnapshot(data);
      break;
    case "session.status":
      setStatus(payload.status || data.status);
      if (payload.mode) renderModes(state.allowedModes, payload.mode);
      // Runtime 就绪后 CLI 才会返回模式清单，刷新一次能力面。
      else if ((payload.status || data.status) === "running"
               || (payload.status || data.status) === "waiting_approval") {
        loadCapabilities();
      }
      break;
    case "session.meta":
      if (payload.title) {
        setText(el.title, payload.title);
        sidebar?.setActive(state.sessionId);
      }
      break;
    case "turn.start":
      state.busy = true;
      updateComposer();
      break;
    case "message.delta":
      appendAssistantDelta(turnId, payload.text || "");
      break;
    case "thought.delta":
      if (payload.text) appendThought(turnId, payload.text);
      break;
    case "tool.start":
    case "tool.update":
    case "tool.end":
      upsertToolCard(turnId, payload);
      break;
    case "permission.request":
      upsertApprovalCard(payload, data.ts);
      break;
    case "permission.resolved":
      resolveApproval(payload.request_id, payload);
      break;
    case "plan.update":
      if (plan) plan.update(payload.entries || []);
      break;
    case "usage":
      state.usage = { used: payload.used, size: payload.size };
      break;
    case "turn.summary":
      renderTurnSummary(turnId, payload);
      break;
    case "turn.end":
      state.busy = false;
      updateComposer();
      break;
    case "error":
      addError(`${payload.code || "ERROR"}: ${payload.message || ""}`);
      state.busy = false;
      updateComposer();
      break;
    default:
      break; // heartbeat / unknown 忽略
  }
}

function renderTurnSummary(turnId, payload) {
  const changes = payload.changes || [];
  if (!changes.length) return;
  const total = changes.reduce(
    (acc, c) => ({ added: acc.added + (c.added || 0), deleted: acc.deleted + (c.deleted || 0) }),
    { added: 0, deleted: 0 },
  );
  addNote(turnId, `· 变更汇总：${changes.length} 个文件 +${total.added}/-${total.deleted}`);
}

// ---------- 会话生命周期 ----------
function openSession(sessionId) {
  state.sessionId = sessionId;
  // 丢弃指向其他会话的过期定位请求，避免误高亮。
  if (state.pendingLocate && state.pendingLocate.sessionId !== sessionId) {
    state.pendingLocate = null;
  }
  localStorage.setItem(STORAGE_KEY, sessionId);
  if (sse) sse.close();
  if (plan) plan.clear();
  state.usage = null;
  sse = new SseClient(`/api/sessions/${sessionId}/stream`, {
    onEvent,
    onStatus: setConn,
  });
  sse.connect();
  updateComposer();
  restorePendingPermissions(sessionId);
  loadCapabilities();
  sidebar.setActive(sessionId);
}

// 打开指定会话：先取元信息刷新标题栏，再建立事件流。
async function openSessionById(sessionId) {
  if (!sessionId) return;
  try {
    const session = await api(`/sessions/${sessionId}`);
    setText(el.title, session.title || session.id);
    setText(el.cwd, session.cwd || "");
    openSession(sessionId);
  } catch (err) {
    addError(`${err.code || "ERROR"}: ${err.message}`);
  }
}

// 搜索结果点击：打开会话并定位到命中消息（4.4）。
function locateMessage(sessionId, messageId) {
  state.pendingLocate = { sessionId, messageId };
  if (state.sessionId === sessionId) applyPendingLocate();
  else openSessionById(sessionId);
}

async function restoreOrSetup() {
  const saved = localStorage.getItem(STORAGE_KEY);
  if (saved) {
    try {
      await api(`/sessions/${saved}`); // 校验会话仍存在
      await openSessionById(saved);
      return;
    } catch {
      localStorage.removeItem(STORAGE_KEY);
    }
  }
  // 无可用会话：优先打开最近一条，否则引导新建。
  const first = sidebar.items && sidebar.items[0];
  if (first) {
    await openSessionById(first.id);
  } else {
    el.setup.showModal();
  }
}

async function init() {
  await sidebar.refresh();
  await restoreOrSetup();
}

async function createSession() {
  const cwd = el.setupCwd.value.trim();
  if (!cwd) {
    setText(el.setupErr, "请填写工作目录");
    return;
  }
  setText(el.setupErr, "");
  try {
    await api("/projects", { method: "POST", body: { path: cwd, trusted: el.setupTrust.checked } });
    const session = await api("/sessions", { method: "POST", body: { cwd } });
    el.setup.close();
    setText(el.title, session.title || session.id);
    setText(el.cwd, session.cwd || "");
    openSession(session.id);
    await sidebar.refresh();
    sidebar.setActive(session.id);
  } catch (err) {
    setText(el.setupErr, `${err.code || "ERROR"}: ${err.message}`);
  }
}

async function sendPrompt() {
  const text = el.prompt.value;
  if (!text.trim() || !state.sessionId || state.busy) return;
  try {
    const turn = await api(`/sessions/${state.sessionId}/turns`, {
      method: "POST",
      body: { prompt: text },
    });
    addUserBubble(turn.id, text);
    state.busy = true;
    el.prompt.value = "";
    updateComposer();
    scrollToBottom();
  } catch (err) {
    addError(`${err.code || "ERROR"}: ${err.message}`);
    updateComposer();
  }
}

async function stopTurn() {
  if (!state.sessionId) return;
  try {
    await api(`/sessions/${state.sessionId}/stop`, { method: "POST" });
  } catch (err) {
    addError(`${err.code || "ERROR"}: ${err.message}`);
  }
}

async function showDiagnostics() {
  el.diagContent.textContent = "加载中…";
  el.diag.showModal();
  try {
    const data = await api("/diagnostics");
    el.diagContent.textContent = JSON.stringify(data, null, 2);
  } catch (err) {
    el.diagContent.textContent = `${err.code || "ERROR"}: ${err.message}`;
  }
}

// ---------- 事件绑定 ----------
el.send.addEventListener("click", sendPrompt);
el.stop.addEventListener("click", stopTurn);
el.prompt.addEventListener("input", updateComposer);
el.prompt.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendPrompt();
  }
});
if (el.modeSelect) el.modeSelect.addEventListener("change", () => changeMode(el.modeSelect.value));
el.setupCreate.addEventListener("click", createSession);
el.diagLink.addEventListener("click", (e) => {
  e.preventDefault();
  showDiagnostics();
});
el.diagClose.addEventListener("click", () => el.diag.close());
el.diagCopy.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(el.diagContent.textContent || "");
  } catch { /* 剪贴板不可用 */ }
});

updateComposer();
renderConn();
init();
