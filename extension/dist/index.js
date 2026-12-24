// EasyEDA Pro IIFE Runtime Bundle (`edaEsbuildExportName`) — AgentEDA-Flow Companion v4.0.0
// Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
var edaEsbuildExportName = (() => {
  "use strict";
  const PANEL_ID = "agent-eda-flow-companion-panel";
  const PANEL_WIDTH = 460;
  const PANEL_HEIGHT = 740;

  async function openTab(tab, subtitle) {
    const title = subtitle
      ? "AgentEDA-Flow — " + subtitle
      : "AgentEDA-Flow AI 硬件副驾";
    const targetTab = tab === "tools" ? "tools" : (tab === "history" ? "history" : "copilot");
    try {
      if (typeof eda !== "undefined" && eda.sys_Storage && typeof eda.sys_Storage.setExtensionUserConfig === "function") {
        await Promise.resolve(eda.sys_Storage.setExtensionUserConfig("aef_initial_tab", targetTab)).catch(() => undefined);
      }
    } catch (_err) {
      // Ignore storage errors
    }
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

    const opts = {
      title,
      minimizeButton: true,
      maximizeButton: true,
      minimizeStyle: "collapsed",
      grayscaleMask: false
    };
    try {
      if (typeof window !== "undefined" && Number(window.innerWidth) > 520) {
        opts.x = Math.max(24, Math.round(window.innerWidth - PANEL_WIDTH - 24));
        opts.y = 56;
      }
    } catch (_err) {
      // Ignore viewport query errors
    }

    // EasyEDA Pro V4 openIFrame requires exact archive member path without query string.
    await eda.sys_IFrame.openIFrame("/iframe/index.html", PANEL_WIDTH, PANEL_HEIGHT, PANEL_ID, opts);
  }

  function activate() {
    // Lazy activation on menu click; zero background traffic.
  }

  async function openCopilot() {
    await openTab("copilot", "AI 副驾对话");
  }

  async function openTools() {
    await openTab("tools", "常用一键工具");
  }

  // Backward-compatible aliases
  async function openCockpit() {
    await openTab("copilot", "AI 副驾对话");
  }

  async function openWorkbench() {
    await openTab("copilot", "AI 副驾对话");
  }

  async function openStudioBridge() {
    await openTab("copilot", "AI 副驾对话");
  }

  async function openImpedance() {
    await openTab("tools", "常用一键工具");
  }

  async function openPreflight() {
    await openTab("tools", "常用一键工具");
  }

  async function openBomSaver() {
    await openTab("tools", "常用一键工具");
  }

  async function openQuickAudit() {
    await openTab("tools", "常用一键工具");
  }

  async function openCraft() {
    await openTab("tools", "常用一键工具");
  }

  async function openSchAudit() {
    await openTab("tools", "常用一键工具");
  }

  async function openReportLocator() {
    await openTab("tools", "常用一键工具");
  }

  async function about() {
    const msg = [
      "AgentEDA-Flow AI 硬件副驾 v4.0.0 (MIT)",
      "Author: Jeason Liu · GitHub: @linxi27667",
      "GitHub: https://github.com/linxi27667/agent-eda-flow",
      "",
      "• AI 副驾对话（右侧悬浮，不挡画布）：直连 DeepSeek/通义/GLM/Kimi/OpenRouter，或经本机 Studio 代理免 CORS 调用华龙/私有站",
      "• 原生画布工具链：模块化布局、去耦/晶振贴脚、45°短线直连、QFP/BGA 自动扇出、原生自动布线、实时 DRC 闭环与一键撤回",
      "• 常用一键工具：一键体检&修收费孔/丝印、22套叠层阻抗速算写规则、缝合地孔/禁铺区/排针标脚、原理图防呆与 board_pins.h 导出"
    ].join("\n");
    if (typeof eda !== "undefined" && eda.sys_Dialog && typeof eda.sys_Dialog.showInformationMessage === "function") {
      eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow AI 硬件副驾");
    } else if (typeof eda !== "undefined" && eda.sys_ToastMessage && typeof eda.sys_ToastMessage.showMessage === "function") {
      eda.sys_ToastMessage.showMessage("AgentEDA-Flow v4.0.0 (MIT) · @linxi27667");
    }
  }

  return {
    activate,
    openCopilot,
    openTools,
    openCockpit,
    openWorkbench,
    openStudioBridge,
    openImpedance,
    openPreflight,
    openBomSaver,
    openQuickAudit,
    openCraft,
    openSchAudit,
    openReportLocator,
    about
  };
})();
