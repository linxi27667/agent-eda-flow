<script setup lang="ts">
import { computed, ref } from "vue";
import { useStudioStore } from "../stores/studio";
import Icon from "./Icon.vue";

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
    <div class="surface-card">
      <div class="sec-head">
        <div>
          <strong class="sec-title">本地器件实证库</strong>
          <div class="sec-sub">沉淀已核实的供电上限、针序与封装注意事项，跨工程自动复用</div>
        </div>
        <div class="sec-actions">
          <input v-model="query" class="input search-in" placeholder="搜索型号或立创料号" @keyup.enter="onSearch" />
          <button class="btn btn-sm" type="button" @click="onSearch">检索</button>
          <button class="btn btn-soft btn-sm" type="button" @click="adding = !adding">
            <Icon name="plus" :size="13" />
            <span>{{ adding ? "收起" : "录入" }}</span>
          </button>
        </div>
      </div>

      <div v-if="adding" class="add-grid">
        <input v-model="draft.mpn" class="input" placeholder="型号（如 ESP32-S31NRV16）" />
        <input v-model="draft.lcsc" class="input" placeholder="立创料号（如 C123456）" />
        <input v-model="draft.voltage_limits" class="input" placeholder="供电上限（如 VDD max 5.0V）" />
        <input v-model="draft.source_ref" class="input" placeholder="来源页码（如 手册 p.12）" />
        <input v-model="draft.pinout_notes" class="input span-2" placeholder="针序与特殊脚位说明" />
        <input v-model="draft.footprint_pitfalls" class="input span-2" placeholder="封装、焊盘与铺铜注意事项" />
        <div class="span-2 align-r">
          <button class="btn btn-primary btn-sm" type="button" @click="onAdd">保存到实证库</button>
        </div>
      </div>

      <div v-if="store.partFacts.length === 0" class="empty-state mt-10">
        暂未录入器件事实。验证关键器件限制后可点击右上角「录入」。
      </div>
      <table v-else class="clean-table mt-10">
        <thead>
          <tr>
            <th>型号</th>
            <th>料号</th>
            <th>供电边界</th>
            <th>要点与注意事项</th>
            <th>来源</th>
          </tr>
        </thead>
        <tbody>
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

    <div class="surface-card">
      <div class="sec-head">
        <strong class="sec-title">物料清单与制板文件</strong>
        <button class="btn btn-sm" type="button" @click="store.refreshArtifacts">
          <Icon name="refresh" :size="13" />
          <span>刷新</span>
        </button>
      </div>
      <div v-if="bomArtifacts.length === 0" class="empty-state mt-10">
        进入原理图编译或导出阶段后，物料清单与贴片坐标将在此列出。
      </div>
      <table v-else class="clean-table mt-10">
        <thead>
          <tr>
            <th>文件名</th>
            <th>相对路径</th>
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
  gap: 12px;
}
.sec-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 10px;
  flex-wrap: wrap;
}
.sec-title {
  font-size: 13.5px;
  color: var(--ink-1);
}
.sec-sub {
  font-size: 12px;
  color: var(--ink-3);
  margin-top: 2px;
}
.sec-actions {
  display: flex;
  gap: 6px;
  align-items: center;
}
.search-in {
  height: 28px;
  width: 170px;
  font-size: 12px;
}
.add-grid {
  margin-top: 12px;
  padding: 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-subtle);
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
}
.span-2 {
  grid-column: span 2;
}
.align-r {
  text-align: right;
}
.mt-10 {
  margin-top: 10px;
}
</style>
