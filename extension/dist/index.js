// EasyEDA Pro IIFE Runtime Bundle (`edaEsbuildExportName`) — AgentEDA-Flow Companion v4.0.0
// Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
var edaEsbuildExportName = (() => {
  "use strict";
  const PANEL_ID = "agent-eda-flow-companion-panel";
  const PANEL_WIDTH = 410;
  const PANEL_HEIGHT = 740;

  async function openTab(tab, subtitle) {
    const title = subtitle
      ? "AgentEDA-Flow — " + subtitle
      : "AgentEDA-Flow 硬件工具箱与引擎桥";
    const targetTab = tab === "copilot" ? "copilot" : (tab === "history" ? "history" : "tools");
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

    let dynHeight = PANEL_HEIGHT;
    const opts = {
      title,
      minimizeButton: true,
      maximizeButton: true,
      minimizeStyle: "collapsed",
      grayscaleMask: false
    };
    try {
      if (typeof window !== "undefined") {
        if (Number(window.innerHeight) > 520) {
          dynHeight = Math.max(600, Math.min(960, Math.round(window.innerHeight - 92)));
        }
        if (Number(window.innerWidth) > 520) {
          opts.x = Math.max(0, Math.round(window.innerWidth - PANEL_WIDTH));
          opts.y = 65;
        }
      }
    } catch (_err) {
      // Ignore viewport query errors
    }

    // EasyEDA Pro V4 openIFrame requires exact archive member path without query string.
    await eda.sys_IFrame.openIFrame("/iframe/index.html", PANEL_WIDTH, dynHeight, PANEL_ID, opts);
  }

  function activate() {
    // Lazy activation on menu click; zero background traffic.
  }

  async function openTools() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openCopilot() {
    await openTab("copilot", "引擎桥接与立创库加速");
  }

  // Backward-compatible aliases
  async function openCockpit() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openWorkbench() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openStudioBridge() {
    await openTab("copilot", "引擎桥接与立创库加速");
  }

  async function openImpedance() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openPreflight() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openBomSaver() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openQuickAudit() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openCraft() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openSchAudit() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function openReportLocator() {
    await openTab("tools", "离线体检与快捷工具");
  }

  async function about() {
    const msg = [
      "AgentEDA-Flow 硬件工具箱与引擎桥 v4.0.0 (MIT)",
      "Author: Jeason Liu · GitHub: @linxi27667",
      "GitHub: https://github.com/linxi27667/agent-eda-flow",
      "",
      "• 纯离线零权限硬件工具箱（默认即用，无需 Python/API Key）：画布选中件透视、一键体检标红与微孔/丝印安全修复、22 套叠层阻抗写规则、避障地孔/禁铺区/排针标脚、原理图防呆与 board_pins.h 导出，支持全操作回退。",
      "• 可选本机引擎桥接（仅回环 127.0.0.1 + X-AEF-Token）：立创官方库 1 秒直连反向 RPC 加速桥、双向 .epro2 副本同步与 P1–P18 深度体检；配合 signal / draw-sch / draw-pcb 自主绘改（严禁自动布局、自动布线与盲猜手绘）。"
    ].join("\n");
    if (typeof eda !== "undefined" && eda.sys_Dialog && typeof eda.sys_Dialog.showInformationMessage === "function") {
      eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow 硬件工具箱与引擎桥");
    } else if (typeof eda !== "undefined" && eda.sys_ToastMessage && typeof eda.sys_ToastMessage.showMessage === "function") {
      eda.sys_ToastMessage.showMessage("AgentEDA-Flow v4.0.0 (MIT) · @linxi27667");
    }
  }

  return {
    activate,
    openTools,
    openCopilot,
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
