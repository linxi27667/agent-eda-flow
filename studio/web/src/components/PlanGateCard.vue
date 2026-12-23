<script setup lang="ts">
import { ref } from "vue";

const props = defineProps<{ gate: Record<string, any> }>();
const emit = defineEmits<{ (e: "decide", action: "approve" | "revise" | "reject", note: string): void }>();

const note = ref("");
</script>

<template>
  <div class="card-flat gate-card">
    <div class="gate-head">
      <div>
        <strong>计划门 rev {{ gate.rev }}</strong>
        <span class="mono gate-hash">hash={{ gate.plan_hash }}</span>
      </div>
      <span
        class="status-badge"
        :class="{
          warn: gate.status === 'WAITING_CONFIRMATION',
          pass: gate.status === 'APPROVED',
          fail: gate.status === 'REJECTED',
        }"
      >
        {{ gate.status }}
      </span>
    </div>

    <p class="gate-summary">{{ gate.summary }}</p>

    <div v-if="gate.default_assumptions?.length" class="gate-sec">
      <div class="gate-label">AI 默认假设（未经你显式确认）</div>
      <ul>
        <li v-for="(item, idx) in gate.default_assumptions" :key="idx">{{ item }}</li>
      </ul>
    </div>

    <div v-if="gate.rejected_alternatives?.length" class="gate-sec">
      <div class="gate-label">已否决方案及原因</div>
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
        placeholder="如需局部修订（保留未提及部分），请在此填写修改要求；直接批准可留空。"
      />
      <div class="gate-actions">
        <button class="btn btn-danger btn-sm" @click="emit('decide', 'reject', note)">驳回方案</button>
        <button class="btn btn-sm" @click="emit('decide', 'revise', note)">局部修订</button>
        <button class="btn btn-primary btn-sm" @click="emit('decide', 'approve', note)">批准并锁定</button>
      </div>
    </template>
  </div>
</template>

<style scoped>
.gate-card {
  border-color: #bfdbfe;
  background: var(--brand-tint);
}
.gate-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.gate-hash {
  margin-left: 8px;
  font-size: 12px;
  color: var(--ink-3);
}
.gate-summary {
  margin: 6px 0 8px;
  color: var(--ink-1);
}
.gate-sec {
  margin-top: 6px;
  font-size: 12px;
}
.gate-sec ul {
  margin: 3px 0 0;
  padding-left: 18px;
}
.gate-label {
  font-weight: 600;
  color: var(--ink-2);
}
.gate-note {
  width: 100%;
  margin-top: 8px;
  background: #fff;
}
.gate-actions {
  margin-top: 8px;
  display: flex;
  justify-content: flex-end;
  gap: 6px;
}
</style>
