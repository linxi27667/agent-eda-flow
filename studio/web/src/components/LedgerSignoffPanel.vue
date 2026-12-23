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
      <div class="kpi-box">
        <div class="kpi-label">发现问题 (opened)</div>
        <div class="kpi-val tabular">{{ issues.opened }}</div>
      </div>
      <div class="kpi-box">
        <div class="kpi-label">已闭环 (closed)</div>
        <div class="kpi-val tabular pass-text">{{ issues.closed }}</div>
      </div>
      <div class="kpi-box">
        <div class="kpi-label">仍待修 (stillOpen)</div>
        <div class="kpi-val tabular" :class="{ 'fail-text': issues.still_open > 0 }">{{ issues.still_open }}</div>
      </div>
      <div class="kpi-box">
        <div class="kpi-label">总签核状态</div>
        <div class="kpi-val">{{ verdictLabel(store.session.overallVerdict) }}</div>
      </div>
    </div>

    <div class="card-flat">
      <strong>7 阶段门禁总览（严格三态：通过 / 未通过 / 未测）</strong>
      <div class="stage-grid mt-6">
        <div v-for="s in STAGES" :key="s" class="sg-item">
          <span>{{ STAGE_LABELS[s] }}</span>
          <span
            class="status-badge"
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

    <div class="card-flat">
      <div class="sec-head">
        <strong>问题账本与 7 类缺陷归因</strong>
        <select v-model="catFilter" class="select">
          <option value="all">全部类别</option>
          <option v-for="c in DEFECT_CATEGORIES" :key="c" :value="c">
            {{ DEFECT_CATEGORY_LABELS[c] }} ({{ issues.by_category?.[c] || 0 }})
          </option>
        </select>
      </div>

      <table class="grid-table mt-6">
        <thead>
          <tr>
            <th>归因类别</th>
            <th>代码</th>
            <th>位号</th>
            <th>说明</th>
            <th>状态</th>
            <th>联动</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="filteredIssues.length === 0">
            <td colspan="6" class="muted">当前筛选下无记录。</td>
          </tr>
          <tr v-for="row in filteredIssues" :key="row.id">
            <td>{{ DEFECT_CATEGORY_LABELS[row.category] || row.category }}</td>
            <td class="mono">{{ row.code }}</td>
            <td class="mono">{{ (row.refs || []).join(", ") || "—" }}</td>
            <td>{{ row.message }}</td>
            <td>{{ row.status }}</td>
            <td>
              <button
                class="btn btn-sm"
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
  gap: 10px;
}
.kpi-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
.kpi-box {
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 8px 10px;
  background: var(--bg-subtle);
}
.kpi-label {
  font-size: 12px;
  color: var(--ink-3);
}
.kpi-val {
  margin-top: 2px;
  font-size: 18px;
  font-weight: 700;
  color: var(--ink-1);
}
.pass-text {
  color: var(--pass);
}
.fail-text {
  color: var(--fail);
}
.stage-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  gap: 6px;
}
.sg-item {
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 6px 8px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12px;
}
.sec-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.mt-6 {
  margin-top: 6px;
}
.muted {
  color: var(--ink-3);
  text-align: center;
}
</style>
