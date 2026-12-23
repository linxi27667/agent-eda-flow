/**
 * Reconnecting SSE controller using `last_event_id` for lossless replay.
 */

export class SseReconnectController {
  constructor({ buildUrl, onEvent, onStatus, maxDelayMs = 8000, createSource = null }) {
    this.buildUrl = buildUrl;
    this.onEvent = onEvent;
    this.onStatus = onStatus || (() => {});
    this.maxDelayMs = maxDelayMs;
    this.createSource = createSource || ((url) => new EventSource(url));
    this.lastEventId = 0;
    this.attempt = 0;
    this._source = null;
    this._timer = null;
    this._stopped = true;
  }

  start(initialLastEventId = 0) {
    this.stop();
    this._stopped = false;
    this.lastEventId = Math.max(0, Number(initialLastEventId || 0));
    this.attempt = 0;
    this._connect();
  }

  stop() {
    this._stopped = true;
    if (this._timer) {
      clearTimeout(this._timer);
      this._timer = null;
    }
    if (this._source) {
      try {
        this._source.close();
      } catch (_err) {
        // ignore close error
      }
      this._source = null;
    }
  }

  _connect() {
    if (this._stopped) return;
    const url = this.buildUrl(this.lastEventId);
    const es = this.createSource(url);
    this._source = es;

    const handleRaw = (msgEvent) => {
      try {
        const parsed = JSON.parse(msgEvent.data || "{}");
        const evId = Number(parsed.id || msgEvent.lastEventId || 0);
        if (evId > this.lastEventId) this.lastEventId = evId;
        this.attempt = 0;
        this.onEvent(parsed);
      } catch (_err) {
        // Ignore malformed SSE chunk
      }
    };

    const eventTypes = [
      "stage_changed",
      "user_message",
      "assistant_delta",
      "assistant_message",
      "tool_start",
      "tool_end",
      "question_card",
      "plan_gate",
      "compaction",
      "usage_update",
      "brake_triggered",
      "ledger_update",
      "plugin_context",
      "plugin_action_result",
      "error",
    ];
    for (const t of eventTypes) {
      es.addEventListener(t, handleRaw);
    }

    es.onopen = () => {
      this.attempt = 0;
      this.onStatus("connected");
    };

    es.onerror = () => {
      if (this._stopped) return;
      try {
        es.close();
      } catch (_err) {
        // ignore
      }
      this._source = null;
      this.attempt += 1;
      const delay = Math.min(this.maxDelayMs, 400 * Math.pow(2, Math.min(this.attempt - 1, 5)));
      this.onStatus("reconnecting", { attempt: this.attempt, delayMs: delay });
      this._timer = setTimeout(() => this._connect(), delay);
    };
  }
}
