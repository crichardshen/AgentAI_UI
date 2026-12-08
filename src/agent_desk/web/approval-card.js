// 审批卡片：按钮由 kind 决定、倒计时、多标签幂等禁用、规则预选提示（M2-05/06 4.4）。
// 不合成 CLI 未提供的选项；kind 不可识别时禁用并说明。

const KIND_LABEL = {
  allow_once: "允许本次",
  allow_always: "始终允许",
  reject_once: "拒绝本次",
  reject_always: "始终拒绝",
};
const KNOWN_KINDS = new Set(Object.keys(KIND_LABEL));

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function fmtSeconds(ms) {
  const total = Math.max(0, Math.ceil(ms / 1000));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export class ApprovalCardView {
  constructor({ payload, serverTs, api, onResolved }) {
    this.payload = payload;
    this.api = api;
    this.onResolved = onResolved;
    this.resolved = false;
    this._timer = null;
    this._offset = (serverTs ? serverTs * 1000 : Date.now()) - Date.now();

    this.root = el("div", "approval-card");
    const head = el("div", "approval-head");
    head.appendChild(el("span", "badge approval-tag", "审批请求"));
    const name = payload.tool_name || payload.tool_kind || "未知工具";
    head.appendChild(el("span", "approval-tool", name));
    if (payload.tool_kind) {
      head.appendChild(el("span", "badge kind-badge", payload.tool_kind));
    }
    this.countdown = el("span", "muted countdown");
    head.appendChild(this.countdown);
    this.root.appendChild(head);

    this.note = el("div", "approval-note");
    const preselect = payload.preselect || null;
    if (preselect && preselect.option_id) {
      this.note.textContent = "命中历史规则，已为你预选（仍需确认后才生效）";
      this.note.hidden = false;
    } else {
      this.note.hidden = true;
    }
    this.root.appendChild(this.note);

    this.buttons = el("div", "approval-actions");
    this.root.appendChild(this.buttons);

    this.status = el("div", "approval-status muted");
    this.root.appendChild(this.status);

    this._renderButtons();
    this._startCountdown();
  }

  _renderButtons() {
    const options = this.payload.options || [];
    const nodes = [];
    for (const opt of options) {
      const kind = String(opt.kind || "");
      const label = KIND_LABEL[kind];
      const btn = el("button", `approval-btn ${kind || "unknown"}`, label || `选项：${kind || "未知"}`);
      btn.type = "button";
      if (!KNOWN_KINDS.has(kind)) {
        btn.disabled = true;
        btn.classList.add("unknown");
        btn.title = "无法识别的选项类型，已禁用";
      } else {
        btn.addEventListener("click", () => this.decide(opt.option_id));
      }
      if (this.payload.preselect && this.payload.preselect.option_id === opt.option_id) {
        btn.classList.add("preselected");
      }
      nodes.push(btn);
    }
    // 取消入口：始终提供，等价于回传 cancelled。
    const cancel = el("button", "approval-btn cancel", "取消此次请求");
    cancel.type = "button";
    cancel.addEventListener("click", () => this.decide("cancelled"));
    nodes.push(cancel);
    this.buttons.replaceChildren(...nodes);
  }

  _startCountdown() {
    if (!this.payload.deadline_at) {
      this.countdown.textContent = "";
      return;
    }
    const tick = () => {
      if (this.resolved) return;
      const remain = this.payload.deadline_at * 1000 - (Date.now() + this._offset);
      if (remain <= 0) {
        this.countdown.textContent = "已超时（将按拒绝处理）";
        this._disable();
        return;
      }
      this.countdown.textContent = `剩余 ${fmtSeconds(remain)}`;
    };
    tick();
    this._timer = setInterval(tick, 1000);
  }

  _disable() {
    for (const btn of this.buttons.querySelectorAll("button")) btn.disabled = true;
    if (this._timer) {
      clearInterval(this._timer);
      this._timer = null;
    }
  }

  async decide(optionId) {
    if (this.resolved) return;
    this._disable();
    this.status.textContent = "提交中…";
    try {
      const res = await this.api(
        `/sessions/${this.payload.session_id}/permissions/${this.payload.request_id}`,
        { method: "POST", body: { option_id: optionId, decision_id: this.payload.request_id } },
      );
      const source = res && res.duplicate ? "duplicate" : "user";
      this.markResolved({ decision: optionId, decision_source: source });
    } catch (err) {
      if (err.status === 409) {
        this.markResolved({ decision_source: "other_tab" });
      } else {
        this.status.textContent = `${err.code || "ERROR"}: ${err.message}`;
        this._renderButtons();
        this._startCountdown();
      }
    }
  }

  // 本地提交成功或收到 permission.resolved 时收敛卡片。
  markResolved(info = {}) {
    if (this.resolved) return;
    this.resolved = true;
    this._disable();
    this.root.classList.add("resolved");
    const source = info.decision_source || "";
    if (source === "other_tab") {
      this.status.textContent = "已在另一标签页处理";
    } else if (source === "timeout") {
      this.status.textContent = "已超时，按拒绝处理";
    } else if (source === "runtime_exit" || source === "backend_restart") {
      this.status.textContent = "请求已失效";
    } else if (info.orphaned) {
      this.status.textContent = "请求已失效（后端重启）";
    } else {
      const kind = info.decision_kind || "";
      const label = KIND_LABEL[kind] || (info.decision === "cancelled" ? "已取消" : "已处理");
      this.status.textContent = `已处理：${label}`;
    }
    if (this.onResolved) this.onResolved(this.payload.request_id);
  }

  dispose() {
    if (this._timer) clearInterval(this._timer);
    this._timer = null;
  }
}
