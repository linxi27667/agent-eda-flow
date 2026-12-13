/**
 * AgentEDA-Flow Companion Extension Entry for EasyEDA Pro (v3.7.0)
 *
 * Thin, zero-external-permission companion bridge:
 *   - Standalone 17-stackup JLCPCB impedance & IPC-2152 calculator
 *   - Basic-library BOM cost-saving scanner (SCH / PCB)
 *   - Lightweight PCB DFM quick-audit (microvia fees, thin tracks, silkscreen)
 *   - Click-to-Locate viewer for AgentEDA-Flow JSON signoff reports
 */

declare const eda: any;

const PANEL_ID = 'agent-eda-flow-companion-panel';
const PANEL_WIDTH = 860;
const PANEL_HEIGHT = 640;

async function openTab(tab: string, subtitle?: string): Promise<void> {
  const title = subtitle
    ? `AgentEDA-Flow — ${subtitle}`
    : 'AgentEDA-Flow 硬件签核与阻抗助手';
  const htmlPath = `/iframe/index.html?tab=${encodeURIComponent(tab)}`;
  try {
    if (eda?.sys_IFrame?.closeIFrame) {
      await eda.sys_IFrame.closeIFrame(PANEL_ID).catch(() => undefined);
    }
  } catch {
    // Ignore if no previous panel instance exists
  }
  await eda.sys_IFrame.openIFrame(htmlPath, PANEL_WIDTH, PANEL_HEIGHT, PANEL_ID, {
    title,
    minimizeButton: true,
    maximizeButton: true,
  });
}

export function activate(_status?: 'onStartupFinished', _arg?: string): void {
  // Lazy activation via headerMenus; zero background polling or network calls.
}

export async function openWorkbench(): Promise<void> {
  await openTab('impedance', '硬件签核与阻抗工作台');
}

export async function openImpedance(): Promise<void> {
  await openTab('impedance', '17套嘉立创叠层阻抗速算');
}

export async function openBomSaver(): Promise<void> {
  await openTab('bom', '立创基础库 BOM 省费体检');
}

export async function openQuickAudit(): Promise<void> {
  await openTab('dfm', 'PCB 工艺红线快检');
}

export async function openReportLocator(): Promise<void> {
  await openTab('report', '签核报告 JSON 画布定位');
}

export async function about(): Promise<void> {
  const msg = [
    'AgentEDA-Flow Companion v3.7.0 (MIT)',
    '开源项目：https://github.com/linxi27667/agent-eda-flow',
    '在线展台：https://linxi27667.github.io/agent-eda-flow/',
    '',
    '功能亮点：',
    '1. 17套嘉立创真实叠层阻抗求解与 IPC-2152 载流压降速算',
    '2. 当前原理图/PCB 立创基础库 BOM 换料费体检与一键定位',
    '3. PCB 收费微孔 / 细线宽 / 工艺红线轻量快检',
    '4. 拖入 AgentEDA-Flow 签核报告 JSON，点击告警直飞画布高亮定位',
  ].join('\n');
  if (eda?.sys_Dialog?.showInformationMessage) {
    eda.sys_Dialog.showInformationMessage(msg, '关于 AgentEDA-Flow 伴生扩展');
  } else if (eda?.sys_ToastMessage?.showMessage) {
    eda.sys_ToastMessage.showMessage('AgentEDA-Flow Companion v3.7.0 (MIT)');
  }
}
