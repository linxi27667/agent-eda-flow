// EasyEDA Pro IIFE Runtime Bundle (`edaEsbuildExportName`) — AgentEDA-Flow Companion v3.7.0
var edaEsbuildExportName = (() => {
  "use strict";
  const PANEL_ID = "agent-eda-flow-companion-panel";
  const PANEL_WIDTH = 860;
  const PANEL_HEIGHT = 640;

  async function openTab(tab, subtitle) {
    const title = subtitle
      ? "AgentEDA-Flow — " + subtitle
      : "AgentEDA-Flow 硬件签核与阻抗助手";
    const htmlPath = "/iframe/index.html?tab=" + encodeURIComponent(tab || "impedance");
    try {
      if (typeof eda !== "undefined" && eda.sys_IFrame && typeof eda.sys_IFrame.closeIFrame === "function") {
        await Promise.resolve(eda.sys_IFrame.closeIFrame(PANEL_ID)).catch(() => undefined);
      }
    } catch (_err) {
      // Ignore if panel was not open
    }
    if (typeof eda === "undefined" || !eda.sys_IFrame || typeof eda.sys_IFrame.openIFrame !== "function") {
      return;
    }
    await eda.sys_IFrame.openIFrame(htmlPath, PANEL_WIDTH, PANEL_HEIGHT, PANEL_ID, {
      title,
      minimizeButton: true,
      maximizeButton: true
    });
  }

  function activate() {
    // Lazy activation on menu click; zero background traffic or external permissions required.
  }

  async function openWorkbench() {
    await openTab("impedance", "硬件签核与阻抗工作台");
  }

  async function openImpedance() {
    await openTab("impedance", "17套嘉立创叠层阻抗速算");
  }

  async function openBomSaver() {
    await openTab("bom", "立创基础库 BOM 省费体检");
  }

  async function openQuickAudit() {
    await openTab("dfm", "PCB 工艺红线快检");
  }

  async function openReportLocator() {
    await openTab("report", "签核报告 JSON 画布定位");
  }

  async function about() {
    const msg = [
      "AgentEDA-Flow Companion v3.7.0 (MIT)",
      "GitHub: https://github.com/linxi27667/agent-eda-flow",
      "Showcase: https://linxi27667.github.io/agent-eda-flow/",
      "",
      "1. 17套嘉立创真实叠层阻抗求解与 IPC-2152 载流压降速算",
      "2. 当前原理图/PCB 立创基础库 BOM 省费体检与画布高亮定位",
      "3. PCB 收费微孔 / 细线宽 / 工艺红线轻量快检",
      "4. 导入 AgentEDA-Flow 签核报告 JSON，点击告警直飞画布定位"
    ].join("\n");
    if (typeof eda !== "undefined" && eda.sys_Dialog && typeof eda.sys_Dialog.showInformationMessage === "function") {
      eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow 伴生扩展");
    } else if (typeof eda !== "undefined" && eda.sys_ToastMessage && typeof eda.sys_ToastMessage.showMessage === "function") {
      eda.sys_ToastMessage.showMessage("AgentEDA-Flow Companion v3.7.0 (MIT)");
    }
  }

  return {
    activate,
    openWorkbench,
    openImpedance,
    openBomSaver,
    openQuickAudit,
    openReportLocator,
    about
  };
})();
