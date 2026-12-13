# AgentEDA-Flow 硬件签核与阻抗助手（EasyEDA Pro 伴生扩展）

> 开源仓库：`https://github.com/linxi27667/agent-eda-flow` ｜ 在线交互展台：`https://linxi27667.github.io/agent-eda-flow/` ｜ 开源协议：MIT

本扩展是开源硬件工程平台 **AgentEDA-Flow (`v3.7.0`)** 面向嘉立创 EDA 专业版（桌面端与网页端）的**零外部权限轻量伴生插件**。无需安装 Python、无需开启“允许外部交互”权限、无需配置本地服务即可开箱使用；同时与 AgentEDA-Flow CLI / MCP 引擎形成「AI 自动设计签核 → 画布内点击飞检定位」的完整闭环。

## 核心功能

1. **17 套嘉立创真实叠层阻抗速查与 IPC-2152 载流计算器**
   - 覆盖嘉立创 2/4/6 层常见工艺叠层（`7628` / `3313` / `1080` / `2116`、`0.8–1.6mm` 及 `2oz` 重铜）；
   - 一键查看 `50Ω` CPWG 射频微带线、`50Ω` 表层微带线、`90Ω` USB 差分、`100Ω` 以太网/CAN/MIPI 差分推荐线宽（`mil` / `mm`）；
   - 内置 IPC-2152 走线载流、铜箔直流电阻与压降 $\Delta V$ 实时估算。
2. **立创基础库 BOM 省费体检（支持原理图与 PCB）**
   - 读取当前打开文档的全部器件，比对立创 SMT 基础库目录；
   - 自动识别可替换为免费基础库的阻容料号，估算可节省的换料费（约 ¥20/种）；
   - 点击任意器件位号，直接高亮选中并缩放定位到画布对应位置。
3. **PCB 工艺红线轻量快检**
   - 扫描当前 PCB 全部过孔与走线，快速揪出收费微孔（孔径 `< 0.30 mm` 或焊盘 `< 0.50 mm`）、超细线宽风险（`< 4.0 mil`）及异常参数；
   - 点击任意告警条目，直接定位高亮到画布对应图元。
4. **AgentEDA-Flow 签核报告 JSON 画布点击定位（Click-to-Locate）**
   - 拖入或选择由 `agent-eda review`、`agent-eda signoff`、`agent-eda pcb-audit`、`agent-eda tapeout-signoff` 或 `agent-eda sch-audit` 输出的本地 JSON 报告；
   - 纯前端本地解析（不上传任何工程数据），按严重程度展示全部 Error / Warning，点击任意问题立即在嘉立创 EDA 画布中选中并缩放定位对应位号。

## 安装与使用方法

1. 在嘉立创 EDA 专业版顶部菜单点击 **高级 → 扩展管理器**，从扩展广场搜索安装 `AgentEDA-Flow 硬件签核与阻抗助手`（或导入本地 `.eext` 安装包）；
2. 启用扩展并勾选「显示在顶部菜单」（**无需勾选“允许外部交互”**）；
3. 在首页、原理图或 PCB 编辑器顶部菜单点击 **AgentEDA-Flow**，选择需要的功能面板即可使用。

## 与 AgentEDA-Flow 主引擎联动

如需使用完整的 AI Agent 原理图构建、Carbon 分层布局、四层混合布线、四源光绘物理反向签核与 53 工具 MCP 服务，请访问主仓库：

```bash
git clone https://github.com/linxi27667/agent-eda-flow.git
cd agent-eda-flow
uv sync
uv run agent-eda mcp-install --client cursor
```

## 隐私与安全声明

- 本扩展 100% 本地离线运行，不收集、不上传任何工程文件、原理图、PCB 或个人信息；
- 不依赖任何外部 CDN 或第三方网络接口。
