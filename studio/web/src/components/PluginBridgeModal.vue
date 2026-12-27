<script setup lang="ts">
import { computed, ref } from "vue";
import { useStudioStore } from "../stores/studio";
import Icon from "./Icon.vue";

const store = useStudioStore();
const token = computed(() => store.pluginStatus?.pairing_token || "");
const lastSeen = computed(() => store.pluginStatus?.last_seen || "");
const rpcOnline = computed(() => Boolean(store.pluginStatus?.rpc_online));
const currentUrl = computed(() => window.location.origin);

const busyRpc = ref(false);
const rpcError = ref("");
const boardInspect = ref<Record<string, any> | null>(null);
const highlightColor = ref("#e11d48");
const highlightNetsInput = ref("");
const focusRefsInput = ref("");
const highlightResult = ref<Record<string, any> | null>(null);
const captureResult = ref<Record<string, any> | null>(null);

async function copyText(val: string, msg: string) {
  if (!val) return;
  try {
    await navigator.clipboard.writeText(val);
    store.showToast(msg);
  } catch {
    store.showToast("复制失败，请手动选中复制");
  }
}

async function refreshStatus() {
  rpcError.value = "";
  await store.refreshPluginStatus();
}

async function runInspectBoard() {
  busyRpc.value = true;
  rpcError.value = "";
  try {
    const resp = await store.callPluginRpc("canvas_inspect_board", {});
    boardInspect.value = resp.result || null;
    if (!resp.ok) {
      rpcError.value = String(resp.result?.message || resp.result?.error || "读取画布状态失败");
    } else {
      store.showToast("已读取嘉立创实时画布状态");
    }
  } catch (err: any) {
    rpcError.value = String(err?.message || err);
  } finally {
    busyRpc.value = false;
  }
}

