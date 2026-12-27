<script setup lang="ts">
import { STAGES, STAGE_LABELS, formatUsageSummary, verdictLabel } from "@agent-eda/shared";
import { computed, ref } from "vue";
import { useStudioStore } from "../stores/studio";
import Icon from "./Icon.vue";

const store = useStudioStore();
const menuOpen = ref(false);

const usageView = computed(() => formatUsageSummary(store.session.usage));
const stageIdx = computed(() => Math.max(0, STAGES.indexOf(store.session.stage)) + 1);
const currentStageLabel = computed(() => STAGE_LABELS[store.session.stage] || store.session.stage);

function dotClass(stageId: string): string {
  const v = String(store.session.stageVerdicts?.[stageId] || "UNMEASURED").toUpperCase();
  if (store.session.stage === stageId && store.session.status === "RUNNING") return "dot-running";
  if (v === "PASS") return "dot-pass";
  if (v === "FAIL") return "dot-fail";
  return "dot-unmeasured";
}
</script>

<template>
  <header class="wb-header">
    <div class="wh-left">
      <button
        v-if="!store.sidebarOpen"
        class="icon-btn"
        type="button"
        title="展开侧栏"
        @click="store.sidebarOpen = true"
      >
        <Icon name="sidebar" :size="16" />
      </button>

      <h2 class="wh-title" :title="store.session.name">{{ store.session.name }}</h2>

      <div class="stage-drop-wrap">
        <button
          class="stage-pill"
          type="button"
          @click="menuOpen = !menuOpen"
        >
          <span class="dot" :class="dotClass(store.session.stage)"></span>
          <span>{{ currentStageLabel }}</span>
          <span class="stage-step tabular">{{ stageIdx }}/{{ STAGES.length }}</span>
          <Icon name="chevron-down" :size="13" />
        </button>

        <div v-if="menuOpen" class="stage-popover" @mouseleave="menuOpen = false">
          <div class="sp-title">工程推进阶段</div>
          <div v-for="(s, idx) in STAGES" :key="s" class="sp-row" :class="{ active: store.session.stage === s }">
            <span class="dot" :class="dotClass(s)"></span>
            <span class="sp-idx tabular">{{ idx + 1 }}.</span>
            <span class="sp-name">{{ STAGE_LABELS[s] }}</span>
            <span class="sp-verdict">{{ verdictLabel(store.session.stageVerdicts?.[s]) }}</span>
          </div>
        </div>
      </div>
      <div class="mode-seg" role="group" aria-label="协驾模式">
        <button
          type="button"
          class="mode-btn"
          :class="{ active: (store.session.copilotMode || 'free') === 'free' }"
          title="自由协驾：由 Agent 自主读板、决策与显式绘改（signal / draw-sch / draw-pcb），严禁自动布局/自动布线"
          @click="store.setCopilotMode('free')"
        >
          自由协驾
        </button>
        <button
          type="button"
          class="mode-btn"
          :class="{ active: store.session.copilotMode === 'strict' }"
          title="严审把关：窄阶段白名单 + 分步计划门与原理图验收确认"
          @click="store.setCopilotMode('strict')"
        >
          严审把关
        </button>
      </div>
    </div>

    <div class="wh-right">
      <span
        v-if="Number(store.session.usage?.total_tokens || 0) > 0"
        class="cost-chip mono tabular"
        :class="{ warn: usageView.budgetStatus === 'warning', fail: usageView.budgetStatus === 'exceeded' }"
        :title="`输入 ${usageView.inputText} / 缓存读 ${usageView.cacheReadText} / 缓存写 ${usageView.cacheWriteText} / 输出 ${usageView.outputText}`"
      >
        {{ usageView.totalText }} · {{ usageView.budgetText }}
      </span>

      <button class="btn btn-sm" type="button" @click="store.openInEasyEda">
        <Icon name="external" :size="13" />
        <span>打开嘉立创</span>
      </button>

      <button
        class="icon-btn"
        :class="{ active: store.inspectorOpen }"
        type="button"
        title="显示/收起右侧工程视口"
        @click="store.inspectorOpen = !store.inspectorOpen"
      >
        <Icon name="panel-right" :size="16" />
      </button>
    </div>
  </header>
</template>

<style scoped>
.wb-header {
  height: 48px;
  padding: 0 14px;
  border-bottom: 1px solid var(--border-subtle);
  background: #ffffff;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-shrink: 0;
}

.wh-left,
.wh-right {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.wh-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--ink-1);
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.stage-drop-wrap {
  position: relative;
}

.stage-pill {
  appearance: none;
  height: 28px;
  padding: 0 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: #ffffff;
  color: var(--ink-2);
  font-size: 12px;
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
}
.stage-pill:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--ink-1);
}
.stage-step {
  color: var(--ink-3);
}

.mode-seg {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-subtle);
  flex-shrink: 0;
}
.mode-btn {
  appearance: none;
  border: 0;
  background: transparent;
  color: var(--ink-3);
  height: 22px;
  padding: 0 9px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.12s ease, color 0.12s ease;
}
.mode-btn:hover {
  color: var(--ink-1);
}
.mode-btn.active {
  background: #ffffff;
  color: var(--ink-1);
  box-shadow: 0 1px 2px rgba(24, 24, 27, 0.08);
}

.stage-popover {
  position: absolute;
  top: 34px;
  left: 0;
  width: 236px;
  padding: 6px;
  background: #ffffff;
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-popover);
  z-index: 30;
}

.sp-title {
  padding: 4px 8px 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-3);
}

.sp-row {
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12.5px;
  color: var(--ink-2);
}
.sp-row.active {
  background: var(--accent-tint);
  color: var(--accent);
  font-weight: 600;
}
.sp-idx {
  color: var(--ink-3);
  width: 14px;
}
.sp-name {
  flex: 1;
}
.sp-verdict {
  font-size: 12px;
  color: var(--ink-3);
}

.cost-chip {
  height: 24px;
  padding: 0 4px;
  border-radius: 999px;
  border: 0;
  background: transparent;
  color: var(--ink-3);
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
  flex-shrink: 0;
}
.cost-chip.warn {
  padding: 0 8px;
  border: 1px solid var(--warn-border);
  background: var(--warn-tint);
  color: var(--warn);
}
.cost-chip.fail {
  padding: 0 8px;
  border: 1px solid var(--fail-border);
  background: var(--fail-tint);
  color: var(--fail);
}
</style>
