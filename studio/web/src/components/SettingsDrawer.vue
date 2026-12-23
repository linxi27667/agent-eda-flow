<script setup lang="ts">
import { STUDIO_ATTRIBUTION } from "@agent-eda/shared";
import { ref, watch } from "vue";
import { studioApi } from "../api/client";
import { useStudioStore } from "../stores/studio";

const store = useStudioStore();
const tab = ref<"models" | "webhook" | "about">("models");

const localProfiles = ref<Record<string, any>[]>([]);
const archId = ref("");
const workId = ref("");
const budgetLimit = ref(20);
const probeResults = ref<Record<string, string>>({});

const whEnabled = ref(false);
const whChannel = ref("feishu");
const whUrl = ref("");
const whCooldown = ref(60);

watch(
  () => store.settingsOpen,
  (open) => {
    if (!open) return;
    const cfg = store.profilesConfig;
    if (cfg) {
      localProfiles.value = (cfg.profiles || []).map((p: any) => ({ ...p, api_key: "" }));
      archId.value = cfg.architect_profile_id || "";
      workId.value = cfg.worker_profile_id || "";
      budgetLimit.value = Number(cfg.budget_limit_cny ?? 20);
    }
    const wh = store.webhookConfig;
    if (wh) {
      whEnabled.value = Boolean(wh.enabled);
      whChannel.value = String(wh.channel || "feishu");
      whUrl.value = "";
      whCooldown.value = Number(wh.cooldown_s ?? 60);
    }
  },
);

function addCustomProfile() {
  const id = `custom-${Date.now().toString(36)}`;
  localProfiles.value.push({
    id,
    name: "自定义 OpenAI 兼容中转",
    vendor: "Custom",
    preset: "openai",
    protocol: "openai",
    base_url: "https://api.deepseek.com/v1",
    model: "deepseek-chat",
    role: "both",
    api_key_env: "DEEPSEEK_API_KEY",
    api_key: "",
    pricing_cny_per_1m: { input: 2.0, cache_read: 0.5, cache_write: 2.0, output: 8.0 },
  });
}

async function saveModels() {
  await store.saveProfiles({
    architect_profile_id: archId.value,
    worker_profile_id: workId.value,
    budget_limit_cny: budgetLimit.value,
    profiles: localProfiles.value,
  });
}

async function probe(id: string) {
  probeResults.value[id] = "探测中…";
  try {
    await saveModels();
    const res = await studioApi.probeProfile(id);
    probeResults.value[id] = res.ok ? `PASS · ${res.latency_ms}ms` : `FAIL · ${res.error}`;
  } catch (err: any) {
    probeResults.value[id] = `FAIL · ${err?.message || err}`;
  }
}

async function saveWh() {
  await store.saveWebhook({
    enabled: whEnabled.value,
    channel: whChannel.value,
    url: whUrl.value || undefined,
    cooldown_s: whCooldown.value,
  });
  whUrl.value = "";
}
</script>

