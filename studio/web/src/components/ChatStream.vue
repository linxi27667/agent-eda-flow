<script setup lang="ts">
import { verdictLabel } from "@agent-eda/shared";
import { ref } from "vue";
import { useStudioStore } from "../stores/studio";
import { renderMarkdown } from "../utils/markdown";
import Icon from "./Icon.vue";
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
    <div v-if="store.session.brakeState" class="brake-card">
      <div class="bc-head">
        <Icon name="alert" :size="15" />
        <strong>已自动暂停（{{ store.session.brakeState.kind }}）</strong>
      </div>
      <div class="bc-msg">{{ store.session.brakeState.message }}</div>
      <div class="bc-tip">建议：{{ store.session.brakeState.suggestion }}</div>
    </div>

    <div class="stream-scroll">
      <div class="stream-inner">
        <div v-if="store.session.messages.length === 0 && !store.session.streamingText" class="chat-empty">
          <div class="ce-title">工程已就绪</div>
          <div class="ce-desc">先沿真实引脚与网表查清电路（signal），再由 Agent 显式决定原理图与 PCB 几何（draw-sch / draw-pcb）并在新副本重开验净（严禁自动布局/自动布线）。</div>
        </div>

        <template v-for="m in store.session.messages" :key="m.id">
          <div v-if="m.role === 'user'" class="msg-user-wrap">
            <div class="msg-user">{{ m.content }}</div>
          </div>

          <div v-else-if="m.role === 'assistant'" class="msg-assistant">
            <div class="ma-head">
              <Icon name="logo" :size="16" />
              <span class="ma-name">Hardware Agent</span>
              <span v-if="m.model" class="ma-model mono">{{ m.model }}</span>
            </div>
            <div class="md-prose" v-html="renderMarkdown(m.content)"></div>
          </div>

          <div v-else-if="m.role === 'tool'" class="tool-chip">
            <button class="tool-head" type="button" @click="toggleTool(m.id)">
              <Icon :name="expandedTools[m.id] ? 'chevron-down' : 'chevron-right'" :size="13" />
              <span class="dot" :class="toolDot(m.verdict, m.pending)"></span>
              <span class="mono tool-name">{{ m.name }}</span>
              <span class="tool-summary">{{ m.summary }}</span>
              <span class="mono tabular tool-dur">{{ m.pending ? "…" : `${m.durationMs}ms` }}</span>
              <span class="tool-v">{{ m.pending ? "执行中" : verdictLabel(m.verdict) }}</span>
            </button>
            <pre v-if="expandedTools[m.id]" class="tool-json mono">{{ JSON.stringify(m.result ?? m.arguments, null, 2) }}</pre>
          </div>

          <div v-else-if="m.role === 'compaction'" class="compact-card">
            <div class="compact-head">
              <Icon name="compress" :size="13" />
              <span>已压缩上下文摘要 #{{ m.meta?.seq }}</span>
              <span class="mono tabular compact-tok">{{ m.meta?.tokens_before }} → {{ m.meta?.tokens_after }}</span>
            </div>
            <pre class="compact-body">{{ m.content }}</pre>
          </div>

          <div v-else-if="m.role === 'error'" class="err-card">
            <strong class="mono">{{ m.code }}</strong>：{{ m.content }}
          </div>
        </template>

        <div v-if="store.session.streamingText" class="msg-assistant">
          <div class="ma-head">
            <Icon name="logo" :size="16" />
            <span class="ma-name">Hardware Agent</span>
            <span class="ma-model">生成中…</span>
          </div>
          <div class="md-prose" v-html="renderMarkdown(store.session.streamingText)"></div>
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
    </div>

    <footer class="composer-wrap">
      <div class="composer-box">
        <textarea
          v-model="draft"
          class="c-textarea"
          rows="2"
          placeholder="补充需求、确认参数或发送修改指令（Ctrl + Enter 发送）…"
          @keydown.ctrl.enter.prevent="onSend"
          @keydown.meta.enter.prevent="onSend"
        />
        <div class="c-bar">
          <div class="c-left">
            <button
              class="c-pill"
              type="button"
              :title="store.hasConfiguredKey ? '切换模型配置' : '点击配置 API Key'"
              @click="store.settingsOpen = true"
            >
              <span class="dot" :class="store.hasConfiguredKey ? 'dot-pass' : 'dot-warn'"></span>
              <span class="mono">{{ store.activeArchitectModel }}</span>
            </button>
            <button
              class="c-pill"
              type="button"
              title="生成 5 条指针式摘要并清理冗余输出"
              @click="store.compactNow"
            >
              <Icon name="compress" :size="12" />
              <span>压缩上下文</span>
            </button>
          </div>
          <div class="c-right">
            <button
              v-if="store.session.status === 'RUNNING'"
              class="btn btn-danger btn-sm"
              type="button"
              @click="store.cancelTurn"
            >
              <Icon name="stop" :size="12" />
              <span>停止</span>
            </button>
            <button
              v-else
              class="btn btn-primary btn-sm c-send"
              type="button"
              :disabled="!draft.trim()"
              @click="onSend"
            >
              <Icon name="send" :size="13" />
            </button>
          </div>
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
  min-width: 0;
  background: #ffffff;
}

