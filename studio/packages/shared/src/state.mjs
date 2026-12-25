/**
 * Pure session state reducer for AgentEDA-Flow Studio SSE events.
 * Supports incremental delta streaming, tool collapse rows, plan gates, and compaction banners.
 */

import { STAGES } from "./protocol.mjs";
import { combineVerdicts } from "./verdict.mjs";

export function createInitialSessionState() {
  const stageVerdicts = {};
  for (const s of STAGES) {
    stageVerdicts[s] = s === "created" ? "PASS" : "UNMEASURED";
  }
  return {
    projectId: "",
    name: "",
    projectDir: "",
    runDir: "",
    stage: "requirements",
    status: "IDLE",
    copilotMode: "free",
    stageVerdicts,
    overallVerdict: "UNMEASURED",
    messages: [],
    streamingText: "",
    pendingQuestion: null,
    planGate: null,
    lastCompaction: null,
    brakeState: null,
    requirementsLedger: { rev: 0, constraints: [], prohibitions: [], confirmed_items: [], assumed_items: [], open_questions: [] },
    selectionSession: { rev: 0, decisions: [], rejected_alternatives: [] },
    issuesSummary: { opened: 0, closed: 0, still_open: 0, by_category: {}, items: [] },
    pluginContext: null,
    usage: {
      budget_limit_cny: 20,
      budget_status: "ok",
      input_tokens: 0,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      output_tokens: 0,
      total_tokens: 0,
      estimated_cost_cny: 0,
      calls_count: 0,
    },
    lastEventId: 0,
  };
}

export function hydrateFromSnapshot(state, snap) {
  if (!snap || typeof snap !== "object") return state;
  const nextVerdicts = snap.stage_verdicts ? { ...state.stageVerdicts, ...snap.stage_verdicts } : state.stageVerdicts;
  return {
    ...state,
    projectId: snap.project_id || state.projectId,
    name: snap.name || state.name,
    projectDir: snap.project_dir || state.projectDir,
    runDir: snap.run_dir || state.runDir,
    stage: snap.stage || state.stage,
    status: snap.status || state.status,
    copilotMode: snap.copilot_mode || state.copilotMode || "free",
    stageVerdicts: nextVerdicts,
    overallVerdict: combineVerdicts(Object.values(nextVerdicts)),
    pendingQuestion: snap.pending_question ?? null,
    planGate: snap.plan_gate ?? null,
    lastCompaction: snap.last_compaction ?? state.lastCompaction,
    brakeState: snap.brake_state ?? null,
    requirementsLedger: snap.requirements_ledger || state.requirementsLedger,
    selectionSession: snap.selection_session || state.selectionSession,
    issuesSummary: snap.issues_summary || state.issuesSummary,
    pluginContext: snap.plugin_context ?? state.pluginContext,
    usage: snap.usage || state.usage,
  };
}

export function applyStudioEvent(state, ev) {
  if (!ev || typeof ev !== "object") return state;
  const evId = Number(ev.id || 0);
  if (evId > 0 && evId <= state.lastEventId) return state;

  const next = { ...state, lastEventId: evId > 0 ? evId : state.lastEventId };
  const d = ev.data || {};

  switch (ev.type) {
    case "stage_changed": {
      const verdicts = d.stage_verdicts ? { ...next.stageVerdicts, ...d.stage_verdicts } : next.stageVerdicts;
      next.stage = d.stage || next.stage;
      next.stageVerdicts = verdicts;
      next.overallVerdict = combineVerdicts(Object.values(verdicts));
      return next;
    }
    case "user_message": {
      next.messages = [
        ...next.messages,
        { id: `u_${evId}`, role: "user", content: d.content || "", ts: ev.ts || "" },
      ];
      next.pendingQuestion = null;
      next.status = "RUNNING";
      return next;
    }
    case "assistant_delta": {
      next.streamingText = (next.streamingText || "") + String(d.delta || "");
      return next;
    }
    case "assistant_message": {
      next.streamingText = "";
      next.messages = [
        ...next.messages,
        {
          id: `a_${evId}`,
          role: "assistant",
          content: d.content || "",
          model: d.model || "",
          stage: d.stage || next.stage,
          ts: ev.ts || "",
        },
      ];
      if (d.cancelled) next.status = "CANCELLED";
      return next;
    }
    case "tool_start": {
      next.messages = [
        ...next.messages,
        {
          id: `t_${d.call_id || evId}`,
          callId: d.call_id || "",
          role: "tool",
          name: d.name || "tool",
          arguments: d.arguments || {},
          verdict: "UNMEASURED",
          summary: "执行中...",
          durationMs: 0,
          result: null,
          pending: true,
          ts: ev.ts || "",
        },
      ];
      return next;
    }
    case "tool_end": {
      const targetId = d.call_id || "";
      let matched = false;
      next.messages = next.messages.map((m) => {
        if (m.role === "tool" && targetId && m.callId === targetId) {
          matched = true;
          return {
            ...m,
            pending: false,
            verdict: d.verdict || "UNMEASURED",
            summary: d.summary || "已完成",
            durationMs: Number(d.duration_ms || 0),
            result: d.result ?? null,
          };
        }
        return m;
      });
      if (!matched) {
        next.messages = [
          ...next.messages,
          {
            id: `t_${targetId || evId}`,
            callId: targetId,
            role: "tool",
            name: d.name || "tool",
            pending: false,
            verdict: d.verdict || "UNMEASURED",
            summary: d.summary || "已完成",
            durationMs: Number(d.duration_ms || 0),
            result: d.result ?? null,
            ts: ev.ts || "",
          },
        ];
      }
      return next;
    }
    case "question_card": {
      next.pendingQuestion = d;
      next.status = "WAITING_USER";
      return next;
    }
    case "plan_gate": {
      next.planGate = d;
      if (d.status === "WAITING_CONFIRMATION") {
        next.stage = "plan";
        next.status = "WAITING_CONFIRMATION";
      } else {
        next.status = "IDLE";
      }
      return next;
    }
    case "compaction": {
      next.lastCompaction = d;
      next.messages = [
        ...next.messages,
        { id: `c_${evId}`, role: "compaction", content: d.summary || "", meta: d, ts: ev.ts || "" },
      ];
      return next;
    }
    case "usage_update": {
      next.usage = { ...next.usage, ...d };
      return next;
    }
    case "brake_triggered": {
      next.brakeState = d;
      next.status = "PAUSED_BRAKE";
      return next;
    }
    case "ledger_update": {
      if (d.kind === "requirements") next.requirementsLedger = d.data || next.requirementsLedger;
      if (d.kind === "selection") next.selectionSession = d.data || next.selectionSession;
      if (d.kind === "issues") next.issuesSummary = d.data || next.issuesSummary;
      return next;
    }
    case "plugin_context": {
      next.pluginContext = d;
      return next;
    }
    case "mode_changed": {
      if (d.copilot_mode === "free" || d.copilot_mode === "strict") {
        next.copilotMode = d.copilot_mode;
      }
      return next;
    }
    case "error": {
      next.status = "ERROR";
      next.messages = [
        ...next.messages,
        { id: `e_${evId}`, role: "error", content: d.message || "未知错误", code: d.code || "ERROR", ts: ev.ts || "" },
      ];
      return next;
    }
    default:
      return next;
  }
}
