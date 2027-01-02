# AgentEDA-Flow 硬件工具箱 & 引擎桥（EasyEDA Pro v4.0.1）

Author: **Jeason Liu** · GitHub: **@linxi27667**  
Repository: <https://github.com/linxi27667/agent-eda-flow> (MIT)

面向嘉立创 EDA 专业版的**零配置离线硬件工具箱**与可选 **AgentEDA-Flow 本机引擎桥**（默认右侧 `410px` 无遮罩停靠，不挡主操作区）。

> **开发与架构宪章**：本伴生插件严格遵循仓库根目录 [`docs/PLUGIN_AND_BASE_CHARTER.md`](../docs/PLUGIN_AND_BASE_CHARTER.md) 与 [`docs/AGENT_DRAWING.md`](../docs/AGENT_DRAWING.md)。插件定位为 Agent 的 **「精准可控的手 + 实时真实的眼」**——只提供读板事实、实时高亮/透视、立创真库加速、受控微修、`.epro2` 副本同步与事务撤回；**设计决策权归 Agent，严禁自动布局、自动布线与隐式重排**。

## 1. 纯离线零权限工具箱（默认首页，装完即用）

无需安装 Python、无需 API Key、零外网请求即可直接使用，每次画布修改自动记录到「历史回退」支持逐级撤回；在普通浏览器中单独打开 `iframe/index.html` 还会自动出现 **「试玩示例板」** 按钮供免安装体验：

- **画布选中件实时透视**：在原理图或 PCB 随手点选器件、焊盘或走线，顶部卡片自动显示位号、封装、基础库/扩展库省费标牌、引脚网络、载流估算与工程速评，支持一键高亮同网与图板跨探针定位。
- **一键体检 & 安全修板**：扫描 DRC、`<0.30mm` 收费微孔、倒置丝印、板框尺寸、细间距器件逃逸区拥堵与扩展库阻容省费空间，生成六维健康雷达图、**画布一键标红 / 清除标红**、可选**导入外部 JSON 报告定位**（兼容 CLI/MCP 拥堵、体检、签核与 ECO Diff 输出，无需配对 Studio）、安全批量修复与离线 HTML 报告导出。
- **22 套嘉立创真实叠层阻抗速算 & 一键写规则**：单源同步真实叠层参数，支持 `50Ω CPWG`、`90Ω USB`、`100Ω ETH` 实时横截面 SVG 与线宽微调，并一键灌入差分对、网络类与等长组。
- **工艺快捷助手**：沿板框生成避障 `12/20mil` 免费缝合地孔、晶振/电感 L1 禁铺区与排针语义丝印标脚。
- **原理图防呆、离线电源树速览 & `board_pins.h` 导出**：检测单端悬空网、相似网名误写、LED 无串联限流电阻、Type-C CC 引脚风险与退耦缺失，内联渲染离线电源树 SVG，一键复制/导出 C11 `board_pins.h`。
- **硬件实用速算器**：纯离线随手算 IPC-2152 载流温升、Buck/LDO 反馈与分压、以及 LED E24 标准限流电阻与最小封装。

## 2. 可选本机 Studio 引擎桥接 & 立创官方库反向 RPC 加速

仅在用户手动填写本机回环地址 `http://127.0.0.1:<port>` 与配对令牌 `X-AEF-Token` 后启用（拒绝一切非回环地址，未配对时零后台网络流量）：

- **立创官方库 1 秒直连反向 RPC 加速桥**：复用已登录全在线客户端的 `eda.lib_Device` / `getGeometry`，加速本机 AgentEDA Studio / MCP 查料与脚序获取（全程保持全在线模式）。
- **双向 `.epro2` 副本同步与深度体检**：一键拉取 Studio / 自主绘改副本工程并在嘉立创以新工程打开复核（不覆盖源工程），或导出当前板卡进入本机引擎执行 **SCH 19 门禁 + PCB P1–P26 + IPC-2152 深度体检**。
- **Agent 自主绘改边界（禁用自动布局与自动布线）**：新板与改板统一由 Agent 通过 `signal` 查跨网/支路、`draw-sch` 显式绘制紧凑中文 `carbon-a4` 原理图、`draw-pcb` 在新副本显式落笔并重开核对；严禁调用嘉立创原生自动布局/自动布线、外部自动布线器或历史旧版黑盒求解流水线（详见 [`docs/PLUGIN_AND_BASE_CHARTER.md`](../docs/PLUGIN_AND_BASE_CHARTER.md)）。

## 3. 安装与权限说明

- 在嘉立创 EDA 专业版顶部菜单打开「高级(A) → 扩展管理器(E) → 导入」，选择 `agent-eda-flow-companion-4.0.1.eext`。
- **菜单入口位置提示（EasyEDA Pro V4.1.128）**：默认勾选「在顶部菜单栏展示」时，插件入口位于顶部菜单栏 `帮助(H)` / `设置(I)` 右侧或最右 `⌄` 折叠箭头内；若习惯从 `高级(A)` 菜单下打开，可在「高级(A) → 扩展管理器(E) → 已安装 → 配置」中关闭「在顶部菜单栏展示」。
- 离线工具箱无需开启外部交互；如需连接本机 Studio（`127.0.0.1`）启用立创库反向 RPC 与 `.epro2` 同步，请在「已安装 → AgentEDA-Flow → 配置」勾选「允许外部交互」。
- **升级提示（EasyEDA Pro V4.1.128）**：覆盖导入 `.eext` 可能会重置扩展权限开关或本地配置，建议升级时先「卸载」旧版再重新「导入」。

## 4. 一键配置本机环境 & IDE MCP（可选）

仅在需要联动完整 47 工具 Python 引擎 / Studio 时执行（自动保留已有 MCP 配置）：

```powershell
# Windows (PowerShell)
pwsh -NoProfile -File scripts/setup.ps1 -Client all
# 可选：加 -StartStudio 自动拉起本机 Studio
```

```bash
# macOS / Linux
bash scripts/setup.sh --client all
```

插件设置弹窗内也提供 **「自动扫描本机（18432–18438）」** 与 **「一键配置本机环境 & IDE MCP」** 复制向导（支持 Antigravity / Cursor / Claude Code / Codex / WorkBuddy）。
