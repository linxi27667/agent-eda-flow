import {
  SseReconnectController,
  applyStudioEvent,
  createInitialSessionState,
  hydrateFromSnapshot,
} from "@agent-eda/shared";
import { defineStore } from "pinia";
import { getSessionToken, studioApi } from "../api/client";

let sseCtrl: SseReconnectController | null = null;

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
    activeRightTab: "plan" as "plan" | "schematic" | "pcb" | "bom" | "ledger",
    settingsOpen: false,
    sseState: "idle" as string,
    toastMessage: "",
    errorBanner: "",
  }),

  actions: {
    showToast(msg: string) {
      this.toastMessage = msg;
      window.setTimeout(() => {
        if (this.toastMessage === msg) this.toastMessage = "";
      }, 2800);
    },

    async bootstrap() {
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
        if (this.projects.length > 0 && !this.activeProjectId) {
          await this.selectProject(this.projects[0].project_id);
        }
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
      this.projects.unshift(proj);
      await this.selectProject(proj.project_id);
      this.showToast(`已创建工程：${proj.name}`);
    },

    async selectProject(projectId: string) {
      if (sseCtrl) {
        sseCtrl.stop();
        sseCtrl = null;
      }
      this.activeProjectId = projectId;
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
          if (ev.type === "stage_changed" || ev.type === "tool_end") {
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

    async compactNow() {
      if (!this.activeProjectId) return;
      await studioApi.compactContext(this.activeProjectId);
      this.showToast("已完成 5 条指针式上下文压缩");
    },

    async decideGate(action: "approve" | "revise" | "reject", note = "") {
      const gate = this.session.planGate;
      if (!this.activeProjectId || !gate?.plan_hash) return;
      const res = await studioApi.decideGate(this.activeProjectId, action, gate.plan_hash, note);
      if (res.plan_gate) {
        this.session = { ...this.session, planGate: res.plan_gate };
      }
      if (action === "approve") this.showToast("计划门已批准并锁定");
      if (action === "revise") this.showToast("已提交局部修订请求");
      if (action === "reject") this.showToast("已驳回当前方案");
    },

    async openInEasyEda() {
      if (!this.activeProjectId) return;
      const res = await studioApi.openInEasyEda(this.activeProjectId);
      if (res.ok) {
        this.showToast("已请求在嘉立创 EDA 专业版中打开工程");
      } else {
        this.showToast(`未打开（${res.verdict || "UNMEASURED"}）：${res.error || "请确认本机已安装嘉立创桌面端"}`);
      }
    },

    async saveProfiles(payload: Record<string, any>) {
      this.profilesConfig = await studioApi.saveProfiles(payload);
      this.showToast("模型配置已保存（密钥仅存本机受限文件）");
    },

    async saveWebhook(payload: Record<string, any>) {
      this.webhookConfig = await studioApi.saveWebhook(payload);
      this.showToast("Webhook 提醒设置已保存");
    },

    async searchFacts(q: string) {
      const res = await studioApi.queryPartFacts(q);
      this.partFacts = res.facts || [];
    },

    async addFact(fact: Record<string, any>) {
      await studioApi.savePartFact(fact);
      await this.searchFacts("");
      this.showToast(`已沉淀器件事实：${fact.mpn || fact.lcsc}`);
    },

    async dispatchPluginAction(action: string, params: Record<string, any> = {}) {
      await studioApi.queuePluginAction(action, params, this.activeProjectId);
      this.showToast(`已下发插件指令：${action}（等待嘉立创伴生插件拉取）`);
      await this.refreshPluginStatus();
    },
  },
});
