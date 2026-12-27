<script setup lang="ts">
import { STUDIO_ATTRIBUTION } from "@agent-eda/shared";
import { ref, watch } from "vue";
import { studioApi } from "../api/client";
import { useStudioStore } from "../stores/studio";
import Icon from "./Icon.vue";

const store = useStudioStore();
const tab = ref<"models" | "webhook" | "about">("models");

const localProfiles = ref<Record<string, any>[]>([]);
const archId = ref("");
const workId = ref("");
const budgetLimit = ref(20);
const probeResults = ref<Record<string, { ok: boolean; text: string }>>({});

const whEnabled = ref(false);
const whChannel = ref("feishu");
const whUrl = ref("");
const whCooldown = ref(60);

const quickPresets = [
  { key: "deepseek", label: "DeepSeek" },
  { key: "openai", label: "兼容中转" },
  { key: "qwen", label: "通义千问" },
  { key: "glm", label: "智谱 GLM" },
  { key: "anthropic", label: "Claude" },
  { key: "gemini", label: "Gemini" },
  { key: "ollama", label: "Ollama" },
];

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

function addPreset(key: string) {
  const preset = store.profilesConfig?.presets?.[key] || {
    name: "自定义 OpenAI 兼容中转",
    vendor: "Custom",
    protocol: "openai",
    base_url: "https://api.deepseek.com/v1",
    default_model: "deepseek-chat",
    api_key_env: "DEEPSEEK_API_KEY",
    pricing_cny_per_1m: { input: 2.0, cache_read: 0.5, cache_write: 2.0, output: 8.0 },
  };
  const id = `${key}-${Date.now().toString(36)}`;
  localProfiles.value.push({
    id,
    name: key === "openai" ? "OpenAI 兼容中转" : preset.name,
    vendor: preset.vendor,
    preset: key,
    protocol: preset.protocol,
    base_url: preset.base_url,
    model: preset.default_model,
    role: "both",
    api_key_env: preset.api_key_env,
    api_key: "",
    pricing_cny_per_1m: { ...preset.pricing_cny_per_1m },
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
  probeResults.value[id] = { ok: true, text: "探测中…" };
  try {
    await saveModels();
    const res = await studioApi.probeProfile(id);
    probeResults.value[id] = res.ok
      ? { ok: true, text: `通过 · ${res.latency_ms}ms` }
      : { ok: false, text: `失败 · ${res.error}` };
  } catch (err: any) {
    probeResults.value[id] = { ok: false, text: `失败 · ${err?.message || err}` };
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
  <div v-if="store.settingsOpen" class="modal-mask" @click.self="store.settingsOpen = false">
    <div class="modal-shell">
      <nav class="modal-nav">
        <div class="mn-title">偏好设置</div>
        <button class="mn-btn" :class="{ active: tab === 'models' }" type="button" @click="tab = 'models'">
          <Icon name="cpu" :size="15" />
          <span>模型与预算</span>
        </button>
        <button class="mn-btn" :class="{ active: tab === 'webhook' }" type="button" @click="tab = 'webhook'">
          <Icon name="bell" :size="15" />
          <span>异步提醒</span>
        </button>
        <button class="mn-btn" :class="{ active: tab === 'about' }" type="button" @click="tab = 'about'">
          <Icon name="shield" :size="15" />
          <span>关于与署名</span>
        </button>
      </nav>

      <div class="modal-main">
        <div class="mm-head">
          <strong>{{ tab === 'models' ? '模型配置与双档路由' : tab === 'webhook' ? '长任务 Webhook 提醒' : '关于 AgentEDA Studio' }}</strong>
          <button class="icon-btn" type="button" @click="store.settingsOpen = false">
            <Icon name="close" :size="16" />
          </button>
        </div>

        <div v-if="tab === 'models'" class="mm-body">
          <div class="route-grid">
            <label class="field">
              <span>主架构模型（规划 / 选型 / 排障）</span>
              <select v-model="archId" class="select">
                <option v-for="p in localProfiles" :key="p.id" :value="p.id">{{ p.name }} · {{ p.model }}</option>
              </select>
            </label>
            <label class="field">
              <span>轻量执行模型（压缩 / 补水）</span>
              <select v-model="workId" class="select">
                <option v-for="p in localProfiles" :key="p.id" :value="p.id">{{ p.name }} · {{ p.model }}</option>
              </select>
            </label>
            <label class="field">
              <span>参考预算上限（元）</span>
              <input v-model.number="budgetLimit" class="input tabular" type="number" min="0" step="1" />
            </label>
          </div>

          <div class="preset-bar">
            <span class="pb-cap">快速添加：</span>
            <button
              v-for="pr in quickPresets"
              :key="pr.key"
              class="btn btn-sm"
              type="button"
              @click="addPreset(pr.key)"
            >
              + {{ pr.label }}
            </button>
          </div>

          <div v-for="p in localProfiles" :key="p.id" class="surface-card prof-card">
            <div class="prof-row-2">
              <input v-model="p.name" class="input" placeholder="配置名称" />
              <select v-model="p.protocol" class="select">
                <option value="openai">OpenAI 兼容</option>
                <option value="anthropic">Anthropic</option>
                <option value="gemini">Google Gemini</option>
              </select>
            </div>
            <div class="prof-row-2">
              <input v-model="p.base_url" class="input mono" placeholder="接口地址" />
              <input v-model="p.model" class="input mono" placeholder="模型名称" />
            </div>
            <div class="prof-row-key">
              <input
                v-model="p.api_key"
                class="input mono"
                type="password"
                :placeholder="p.has_api_key ? `已保存 ${p.api_key_masked}（留空保持不变）` : '填入 API Key（仅存本机受限文件）'"
              />
              <button class="btn btn-sm" type="button" @click="probe(p.id)">测试连通</button>
            </div>
            <div v-if="probeResults[p.id]" class="probe-line" :class="{ ok: probeResults[p.id].ok, err: !probeResults[p.id].ok }">
              {{ probeResults[p.id].text }}
            </div>
          </div>

          <div class="mm-foot">
            <span class="foot-note">密钥仅保存在用户主目录受限文件中，不会写入工程目录。</span>
            <button class="btn btn-primary" type="button" @click="saveModels">保存配置</button>
          </div>
        </div>

        <div v-else-if="tab === 'webhook'" class="mm-body">
          <label class="switch-row">
            <input v-model="whEnabled" type="checkbox" />
            <span>在等待人工拍板、发现严重冲突、阶段完成或触发刹车时发送通知</span>
          </label>
          <div class="wh-grid">
            <label class="field">
              <span>通知通道</span>
              <select v-model="whChannel" class="select">
                <option value="feishu">飞书机器人</option>
                <option value="wecom">企业微信机器人</option>
                <option value="generic">通用 JSON Hook</option>
              </select>
            </label>
            <label class="field">
              <span>冷却合并（秒）</span>
              <input v-model.number="whCooldown" class="input tabular" type="number" min="0" />
            </label>
          </div>
          <label class="field">
            <span>Webhook 地址</span>
            <input
              v-model="whUrl"
              class="input mono"
              type="password"
              :placeholder="store.webhookConfig?.has_url ? `已配置 ${store.webhookConfig.url_masked}` : 'https://...'"
            />
          </label>
          <div class="mm-foot">
            <span class="foot-note">地址单独保存，不会包含任何 API Key 或原始网表。</span>
            <button class="btn btn-primary" type="button" @click="saveWh">保存设置</button>
          </div>
        </div>

        <div v-else class="mm-body">
          <div class="about-hero">
            <Icon name="logo" :size="44" />
            <div>
              <h3 class="ah-title">{{ STUDIO_ATTRIBUTION.name }} v{{ STUDIO_ATTRIBUTION.version }}</h3>
              <p class="ah-sub">Agent 自主画板工作台 · 读板事实（signal）、显式绘改（draw-sch / draw-pcb）与可信验真底座</p>
            </div>
          </div>

          <div class="surface-card about-rows">
            <div class="ar-row">
              <span class="ar-k">作者</span>
              <span class="ar-v">{{ STUDIO_ATTRIBUTION.author }}</span>
            </div>
            <div class="ar-row">
              <span class="ar-k">GitHub</span>
              <a :href="STUDIO_ATTRIBUTION.githubUrl" target="_blank" rel="noopener noreferrer" class="ar-link mono">
                {{ STUDIO_ATTRIBUTION.githubHandle }}
              </a>
            </div>
            <div class="ar-row">
              <span class="ar-k">开源仓库</span>
              <a :href="STUDIO_ATTRIBUTION.repoUrl" target="_blank" rel="noopener noreferrer" class="ar-link mono">
                {{ STUDIO_ATTRIBUTION.repoUrl }}
              </a>
            </div>
            <div class="ar-row">
              <span class="ar-k">开源协议</span>
              <span class="ar-v">{{ STUDIO_ATTRIBUTION.license }}（零 Python 运行时第三方依赖 · 零外部 CDN）</span>
            </div>
            <div class="ar-row">
              <span class="ar-k">赛事话题</span>
              <span class="pill accent">{{ STUDIO_ATTRIBUTION.competitionTag }}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.modal-mask {
  position: fixed;
  inset: 0;
  background: rgba(15, 23, 42, 0.36);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  z-index: 50;
}

.modal-shell {
  width: 860px;
  max-width: calc(100vw - 40px);
  height: 610px;
  max-height: 90vh;
  background: #ffffff;
  border: 1px solid var(--border);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-modal);
  display: grid;
  grid-template-columns: 184px minmax(0, 1fr);
  overflow: hidden;
}

.modal-nav {
  background: var(--bg-sidebar);
  border-right: 1px solid var(--border-subtle);
  padding: 16px 10px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.mn-title {
  padding: 0 10px 10px;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-3);
}

.mn-btn {
  appearance: none;
  border: 0;
  background: transparent;
  border-radius: var(--radius-md);
  padding: 8px 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-2);
  cursor: pointer;
  text-align: left;
}
.mn-btn:hover {
  background: var(--bg-hover);
  color: var(--ink-1);
}
.mn-btn.active {
  background: var(--bg-active);
  color: var(--ink-1);
  font-weight: 600;
}

.modal-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}

.mm-head {
  height: 52px;
  padding: 0 16px 0 20px;
  border-bottom: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 15px;
  flex-shrink: 0;
}

.mm-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px 20px 20px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.route-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 118px;
  gap: 10px;
}

