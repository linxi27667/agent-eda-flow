// EasyEDA Pro IIFE Runtime Bundle (`edaEsbuildExportName`) — AgentEDA-Flow Companion v4.0.0
// Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
var edaEsbuildExportName = (() => {
  "use strict";
  const PANEL_ID = "agent-eda-flow-companion-panel";
  const PANEL_WIDTH = 1080;
  const PANEL_HEIGHT = 740;

  async function openTab(tab, subtitle) {
    const title = subtitle
      ? "AgentEDA-Flow — " + subtitle
      : "AgentEDA-Flow 硬件工程师全能助手";
    const targetTab = tab || "cockpit";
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
    // EasyEDA Pro V4 openIFrame requires exact archive member path without query string.
    await eda.sys_IFrame.openIFrame("/iframe/index.html", PANEL_WIDTH, PANEL_HEIGHT, PANEL_ID, {
      title,
      minimizeButton: true,
      maximizeButton: true
    });
  }

  function activate() {
    // Lazy activation on menu click; zero background traffic or external permissions required.
  }

  async function openCockpit() {
    await openTab("cockpit", "整板 X-Ray 体检驾驶舱");
  }

  async function openWorkbench() {
    await openTab("cockpit", "整板 X-Ray 体检驾驶舱");
  }

  async function openImpedance() {
    await openTab("impedance", "叠层横截面仿真与规则一键灌入");
  }

  async function openPreflight() {
    await openTab("preflight", "嘉立创免费打样前检与 BOM 省费");
  }

  async function openBomSaver() {
    await openTab("preflight", "立创基础库 BOM 省费体检");
  }

  async function openQuickAudit() {
    await openTab("preflight", "PCB 工艺红线与收费微孔修复");
  }

  async function openCraft() {
    await openTab("craft", "缝合地孔 / 禁布区 / 丝印医生");
  }

  async function openSchAudit() {
    await openTab("schaudit", "原理图拼写防呆 & board_pins.h 导出");
  }

  async function openReportLocator() {
    await openTab("report", "签核报告 JSON 画布定位 & AI 上下文");
  }

  async function openStudioBridge() {
    await openTab("studio", "Studio AI 协驾（可选本地桥接）");
  }

  async function about() {
    const msg = [
      "AgentEDA-Flow Companion v4.0.0 (MIT)",
      "Author: Jeason Liu · GitHub: @linxi27667",
      "GitHub: https://github.com/linxi27667/agent-eda-flow",
      "Showcase: https://linxi27667.github.io/agent-eda-flow/",
      "",
      "1. 整板 X-Ray 体检驾驶舱：六轴健康雷达、省费汇总、画布标红、安全批量修复与离线 HTML 报告",
      "2. 22套嘉立创叠层互动横截面 SVG + 实时阻抗/ΔT/ΔV 滑块仿真器与四梯队规则灌入",
      "3. 免费打样100x100前检、收费微孔修复、过孔墙反焊盘连槽体检与78款基础库BOM省费",
      "4. 尺规正交缝合地孔、晶振/电感L1禁铺框、丝印防压盘扶正、双面端子对中与排针语义标脚",
      "5. 原理图单端悬空与网名拼写防呆(编辑距离纠错) + 一键导出 C11 board_pins.h",
      "6. 签核报告 JSON 画布飞检定位 & AI 诊断上下文提取",
      "7. AI 协驾舱（可选）：仅显式配对本机 127.0.0.1 + X-AEF-Token 后内嵌对话、位号直飞与轻修联动"
    ].join("\n");
    if (typeof eda !== "undefined" && eda.sys_Dialog && typeof eda.sys_Dialog.showInformationMessage === "function") {
      eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow 伴生扩展");
    } else if (typeof eda !== "undefined" && eda.sys_ToastMessage && typeof eda.sys_ToastMessage.showMessage === "function") {
      eda.sys_ToastMessage.showMessage("AgentEDA-Flow Companion v4.0.0 (MIT) · @linxi27667");
    }
  }

  return {
    activate,
    openCockpit,
    openWorkbench,
    openImpedance,
    openPreflight,
    openBomSaver,
    openQuickAudit,
    openCraft,
    openSchAudit,
    openReportLocator,
    openStudioBridge,
    about
  };
})();
