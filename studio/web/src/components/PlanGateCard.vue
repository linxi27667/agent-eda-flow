<script setup lang="ts">
import { ref } from "vue";

defineProps<{ gate: Record<string, any> }>();
const emit = defineEmits<{ (e: "decide", action: "approve" | "revise" | "reject", note: string): void }>();

const note = ref("");
</script>

<template>
  <div class="gate-card">
    <div class="gate-head">
      <div class="gate-title">
        <strong>方案确认门 · 第 {{ gate.rev }} 版</strong>
        <span class="mono gate-hash">{{ gate.plan_hash }}</span>
      </div>
      <span
        class="pill"
        :class="{
          warn: gate.status === 'WAITING_CONFIRMATION',
          pass: gate.status === 'APPROVED',
          fail: gate.status === 'REJECTED',
        }"
      >
        {{
          gate.status === 'WAITING_CONFIRMATION'
            ? '等待批准'
            : gate.status === 'APPROVED'
              ? '已批准锁定'
              : gate.status === 'REJECTED'
                ? '已驳回'
                : '修订中'
        }}
      </span>
    </div>

    <p class="gate-summary">{{ gate.summary }}</p>

    <div v-if="gate.default_assumptions?.length" class="gate-sec">
      <div class="gate-label">AI 默认假设（未经你确认）</div>
      <ul>
        <li v-for="(item, idx) in gate.default_assumptions" :key="idx">{{ item }}</li>
      </ul>
    </div>

    <div v-if="gate.rejected_alternatives?.length" class="gate-sec">
      <div class="gate-label">已排除方案及原因</div>
      <ul>
        <li v-for="(item, idx) in gate.rejected_alternatives" :key="idx">
          <span class="mono">{{ item.mpn || item.module }}</span>：{{ item.reason }}
        </li>
      </ul>
    </div>

    <template v-if="gate.status === 'WAITING_CONFIRMATION'">
      <textarea
        v-model="note"
        class="textarea gate-note"
        placeholder="如需局部调整（未提及部分保持不变），在此填写说明；直接批准可留空。"
      />
      <div class="gate-actions">
        <button class="btn btn-danger btn-sm" type="button" @click="emit('decide', 'reject', note)">驳回</button>
        <button class="btn btn-sm" type="button" @click="emit('decide', 'revise', note)">局部修订</button>
        <button class="btn btn-primary btn-sm" type="button" @click="emit('decide', 'approve', note)">批准并建图</button>
      </div>
    </template>
  </div>
</template>

<style scoped>
.gate-card {
  padding: 14px 16px;
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-strong);
  background: #ffffff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.04);
}
.gate-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.gate-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
}
.gate-hash {
  font-size: 12px;
  color: var(--ink-3);
}
.gate-summary {
  margin: 8px 0 6px;
  color: var(--ink-1);
  font-size: 13.5px;
  line-height: 1.55;
}
.gate-sec {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border-subtle);
  font-size: 12.5px;
}
.gate-sec ul {
  margin: 4px 0 0;
  padding-left: 18px;
}
.gate-label {
  font-weight: 600;
  color: var(--ink-2);
}
.gate-note {
  width: 100%;
  margin-top: 10px;
  background: #ffffff;
}
.gate-actions {
  margin-top: 10px;
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
