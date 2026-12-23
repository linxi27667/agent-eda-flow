<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { studioApi } from "../api/client";
import { useStudioStore } from "../stores/studio";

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
    <div class="vp-toolbar">
      <div class="vp-files">
        <span v-if="images.length === 0" class="vp-hint">
          {{ mode === "schematic" ? "尚未生成原理图渲染图" : "尚未生成 PCB / X 光透视图" }}
        </span>
        <button
          v-for="img in images"
          :key="img.path"
          class="btn btn-sm"
          :class="{ 'btn-soft': selectedPath === img.path }"
          @click="selectedPath = img.path; resetView()"
        >
          {{ img.name }}
        </button>
      </div>
      <div class="vp-controls">
        <span class="mono tabular vp-zoom">{{ Math.round(scale * 100) }}%</span>
        <button class="btn btn-sm" @click="scale = Math.max(0.25, scale * 0.8)">-</button>
        <button class="btn btn-sm" @click="scale = Math.min(8, scale * 1.25)">+</button>
        <button class="btn btn-sm" @click="resetView">适配</button>
        <button class="btn btn-sm" @click="store.refreshArtifacts">刷新</button>
      </div>
    </div>

    <div
      class="vp-canvas"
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
        {{
          mode === "schematic"
            ? "完成原理图编译后，此处自动显示分页高清 SVG/PNG 供逐页缩放审图。"
            : "完成布局布线或 X 光透视（pcb-inspect）后，此处自动展示分层图、电源岛与走线美学视图。"
        }}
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
.vp-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.vp-files,
.vp-controls {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}
.vp-hint,
.vp-zoom {
  font-size: 12px;
  color: var(--ink-3);
}
.vp-canvas {
  flex: 1;
  min-height: 280px;
  background: var(--cad-bg);
  border: 1px solid var(--border-strong);
  border-radius: 4px;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: grab;
  user-select: none;
}
.vp-canvas:active {
  cursor: grabbing;
}
.vp-img {
  max-width: 96%;
  max-height: 96%;
  transform-origin: center center;
  pointer-events: none;
}
.vp-empty {
  color: #94a3b8;
  font-size: 12px;
  padding: 20px;
  text-align: center;
}
</style>
