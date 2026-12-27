<script setup lang="ts">
import { PLUGIN_ACTIONS } from "@agent-eda/shared";
import { computed } from "vue";
import { useStudioStore } from "../stores/studio";
import Icon from "./Icon.vue";

const store = useStudioStore();
const token = computed(() => store.pluginStatus?.pairing_token || "");
const lastSeen = computed(() => store.pluginStatus?.last_seen || "");
const pendingCount = computed(() => Number(store.pluginStatus?.pending_actions || 0));
const currentUrl = computed(() => window.location.origin);

async function copyText(val: string, msg: string) {
  if (!val) return;
  try {
    await navigator.clipboard.writeText(val);
    store.showToast(msg);
  } catch {
    store.showToast("复制失败，请手动选中复制");
  }
}
</script>

<template>
  <div v-if="store.bridgeModalOpen" class="modal-mask" @click.self="store.bridgeModalOpen = false">
    <div class="modal-card">
      <div class="mc-head">
        <div class="mc-title-wrap">
          <Icon name="plug" :size="18" />
          <strong>嘉立创专业版伴生插件桥接</strong>
        </div>
        <button class="icon-btn" type="button" @click="store.bridgeModalOpen = false">
          <Icon name="close" :size="16" />
        </button>
      </div>

      <div class="mc-body">
        <div class="status-card">
          <span class="dot" :class="lastSeen ? 'dot-pass' : 'dot-unmeasured'"></span>
          <div class="sc-info">
            <div class="sc-title">{{ lastSeen ? "已收到伴生插件上报" : "尚未与嘉立创插件配对（可选）" }}</div>
            <div class="sc-sub mono tabular">
              {{ lastSeen ? `最近通信 ${lastSeen} · 待拉取动作 ${pendingCount}` : "伴生插件定位为「精准可控的手 + 实时真实的眼」：纯离线体检/选中件透视/阻抗/回退开箱即用；配对后启用立创真库反向 RPC 与 .epro2 副本同步（严禁自动布线）" }}
            </div>
          </div>
        </div>

        <div class="pair-box">
          <div class="pb-label">配对参数（填入插件右上角「配对引擎 → 本机引擎桥接」）</div>
          <div class="pb-row">
            <span class="pb-key">本机地址</span>
            <code class="pb-val mono">{{ currentUrl }}</code>
            <button class="btn btn-sm" type="button" @click="copyText(currentUrl, '已复制本机地址')">
              <Icon name="copy" :size="12" />
              <span>复制</span>
            </button>
          </div>
          <div class="pb-row">
            <span class="pb-key">配对令牌</span>
            <code class="pb-val mono">{{ token || "未生成" }}</code>
            <button class="btn btn-sm" type="button" @click="copyText(token, '已复制配对令牌')">
              <Icon name="copy" :size="12" />
              <span>复制</span>
            </button>
          </div>
        </div>

        <div class="quick-box">
          <div class="pb-label">向已配对的嘉立创画布发送受控辅助动作（遵循宪章：仅做高亮/微修，不做自动布线）</div>
          <div class="quick-grid">
            <button
              v-for="act in PLUGIN_ACTIONS.slice(1)"
              :key="act.id"
              class="btn btn-sm"
              type="button"
              :disabled="!store.activeProjectId"
              @click="store.dispatchPluginAction(act.id)"
            >
              {{ act.label }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.modal-mask {
  position: fixed;
  inset: 0;
  background: rgba(15, 23, 42, 0.36);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  z-index: 50;
}

.modal-card {
  width: 560px;
  max-width: 100%;
  background: #ffffff;
  border: 1px solid var(--border);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-modal);
  overflow: hidden;
}

.mc-head {
  padding: 14px 18px;
  border-bottom: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.mc-title-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 15px;
  color: var(--ink-1);
}

.mc-body {
  padding: 16px 18px 20px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.status-card {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--bg-subtle);
  display: flex;
  align-items: center;
  gap: 10px;
}
.sc-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-1);
}
.sc-sub {
  font-size: 12px;
  color: var(--ink-3);
  margin-top: 2px;
}

.pair-box,
.quick-box {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.pb-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-2);
}

.pb-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #ffffff;
}
.pb-key {
  font-size: 12px;
  color: var(--ink-3);
  width: 56px;
  flex-shrink: 0;
}
.pb-val {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: var(--ink-1);
}

.quick-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
</style>