async function runHighlightNets() {
  const nets = highlightNetsInput.value
    .split(/[,，\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  const refs = focusRefsInput.value
    .split(/[,，\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (!nets.length && !refs.length) {
    rpcError.value = "请至少填写要高亮的网络名或要聚焦的器件位号";
    return;
  }
  const params: Record<string, any> = {};
  if (nets.length) {
    params.colors = { [highlightColor.value]: nets };
  }
  if (refs.length) {
    params.focus_refs = refs;
  }
  busyRpc.value = true;
  rpcError.value = "";
  try {
    const resp = await store.callPluginRpc("canvas_highlight_nets", params);
    highlightResult.value = resp.result || null;
    if (!resp.ok) {
      const firstErr = Array.isArray(resp.result?.errors) ? resp.result.errors[0]?.message : "";
      rpcError.value = String(firstErr || resp.result?.message || resp.result?.error || "高亮失败");
    } else {
      store.showToast("已在嘉立创画布应用多网分色/聚焦");
    }
  } catch (err: any) {
    rpcError.value = String(err?.message || err);
  } finally {
    busyRpc.value = false;
  }
}

async function runClearHighlight() {
  busyRpc.value = true;
  rpcError.value = "";
  try {
    const resp = await store.callPluginRpc("canvas_highlight_nets", { clear: true });
    highlightResult.value = resp.result || null;
    if (!resp.ok) {
      rpcError.value = String(resp.result?.message || resp.result?.error || "清除高亮失败");
    } else {
      store.showToast("已清除画布高亮与标红");
    }
  } catch (err: any) {
    rpcError.value = String(err?.message || err);
  } finally {
    busyRpc.value = false;
  }
}

async function runCaptureViewport() {
  busyRpc.value = true;
  rpcError.value = "";
  try {
    const refs = focusRefsInput.value
      .split(/[,，\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    const params: Record<string, any> = { restore_view: true };
    if (refs.length) params.focus_refs = refs;
    const resp = await store.callPluginRpc("canvas_capture_viewport", params, 20);
    captureResult.value = resp.result || null;
    if (resp.result?.unsupported) {
      rpcError.value = String(resp.result.reason || "当前嘉立创宿主未暴露画布抓图接口");
    } else if (!resp.ok) {
      rpcError.value = String(resp.result?.reason || resp.result?.error || "视口抓图失败");
    } else {
      store.showToast("已捕获当前嘉立创视口画面");
    }
  } catch (err: any) {
    rpcError.value = String(err?.message || err);
  } finally {
    busyRpc.value = false;
  }
}
</script>

<template>
  <div v-if="store.bridgeModalOpen" class="modal-mask" @click.self="store.bridgeModalOpen = false">
    <div class="modal-card">
      <div class="mc-head">
        <div class="mc-title-wrap">
          <Icon name="plug" :size="18" />
          <strong>嘉立创伴生插件 · 统一反向 RPC 控制台</strong>
        </div>
        <button class="icon-btn" type="button" @click="store.bridgeModalOpen = false">
          <Icon name="close" :size="16" />
        </button>
      </div>

      <div class="mc-body">
        <div class="status-card">
          <span class="dot" :class="rpcOnline ? 'dot-pass' : (lastSeen ? 'dot-warn' : 'dot-unmeasured')"></span>
          <div class="sc-info">
            <div class="sc-title">
              {{ rpcOnline ? "伴生插件反向 RPC 就绪" : (lastSeen ? "曾收到插件上报，当前反向 RPC 离线" : "等待与嘉立创伴生插件配对（可选）") }}
            </div>
            <div class="sc-sub mono tabular">
              {{
                rpcOnline
                  ? `信道：/api/plugin/rpc/call · 最近通信 ${lastSeen || "刚刚"}`
                  : "插件定位为「精准可控的手 + 实时真实的眼」：支持实时查板、信号追查、多网分色、视口抓图与受控显式补丁（严禁自动布线）"
              }}
            </div>
          </div>
          <button class="btn btn-sm" type="button" :disabled="busyRpc" @click="refreshStatus">
            <Icon name="refresh" :size="13" />
            <span>刷新</span>
          </button>
        </div>

        <div class="pair-box">
          <div class="pb-label">本机回环配对参数（填入插件右上角「配对引擎 → 本机引擎桥接」）</div>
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

        <div class="rpc-console">
          <div class="pb-label">实时画布反向 RPC 控制（统一经 POST /api/plugin/rpc/call）</div>

          <div class="rpc-toolbar">
            <button class="btn btn-sm btn-primary" type="button" :disabled="busyRpc" @click="runInspectBoard">
              <Icon name="layers" :size="13" />
              <span>实时查板状态</span>
            </button>
            <button class="btn btn-sm" type="button" :disabled="busyRpc" @click="runCaptureViewport">
              <Icon name="fit" :size="13" />
              <span>视口实时抓图</span>
            </button>
            <button class="btn btn-sm" type="button" :disabled="busyRpc" @click="runClearHighlight">
              <Icon name="close" :size="13" />
              <span>清除高亮</span>
            </button>
          </div>

          <div class="rpc-form">
            <div class="rf-row">
              <label class="rf-label" for="rpcColorInput">分色</label>
              <input id="rpcColorInput" v-model="highlightColor" class="rf-color" type="color" />
              <input
                v-model="highlightNetsInput"
                class="rf-input mono"
                type="text"
                placeholder="精确网名（逗号分隔，如 EMMC_CLK, $4N967）"
              />
            </div>
            <div class="rf-row">
              <label class="rf-label" for="rpcRefsInput">聚焦</label>
              <input
                id="rpcRefsInput"
                v-model="focusRefsInput"
                class="rf-input mono"
                type="text"
                placeholder="可选位号（如 U1, R12）"
              />
              <button class="btn btn-sm" type="button" :disabled="busyRpc" @click="runHighlightNets">
                <span>多网分色高亮</span>
              </button>
            </div>
          </div>

          <div v-if="rpcError" class="rpc-notice rpc-notice-err">{{ rpcError }}</div>

          <div v-if="boardInspect && boardInspect.ok" class="rpc-result">
            <div class="rr-head">
              <strong>当前文档：{{ boardInspect.doc_type?.toUpperCase() || "NONE" }} · {{ boardInspect.doc_name || "未打开" }}</strong>
              <span class="mono tabular">{{ boardInspect.layer_count || 0 }}L</span>
            </div>
            <div class="rr-meta mono tabular">
              器件 {{ boardInspect.counts?.components ?? 0 }} · 焊盘 {{ boardInspect.counts?.pads ?? 0 }} · 线段 {{ boardInspect.counts?.tracks ?? 0 }} · 过孔 {{ boardInspect.counts?.vias ?? 0 }} · 飞线 {{ boardInspect.counts?.ratlines ?? 0 }}
            </div>
            <div v-if="Array.isArray(boardInspect.bbox_mil)" class="rr-meta mono tabular">
              板框 (mil)：[{{ boardInspect.bbox_mil.join(", ") }}]
            </div>
          </div>

          <div v-if="highlightResult && highlightResult.ok" class="rpc-result">
            <div class="rr-meta mono">
              {{
                highlightResult.cleared
                  ? `已清除高亮（恢复 ${highlightResult.restored_nets?.length || 0} 条网络配色）`
                  : `已高亮网络：${(highlightResult.highlighted_nets || []).join(", ") || "无"} · 聚焦位号：${(highlightResult.focused_refs || []).join(", ") || "无"}`
              }}
            </div>
          </div>

          <div v-if="captureResult" class="rpc-result">
            <template v-if="captureResult.ok && captureResult.data_url">
              <div class="rr-head">
                <strong>视口截图（{{ captureResult.capture_method }}）</strong>
                <span class="mono tabular">{{ captureResult.view_restored ? "视口已复原" : "未复原视口" }}</span>
              </div>
              <img :src="captureResult.data_url" alt="嘉立创实时视口截图" class="capture-img" />
            </template>
            <template v-else-if="captureResult.unsupported">
              <div class="rr-meta">
                <strong>宿主暂不支持画布抓图：</strong>{{ captureResult.reason }}
              </div>
              <div v-if="captureResult.fallback_hint" class="rr-meta mono">
                建议：{{ captureResult.fallback_hint }}
              </div>
            </template>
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
  width: 620px;
  max-width: 100%;
  max-height: 88vh;
  background: #ffffff;
  border: 1px solid var(--border);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-modal);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.mc-head {
  padding: 14px 18px;
  border-bottom: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-shrink: 0;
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
  overflow-y: auto;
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
.sc-info {
  flex: 1;
  min-width: 0;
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
.rpc-console {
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

.rpc-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.rpc-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
}

.rf-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.rf-label {
  width: 34px;
  font-size: 12px;
  color: var(--ink-2);
  flex-shrink: 0;
}

.rf-color {
  width: 32px;
  height: 28px;
  padding: 1px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: #ffffff;
  cursor: pointer;
  flex-shrink: 0;
}

.rf-input {
  flex: 1;
  min-width: 0;
  height: 28px;
  padding: 0 9px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: #ffffff;
  font-size: 12px;
  color: var(--ink-1);
}

.rpc-notice {
  padding: 8px 10px;
  border-radius: var(--radius-md);
  font-size: 12px;
  border: 1px solid var(--border);
}
.rpc-notice-err {
  background: var(--fail-tint);
  border-color: var(--fail-border);
  color: var(--fail);
}

.rpc-result {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #ffffff;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.rr-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12.5px;
  color: var(--ink-1);
}
.rr-meta {
  font-size: 12px;
  color: var(--ink-2);
  word-break: break-word;
}
.capture-img {
  width: 100%;
  max-height: 260px;
  object-fit: contain;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--cad-bench);
}
</style>