<template>
  <div v-if="store.settingsOpen" class="drawer-mask" @click.self="store.settingsOpen = false">
    <aside class="drawer">
      <div class="dw-head">
        <strong>设置与关于</strong>
        <button class="btn btn-sm" @click="store.settingsOpen = false">关闭</button>
      </div>

      <div class="dw-tabs">
        <button class="btn btn-sm" :class="{ 'btn-soft': tab === 'models' }" @click="tab = 'models'">模型与预算</button>
        <button class="btn btn-sm" :class="{ 'btn-soft': tab === 'webhook' }" @click="tab = 'webhook'">Webhook 提醒</button>
        <button class="btn btn-sm" :class="{ 'btn-soft': tab === 'about' }" @click="tab = 'about'">关于与署名</button>
      </div>

      <div v-if="tab === 'models'" class="dw-body">
        <div class="route-grid">
          <label class="field">
            <span>主架构档（规划/选型/排障）</span>
            <select v-model="archId" class="select">
              <option v-for="p in localProfiles" :key="p.id" :value="p.id">{{ p.name }} ({{ p.model }})</option>
            </select>
          </label>
          <label class="field">
            <span>轻量执行档（压缩/补水）</span>
            <select v-model="workId" class="select">
              <option v-for="p in localProfiles" :key="p.id" :value="p.id">{{ p.name }} ({{ p.model }})</option>
            </select>
          </label>
          <label class="field">
            <span>单任务参考预算上限（元）</span>
            <input v-model.number="budgetLimit" class="input tabular" type="number" min="0" step="1" />
          </label>
        </div>

        <div v-for="p in localProfiles" :key="p.id" class="card-flat prof-card">
          <div class="prof-row">
            <input v-model="p.name" class="input" placeholder="配置名称" />
            <select v-model="p.protocol" class="select">
              <option value="openai">openai</option>
              <option value="anthropic">anthropic</option>
              <option value="gemini">gemini</option>
            </select>
          </div>
          <div class="prof-row">
            <input v-model="p.base_url" class="input mono" placeholder="https://api.deepseek.com/v1" />
            <input v-model="p.model" class="input mono" placeholder="模型名" />
          </div>
          <div class="prof-row">
            <input
              v-model="p.api_key"
              class="input mono"
              type="password"
              :placeholder="p.has_api_key ? `已配置 ${p.api_key_masked}（留空保持不变）` : '填入 API Key（仅存本机受限文件）'"
            />
            <button class="btn btn-sm" @click="probe(p.id)">Probe 探测</button>
          </div>
          <div v-if="probeResults[p.id]" class="probe-msg mono">{{ probeResults[p.id] }}</div>
        </div>

        <div class="dw-footer">
          <button class="btn btn-sm" @click="addCustomProfile">+ 新增兼容端点</button>
          <button class="btn btn-primary btn-sm" @click="saveModels">保存模型配置</button>
        </div>
      </div>

      <div v-else-if="tab === 'webhook'" class="dw-body">
        <label class="check-row">
          <input v-model="whEnabled" type="checkbox" />
          <span>启用长耗时异步提醒（计划门/冲突/完成/刹车）</span>
        </label>
        <label class="field">
          <span>通道格式</span>
          <select v-model="whChannel" class="select">
            <option value="feishu">飞书机器人</option>
            <option value="wecom">企业微信机器人</option>
            <option value="generic">通用 JSON Hook</option>
          </select>
        </label>
        <label class="field">
          <span>Webhook 地址</span>
          <input
            v-model="whUrl"
            class="input mono"
            type="password"
            :placeholder="store.webhookConfig?.has_url ? `已配置 ${store.webhookConfig.url_masked}` : 'https://...'"
          />
        </label>
        <label class="field">
          <span>同事件冷却合并（秒）</span>
          <input v-model.number="whCooldown" class="input tabular" type="number" min="0" />
        </label>
        <div class="dw-footer">
          <button class="btn btn-primary btn-sm" @click="saveWh">保存 Webhook 设置</button>
        </div>
      </div>

      <div v-else class="dw-body">
        <div class="card-flat about-card">
          <h3>{{ STUDIO_ATTRIBUTION.name }} v{{ STUDIO_ATTRIBUTION.version }}</h3>
          <p>作者：<strong>{{ STUDIO_ATTRIBUTION.author }}</strong></p>
          <p>
            GitHub：
            <a :href="STUDIO_ATTRIBUTION.githubUrl" target="_blank" rel="noopener noreferrer" class="mono">
              {{ STUDIO_ATTRIBUTION.githubHandle }}
            </a>
          </p>
          <p>
            开源仓库：
            <a :href="STUDIO_ATTRIBUTION.repoUrl" target="_blank" rel="noopener noreferrer" class="mono">
              {{ STUDIO_ATTRIBUTION.repoUrl }}
            </a>
          </p>
          <p>开源协议：{{ STUDIO_ATTRIBUTION.license }} · 零 Python 运行时第三方依赖 · 零外部 CDN</p>
          <p>赛事话题：<code>{{ STUDIO_ATTRIBUTION.competitionTag }}</code></p>
        </div>
      </div>
    </aside>
  </div>
</template>

<style scoped>
.drawer-mask {
  position: fixed;
  inset: 0;
  background: rgba(17, 24, 39, 0.35);
  display: flex;
  justify-content: flex-end;
  z-index: 40;
}
.drawer {
  width: 520px;
  max-width: 96vw;
  height: 100%;
  background: #ffffff;
  border-left: 1px solid var(--border);
  display: flex;
  flex-direction: column;
}
.dw-head {
  padding: 12px 14px;
  border-bottom: 1px solid var(--border);
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.dw-tabs {
  padding: 8px 14px;
  border-bottom: 1px solid var(--border);
  display: flex;
  gap: 6px;
}
.dw-body {
  flex: 1;
  overflow-y: auto;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.route-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 8px;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--ink-2);
}
.check-row {
  display: flex;
  align-items: center;
  gap: 6px;
}
.prof-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.prof-row {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 6px;
}
.probe-msg {
  font-size: 12px;
  color: var(--ink-2);
}
.dw-footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}
.about-card h3 {
  margin: 0 0 8px;
}
.about-card p {
  margin: 4px 0;
}
</style>
