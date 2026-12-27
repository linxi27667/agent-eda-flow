/**
 * AgentEDA-Flow Offline Hardware Toolkit & Engine Bridge for EasyEDA Pro (v4.0.0)
 * Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
 *
 * Defaults to zero-config, zero-network offline hardware tools (DRC/DFM audit, stackup impedance,
 * stitching vias, keepouts, header silkscreen, schematic check & board_pins.h export).
 * Optionally pairs with local AgentEDA Studio (127.0.0.1 + X-AEF-Token) for live JLC library
 * reverse-RPC acceleration and bidirectional .epro2 sync.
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
        minimizeStyle?: "collapsed" | "constricted";
        grayscaleMask?: boolean;
        x?: number;
        y?: number;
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
const PANEL_WIDTH = 410;
const PANEL_HEIGHT = 740;

async function openTab(tab: string, subtitle?: string): Promise<void> {
  const title = subtitle ? `AgentEDA-Flow — ${subtitle}` : "AgentEDA-Flow 硬件工具箱与引擎桥";
  const targetTab = tab === "copilot" ? "copilot" : (tab === "history" ? "history" : "tools");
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

  let dynHeight = PANEL_HEIGHT;
  const opts: {
    title: string;
    minimizeButton: boolean;
    maximizeButton: boolean;
    minimizeStyle: "collapsed";
    grayscaleMask: boolean;
    x?: number;
    y?: number;
  } = {
    title,
    minimizeButton: true,
    maximizeButton: true,
    minimizeStyle: "collapsed",
    grayscaleMask: false,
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
  } catch {
    // Ignore viewport query failures
  }

  // EasyEDA Pro V4 `openIFrame` looks up exact archive member paths; query strings like `?tab=` fail lookup.
  await eda.sys_IFrame.openIFrame("/iframe/index.html", PANEL_WIDTH, dynHeight, PANEL_ID, opts);
}

export function activate(): void {
  // Zero background traffic; runs lazily when the engineer opens a menu item.
}

export async function openTools(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openCopilot(): Promise<void> {
  await openTab("copilot", "引擎桥接与立创库加速");
}

// Backward-compatible menu handler aliases
export async function openCockpit(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openWorkbench(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openStudioBridge(): Promise<void> {
  await openTab("copilot", "引擎桥接与立创库加速");
}

export async function openImpedance(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openPreflight(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openBomSaver(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openQuickAudit(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openCraft(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openSchAudit(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function openReportLocator(): Promise<void> {
  await openTab("tools", "离线体检与快捷工具");
}

export async function about(): Promise<void> {
  const msg = [
    "AgentEDA-Flow 硬件工具箱与引擎桥 v4.0.0 (MIT)",
    "Author: Jeason Liu · GitHub: @linxi27667",
    "GitHub: https://github.com/linxi27667/agent-eda-flow",
    "",
    "• 纯离线零权限硬件工具箱（默认即用，无需 Python/API Key）：画布选中件透视、一键体检标红与微孔/丝印安全修复、22 套叠层阻抗写规则、避障地孔/禁铺区/排针标脚、原理图防呆与 board_pins.h 导出，支持全操作回退。",
    "• 可选本机引擎桥接（仅回环 127.0.0.1 + X-AEF-Token）：立创官方库 1 秒直连反向 RPC 加速桥、双向 .epro2 副本同步与 P1–P18 深度体检；配合 signal / draw-sch / draw-pcb 自主绘改（严禁自动布局、自动布线与盲猜手绘）。",
  ].join("\n");
  if (typeof eda !== "undefined" && eda.sys_Dialog?.showInformationMessage) {
    eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow 硬件工具箱与引擎桥");
  } else if (typeof eda !== "undefined" && eda.sys_ToastMessage?.showMessage) {
    eda.sys_ToastMessage.showMessage("AgentEDA-Flow v4.0.0 (MIT) · @linxi27667");
  }
}
