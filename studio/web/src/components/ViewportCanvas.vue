<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { studioApi } from "../api/client";
import { useStudioStore } from "../stores/studio";
import Icon from "./Icon.vue";

const props = defineProps<{ mode: "schematic" | "pcb" }>();
const store = useStudioStore();

const scale = ref(1);
const offsetX = ref(0);
const offsetY = ref(0);
const dragging = ref(false);
const dragStart = ref({ x: 0, y: 0 });
const selectedPath = ref("");

const images = computed(() =>
  store.artifacts.filter((a) => {
    if (![".png", ".svg", ".jpg", ".jpeg"].includes(String(a.ext).toLowerCase())) return false;
    return props.mode === "schematic" ? a.kind === "schematic" : a.kind === "pcb" || a.kind === "image";
  }),
);

watch(
  images,
  (list) => {
    if (list.length > 0 && !list.some((x) => x.path === selectedPath.value)) {
      selectedPath.value = list[0].path;
      resetView();
    } else if (list.length === 0) {
      selectedPath.value = "";
    }
  },
  { immediate: true },
);

const activeUrl = computed(() =>
  selectedPath.value && store.activeProjectId
    ? studioApi.artifactFileUrl(store.activeProjectId, selectedPath.value)
    : "",
);

function resetView() {
  scale.value = 1;
  offsetX.value = 0;
  offsetY.value = 0;
}

function onWheel(e: WheelEvent) {
  const factor = e.deltaY < 0 ? 1.12 : 0.89;
  scale.value = Math.min(8, Math.max(0.25, Number((scale.value * factor).toFixed(3))));
}

function onDown(e: MouseEvent) {
  dragging.value = true;
  dragStart.value = { x: e.clientX - offsetX.value, y: e.clientY - offsetY.value };
}

function onMove(e: MouseEvent) {
  if (!dragging.value) return;
  offsetX.value = e.clientX - dragStart.value.x;
  offsetY.value = e.clientY - dragStart.value.y;
}

function onUp() {
  dragging.value = false;
}
</script>

<template>
  <div class="vp-wrap">
    <div class="vp-bar">
      <div class="vp-files">
        <span v-if="images.length === 0" class="vp-hint">
          {{ mode === "schematic" ? "等待原理图生成" : "等待 PCB 视口渲染" }}
        </span>
        <button
          v-for="img in images"
          :key="img.path"
          class="btn btn-sm"
          :class="{ 'btn-soft': selectedPath === img.path }"
          type="button"
          @click="selectedPath = img.path; resetView()"
        >
          {{ img.name }}
        </button>
      </div>
      <div class="vp-tools">
        <span class="mono tabular vp-zoom">{{ Math.round(scale * 100) }}%</span>
        <button class="icon-btn" type="button" title="缩小" @click="scale = Math.max(0.25, scale * 0.8)">
          <Icon name="zoom-out" :size="15" />
        </button>
        <button class="icon-btn" type="button" title="放大" @click="scale = Math.min(8, scale * 1.25)">
          <Icon name="zoom-in" :size="15" />
        </button>
        <button class="icon-btn" type="button" title="适配窗口" @click="resetView">
          <Icon name="fit" :size="15" />
        </button>
        <button class="icon-btn" type="button" title="刷新视口" @click="store.refreshArtifacts">
          <Icon name="refresh" :size="15" />
        </button>
      </div>
    </div>

    <div
      class="vp-bench"
      @wheel.prevent="onWheel"
      @mousedown="onDown"
      @mousemove="onMove"
      @mouseup="onUp"
      @mouseleave="onUp"
    >
      <img
        v-if="activeUrl"
        :src="activeUrl"
        class="vp-img"
        draggable="false"
        :style="{ transform: `translate(${offsetX}px, ${offsetY}px) scale(${scale})` }"
      />
      <div v-else class="vp-empty">
        <Icon :name="mode === 'schematic' ? 'file' : 'layers'" :size="28" />
        <div class="ve-title">{{ mode === "schematic" ? "原理图审图视口" : "PCB 分层与光学检视台" }}</div>
        <div class="ve-desc">
          {{
            mode === "schematic"
              ? "原理图编译完成后，在此逐页无损缩放检查标注、电源轨与跨页连接。"
              : "布局布线或空间透视完成后，在此查看分层走线、电源分块平面与美学分析图。"
          }}
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.vp-wrap {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  gap: 8px;
}
.vp-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.vp-files,
.vp-tools {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}
.vp-hint,
.vp-zoom {
  font-size: 12px;
  color: var(--ink-3);
  padding: 0 4px;
}
.vp-bench {
  flex: 1;
  min-height: 300px;
  border-radius: var(--radius-lg);
  border: 1px solid #232934;
  background-color: var(--cad-bench);
  background-image:
    linear-gradient(rgba(255, 255, 255, 0.03) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255, 255, 255, 0.03) 1px, transparent 1px);
  background-size: 28px 28px;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: grab;
  user-select: none;
}
.vp-bench:active {
  cursor: grabbing;
}
.vp-img {
  max-width: 94%;
  max-height: 94%;
  transform-origin: center center;
  pointer-events: none;
}
.vp-empty {
  max-width: 340px;
  text-align: center;
  color: #9ca3af;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 24px;
}
.ve-title {
  font-size: 14px;
  font-weight: 600;
  color: #e5e7eb;
}
.ve-desc {
  font-size: 12.5px;
  line-height: 1.55;
  color: #9ca3af;
}
</style>
