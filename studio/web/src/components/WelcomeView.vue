<script setup lang="ts">
import { ref } from "vue";
import { useStudioStore } from "../stores/studio";
import Icon from "./Icon.vue";

const store = useStudioStore();
const promptText = ref("");
const localDirOpen = ref(false);
const localDirPath = ref("");
const submitting = ref(false);

const starters = [
  {
    title: "四层 ESP32-S31 核心板",
    prompt: "设计一块紧凑的四层 ESP32-S31 裸芯核心板：USB-C 供电与调试、16MB PSRAM、板边 2.4GHz 50Ω 天线与 π 匹配、完整去耦与 Boot/RST 按键。请先澄清供电与尺寸边界并提交方案计划门。",
  },
  {
    title: "六层 STM32H7 音频板",
    prompt: "设计一块六层 STM32H743 音频采样开发板：JLC06161H-3313 叠层、32MiB FMC SDRAM、QSPI Flash、PCM3168A 编解码、USB 90Ω 差分与四轨分块电源平面。请先核对关键引脚与供电边界。",
  },
  {
    title: "四层 24V 工业控制板",
    prompt: "设计一块四层 24V 工业控制板：9-36V 防反接与浪涌保护、Buck 降压 5V/3.3V、STM32 主控、隔离 RS485 与 CAN 总线、优先立创基础库物料以降低贴片费。",
  },
];

function applyStarter(text: string) {
  promptText.value = text;
}

async function onSubmit() {
  const txt = promptText.value.trim();
  const dir = localDirPath.value.trim() || undefined;
  if ((!txt && !dir) || submitting.value) return;
  submitting.value = true;
  try {
    await store.startNewFromPrompt(txt, dir);
    promptText.value = "";
    localDirPath.value = "";
    localDirOpen.value = false;
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <section class="welcome">
    <div class="w-top-bar">
      <button
        v-if="!store.sidebarOpen"
        class="icon-btn"
        type="button"
        title="展开侧栏"
        @click="store.sidebarOpen = true"
      >
        <Icon name="sidebar" :size="17" />
      </button>
    </div>

    <div class="w-center">
      <div class="w-hero">
        <div class="w-emblem">
          <Icon name="logo" :size="38" />
        </div>
        <h1 class="w-title">今天设计什么板子？</h1>
      </div>

      <div class="hero-composer">
        <textarea
          v-model="promptText"
          class="hc-textarea"
          rows="3"
          placeholder="描述你的目标板卡（主控、供电、接口、层数或尺寸约束），回车即可自动建档开始..."
          @keydown.ctrl.enter.prevent="onSubmit"
          @keydown.meta.enter.prevent="onSubmit"
        />

        <div v-if="localDirOpen" class="hc-dir-row">
          <Icon name="folder" :size="14" />
          <input
            v-model="localDirPath"
            class="hc-dir-input mono"
            placeholder="输入本机已有工程目录路径（可留空自动创建）"
          />
          <button class="icon-btn" type="button" title="关闭" @click="localDirOpen = false; localDirPath = ''">
            <Icon name="close" :size="14" />
          </button>
        </div>

        <div class="hc-footer">
          <div class="hc-left">
            <button
              class="hc-chip"
              type="button"
              :title="store.hasConfiguredKey ? '切换或管理模型配置' : '尚未配置 API Key，点击前往设置'"
              @click="store.settingsOpen = true"
            >
              <span class="dot" :class="store.hasConfiguredKey ? 'dot-pass' : 'dot-warn'"></span>
              <span class="mono">{{ store.activeArchitectModel }}</span>
              <span v-if="!store.hasConfiguredKey" class="hc-chip-hint">· 待填 Key</span>
            </button>
            <button
              class="hc-chip"
              type="button"
              @click="localDirOpen = !localDirOpen"
            >
              <Icon name="folder" :size="13" />
              <span>打开本地工程</span>
            </button>
          </div>

          <button
            class="btn btn-primary hc-send"
            type="button"
            :disabled="submitting || (!promptText.trim() && !localDirPath.trim())"
            @click="onSubmit"
          >
            <span>开始设计</span>
            <Icon name="send" :size="14" />
          </button>
        </div>
      </div>

      <div class="starter-pills">
        <button
          v-for="s in starters"
          :key="s.title"
          type="button"
          class="starter-pill"
          @click="applyStarter(s.prompt)"
        >
          {{ s.title }}
        </button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.welcome {
  flex: 1;
  min-width: 0;
  height: 100%;
  background: var(--bg-app);
  display: flex;
  flex-direction: column;
  overflow-y: auto;
}

.w-top-bar {
  height: 52px;
  padding: 0 14px;
  display: flex;
  align-items: center;
  flex-shrink: 0;
}

.w-center {
  flex: 1;
  width: 100%;
  max-width: 680px;
  margin: 0 auto;
  padding: 28px 24px 48px;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 20px;
}

.w-hero {
  text-align: center;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
}

.w-emblem {
  margin-bottom: 0;
}

.w-title {
  margin: 0;
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.025em;
  color: var(--ink-1);
}

.hero-composer {
  background: #ffffff;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-composer);
  padding: 14px 16px 12px;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.hero-composer:focus-within {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px rgba(24, 24, 27, 0.08), var(--shadow-composer);
}

.hc-textarea {
  width: 100%;
  border: 0;
  outline: none;
  resize: none;
  background: transparent;
  font-size: 14px;
  line-height: 1.6;
  color: var(--ink-1);
  min-height: 76px;
}
.hc-textarea::placeholder {
  color: var(--ink-3);
}

.hc-dir-row {
  margin-top: 8px;
  padding: 4px 4px 4px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-subtle);
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--ink-2);
}
.hc-dir-input {
  flex: 1;
  border: 0;
  outline: none;
  background: transparent;
  font-size: 12.5px;
  color: var(--ink-1);
}

.hc-footer {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.hc-left {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.hc-chip {
  appearance: none;
  height: 28px;
  padding: 0 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-subtle);
  color: var(--ink-2);
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
}
.hc-chip:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--ink-1);
}
.hc-chip-hint {
  color: var(--warn);
}

.hc-send {
  height: 32px;
  padding: 0 14px;
  border-radius: 999px;
}

.starter-pills {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
}

.starter-pill {
  appearance: none;
  height: 32px;
  padding: 0 14px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: #ffffff;
  color: var(--ink-2);
  font-size: 12.5px;
  cursor: pointer;
  white-space: nowrap;
  transition: border-color 0.14s ease, background 0.14s ease, color 0.14s ease;
}
.starter-pill:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
  color: var(--ink-1);
}
</style>
