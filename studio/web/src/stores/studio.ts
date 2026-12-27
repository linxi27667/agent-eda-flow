import {
  SseReconnectController,
  applyStudioEvent,
  createInitialSessionState,
  hydrateFromSnapshot,
} from "@agent-eda/shared";
import { defineStore } from "pinia";
import {
  type PluginRpcMethod,
  type SignalTraceParams,
  getSessionToken,
  studioApi,
} from "../api/client";

let sseCtrl: SseReconnectController | null = null;

function deriveProjectName(promptText: string, projectDir?: string): string {
  if (projectDir && projectDir.trim()) {
    const parts = projectDir.trim().replace(/[\\/]+$/, "").split(/[\\/]/);
    const leaf = parts[parts.length - 1];
    if (leaf) return leaf.slice(0, 32);
  }
  const cleaned = promptText.trim().replace(/\s+/g, " ");
  if (!cleaned) return "新硬件工程";
  return cleaned.length > 20 ? `${cleaned.slice(0, 20)}…` : cleaned;
}

export const useStudioStore = defineStore("studio", {
  state: () => ({
    meta: null as Record<string, any> | null,
    profilesConfig: null as Record<string, any> | null,
    webhookConfig: null as Record<string, any> | null,
    projects: [] as Record<string, any>[],
    activeProjectId: "",
    session: createInitialSessionState(),
    artifacts: [] as Record<string, any>[],
    partFacts: [] as Record<string, any>[],
    pluginStatus: null as Record<string, any> | null,
    viewMode: "welcome" as "welcome" | "workbench",
    sidebarOpen: true,
    inspectorOpen: true,
    activeRightTab: "plan" as "plan" | "schematic" | "pcb" | "bom" | "ledger",
    settingsOpen: false,
    bridgeModalOpen: false,
    sseState: "idle" as string,
    toastMessage: "",
    errorBanner: "",
  }),

  getters: {
    activeArchitectModel(state): string {
      const cfg = state.profilesConfig;
      if (!cfg?.profiles?.length) return "未配置模型";
      const p = cfg.profiles.find((x: any) => x.id === cfg.architect_profile_id) || cfg.profiles[0];
      return p?.model || p?.name || "未配置模型";
    },
    hasConfiguredKey(state): boolean {
      const cfg = state.profilesConfig;
      if (!cfg?.profiles?.length) return false;
      const p = cfg.profiles.find((x: any) => x.id === cfg.architect_profile_id) || cfg.profiles[0];
      return Boolean(p?.has_api_key || p?.preset === "ollama");
    },
  },

  actions: {
    showToast(msg: string) {
      this.toastMessage = msg;
      window.setTimeout(() => {
        if (this.toastMessage === msg) this.toastMessage = "";
      }, 2800);
    },

    goWelcome() {
      this.viewMode = "welcome";
      this.errorBanner = "";
    },

    async bootstrap() {
      const qs = new URLSearchParams(window.location.search);
      const forcedView = qs.get("view");
      const forcedPanel = qs.get("panel");
      try {
        this.meta = await studioApi.getMeta();
        const [profiles, webhook, projRes, factsRes, plugRes] = await Promise.all([
          studioApi.getProfiles(),
          studioApi.getWebhook(),
          studioApi.listProjects(),
          studioApi.queryPartFacts(""),
          studioApi.getPluginStatus(),
        ]);
        this.profilesConfig = profiles;
        this.webhookConfig = webhook;
        this.projects = projRes.projects || [];
        this.partFacts = factsRes.facts || [];
        this.pluginStatus = plugRes;

        if (forcedView === "welcome") {
          this.viewMode = "welcome";
        } else if (this.projects.length > 0 && !this.activeProjectId) {
          await this.selectProject(this.projects[0].project_id);
        } else {
          this.viewMode = "welcome";
        }

        if (forcedPanel === "settings") this.settingsOpen = true;
        if (forcedPanel === "bridge") this.bridgeModalOpen = true;
      } catch (err: any) {
        this.errorBanner = String(err?.message || err);
      }
    },

    async refreshPluginStatus() {
      try {
        this.pluginStatus = await studioApi.getPluginStatus();
      } catch {
        // Ignore transient failure
      }
    },

    async refreshArtifacts() {
      if (!this.activeProjectId) return;
      try {
        const res = await studioApi.listArtifacts(this.activeProjectId);
        this.artifacts = res.artifacts || [];
      } catch {
        this.artifacts = [];
      }
    },

    async createProject(name: string, projectDir?: string) {
      const res = await studioApi.createProject(name, projectDir);
      const proj = res.project;
      const exists = this.projects.find((p) => p.project_id === proj.project_id);
      if (!exists) this.projects.unshift(proj);
      await this.selectProject(proj.project_id);
      return proj;
    },

    async startNewFromPrompt(promptText: string, projectDir?: string) {
      const cleaned = promptText.trim();
      const name = deriveProjectName(cleaned, projectDir);
      this.errorBanner = "";
      try {
        await this.createProject(name, projectDir);
        if (cleaned) {
          await this.sendMessage(cleaned);
        }
      } catch (err: any) {
        this.errorBanner = String(err?.message || err);
      }
    },

    async selectProject(projectId: string) {
      if (sseCtrl) {
        sseCtrl.stop();
        sseCtrl = null;
      }
      this.activeProjectId = projectId;
      this.viewMode = "workbench";
      this.session = createInitialSessionState();
      const res = await studioApi.getProject(projectId);
      this.session = hydrateFromSnapshot(this.session, res.project);
      await this.refreshArtifacts();

      const token = getSessionToken();
      sseCtrl = new SseReconnectController({
        buildUrl: (lastId: number) =>
          `/api/projects/${encodeURIComponent(projectId)}/events?last_event_id=${lastId}&token=${encodeURIComponent(token)}`,
        onEvent: (ev: Record<string, any>) => {
          this.session = applyStudioEvent(this.session, ev);
          if (ev.type === "stage_changed" || ev.type === "tool_end" || ev.type === "artifacts_updated") {
            void this.refreshArtifacts();
          }
          if (ev.type === "plugin_context") {
            void this.refreshPluginStatus();
          }
        },
        onStatus: (status: string) => {
          this.sseState = status;
        },
      });
      sseCtrl.start(0);
    },

    async sendMessage(text: string) {
      if (!this.activeProjectId || !text.trim()) return;
      this.errorBanner = "";
      try {
        await studioApi.sendChat(this.activeProjectId, text.trim());
      } catch (err: any) {
        this.errorBanner = String(err?.message || err);
      }
    },

    async cancelTurn() {
      if (!this.activeProjectId) return;
      await studioApi.cancelTurn(this.activeProjectId);
      this.showToast("已发送暂停指令");
    },

    async setCopilotMode(mode: "free" | "strict") {
      if (!this.activeProjectId) return;
      try {
        const res = await studioApi.setMode(this.activeProjectId, mode);
        this.session = { ...this.session, copilotMode: res.copilot_mode || mode };
        this.showToast(mode === "free" ? "已切换：自由协驾（Agent 自主绘改 · 禁用自动布线）" : "已切换：严审把关（分阶段确认门）");
      } catch (err: any) {
        this.errorBanner = String(err?.message || err);
      }
    },

    async compactNow() {
      if (!this.activeProjectId) return;
      await studioApi.compactContext(this.activeProjectId);
      this.showToast("已压缩上下文并保留关键指针");
    },

    async decideGate(action: "approve" | "revise" | "reject", note = "") {
      const gate = this.session.planGate;
      if (!this.activeProjectId || !gate?.plan_hash) return;
      const res = await studioApi.decideGate(this.activeProjectId, action, gate.plan_hash, note);
      if (res.plan_gate) {
        this.session = { ...this.session, planGate: res.plan_gate };
      }
      if (action === "approve") this.showToast("方案已批准并锁定");
      if (action === "revise") this.showToast("已提交局部修订要求");
      if (action === "reject") this.showToast("已驳回当前方案");
    },

    async openInEasyEda() {
      if (!this.activeProjectId) return;
      const res = await studioApi.openInEasyEda(this.activeProjectId);
      if (res.ok) {
        this.showToast("已请求在嘉立创 EDA 专业版中打开");
      } else {
        this.showToast(`未打开（${res.verdict || "未测"}）：${res.error || "请确认本机已安装嘉立创桌面端"}`);
      }
    },

    async saveProfiles(payload: Record<string, any>) {
      this.profilesConfig = await studioApi.saveProfiles(payload);
      this.showToast("模型配置已保存到本机");
    },

    async saveWebhook(payload: Record<string, any>) {
      this.webhookConfig = await studioApi.saveWebhook(payload);
      this.showToast("提醒设置已保存");
    },

    async searchFacts(q: string) {
      const res = await studioApi.queryPartFacts(q);
      this.partFacts = res.facts || [];
    },

    async addFact(fact: Record<string, any>) {
      await studioApi.savePartFact(fact);
      await this.searchFacts("");
      this.showToast(`已收录器件事实：${fact.mpn || fact.lcsc}`);
    },

    async callPluginRpc(method: PluginRpcMethod, params: Record<string, any> = {}, timeoutS = 15) {
      const resp = await studioApi.callPluginRpc(method, params, timeoutS);
      await this.refreshPluginStatus();
      return resp;
    },

    async traceSignal(params: SignalTraceParams) {
      if (!this.activeProjectId) {
        throw new Error("请先打开或选择一个工程后再执行信号追查");
      }
      return studioApi.traceSignal(this.activeProjectId, params);
    },

    async dispatchPluginAction(action: string, params: Record<string, any> = {}) {
      const res = await studioApi.queuePluginAction(action, params, this.activeProjectId);
      if (res.routed_via_rpc) {
        this.showToast(`已通过反向 RPC 执行：${res.rpc_method || action}`);
      } else {
        this.showToast(`已提交画布动作：${action}`);
      }
      await this.refreshPluginStatus();
      return res;
    },

    openFactsLibrary() {
      if (this.viewMode === "welcome" && this.projects.length > 0) {
        void this.selectProject(this.projects[0].project_id);
      }
      this.inspectorOpen = true;
      this.activeRightTab = "bom";
    },
  },
});
