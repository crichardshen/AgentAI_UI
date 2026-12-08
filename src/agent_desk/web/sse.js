// SSE 封装：EventSource 生命周期、指数退避重连、Last-Event-ID 携带（M1 4.14）。
const EVENT_TYPES = [
  "snapshot", "session.status", "session.meta", "turn.start", "message.delta",
  "thought.delta", "tool.start", "tool.update", "tool.end", "permission.request",
  "permission.resolved", "plan.update", "usage", "turn.summary", "turn.end",
  "error", "heartbeat", "unknown",
];

const BACKOFFS = [1000, 2000, 5000, 10000];

export class SseClient {
  constructor(baseUrl, { onEvent, onStatus }) {
    this.baseUrl = baseUrl;
    this.onEvent = onEvent;
    this.onStatus = onStatus;
    this.lastEventId = null;
    this.es = null;
    this.attempt = 0;
    this.closed = false;
    this._timer = null;
  }

  connect() {
    if (this.closed) return;
    const url = this.lastEventId
      ? `${this.baseUrl}?last_event_id=${encodeURIComponent(this.lastEventId)}`
      : this.baseUrl;
    const es = new EventSource(url, { withCredentials: true });
    this.es = es;

    es.onopen = () => {
      this.attempt = 0;
      this.onStatus("connected");
    };
    es.onerror = () => {
      // 断线：关闭并退回手动重连（可控退避）。断开不终止后端 Turn。
      es.close();
      this._scheduleReconnect();
    };
    for (const type of EVENT_TYPES) {
      es.addEventListener(type, (e) => {
        if (e.lastEventId) this.lastEventId = e.lastEventId;
        let data;
        try {
          data = JSON.parse(e.data);
        } catch {
          data = { raw: e.data };
        }
        this.onEvent(type, data);
      });
    }
  }

  _scheduleReconnect() {
    if (this.closed || this._timer) return;
    const delay = BACKOFFS[Math.min(this.attempt, BACKOFFS.length - 1)];
    this.attempt += 1;
    this.onStatus("reconnecting");
    this._timer = setTimeout(() => {
      this._timer = null;
      this.connect();
    }, delay);
  }

  close() {
    this.closed = true;
    if (this._timer) clearTimeout(this._timer);
    if (this.es) this.es.close();
    this.onStatus("offline");
  }
}
