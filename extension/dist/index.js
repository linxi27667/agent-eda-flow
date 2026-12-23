// EasyEDA Pro IIFE Runtime Bundle (`edaEsbuildExportName`) — AgentEDA-Flow Companion v4.0.0
// Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
var edaEsbuildExportName = (() => {
  "use strict";
  const PANEL_ID = "agent-eda-flow-companion-panel";
  const PANEL_WIDTH = 980;
  const PANEL_HEIGHT = 700;

  async function openTab(tab, subtitle) {
    const title = subtitle
      ? "AgentEDA-Flow — " + subtitle
      : "AgentEDA-Flow 硬件工程师全能助手";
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
    await openTab("impedance", "硬件工程师全能工作台");
  }

  async function openImpedance() {
    await openTab("impedance", "17套嘉立创叠层阻抗与规则一键灌入");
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
      "1. 17套嘉立创真实叠层阻抗/CPWG铺铜间隙联动 + 四梯队网络规则一键灌入",
      "2. 免费打样100x100前检、收费微孔修复、过孔墙孔壁距/反焊盘连槽体检与基础库BOM省费",
      "3. 尺规正交缝合地孔(含禁布区与内层电源窄颈护航)、晶振/电感L1禁铺框、丝印防压盘扶正与双面端子丝印放大对中",
      "4. 原理图单端悬空与网名拼写防呆(编辑距离纠错) + 一键导出 C11 board_pins.h",
      "5. 导入 AgentEDA-Flow 签核报告 JSON 画布飞检定位 & 一键复制 AI 诊断上下文",
      "6. Studio AI 协驾（可选）：仅显式开启后连接本机 127.0.0.1 + X-AEF-Token 双向联动"
    ].join("\n");
    if (typeof eda !== "undefined" && eda.sys_Dialog && typeof eda.sys_Dialog.showInformationMessage === "function") {
      eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow 伴生扩展");
    } else if (typeof eda !== "undefined" && eda.sys_ToastMessage && typeof eda.sys_ToastMessage.showMessage === "function") {
      eda.sys_ToastMessage.showMessage("AgentEDA-Flow Companion v4.0.0 (MIT) · @linxi27667");
    }
  }

  return {
    activate,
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
