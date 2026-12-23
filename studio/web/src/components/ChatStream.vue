<script setup lang="ts">
import { verdictLabel } from "@agent-eda/shared";
import { ref } from "vue";
import { useStudioStore } from "../stores/studio";
import PlanGateCard from "./PlanGateCard.vue";
import QuestionCard from "./QuestionCard.vue";

const store = useStudioStore();
const draft = ref("");
const expandedTools = ref<Record<string, boolean>>({});

function toggleTool(id: string) {
  expandedTools.value[id] = !expandedTools.value[id];
}

async function onSend() {
  const txt = draft.value.trim();
  if (!txt) return;
  draft.value = "";
  await store.sendMessage(txt);
}

function toolDot(v: string, pending?: boolean): string {
  if (pending) return "dot-running";
  if (v === "PASS") return "dot-pass";
  if (v === "FAIL") return "dot-fail";
  return "dot-unmeasured";
}
</script>

<template>
  <section class="chat-pane">
    <div v-if="store.session.brakeState" class="brake-banner">
      <strong>自动刹车暂停（{{ store.session.brakeState.kind }}）</strong>
      <div>{{ store.session.brakeState.message }}</div>
      <div class="brake-tip">建议：{{ store.session.brakeState.suggestion }}</div>
    </div>

    <div class="stream-scroll">
      <div v-if="store.session.messages.length === 0 && !store.session.streamingText" class="panel-empty">
        在下方输入硬件需求（如“设计一块四层 ESP32-S31 核心板，USB-C 供电，带 16MB PSRAM 与板边天线”）。<br />
        Agent 会按 7 阶段流程追问边界、沉淀选型账本并提交计划门供你拍板。
      </div>

      <template v-for="m in store.session.messages" :key="m.id">
        <div v-if="m.role === 'user'" class="msg msg-user">
          <div class="msg-meta">你</div>
          <div class="msg-text">{{ m.content }}</div>
        </div>

        <div v-else-if="m.role === 'assistant'" class="msg msg-assistant">
          <div class="msg-meta">
            <span>Agent</span>
            <span v-if="m.model" class="mono">{{ m.model }}</span>
          </div>
          <div class="msg-text">{{ m.content }}</div>
        </div>

        <div v-else-if="m.role === 'tool'" class="tool-row">
          <button class="tool-head" @click="toggleTool(m.id)">
            <span class="dot" :class="toolDot(m.verdict, m.pending)"></span>
            <span class="mono tool-name">{{ m.name }}</span>
            <span class="tool-summary">{{ m.summary }}</span>
            <span class="mono tabular tool-dur">{{ m.pending ? "…" : `${m.durationMs}ms` }}</span>
            <span class="tool-v">{{ m.pending ? "运行中" : verdictLabel(m.verdict) }}</span>
          </button>
          <pre v-if="expandedTools[m.id]" class="tool-json mono">{{ JSON.stringify(m.result ?? m.arguments, null, 2) }}</pre>
        </div>

        <div v-else-if="m.role === 'compaction'" class="compact-card">
          <div class="compact-title">
            5 条指针式上下文压缩 #{{ m.meta?.seq }}
            <span class="mono tabular">({{ m.meta?.tokens_before }} → {{ m.meta?.tokens_after }} tok)</span>
          </div>
          <pre class="compact-body">{{ m.content }}</pre>
        </div>

        <div v-else-if="m.role === 'error'" class="err-card">
          <strong class="mono">{{ m.code }}</strong>：{{ m.content }}
        </div>
      </template>

      <div v-if="store.session.streamingText" class="msg msg-assistant">
        <div class="msg-meta">Agent（输出中…）</div>
        <div class="msg-text">{{ store.session.streamingText }}</div>
      </div>

      <QuestionCard
        v-if="store.session.pendingQuestion"
        :question="store.session.pendingQuestion"
        @answer="(ans) => store.sendMessage(ans)"
      />

      <PlanGateCard
        v-if="store.session.planGate"
        :gate="store.session.planGate"
        @decide="(act, note) => store.decideGate(act, note)"
      />
    </div>

    <footer class="composer">
      <textarea
        v-model="draft"
        class="textarea composer-input"
        :disabled="!store.activeProjectId"
        placeholder="输入需求、回复追问或局部修改要求（Ctrl+Enter 发送）..."
        @keydown.ctrl.enter.prevent="onSend"
      />
      <div class="composer-bar">
        <div class="composer-left">
          <button
            class="btn btn-sm"
            :disabled="!store.activeProjectId"
            title="生成 5 条指针式简体中文摘要并丢弃原始大日志"
            @click="store.compactNow"
          >
            压缩上下文
          </button>
          <span class="status-text mono">{{ store.session.status }}</span>
        </div>
        <div class="composer-right">
          <button
            v-if="store.session.status === 'RUNNING'"
            class="btn btn-danger btn-sm"
            @click="store.cancelTurn"
          >
            停止
          </button>
          <button
            class="btn btn-primary btn-sm"
            :disabled="!store.activeProjectId || !draft.trim()"
            @click="onSend"
          >
            发送
          </button>
        </div>
      </div>
    </footer>
  </section>
