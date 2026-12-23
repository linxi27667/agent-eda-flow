<script setup lang="ts">
import { STAGE_LABELS, STUDIO_ATTRIBUTION } from "@agent-eda/shared";
import { useStudioStore } from "../stores/studio";
import Icon from "./Icon.vue";

const store = useStudioStore();

function dotClass(proj: Record<string, any>): string {
  if (proj.status === "RUNNING") return "dot-running";
  if (proj.overall_verdict === "PASS") return "dot-pass";
  if (proj.overall_verdict === "FAIL") return "dot-fail";
  return "dot-unmeasured";
}
</script>

<template>
  <aside v-if="store.sidebarOpen" class="sidebar">
    <div class="sb-top">
      <button class="sb-brand" type="button" @click="store.goWelcome">
        <Icon name="logo" :size="24" />
        <span class="sb-brand-text">AgentEDA Studio</span>
      </button>
      <button
        class="icon-btn"
        type="button"
        title="收起侧栏"
        @click="store.sidebarOpen = false"
      >
        <Icon name="sidebar" :size="16" />
      </button>
    </div>

    <div class="sb-cta">
      <button class="btn sb-new-btn" type="button" @click="store.goWelcome">
        <Icon name="plus" :size="15" />
        <span>新建工程</span>
      </button>
    </div>

    <div class="sb-section-label">我的工程</div>
    <div class="sb-list">
      <div v-if="store.projects.length === 0" class="sb-empty">
        暂无工程，在右侧直接输入需求即可创建。
      </div>
      <button
        v-for="p in store.projects"
        :key="p.project_id"
        type="button"
        class="sb-item"
        :class="{ active: store.viewMode === 'workbench' && store.activeProjectId === p.project_id }"
        @click="store.selectProject(p.project_id)"
      >
        <span class="dot" :class="dotClass(p)"></span>
        <span class="sb-item-body">
          <span class="sb-item-name">{{ p.name }}</span>
          <span class="sb-item-sub">{{ STAGE_LABELS[p.stage] || p.stage }}</span>
        </span>
      </button>
    </div>

    <div class="sb-dock">
      <button class="sb-dock-btn" type="button" @click="store.openFactsLibrary">
        <Icon name="book" :size="15" />
        <span class="sb-dock-label">器件库</span>
        <span class="sb-dock-meta tabular">{{ store.partFacts.length }}</span>
      </button>
      <button class="sb-dock-btn" type="button" @click="store.bridgeModalOpen = true">
        <Icon name="plug" :size="15" />
        <span class="sb-dock-label">插件桥接</span>
        <span v-if="store.pluginStatus?.last_seen" class="dot dot-pass"></span>
      </button>
      <button class="sb-dock-btn" type="button" @click="store.settingsOpen = true">
        <Icon name="sliders" :size="15" />
        <span class="sb-dock-label">设置</span>
        <span class="sb-dock-meta mono">{{ store.activeArchitectModel.slice(0, 12) }}</span>
      </button>

      <a
        class="sb-author"
        :href="STUDIO_ATTRIBUTION.repoUrl"
        target="_blank"
        rel="noopener noreferrer"
        :title="`${STUDIO_ATTRIBUTION.author} (${STUDIO_ATTRIBUTION.githubHandle})`"
      >
        <Icon name="github" :size="14" />
        <span>{{ STUDIO_ATTRIBUTION.author }} · {{ STUDIO_ATTRIBUTION.githubHandle }}</span>
      </a>
    </div>
  </aside>
</template>

<style scoped>
.sidebar {
  width: 228px;
  flex-shrink: 0;
  height: 100%;
  background: var(--bg-sidebar);
  border-right: 1px solid var(--border-subtle);
  display: flex;
  flex-direction: column;
  user-select: none;
}

.sb-top {
  height: 52px;
  padding: 0 10px 0 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.sb-brand {
  appearance: none;
  border: 0;
  background: transparent;
  display: inline-flex;
  align-items: center;
  gap: 9px;
  padding: 4px 2px;
  cursor: pointer;
  color: var(--ink-1);
}

.sb-brand-text {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.015em;
  white-space: nowrap;
}

.sb-cta {
  padding: 2px 12px 12px;
}

.sb-new-btn {
  width: 100%;
  height: 34px;
  font-size: 13px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
}

.sb-section-label {
  padding: 6px 14px 4px;
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-3);
}

.sb-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 2px 8px 8px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.sb-empty {
  padding: 12px 10px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--ink-3);
}

.sb-item {
  appearance: none;
  width: 100%;
  border: 0;
  background: transparent;
  border-radius: var(--radius-md);
  padding: 8px 10px;
  display: flex;
  align-items: center;
  gap: 9px;
  cursor: pointer;
  text-align: left;
  transition: background 0.12s ease;
}
.sb-item:hover {
  background: var(--bg-hover);
}
.sb-item.active {
  background: var(--bg-active);
}

.sb-item-body {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.sb-item-name {
  font-size: 13px;
  font-weight: 500;
  color: var(--ink-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sb-item-sub {
  font-size: 12px;
  color: var(--ink-3);
}

.sb-dock {
  border-top: 1px solid var(--border-subtle);
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.sb-dock-btn {
  appearance: none;
  width: 100%;
  border: 0;
  background: transparent;
  border-radius: var(--radius-md);
  padding: 7px 10px;
  display: flex;
  align-items: center;
  gap: 9px;
  font-size: 13px;
  color: var(--ink-2);
  cursor: pointer;
  text-align: left;
}
.sb-dock-btn:hover {
  background: var(--bg-hover);
  color: var(--ink-1);
}
.sb-dock-label {
  flex: 1;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sb-dock-meta {
  font-size: 12px;
  color: var(--ink-3);
  max-width: 84px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sb-author {
  margin-top: 6px;
  padding: 7px 10px 4px;
  border-top: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  color: var(--ink-3);
  text-decoration: none;
}
.sb-author:hover {
  color: var(--ink-1);
}
</style>
