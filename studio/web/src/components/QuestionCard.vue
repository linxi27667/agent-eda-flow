<script setup lang="ts">
import { ref, watch } from "vue";

const props = defineProps<{ question: Record<string, any> }>();
const emit = defineEmits<{ (e: "answer", text: string): void }>();

const selectedSingle = ref("");
const selectedMulti = ref<string[]>([]);
const customText = ref("");

watch(
  () => props.question?.id,
  () => {
    selectedSingle.value = props.question?.default_assumption || "";
    selectedMulti.value = [];
    customText.value = "";
  },
  { immediate: true },
);

function submit() {
  if (props.question.input_type === "multi_select" && selectedMulti.value.length > 0) {
    const extra = customText.value.trim();
    emit("answer", extra ? `${selectedMulti.value.join("、")}；补充：${extra}` : selectedMulti.value.join("、"));
    return;
  }
  const val = customText.value.trim() || selectedSingle.value.trim() || String(props.question.default_assumption || "");
  if (!val) return;
  emit("answer", val);
}
</script>

<template>
  <div class="q-card">
    <div class="q-head">
      <strong>{{ question.title || "请确认关键设计边界" }}</strong>
      <span class="pill warn">待你确认</span>
    </div>
    <p class="q-body">{{ question.question }}</p>

    <div v-if="question.input_type === 'single_select' && question.options?.length" class="q-opts">
      <label v-for="opt in question.options" :key="opt" class="q-opt" :class="{ picked: selectedSingle === opt }">
        <input v-model="selectedSingle" type="radio" :value="opt" />
        <span>{{ opt }}</span>
      </label>
    </div>

    <div v-else-if="question.input_type === 'multi_select' && question.options?.length" class="q-opts">
      <label v-for="opt in question.options" :key="opt" class="q-opt" :class="{ picked: selectedMulti.includes(opt) }">
        <input v-model="selectedMulti" type="checkbox" :value="opt" />
        <span>{{ opt }}</span>
      </label>
    </div>

    <input
      v-model="customText"
      class="input q-input"
      :placeholder="question.default_assumption ? `默认参考：${question.default_assumption}` : '输入补充说明或具体数值…'"
      @keyup.enter="submit"
    />

    <div class="q-actions">
      <button class="btn btn-primary btn-sm" type="button" @click="submit">确认并继续</button>
    </div>
  </div>
</template>

<style scoped>
.q-card {
  padding: 14px 16px;
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-strong);
  background: #ffffff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.04);
}
.q-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
  font-size: 13.5px;
}
.q-body {
  margin: 0 0 10px;
  color: var(--ink-1);
  font-size: 13.5px;
  line-height: 1.55;
}
.q-opts {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 10px;
}
.q-opt {
  padding: 7px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: #ffffff;
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  font-size: 13px;
}
.q-opt.picked {
  border-color: var(--accent);
  background: var(--accent-tint);
}
.q-input {
  width: 100%;
  margin-bottom: 10px;
}
.q-actions {
  display: flex;
  justify-content: flex-end;
}
</style>