</template>

<style scoped>
.chat-pane {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  border-right: 1px solid var(--border);
  background: #ffffff;
}
.brake-banner {
  margin: 8px 10px 0;
  padding: 8px 10px;
  border: 1px solid #fecaca;
  border-radius: 4px;
  background: var(--fail-tint);
  color: var(--fail);
  font-size: 12px;
}
.brake-tip {
  margin-top: 3px;
  color: var(--ink-2);
}
.stream-scroll {
  flex: 1;
  overflow-y: auto;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.msg {
  padding: 8px 10px;
  border-radius: 4px;
  border: 1px solid var(--border);
}
.msg-user {
  background: var(--bg-subtle);
  align-self: flex-end;
  max-width: 92%;
}
.msg-assistant {
  background: #ffffff;
}
.msg-meta {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--ink-3);
  margin-bottom: 3px;
}
.msg-text {
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--ink-1);
}
.tool-row {
  border: 1px solid var(--border);
  border-radius: 4px;
  background: var(--bg-subtle);
  overflow: hidden;
}
.tool-head {
  width: 100%;
  border: 0;
  background: transparent;
  padding: 5px 8px;
  display: flex;
  align-items: center;
  gap: 7px;
  cursor: pointer;
  text-align: left;
  font-size: 12px;
}
.tool-head:hover {
  background: var(--bg-muted);
}
.tool-name {
  color: var(--ink-1);
  font-weight: 600;
}
.tool-summary {
  color: var(--ink-3);
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tool-dur,
.tool-v {
  color: var(--ink-3);
  font-size: 12px;
  white-space: nowrap;
}
.tool-json {
  margin: 0;
  padding: 8px;
  border-top: 1px solid var(--border);
  background: #ffffff;
  font-size: 12px;
  max-height: 220px;
  overflow: auto;
}
.compact-card {
  border: 1px solid var(--border-strong);
  border-radius: 4px;
  background: var(--bg-subtle);
  padding: 8px 10px;
  font-size: 12px;
}
.compact-title {
  font-weight: 600;
  color: var(--ink-2);
  margin-bottom: 4px;
}
.compact-body {
  margin: 0;
  white-space: pre-wrap;
  font-family: var(--font-sans);
  color: var(--ink-1);
}
.err-card {
  border: 1px solid #fecaca;
  border-radius: 4px;
  background: var(--fail-tint);
  color: var(--fail);
  padding: 8px 10px;
  font-size: 12px;
}
.composer {
  border-top: 1px solid var(--border);
  padding: 8px 10px;
  background: var(--bg-subtle);
}
.composer-input {
  width: 100%;
  min-height: 60px;
  background: #ffffff;
}
.composer-bar {
  margin-top: 6px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.composer-left,
.composer-right {
  display: flex;
  align-items: center;
  gap: 8px;
}
.status-text {
  font-size: 12px;
  color: var(--ink-3);
}
</style>