.brake-card {
  margin: 12px 18px 0;
  padding: 10px 13px;
  border-radius: var(--radius-lg);
  border: 1px solid var(--fail-border);
  background: var(--fail-tint);
  font-size: 12.5px;
  color: var(--fail);
}
.bc-head {
  display: flex;
  align-items: center;
  gap: 6px;
}
.bc-msg {
  margin-top: 3px;
}
.bc-tip {
  margin-top: 3px;
  color: var(--ink-2);
}

.stream-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 18px 20px 12px;
}

.stream-inner {
  max-width: 720px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.chat-empty {
  padding: 36px 20px;
  text-align: center;
}
.ce-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--ink-1);
}
.ce-desc {
  margin-top: 6px;
  font-size: 13px;
  color: var(--ink-3);
}

.msg-user-wrap {
  display: flex;
  justify-content: flex-end;
}
.msg-user {
  max-width: 84%;
  padding: 10px 14px;
  border-radius: 14px;
  background: var(--bg-hover);
  color: var(--ink-1);
  font-size: 14px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
}

.msg-assistant {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ma-head {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12.5px;
}
.ma-name {
  font-weight: 600;
  color: var(--ink-1);
}
.ma-model {
  color: var(--ink-3);
  font-size: 12px;
}

.tool-chip {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
  overflow: hidden;
}
.tool-head {
  width: 100%;
  appearance: none;
  border: 0;
  background: transparent;
  padding: 7px 10px;
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  cursor: pointer;
  color: var(--ink-2);
  text-align: left;
}
.tool-head:hover {
  background: var(--bg-hover);
}
.tool-name {
  color: var(--ink-1);
  font-weight: 600;
}
.tool-summary {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ink-3);
}
.tool-dur,
.tool-v {
  color: var(--ink-3);
  white-space: nowrap;
  flex-shrink: 0;
}
.tool-json {
  margin: 0;
  padding: 10px 12px;
  border-top: 1px solid var(--border);
  background: #ffffff;
  font-size: 12px;
  line-height: 1.5;
  max-height: 220px;
  overflow: auto;
}

.compact-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--bg-subtle);
  padding: 10px 12px;
}
.compact-head {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-2);
  margin-bottom: 6px;
}
.compact-tok {
  margin-left: auto;
  color: var(--ink-3);
  font-weight: 400;
}
.compact-body {
  margin: 0;
  white-space: pre-wrap;
  font-family: var(--font-sans);
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--ink-1);
}

.err-card {
  border: 1px solid var(--fail-border);
  border-radius: var(--radius-lg);
  background: var(--fail-tint);
  color: var(--fail);
  padding: 10px 12px;
  font-size: 12.5px;
}

.composer-wrap {
  padding: 10px 18px 16px;
  background: #ffffff;
}
.composer-box {
  max-width: 720px;
  margin: 0 auto;
  border: 1px solid var(--border-strong);
  border-radius: 14px;
  background: #ffffff;
  box-shadow: var(--shadow-composer);
  padding: 10px 12px 9px;
}
.composer-box:focus-within {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px rgba(24, 24, 27, 0.08), var(--shadow-composer);
}
.c-textarea {
  width: 100%;
  border: 0;
  outline: none;
  resize: none;
  background: transparent;
  font-size: 13.5px;
  line-height: 1.55;
  color: var(--ink-1);
}
.c-textarea::placeholder {
  color: var(--ink-3);
}
.c-bar {
  margin-top: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.c-left,
.c-right {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.c-pill {
  appearance: none;
  height: 26px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-subtle);
  color: var(--ink-2);
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
}
.c-pill:hover {
  background: var(--bg-hover);
  color: var(--ink-1);
}
.c-send {
  width: 30px;
  height: 30px;
  padding: 0;
  border-radius: 999px;
}
</style>