.wh-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 160px;
  gap: 10px;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
  font-size: 12px;
  color: var(--ink-2);
  font-weight: 500;
}

.field .input,
.field .select,
.prof-card .input,
.prof-card .select {
  width: 100%;
  min-width: 0;
}

.preset-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.pb-cap {
  font-size: 12px;
  color: var(--ink-3);
}

.prof-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}
.prof-row-2 {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr);
  gap: 8px;
}
.prof-row-key {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 8px;
}

.probe-line {
  font-size: 12px;
}
.probe-line.ok {
  color: var(--pass);
}
.probe-line.err {
  color: var(--fail);
}

.switch-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-1);
}

.mm-foot {
  margin-top: auto;
  padding-top: 10px;
  border-top: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.foot-note {
  font-size: 12px;
  color: var(--ink-3);
}

.about-hero {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 6px 0;
}
.ah-title {
  margin: 0;
  font-size: 18px;
  color: var(--ink-1);
}
.ah-sub {
  margin: 3px 0 0;
  font-size: 13px;
  color: var(--ink-2);
}

.about-rows {
  display: flex;
  flex-direction: column;
  gap: 0;
  padding: 4px 16px;
}
.ar-row {
  padding: 11px 0;
  border-bottom: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  gap: 14px;
  font-size: 13px;
}
.ar-row:last-child {
  border-bottom: 0;
}
.ar-k {
  width: 72px;
  color: var(--ink-3);
  flex-shrink: 0;
}
.ar-v {
  color: var(--ink-1);
}
.ar-link {
  color: var(--link);
  text-decoration: none;
}
.ar-link:hover {
  text-decoration: underline;
}

@media (max-width: 720px) {
  .modal-shell {
    grid-template-columns: 1fr;
    height: auto;
  }
  .route-grid,
  .prof-row-2 {
    grid-template-columns: 1fr;
  }
}
</style>
