<script setup lang="ts">
import { STAGES, STAGE_LABELS, STUDIO_ATTRIBUTION, formatUsageSummary } from "@agent-eda/shared";
import { computed, ref } from "vue";
import { useStudioStore } from "../stores/studio";

const store = useStudioStore();
const creating = ref(false);
const newName = ref("");

const usageView = computed(() => formatUsageSummary(store.session.usage));
const activeArch = computed(() => {
  const cfg = store.profilesConfig;
  if (!cfg?.profiles) return "未配置";
  const p = cfg.profiles.find((x: any) => x.id === cfg.architect_profile_id);
  return p?.model || "未配置";
});

function dotClass(stageId: string): string {
  const v = String(store.session.stageVerdicts?.[stageId] || "UNMEASURED").toUpperCase();
  if (store.session.stage === stageId && store.session.status === "RUNNING") return "dot-running";
  if (v === "PASS") return "dot-pass";
  if (v === "FAIL") return "dot-fail";
  return "dot-unmeasured";
}

async function onCreate() {
  const n = newName.value.trim();
  if (!n) return;
  await store.createProject(n);
  newName.value = "";
  creating.value = false;
}
</script>

<template>
  <header class="topbar">
    <div class="tb-left">
      <strong class="brand-name">AgentEDA Studio</strong>
      <span class="ver-tag mono">v{{ STUDIO_ATTRIBUTION.version }}</span>

      <template v-if="creating">
        <input
          v-model="newName"
          class="input tb-new-input"
          placeholder="输入工程名..."
          @keyup.enter="onCreate"
        />
        <button class="btn btn-primary btn-sm" @click="onCreate">创建</button>
        <button class="btn btn-sm" @click="creating = false">取消</button>
      </template>
      <template v-else>
        <select
          class="select tb-proj-select"
          :value="store.activeProjectId"
          @change="(e) => store.selectProject((e.target as HTMLSelectElement).value)"
        >
          <option v-if="store.projects.length === 0" value="">暂无工程</option>
          <option v-for="p in store.projects" :key="p.project_id" :value="p.project_id">
            {{ p.name }}
          </option>
        </select>
        <button class="btn btn-soft btn-sm" @click="creating = true">+ 新建</button>
      </template>
    </div>

    <nav class="stage-rail" aria-label="7 阶段进度">
      <span
        v-for="s in STAGES"
        :key="s"
        class="stage-chip"
        :class="{ active: store.session.stage === s }"
        :title="`${STAGE_LABELS[s]} (${store.session.stageVerdicts?.[s] || 'UNMEASURED'})`"
      >
        <span class="dot" :class="dotClass(s)"></span>
        <span>{{ STAGE_LABELS[s] }}</span>
      </span>
    </nav>

    <div class="tb-right">
      <span
        class="usage-pill mono tabular"
        :class="{ warn: usageView.budgetStatus === 'warning', fail: usageView.budgetStatus === 'exceeded' }"
        :title="`输入 ${usageView.inputText} / 缓存读 ${usageView.cacheReadText} / 缓存写 ${usageView.cacheWriteText} / 输出 ${usageView.outputText}`"
      >
        {{ activeArch }} · {{ usageView.totalText }} · {{ usageView.budgetText }}
      </span>
      <button class="btn btn-sm" :disabled="!store.activeProjectId" @click="store.openInEasyEda">
        导入嘉立创
      </button>
      <button class="btn btn-sm" @click="store.settingsOpen = true">设置</button>
      <a
        class="author-link mono"
        :href="STUDIO_ATTRIBUTION.repoUrl"
        target="_blank"
        rel="noopener noreferrer"
        :title="`${STUDIO_ATTRIBUTION.author} (${STUDIO_ATTRIBUTION.githubHandle})`"
      >
        by {{ STUDIO_ATTRIBUTION.author }} ({{ STUDIO_ATTRIBUTION.githubHandle }})
      </a>
    </div>
  </header>
</template>

<style scoped>
.topbar {
  height: 44px;
  padding: 0 12px;
  background: var(--bg-subtle);
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  overflow-x: auto;
}
.tb-left,
.tb-right {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-shrink: 0;
}
.brand-name {
  font-size: 14px;
  color: var(--ink-1);
  letter-spacing: -0.01em;
}
.ver-tag {
  font-size: 12px;
  color: var(--ink-3);
  border: 1px solid var(--border);
  background: #fff;
  padding: 0 5px;
  border-radius: 3px;
}
.tb-proj-select {
  height: 27px;
  max-width: 170px;
  font-size: 12px;
}
.tb-new-input {
  height: 27px;
  width: 130px;
  font-size: 12px;
}
.stage-rail {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}
.stage-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  padding: 2px 7px;
  border-radius: 3px;
  color: var(--ink-3);
  border: 1px solid transparent;
  white-space: nowrap;
}
.stage-chip.active {
  color: var(--ink-1);
  font-weight: 600;
  background: #ffffff;
  border-color: var(--border-strong);
}
.usage-pill {
  font-size: 12px;
  color: var(--ink-2);
  background: #ffffff;
  border: 1px solid var(--border);
  border-radius: 3px;
  padding: 2px 7px;
  white-space: nowrap;
}
.usage-pill.warn {
  border-color: #fde68a;
  background: var(--warn-tint);
  color: #b45309;
}
.usage-pill.fail {
  border-color: #fecaca;
  background: var(--fail-tint);
  color: var(--fail);
}
.author-link {
  font-size: 12px;
  color: var(--ink-3);
  text-decoration: none;
  white-space: nowrap;
}
.author-link:hover {
  color: var(--brand);
  text-decoration: underline;
}
</style>
