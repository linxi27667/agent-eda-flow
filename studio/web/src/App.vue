<script setup lang="ts">
import { computed, onMounted } from "vue";
import BomFactsPanel from "./components/BomFactsPanel.vue";
import ChatStream from "./components/ChatStream.vue";
import LedgerSignoffPanel from "./components/LedgerSignoffPanel.vue";
import PhaseRail from "./components/PhaseRail.vue";
import PluginBridgeBar from "./components/PluginBridgeBar.vue";
import SettingsDrawer from "./components/SettingsDrawer.vue";
import ViewportCanvas from "./components/ViewportCanvas.vue";
import { useStudioStore } from "./stores/studio";

const store = useStudioStore();
const reqLedger = computed(() => store.session.requirementsLedger || {});
const selSession = computed(() => store.session.selectionSession || {});

const tabs: Array<{ id: "plan" | "schematic" | "pcb" | "bom" | "ledger"; label: string }> = [
  { id: "plan", label: "需求与方案" },
  { id: "schematic", label: "原理图" },
  { id: "pcb", label: "PCB & X 光" },
  { id: "bom", label: "BOM 与事实库" },
  { id: "ledger", label: "账本与签核" },
];

onMounted(() => {
  void store.bootstrap();
});
</script>

<template>
  <div class="shell">
    <PhaseRail />

    <div v-if="store.errorBanner" class="err-strip">
      <span>{{ store.errorBanner }}</span>
      <button class="btn btn-sm" @click="store.errorBanner = ''">关闭</button>
    </div>

    <main class="workspace">
      <ChatStream class="col-left" />

      <section class="col-right">
        <div class="right-tabs">
          <button
            v-for="t in tabs"
            :key="t.id"
            class="rtab"
            :class="{ active: store.activeRightTab === t.id }"
            @click="store.activeRightTab = t.id"
          >
            {{ t.label }}
          </button>
        </div>

        <div class="right-body">
          <div v-if="store.activeRightTab === 'plan'" class="plan-view">
            <div class="card-flat">
              <div class="pv-head">
                <strong>需求账本（requirements_ledger.json）</strong>
                <span class="mono pv-rev">rev={{ reqLedger.rev || 0 }}</span>
              </div>
              <p class="pv-summary">{{ reqLedger.target_summary || "尚无目标摘要，可在左侧输入设计需求开始。" }}</p>
              <div class="pv-grid">
                <div>
                  <div class="pv-label">已确认项</div>
                  <ul v-if="(reqLedger.confirmed_items || []).length">
                    <li v-for="(x, i) in reqLedger.confirmed_items" :key="i">{{ x }}</li>
                  </ul>
                  <div v-else class="pv-empty">暂无</div>
                </div>
                <div>
                  <div class="pv-label">AI 默认假设（待确认）</div>
                  <ul v-if="(reqLedger.assumed_items || []).length">
                    <li v-for="(x, i) in reqLedger.assumed_items" :key="i">{{ x }}</li>
                  </ul>
                  <div v-else class="pv-empty">暂无</div>
                </div>
              </div>
            </div>

            <div class="card-flat">
              <div class="pv-head">
                <strong>选型会话（selection_session.json）</strong>
                <span class="mono pv-rev">rev={{ selSession.rev || 0 }}</span>
              </div>
              <table class="grid-table mt-6">
                <thead>
                  <tr>
                    <th>模块</th>
                    <th>已选 MPN</th>
                    <th>LCSC</th>
                    <th>封装</th>
                    <th>来源</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-if="!(selSession.decisions || []).length">
                    <td colspan="5" class="pv-empty">尚无已定选型。</td>
                  </tr>
                  <tr v-for="(d, i) in selSession.decisions" :key="i">
                    <td>{{ d.module || "—" }}</td>
                    <td class="mono">{{ d.mpn || "—" }}</td>
                    <td class="mono">{{ d.lcsc || "—" }}</td>
                    <td class="mono">{{ d.package || "—" }}</td>
                    <td class="mono">{{ d.source_ref || "—" }}</td>
                  </tr>
                </tbody>
              </table>

              <div v-if="(selSession.rejected_alternatives || []).length" class="rej-sec">
                <div class="pv-label">被否决方案及原因（防止压缩后重复推荐）</div>
                <ul>
                  <li v-for="(r, i) in selSession.rejected_alternatives" :key="i">
                    <span class="mono">{{ r.mpn || r.module }}</span>：{{ r.reason }}
                  </li>
                </ul>
              </div>
            </div>
          </div>

          <ViewportCanvas v-else-if="store.activeRightTab === 'schematic'" mode="schematic" />
          <ViewportCanvas v-else-if="store.activeRightTab === 'pcb'" mode="pcb" />
          <BomFactsPanel v-else-if="store.activeRightTab === 'bom'" />
          <LedgerSignoffPanel v-else />
        </div>

        <PluginBridgeBar />
      </section>
    </main>

    <SettingsDrawer />
    <div v-if="store.toastMessage" class="toast">{{ store.toastMessage }}</div>
  </div>
</template>

<style scoped>
.shell {
  display: flex;
  flex-direction: column;
  height: 100vh;
  overflow: hidden;
}
.err-strip {
  padding: 6px 12px;
  background: var(--fail-tint);
  border-bottom: 1px solid #fecaca;
  color: var(--fail);
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12px;
}
.workspace {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: 38% 62%;
}
.col-left,
.col-right {
  min-width: 0;
  min-height: 0;
}
.col-right {
  display: flex;
  flex-direction: column;
  background: #ffffff;
}
.right-tabs {
  height: 36px;
  padding: 0 10px;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: stretch;
  gap: 4px;
  background: #ffffff;
}
.rtab {
  appearance: none;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  padding: 0 11px;
  font-size: 13px;
  color: var(--ink-3);
  cursor: pointer;
  white-space: nowrap;
}
.rtab:hover {
  color: var(--ink-1);
}
.rtab.active {
  color: var(--brand);
  border-bottom-color: var(--brand);
  font-weight: 600;
}
.right-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px;
}
.plan-view {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.pv-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.pv-rev {
  font-size: 12px;
  color: var(--ink-3);
}
.pv-summary {
  margin: 6px 0 10px;
  color: var(--ink-1);
}
.pv-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}
.pv-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-2);
  margin-bottom: 4px;
}
.pv-empty {
  font-size: 12px;
  color: var(--ink-3);
}
.pv-grid ul,
.rej-sec ul {
  margin: 0;
  padding-left: 18px;
  font-size: 12px;
}
.rej-sec {
  margin-top: 8px;
}
.mt-6 {
  margin-top: 6px;
}
.toast {
  position: fixed;
  right: 18px;
  bottom: 48px;
  background: #111827;
  color: #ffffff;
  padding: 7px 12px;
  border-radius: 4px;
  font-size: 12px;
  z-index: 60;
}
</style>
