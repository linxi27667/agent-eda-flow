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
  <div class="card-flat q-card">
    <div class="q-head">
      <strong>{{ question.title || "待确认边界参数" }}</strong>
      <span class="status-badge warn">等待你确认</span>
    </div>
    <p class="q-body">{{ question.question }}</p>

    <div v-if="question.input_type === 'single_select' && question.options?.length" class="q-opts">
      <label v-for="opt in question.options" :key="opt" class="q-opt">
        <input v-model="selectedSingle" type="radio" :value="opt" />
        <span>{{ opt }}</span>
      </label>
    </div>

    <div v-else-if="question.input_type === 'multi_select' && question.options?.length" class="q-opts">
      <label v-for="opt in question.options" :key="opt" class="q-opt">
        <input v-model="selectedMulti" type="checkbox" :value="opt" />
        <span>{{ opt }}</span>
      </label>
    </div>

    <input
      v-model="customText"
      class="input q-input"
      :placeholder="question.default_assumption ? `默认参考：${question.default_assumption}` : '输入补充说明或具体数值...'"
      @keyup.enter="submit"
    />

    <div class="q-actions">
      <button class="btn btn-primary btn-sm" @click="submit">提交确认并继续</button>
    </div>
  </div>
</template>

<style scoped>
.q-card {
  background: var(--warn-tint);
  border-color: #fde68a;
}
.q-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 6px;
}
.q-body {
  margin: 0 0 8px;
  color: var(--ink-1);
}
.q-opts {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-bottom: 8px;
}
.q-opt {
  display: flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
}
.q-input {
  width: 100%;
  margin-bottom: 8px;
}
.q-actions {
  display: flex;
  justify-content: flex-end;
}
</style>
