/**
 * AgentEDA-Flow Hardware Engineering Companion Extension for EasyEDA Pro (v4.0.0)
 * Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
 *
 * Default mode: zero external interactions, zero external CDNs, 100% local & offline-capable.
 * Optional Tab 6 (`Studio AI 协驾`) connects strictly to loopback `127.0.0.1` when explicitly enabled.
 */

declare const eda: {
  sys_IFrame?: {
    openIFrame: (
      htmlPath: string,
      width?: number,
      height?: number,
      id?: string,
      options?: {
        title?: string;
        maximizeButton?: boolean;
        minimizeButton?: boolean;
        grayscaleMask?: boolean;
      },
    ) => Promise<boolean>;
    closeIFrame?: (id?: string) => Promise<boolean>;
  };
  sys_Storage?: {
    setExtensionUserConfig?: (key: string, value: unknown) => Promise<boolean> | boolean;
  };
  sys_Dialog?: {
    showInformationMessage?: (content: string, title?: string) => void;
  };
  sys_ToastMessage?: {
    showMessage?: (message: string, messageType?: string, timer?: number) => void;
  };
};

const PANEL_ID = "agent-eda-flow-companion-panel";
const PANEL_WIDTH = 1080;
const PANEL_HEIGHT = 740;

async function openTab(tab: string, subtitle?: string): Promise<void> {
  const title = subtitle ? `AgentEDA-Flow — ${subtitle}` : "AgentEDA-Flow 硬件工程师全能助手";
  const targetTab = tab || "cockpit";
  try {
    if (typeof eda !== "undefined" && eda.sys_Storage?.setExtensionUserConfig) {
      await Promise.resolve(eda.sys_Storage.setExtensionUserConfig("aef_initial_tab", targetTab)).catch(() => undefined);
    }
  } catch {
    // Ignore storage failures in preview environments
  }
  try {
    if (typeof eda !== "undefined" && eda.sys_IFrame?.closeIFrame) {
      await Promise.resolve(eda.sys_IFrame.closeIFrame(PANEL_ID)).catch(() => undefined);
    }
  } catch {
    // Ignore when no previous iframe exists
  }
  if (typeof eda === "undefined" || !eda.sys_IFrame?.openIFrame) {
    return;
  }
  // EasyEDA Pro V4 `openIFrame` looks up exact archive member paths; query strings like `?tab=` fail lookup.
  await eda.sys_IFrame.openIFrame("/iframe/index.html", PANEL_WIDTH, PANEL_HEIGHT, PANEL_ID, {
    title,
    minimizeButton: true,
    maximizeButton: true,
  });
}

export function activate(): void {
  // Zero background traffic; all work runs lazily when the engineer opens a menu item.
}

export async function openCockpit(): Promise<void> {
  await openTab("cockpit", "整板 X-Ray 体检驾驶舱");
}

export async function openWorkbench(): Promise<void> {
  await openTab("cockpit", "整板 X-Ray 体检驾驶舱");
}

export async function openImpedance(): Promise<void> {
  await openTab("impedance", "叠层横截面仿真与规则一键灌入");
}

export async function openPreflight(): Promise<void> {
  await openTab("preflight", "嘉立创免费打样前检与 BOM 省费");
}

export async function openBomSaver(): Promise<void> {
  await openTab("preflight", "立创基础库 BOM 省费体检");
}

export async function openQuickAudit(): Promise<void> {
  await openTab("preflight", "PCB 工艺红线与收费微孔修复");
}

export async function openCraft(): Promise<void> {
  await openTab("craft", "缝合地孔 / 禁布区 / 丝印医生");
}

export async function openSchAudit(): Promise<void> {
  await openTab("schaudit", "原理图拼写防呆 & board_pins.h 导出");
}

export async function openReportLocator(): Promise<void> {
  await openTab("report", "签核报告 JSON 画布定位 & AI 上下文");
}

export async function openStudioBridge(): Promise<void> {
  await openTab("studio", "Studio AI 协驾（可选本地桥接）");
}

export async function about(): Promise<void> {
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
    "7. AI 协驾舱（可选）：仅显式配对本机 127.0.0.1 + X-AEF-Token 后内嵌对话、位号直飞与轻修联动",
  ].join("\n");
  if (typeof eda !== "undefined" && eda.sys_Dialog?.showInformationMessage) {
    eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow 伴生扩展");
  } else if (typeof eda !== "undefined" && eda.sys_ToastMessage?.showMessage) {
    eda.sys_ToastMessage.showMessage("AgentEDA-Flow Companion v4.0.0 (MIT) · @linxi27667");
  }
}
