<script setup lang="ts">
import { PLUGIN_ACTIONS } from "@agent-eda/shared";
import { computed } from "vue";
import { useStudioStore } from "../stores/studio";

const store = useStudioStore();
const token = computed(() => store.pluginStatus?.pairing_token || "");
const lastSeen = computed(() => store.pluginStatus?.last_seen || "");
const pendingCount = computed(() => Number(store.pluginStatus?.pending_actions || 0));

async function copyToken() {
  if (!token.value) return;
  try {
    await navigator.clipboard.writeText(token.value);
    store.showToast("已复制插件配对令牌 X-AEF-Token");
  } catch {
    store.showToast("复制失败，请手动选中复制");
  }
}
</script>

<template>
  <footer class="bridge-bar">
    <div class="bb-left">
      <span class="dot" :class="lastSeen ? 'dot-pass' : 'dot-unmeasured'"></span>
      <span class="bb-title">嘉立创伴生插件 v4.0 桥接</span>
      <span class="mono bb-meta">
        {{ lastSeen ? `最近上报 ${lastSeen}` : "未配对（可选）" }} · 待拉取 {{ pendingCount }}
      </span>
      <button class="btn btn-sm" @click="copyToken">复制配对令牌</button>
    </div>
    <div class="bb-actions">
      <button
        v-for="act in PLUGIN_ACTIONS.slice(1)"
        :key="act.id"
        class="btn btn-sm"
        @click="store.dispatchPluginAction(act.id)"
      >
        {{ act.label }}
      </button>
    </div>
  </footer>
</template>

<style scoped>
.bridge-bar {
  border-top: 1px solid var(--border);
  background: var(--bg-subtle);
  padding: 6px 10px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.bb-left,
.bb-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.bb-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-2);
}
.bb-meta {
  font-size: 12px;
  color: var(--ink-3);
}
</style>
