/**
 * AgentEDA-Flow Floating Cursor-Style AI Copilot for EasyEDA Pro (v4.0.0)
 * Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
 *
 * Opens a sleek 440x720 right-side floating Copilot sidebar without grey backdrop mask
 * so engineers watch live placement, fanout, routing & DRC checks right on the PCB canvas.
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
  const title = subtitle ? `AgentEDA-Flow — ${subtitle}` : "AgentEDA-Flow AI 硬件副驾";
  const targetTab = tab === "tools" ? "tools" : (tab === "history" ? "history" : "copilot");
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

export async function openCopilot(): Promise<void> {
  await openTab("copilot", "AI 副驾对话");
}

export async function openTools(): Promise<void> {
  await openTab("tools", "常用一键工具");
}

// Backward-compatible menu handler aliases
export async function openCockpit(): Promise<void> {
  await openTab("copilot", "AI 副驾对话");
}

export async function openWorkbench(): Promise<void> {
  await openTab("copilot", "AI 副驾对话");
}

export async function openStudioBridge(): Promise<void> {
  await openTab("copilot", "AI 副驾对话");
}

export async function openImpedance(): Promise<void> {
  await openTab("tools", "常用一键工具");
}

export async function openPreflight(): Promise<void> {
  await openTab("tools", "常用一键工具");
}

export async function openBomSaver(): Promise<void> {
  await openTab("tools", "常用一键工具");
}

export async function openQuickAudit(): Promise<void> {
  await openTab("tools", "常用一键工具");
}

export async function openCraft(): Promise<void> {
  await openTab("tools", "常用一键工具");
}

export async function openSchAudit(): Promise<void> {
  await openTab("tools", "常用一键工具");
}

export async function openReportLocator(): Promise<void> {
  await openTab("tools", "常用一键工具");
}

export async function about(): Promise<void> {
  const msg = [
    "AgentEDA-Flow AI 硬件副驾 v4.0.0 (MIT)",
    "Author: Jeason Liu · GitHub: @linxi27667",
    "GitHub: https://github.com/linxi27667/agent-eda-flow",
    "",
    "• AI 副驾对话（右侧悬浮，不挡画布）：直连 DeepSeek/通义/GLM/Kimi/OpenRouter，或经本机 Studio 代理免 CORS 调用华龙/私有站",
    "• 原生画布工具链：模块化布局、去耦/晶振贴脚、45°短线直连、QFP/BGA 自动扇出、原生自动布线、实时 DRC 闭环与一键撤回",
    "• 常用一键工具：一键体检&修收费孔/丝印、22套叠层阻抗速算写规则、缝合地孔/禁铺区/排针标脚、原理图防呆与 board_pins.h 导出",
  ].join("\n");
  if (typeof eda !== "undefined" && eda.sys_Dialog?.showInformationMessage) {
    eda.sys_Dialog.showInformationMessage(msg, "关于 AgentEDA-Flow AI 硬件副驾");
  } else if (typeof eda !== "undefined" && eda.sys_ToastMessage?.showMessage) {
    eda.sys_ToastMessage.showMessage("AgentEDA-Flow v4.0.0 (MIT) · @linxi27667");
  }
}
