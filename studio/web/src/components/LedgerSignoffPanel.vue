<script setup lang="ts">
import { DEFECT_CATEGORIES, DEFECT_CATEGORY_LABELS, STAGE_LABELS, STAGES, verdictLabel } from "@agent-eda/shared";
import { computed, ref } from "vue";
import { useStudioStore } from "../stores/studio";

const store = useStudioStore();
const catFilter = ref("all");

const issues = computed(() => store.session.issuesSummary || { opened: 0, closed: 0, still_open: 0, by_category: {}, items: [] });
const filteredIssues = computed(() => {
  const list = issues.value.items || [];
  if (catFilter.value === "all") return list;
  return list.filter((x: any) => x.category === catFilter.value);
});

function highlight(refs: string[]) {
  if (!refs?.length) return;
  void store.dispatchPluginAction("highlight_locate", { refs });
}
</script>

<template>
  <div class="ls-wrap">
    <div class="kpi-row">
      <div class="kpi-card">
        <div class="kpi-label">累计发现</div>
        <div class="kpi-val tabular">{{ issues.opened }}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">已闭环</div>
        <div class="kpi-val tabular ok">{{ issues.closed }}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">仍待修复</div>
        <div class="kpi-val tabular" :class="{ bad: issues.still_open > 0 }">{{ issues.still_open }}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">整板状态</div>
        <div class="kpi-val-sm">{{ verdictLabel(store.session.overallVerdict) }}</div>
      </div>
    </div>

    <div class="surface-card">
      <div class="sec-title">阶段门禁清单</div>
      <div class="stage-grid">
        <div v-for="s in STAGES" :key="s" class="sg-item">
          <span class="sg-name">{{ STAGE_LABELS[s] }}</span>
          <span
            class="pill"
            :class="{
              pass: store.session.stageVerdicts?.[s] === 'PASS',
              fail: store.session.stageVerdicts?.[s] === 'FAIL',
            }"
          >
            {{ verdictLabel(store.session.stageVerdicts?.[s]) }}
          </span>
        </div>
      </div>
    </div>

    <div class="surface-card">
      <div class="sec-head">
        <div>
          <div class="sec-title">问题账本与缺陷归因</div>
          <div class="sec-sub">按 7 类工程根因归档，配对伴生插件后可一键飞检定位</div>
        </div>
        <select v-model="catFilter" class="select filter-sel">
          <option value="all">全部类别</option>
          <option v-for="c in DEFECT_CATEGORIES" :key="c" :value="c">
            {{ DEFECT_CATEGORY_LABELS[c] }}（{{ issues.by_category?.[c] || 0 }}）
          </option>
        </select>
      </div>

      <div v-if="filteredIssues.length === 0" class="empty-state mt-10">
        当前没有需要处理的缺陷记录。
      </div>
      <table v-else class="clean-table mt-10">
        <thead>
          <tr>
            <th>归因</th>
            <th>编号</th>
            <th>位号</th>
            <th>说明</th>
            <th>状态</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in filteredIssues" :key="row.id">
            <td>{{ DEFECT_CATEGORY_LABELS[row.category] || row.category }}</td>
            <td class="mono">{{ row.code }}</td>
            <td class="mono">{{ (row.refs || []).join(", ") || "—" }}</td>
            <td>{{ row.message }}</td>
            <td>{{ row.status === 'closed' ? '已闭环' : '待修' }}</td>
            <td>
              <button
                class="btn btn-sm"
                type="button"
                :disabled="!(row.refs || []).length"
                @click="highlight(row.refs)"
              >
                定位
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<style scoped>
.ls-wrap {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.kpi-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}
.kpi-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 14px;
  background: var(--bg-subtle);
}
.kpi-label {
  font-size: 12px;
  color: var(--ink-3);
}
.kpi-val {
  margin-top: 4px;
  font-size: 22px;
  font-weight: 600;
  color: var(--ink-1);
  line-height: 1.2;
}
.kpi-val.ok {
  color: var(--pass);
}
.kpi-val.bad {
  color: var(--fail);
}
.kpi-val-sm {
  margin-top: 6px;
  font-size: 16px;
  font-weight: 600;
  color: var(--ink-1);
}
.sec-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 10px;
}
.sec-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink-1);
}
.sec-sub {
  font-size: 12px;
  color: var(--ink-3);
  margin-top: 2px;
}
.filter-sel {
  height: 28px;
  font-size: 12px;
}
.stage-grid {
  margin-top: 10px;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(156px, 1fr));
  gap: 8px;
}
.sg-item {
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  padding: 7px 10px;
  background: var(--bg-subtle);
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12.5px;
}
.sg-name {
  color: var(--ink-1);
}
.mt-10 {
  margin-top: 10px;
}
</style>
