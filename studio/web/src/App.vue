<script setup lang="ts">
import { onMounted } from "vue";
import ChatStream from "./components/ChatStream.vue";
import InspectorPane from "./components/InspectorPane.vue";
import PluginBridgeModal from "./components/PluginBridgeModal.vue";
import ProjectHeader from "./components/ProjectHeader.vue";
import SettingsModal from "./components/SettingsModal.vue";
import SidebarNav from "./components/SidebarNav.vue";
import WelcomeView from "./components/WelcomeView.vue";
import { useStudioStore } from "./stores/studio";

const store = useStudioStore();

onMounted(() => {
  void store.bootstrap();
});
</script>

<template>
  <div class="app-shell">
    <SidebarNav />

    <div class="main-col">
      <div v-if="store.errorBanner" class="err-banner">
        <span>{{ store.errorBanner }}</span>
        <button class="btn btn-sm" type="button" @click="store.errorBanner = ''">关闭</button>
      </div>

      <WelcomeView v-if="store.viewMode === 'welcome'" />

      <div v-else class="workbench-shell">
        <ProjectHeader />
        <div class="wb-split" :class="{ 'single-col': !store.inspectorOpen }">
          <ChatStream />
          <InspectorPane />
        </div>
      </div>
    </div>

    <SettingsModal />
    <PluginBridgeModal />
    <div v-if="store.toastMessage" class="toast">{{ store.toastMessage }}</div>
  </div>
</template>

<style scoped>
.app-shell {
  height: 100vh;
  width: 100vw;
  display: flex;
  overflow: hidden;
  background: var(--bg-app);
}

.main-col {
  flex: 1;
  min-width: 0;
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.err-banner {
  padding: 8px 14px;
  background: var(--fail-tint);
  border-bottom: 1px solid var(--fail-border);
  color: var(--fail);
  font-size: 12.5px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.workbench-shell {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.wb-split {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(380px, 44%) 1fr;
  overflow: hidden;
}

.wb-split.single-col {
  grid-template-columns: 1fr;
}

.toast {
  position: fixed;
  left: 50%;
  bottom: 24px;
  transform: translateX(-50%);
  padding: 8px 16px;
  border-radius: 999px;
  background: #111827;
  color: #ffffff;
  font-size: 12.5px;
  box-shadow: var(--shadow-popover);
  z-index: 80;
}
</style>
