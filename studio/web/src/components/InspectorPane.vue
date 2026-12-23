<script setup lang="ts">
import { computed } from "vue";
import { useStudioStore } from "../stores/studio";
import BomFactsPanel from "./BomFactsPanel.vue";
import LedgerSignoffPanel from "./LedgerSignoffPanel.vue";
import ViewportCanvas from "./ViewportCanvas.vue";

const store = useStudioStore();
const reqLedger = computed(() => store.session.requirementsLedger || {});
const selSession = computed(() => store.session.selectionSession || {});

const tabs: Array<{ id: "plan" | "schematic" | "pcb" | "bom" | "ledger"; label: string }> = [
  { id: "plan", label: "规格" },
  { id: "schematic", label: "原理图" },
  { id: "pcb", label: "PCB" },
  { id: "bom", label: "物料库" },
  { id: "ledger", label: "签核" },
];
</script>

<template>
  <section v-if="store.inspectorOpen" class="inspector">
    <nav class="insp-tabs">
      <button
        v-for="t in tabs"
        :key="t.id"
        class="itab"
        :class="{ active: store.activeRightTab === t.id }"
        type="button"
        @click="store.activeRightTab = t.id"
      >
        {{ t.label }}
      </button>
    </nav>

    <div class="insp-body">
      <div v-if="store.activeRightTab === 'plan'" class="spec-sheet">
        <div class="spec-sec">
          <div class="ss-head">
            <strong class="ss-title">设计需求规格</strong>
            <span class="pill">修订 {{ reqLedger.rev || 0 }}</span>
          </div>
          <p class="ss-summary">
            {{ reqLedger.target_summary || "在左侧对话描述板卡目标后，这里会自动归纳供电边界、接口协议与已确认约束。" }}
          </p>
          <div class="ss-cols">
            <div class="ss-col">
              <div class="ss-col-head">已确认要求</div>
              <ul v-if="(reqLedger.confirmed_items || []).length" class="ss-list">
                <li v-for="(x, i) in reqLedger.confirmed_items" :key="i">{{ x }}</li>
              </ul>
              <div v-else class="ss-empty">暂无已确认条目</div>
            </div>
            <div class="ss-col">
              <div class="ss-col-head">待确认默认假设</div>
              <ul v-if="(reqLedger.assumed_items || []).length" class="ss-list">
                <li v-for="(x, i) in reqLedger.assumed_items" :key="i">{{ x }}</li>
              </ul>
              <div v-else class="ss-empty">暂无待确认假设</div>
            </div>
          </div>
        </div>

        <div class="spec-sec">
          <div class="ss-head">
            <strong class="ss-title">核心器件选型</strong>
            <span class="pill">修订 {{ selSession.rev || 0 }}</span>
          </div>

          <div v-if="!(selSession.decisions || []).length" class="empty-state mt-10">
            完成需求确认后，主控、电源、接口与关键外围选型会汇总于此。
          </div>
          <table v-else class="clean-table mt-10">
            <thead>
              <tr>
                <th>模块</th>
                <th>器件型号</th>
                <th>立创料号</th>
                <th>封装</th>
                <th>依据</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(d, i) in selSession.decisions" :key="i">
                <td>{{ d.module || "—" }}</td>
                <td class="mono">{{ d.mpn || "—" }}</td>
                <td class="mono">{{ d.lcsc || "—" }}</td>
                <td class="mono">{{ d.package || "—" }}</td>
                <td>{{ d.source_ref || "—" }}</td>
              </tr>
            </tbody>
          </table>

          <div v-if="(selSession.rejected_alternatives || []).length" class="rej-box">
            <div class="ss-col-head">已排除方案与原因</div>
            <ul class="ss-list">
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
  </section>
</template>

<style scoped>
.inspector {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  min-width: 0;
  background: #ffffff;
  border-left: 1px solid var(--border-subtle);
}

.insp-tabs {
  height: 44px;
  padding: 0 12px;
  background: #ffffff;
  border-bottom: 1px solid var(--border-subtle);
  display: flex;
  align-items: stretch;
  gap: 2px;
  overflow-x: auto;
  flex-shrink: 0;
}

.itab {
  appearance: none;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  padding: 0 12px;
  font-size: 13px;
  color: var(--ink-3);
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: color 0.12s ease;
}
.itab:hover {
  color: var(--ink-1);
}
.itab.active {
  color: var(--ink-1);
  border-bottom-color: var(--accent);
  font-weight: 600;
}

.insp-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px;
}

.spec-sheet {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.spec-sec {
  padding-bottom: 16px;
  border-bottom: 1px solid var(--border-subtle);
}
.spec-sec:last-child {
  padding-bottom: 0;
  border-bottom: 0;
}

.ss-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.ss-title {
  font-size: 13.5px;
  color: var(--ink-1);
}
.ss-summary {
  margin: 8px 0 12px;
  font-size: 13.5px;
  line-height: 1.6;
  color: var(--ink-2);
}

.ss-cols {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}
.ss-col {
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
  padding: 10px 12px;
}
.ss-col-head {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-2);
  margin-bottom: 6px;
}
.ss-list {
  margin: 0;
  padding-left: 16px;
  font-size: 12.5px;
  color: var(--ink-1);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ss-empty {
  font-size: 12px;
  color: var(--ink-3);
}

.rej-box {
  margin-top: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
}

.mt-10 {
  margin-top: 10px;
}

@media (max-width: 1100px) {
  .ss-cols {
    grid-template-columns: 1fr;
  }
}
</style>
