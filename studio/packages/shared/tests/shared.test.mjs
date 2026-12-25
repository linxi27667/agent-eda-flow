import assert from "node:assert/strict";
import test from "node:test";
import {
  DEFECT_CATEGORIES,
  STAGES,
  STUDIO_ATTRIBUTION,
  SseReconnectController,
  applyStudioEvent,
  combineVerdicts,
  createInitialSessionState,
  formatUsageSummary,
} from "../src/index.mjs";

test("protocol exports 7 stages, 7 defect categories & author attribution", () => {
  assert.equal(STAGES.length, 7);
  assert.equal(DEFECT_CATEGORIES.length, 7);
  assert.equal(STUDIO_ATTRIBUTION.author, "Jeason Liu");
  assert.equal(STUDIO_ATTRIBUTION.github, "linxi27667");
  assert.equal(STUDIO_ATTRIBUTION.repoUrl, "https://github.com/linxi27667/agent-eda-flow");
});

test("honest 3-state verdict rollup never promotes UNMEASURED or FAIL", () => {
  assert.equal(combineVerdicts("PASS", "PASS"), "PASS");
  assert.equal(combineVerdicts("PASS", "UNMEASURED"), "UNMEASURED");
  assert.equal(combineVerdicts("PASS", "UNMEASURED", "FAIL"), "FAIL");
  assert.equal(combineVerdicts(), "UNMEASURED");
});

test("reducer merges streaming delta, tool lifecycle, compaction & ignores duplicate ids", () => {
  let st = createInitialSessionState();
  st = applyStudioEvent(st, { id: 1, type: "user_message", data: { content: "Design 6L board" } });
  st = applyStudioEvent(st, { id: 2, type: "assistant_delta", data: { delta: "Hello " } });
  st = applyStudioEvent(st, { id: 3, type: "assistant_delta", data: { delta: "world" } });
  assert.equal(st.streamingText, "Hello world");
  st = applyStudioEvent(st, { id: 4, type: "tool_start", data: { call_id: "c1", name: "eda_detect_env", arguments: {} } });
  st = applyStudioEvent(st, { id: 5, type: "tool_end", data: { call_id: "c1", name: "eda_detect_env", verdict: "PASS", summary: "ok", duration_ms: 12 } });
  const toolMsg = st.messages.find((m) => m.callId === "c1");
  assert.equal(toolMsg.pending, false);
  assert.equal(toolMsg.verdict, "PASS");
  st = applyStudioEvent(st, { id: 6, type: "assistant_message", data: { content: "Hello world", model: "deepseek-chat" } });
  assert.equal(st.streamingText, "");
  const countBeforeDup = st.messages.length;
  st = applyStudioEvent(st, { id: 6, type: "assistant_message", data: { content: "dup" } });
  assert.equal(st.messages.length, countBeforeDup);

  const summary = formatUsageSummary({
    total_tokens: 125000,
    input_tokens: 100000,
    cache_read_tokens: 20000,
    cache_write_tokens: 0,
    output_tokens: 5000,
    estimated_cost_cny: 0.42,
    budget_limit_cny: 20,
    budget_status: "ok",
  });
  assert.equal(summary.totalText, "125.0k");
  assert.equal(summary.costText, "¥0.42");
});

test("SSE reconnect controller tracks lastEventId cleanly", () => {
  const listeners = new Map();
  let lastUrl = "";
  const fakeSource = {
    addEventListener(type, fn) { listeners.set(type, fn); },
    close() {},
  };
  const received = [];
  const ctrl = new SseReconnectController({
    buildUrl: (id) => { lastUrl = `/events?last_event_id=${id}`; return lastUrl; },
    onEvent: (ev) => received.push(ev),
    createSource: () => fakeSource,
  });
  ctrl.start(5);
  assert.equal(lastUrl, "/events?last_event_id=5");
  listeners.get("assistant_message")({ data: JSON.stringify({ id: 9, type: "assistant_message", data: { content: "hi" } }) });
  assert.equal(ctrl.lastEventId, 9);
  assert.equal(received.length, 1);
  ctrl.stop();
});
