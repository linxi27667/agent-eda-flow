<script setup lang="ts">
import { computed, ref } from "vue";
import { useStudioStore } from "../stores/studio";

const store = useStudioStore();
const query = ref("");
const adding = ref(false);
const draft = ref({
  mpn: "",
  lcsc: "",
  category: "ic",
  voltage_limits: "",
  pinout_notes: "",
  footprint_pitfalls: "",
  source_ref: "",
});

const bomArtifacts = computed(() => store.artifacts.filter((a) => a.kind === "bom"));

async function onSearch() {
  await store.searchFacts(query.value);
}

async function onAdd() {
  if (!draft.value.mpn.trim() && !draft.value.lcsc.trim()) return;
  await store.addFact({ ...draft.value });
  draft.value = { mpn: "", lcsc: "", category: "ic", voltage_limits: "", pinout_notes: "", footprint_pitfalls: "", source_ref: "" };
  adding.value = false;
}
</script>

<template>
  <div class="bf-wrap">
    <div class="card-flat">
      <div class="sec-head">
        <strong>本地可复用器件实证事实库（~/.agent-eda/part_facts/）</strong>
        <div class="sec-actions">
          <input v-model="query" class="input" placeholder="搜型号 / LCSC / 坑点..." @keyup.enter="onSearch" />
          <button class="btn btn-sm" @click="onSearch">检索</button>
          <button class="btn btn-soft btn-sm" @click="adding = !adding">{{ adding ? "收起" : "+ 录入事实" }}</button>
        </div>
      </div>

      <div v-if="adding" class="add-grid">
        <input v-model="draft.mpn" class="input" placeholder="MPN（如 ESP32-S31NRV16）" />
        <input v-model="draft.lcsc" class="input" placeholder="LCSC（如 C123456）" />
        <input v-model="draft.voltage_limits" class="input" placeholder="电压上限（如 VDD max 5.0V）" />
        <input v-model="draft.source_ref" class="input" placeholder="来源（如 Datasheet p.12）" />
        <input v-model="draft.pinout_notes" class="input span-2" placeholder="针序/特殊脚位说明" />
        <input v-model="draft.footprint_pitfalls" class="input span-2" placeholder="封装/焊盘/铺铜注意事项" />
        <div class="span-2 align-r">
          <button class="btn btn-primary btn-sm" @click="onAdd">保存至本地事实库</button>
        </div>
      </div>

      <table class="grid-table mt-8">
        <thead>
          <tr>
            <th>MPN</th>
            <th>LCSC</th>
            <th>电压边界</th>
            <th>针序 / 焊盘要点</th>
            <th>来源</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="store.partFacts.length === 0">
            <td colspan="5" class="muted">暂无沉淀事实。核实器件关键限制后录入，跨项目自动复用。</td>
          </tr>
          <tr v-for="f in store.partFacts" :key="`${f.mpn}-${f.lcsc}`">
            <td class="mono">{{ f.mpn || "—" }}</td>
            <td class="mono">{{ f.lcsc || "—" }}</td>
            <td>{{ f.voltage_limits || "—" }}</td>
            <td>{{ [f.pinout_notes, f.footprint_pitfalls].filter(Boolean).join("；") || "—" }}</td>
            <td class="mono">{{ f.source_ref || "—" }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="card-flat">
      <div class="sec-head">
        <strong>BOM 与制造输出文件</strong>
        <button class="btn btn-sm" @click="store.refreshArtifacts">刷新列表</button>
      </div>
      <div v-if="bomArtifacts.length === 0" class="panel-empty">尚未产出 BOM 文件，进入原理图或导出阶段后自动出现。</div>
      <table v-else class="grid-table">
        <thead>
          <tr>
            <th>文件名</th>
            <th>位置</th>
            <th>大小</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="b in bomArtifacts" :key="b.path">
            <td class="mono">{{ b.name }}</td>
            <td class="mono">{{ b.rel_path }}</td>
            <td class="mono tabular">{{ b.size_bytes }} B</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<style scoped>
.bf-wrap {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.sec-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.sec-actions {
  display: flex;
  gap: 6px;
  align-items: center;
}
.add-grid {
  margin-top: 8px;
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 6px;
}
.span-2 {
  grid-column: span 2;
}
.align-r {
  text-align: right;
}
.mt-8 {
  margin-top: 8px;
}
.muted {
  color: var(--ink-3);
  text-align: center;
}
</style>
