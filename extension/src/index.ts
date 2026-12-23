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
  sys_Dialog?: {
    showInformationMessage?: (content: string, title?: string) => void;
  };
  sys_ToastMessage?: {
    showMessage?: (message: string, messageType?: string, timer?: number) => void;
  };
};

const PANEL_ID = "agent-eda-flow-companion-panel";
const PANEL_WIDTH = 980;
const PANEL_HEIGHT = 700;

async function openTab(tab: string, subtitle?: string): Promise<void> {
  const title = subtitle ? `AgentEDA-Flow — ${subtitle}` : "AgentEDA-Flow 硬件工程师全能助手";
  const htmlPath = `/iframe/index.html?tab=${encodeURIComponent(tab || "impedance")}`;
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
  await eda.sys_IFrame.openIFrame(htmlPath, PANEL_WIDTH, PANEL_HEIGHT, PANEL_ID, {
    title,
    minimizeButton: true,
    maximizeButton: true,
  });
}

export function activate(): void {
  // Zero background traffic; all work runs lazily when the engineer opens a menu item.
}

export async function openWorkbench(): Promise<void> {
  await openTab("impedance", "硬件工程师全能工作台");
}

export async function openImpedance(): Promise<void> {
  await openTab("impedance", "17套嘉立创叠层阻抗与规则一键灌入");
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
    "1. 17套嘉立创真实叠层阻抗/CPWG铺铜间隙联动 + 四梯队网络规则一键灌入",
    "2. 免费打样100x100前检、收费微孔修复、过孔墙孔壁距/反焊盘连槽体检与基础库BOM省费",
    "3. 尺规正交缝合地孔(含禁布区与内层电源窄颈护航)、晶振/电感L1禁铺框、丝印防压盘扶正与双面端子丝印放大对中",
    "4. 原理图单端悬空与网名拼写防呆(编辑距离纠错) + 一键导出 C11 board_pins.h",
    "5. 导入 AgentEDA-Flow 签核报告 JSON 画布飞检定位 & 一键复制 AI 诊断上下文",
    "6. Studio AI 协驾（可选）：仅显式开启后连接本机 127.0.0.1 + X-AEF-Token 双向联动",
  ].join("\n");
  if (typeof eda !== "undefined" && eda.sys_Dialog?.showInformationMessage) {
    eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow 伴生扩展");
  } else if (typeof eda !== "undefined" && eda.sys_ToastMessage?.showMessage) {
    eda.sys_ToastMessage.showMessage("AgentEDA-Flow Companion v4.0.0 (MIT) · @linxi27667");
  }
}
