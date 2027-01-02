<div align="center">

# AgentEDA-Flow（`agent-eda-flow`）

**删掉 70,820 行黑盒自动布线，让 AI 用 19 把 CAD 尺子在嘉立创 EDA 专业版自主画出 6 层 254 器件 0-DRC 复杂板。**

[![Release v4.0.1](https://img.shields.io/badge/Release-v4.0.1_(Wave_8.0)-0E6B47.svg)](https://github.com/linxi27667/agent-eda-flow/releases/tag/v4.0.1)
[![Companion .eext](https://img.shields.io/badge/EasyEDA_Pro-.eext_v4.0.1_下载-0066FF.svg)](https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.1/agent-eda-flow-companion-4.0.1.eext)
[![Demo Video](https://img.shields.io/badge/B站_4K60_演示-BV1YB2YzEEdY-FB7299.svg)](https://www.bilibili.com/video/BV1YB2YzEEdY/)
[![Live Showcase](https://img.shields.io/badge/在线交互展台-GitHub_Pages-2563EB.svg)](https://linxi27667.github.io/agent-eda-flow/)
[![MCP Server](https://img.shields.io/badge/MCP-47_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)
[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/Tests-777_Passed-16A34A.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[**B 站 4K60 完整演示视频**](https://www.bilibili.com/video/BV1YB2YzEEdY/) · [**评委 3 分钟一键验收指南**](docs/JUDGES_GUIDE.md) · [**在线交互展台（多层走线 + 3D 滑块）**](https://linxi27667.github.io/agent-eda-flow/) · [**下载 `.eext v4.0.1` 伴生扩展**](https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.1/agent-eda-flow-companion-4.0.1.eext) · [**立项目标验收表**](ACCEPTANCE.md) · [**Agent Skill**](SKILL.md) · [**English**](README_EN.md)

参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（插件 / CLI / SDK / MCP）** ｜ 基线：**`v4.0.1` · `Wave 8.0`**

<br>

<a href="https://linxi27667.github.io/agent-eda-flow/">
  <img src="https://raw.githubusercontent.com/linxi27667/agent-eda-flow/media/hero_demo.webp" width="900" alt="AgentEDA-Flow v4.0.0 15秒实机高光演示：4块板2064器件 -> AI原理图与6层PCB布线 -> 0飞线/126项原生0-DRC -> 伴生插件94A -> WebGPU 3D实景">
</a>

<sub>15 秒真机精华：4 块实板 2,064 元件 → AI 双屏实机画原理图 & 6 层 PCB 布线 → TitanEdge-S31 V1 <b>0 条未布飞线 / 原生 DRC 126 项 0 违规</b> → 伴生插件 <b>94 A</b> → WebGPU 3D <b>243/243 100% 实模</b>（<a href="https://www.bilibili.com/video/BV1YB2YzEEdY/">观看 4K60 完整演示视频 BV1YB2YzEEdY</a> · <a href="https://linxi27667.github.io/agent-eda-flow/">进入交互展台放大细节</a>）</sub>

</div>

---

### 「真眼 · 真尺 · 铁闸」——为什么把 12 个自动求解器全删了？

黑盒自动布局/布线改不动、讲不清、过不了高速和安规。`AgentEDA-Flow`（`v4.0.1` · `Wave 8.0`）于 `v7.0` 物理移除全部 **12 个旧自动求解器（净减 `70,820` 行代码）**，工程读写 **零第三方运行依赖**（`pyproject.toml` `dependencies = []`，纯 Python 3.11+ `<0.5s` 直写嘉立创 V4 `.eprj3` / `.epro2`），把每颗器件坐标、每条拐弯和每颗过孔的决策权 100% 交还给工程师与 AI Agent（详见 [Agent 自主绘改短指南](docs/AGENT_DRAWING.md) · [`AGENTS.md`](AGENTS.md) · [`DESIGN.md`](DESIGN.md)）：

1. **真眼（实时感知 + WebGPU 3D 直连）**：`47` 个精简 stdio MCP 工具（OpenAI / Anthropic / Gemini Schema **`47/47/47`** 零违例）+ 嘉立创专业版伴生扩展 **`.eext v4.0.1`**（[`extension/`](extension/README.md)）+ **真机 WebGPU 4 视角 3D 实拍（`review_3d: VERIFIED`）**。
2. **真尺（19 模式确定性 CAD 制图尺子）**：原理图侧 `sch-compose` / `eda_sch_compose` 实现 0-Token 紧凑中文 `carbon-a4` 模块排布与声明式 `links`；PCB 侧 `pcb-ruler` / `eda_pcb_ruler` 提供 `place_array`、`place_relative`、`via_pockets`、`qfn_escape`、`diff_pair`、`diff_bundle`、`bga_fanout`、`corridor`、`bus_river`、`power_fanout`、`via_fence`、`prune_redundant`、`gloss`、`bundle_inspect` 及 Wave 7.8 新增 `rounded45_pair`、`round_tune`、`check_channels`、`near_fanout`、`return_stitch`。
3. **铁闸（四重硬门禁 + 三态裁决不造假）**：原理图 `G_SCH1..19` → PCB `P1..P26`（`--strict-3d` 100% 3D 标准化 + 独立 `STRING` `S4` + 白框防粘连 + 双面可焊性/高件焊接阴影 + 1:1 原生 `11.8 mil` 清障对齐）→ RS-274X/Excellon 实铜矢量 LVS 与回流走廊（需可选 `geometry` 依赖）→ 嘉立创专业版原生 `sch-drc` / `pcb-drc` 重铺铜验收。所有检查统一输出 **`PASS / FAIL / UNMEASURED`（退出码 `0 / 1 / 2`）** 与输入哈希证据链，离线通过绝不自动授予投板放行权限（详规见 [W0–W1](docs/W01_VERIFICATION.md) · [W2 实铜 LVS](docs/W02_ARTWORK_LVS.md) · [W3 原生制造包](docs/W03_NATIVE_VERIFICATION.md) · [W4 SPICE](docs/W04_SPICE_VERIFICATION.md) · [W5 候选对照](docs/W05_CANDIDATE_OPTIMIZER.md) · [W6 模块契约](docs/W06_MODULE_CONTRACTS.md)）。

> **Wave 7.7/7.8 实拍直击（`TitanEdge-S31-4G-NFC 6L` · 254 解析件 · 243/243 100% 真实 3D · 原生 126 项 0-DRC · 伴生插件 94 A）**
>
> <img src="docs/assets/showcase_v78/titanedge_before_after_3d.jpg" width="820" alt="TitanEdge 3D Standardization Before vs After">
>
> <img src="docs/assets/showcase_v78/titanedge_native_0drc.jpg" width="404" alt="TitanEdge Native 0-DRC"> <img src="docs/assets/showcase_v78/titanedge_plugin_94a.jpg" width="404" alt="TitanEdge Companion Plugin 94 A">

---

## 一、30 秒零门槛上手（按需选一条路径）

### 路径 A：免 Python · 10 秒体验伴生扩展（推荐硬件工程师）
1. 直接下载 Release 成品：[**`agent-eda-flow-companion-4.0.1.eext`**](https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.1/agent-eda-flow-companion-4.0.1.eext)（`288 KB`，默认纯离线、零外网权限即用；已修复 DRC 分组树误计与 132 条常用基础库三态核验）。
2. 在嘉立创 EDA 专业版点击 **`高级(A) → 扩展管理器(E) → 导入`** 选择 `.eext`，右侧停靠即用（选件透视 + 高亮同网 + 一键体检标红 + 22 套叠层阻抗 + 离线电源树 & `board_pins.h`）。
3. **甚至不用装客户端**：直接用浏览器打开仓内 [`extension/iframe/index.html`](extension/iframe/index.html)，点击 **「试玩示例板」** 即可体验全部 5 大离线工作台。

### 路径 B：1 行命令给你的 AI 装上 Skill 与 47 MCP（推荐 AI 玩家 / 开发者）
```bash
# 1. 给 Claude Code / Cursor / Codex / Antigravity 装上本仓硬件工程 Skill（含 16 篇 EMC/原理图实战手册）
npx skills add linxi27667/agent-eda-flow
```
```powershell
# 2. Windows 一键安装依赖（优先 uv，自动回退 pip）+ 体检 + 挂载 47 MCP
irm https://raw.githubusercontent.com/linxi27667/agent-eda-flow/main/scripts/setup.ps1 | iex
```
```bash
# 2. macOS / Linux 一键安装依赖 + 体检 + 挂载 47 MCP
curl -fsSL https://raw.githubusercontent.com/linxi27667/agent-eda-flow/main/scripts/setup.sh | bash
```
> 本地克隆后也可使用 30 秒接入向导（严守 `47` MCP 冻结，自动检测 Python / `.venv` / `uv` / `node` / 嘉立创端口）：
> - `uv run agent-eda init-mcp --client all` — 零写入预览 5 大客户端（`claude | cursor | codex | antigravity | windsurf`）JSON/TOML 配置；
> - `uv run agent-eda init-mcp --client cursor --apply` — 原子合并目标配置并自动生成 `.bak` 备份（保留全部既有 MCP 服务；亦可用 `scripts/setup.ps1 -Client cursor` / `scripts/setup.sh --client claude`）。

### 路径 C：完整 CLI · 2 秒跑通 4 套开源 `.eprj3` 工程 + 10 秒打样省钱体检（推荐评委 & 源码复现）
```bash
git clone https://github.com/linxi27667/agent-eda-flow.git && cd agent-eda-flow
uv sync --extra dev                                                              # 或：pip install -e ".[dev]"
uv run python scripts/run_competition_cases.py --out-dir out/competition_demo    # 2 秒验完 4 套开源工程
uv run agent-eda tapeout-signoff --path examples/case1-555-typec-breath-led/board_eprj3 --benchmark-mutations

# 10 秒对比嘉立创免费打样券红线 + SMT 基础库换料省费（输出零 CDN HTML 报告）
uv run agent-eda fab-cost --path examples/case2-4layer-mcu-emc-audit/faulty_board --html out/case2_faulty_cost.html
uv run agent-eda fab-cost --path examples/case2-4layer-mcu-emc-audit/fixed_board  --html out/case2_fixed_cost.html

# Wave 8.0 热拔插可选能力总线 & 可选电路仿真（默认按需开关，不膨胀 47 MCP）
uv run agent-eda plugin list                                                      # 查看 5 大内置 + 外部热插拔模块状态
uv run agent-eda plugin enable sim                                                # 按需开启可选 SPICE 仿真模块（或 disable 关闭）
uv run agent-eda sim examples/case1-555-typec-breath-led/board_eprj3 --html out/sim.html  # 自动抽子电路 + 真 ngspice 波形 SVG 报告
uv run agent-eda plugin scaffold my-check --target-dir .agent-eda/plugins         # 1 秒生成自定义热插拔模块 + 单测，即写即跑
```
运行后终端末行输出 `"all_cases_verified": true`；`fab-cost` 实测可将 `faulty_board`（`FAIL`：2 处 4L 信号盘中孔 + `0.203mm` 小孔 + 4 种扩展料换基础库，5 片整单 `¥355~¥644 → 优化 ¥80~¥110`）与 `fixed_board`（**`PASS · 4L 免费券 5片 ¥0`**）一目了然对比呈现。热拔插总线与可选仿真架构详见 [**Wave 8.0 热拔插模块与可选仿真指南**](docs/HOTPLUG_PLUGINS.md)；完整评委验收命令与预期断言见 [**评委 3 分钟一键验收指南**](docs/JUDGES_GUIDE.md)。

### 收藏即用：直接复制发给 AI 的 2 段实战提示词

> **场景 1 · 新板开局规划与自主画板**（发给已挂载 `agent-eda-flow` Skill / MCP 的 AI）
> ```text
> 请使用 agent-eda-flow 为我设计一块【6层 / JLC06161H-3313 / 板框 70×50mm】的【ESP32-S3 + USB-C + RS485 + 24V转3.3V Buck】控制板：
> 1. 先跑 roadmap、impedance 和 lcsc-pins / SYS_LIB 冻结真实料号、叠层线宽与三张总账（热耗散/电平域/TVS残压），严禁编造引脚；
> 2. 用 sch-compose 绘制紧凑中文 carbon-a4 原理图（同框直连、跨框语义标签零穿墙），过 ERC 0/0 与 sch-audit --strict-opc --strict-visual --strict-craftsmanship 后等我确认；
> 3. 确认后再按「70% 布局 / 30% 布线」与两阶段丝印流程，调用 19 模式 pcb-ruler + draw-pcb 分步推进，输出每轮实测指标，严禁调用任何自动布线求解器。
> ```

> **场景 2 · 投板前硬核复核与打样/BOM 省费体检**（对任意已有 `.eprj3` / `.epro2` 工程）
> ```text
> 请使用 agent-eda-flow 对我当前工程（路径：<你的工程目录>）做一次零放水的投板前硬核体检：
> 1. 依次运行 review、fab-cost、bom-optimize、pi-audit、pcb-audit --strict-3d 与 tapeout-signoff；
> 2. 按三态裁决（PASS / FAIL / UNMEASURED）列出所有硬错精确坐标、嘉立创免费打样券红线（尺寸/盘中孔/最小钻孔）、3D 模型缺失率、扩展库换基础库可省换料费（¥）与独立丝印/双面可焊性隐患；
> 3. 未测项明确标 UNMEASURED，严禁编造 DRC 结论，最后给出按风险与省费收益排序的最小返修补丁清单。
> ```

---

## 二、五块真实量产验证板图文画廊（真机 WebGPU 3D & 原生 2D 红铜）

> 全部实图源自嘉立创 EDA 专业版 `V4.1.128` 真机实拍，等比压缩至 `<= 350 KB` 并剥离 EXIF（位于 [`docs/assets/showcase_v78/`](docs/assets/showcase_v78/) 与 [`docs/assets/showcase_v761/`](docs/assets/showcase_v761/)，支持在 [在线交互展台](https://linxi27667.github.io/agent-eda-flow/) 逐层检查走线与 3D 对比）。

| 板卡与核心参数 | 真机 3D 斜视 | 真机 3D 顶视 / 底视 | 原生 2D 红铜 |
| :--- | :---: | :---: | :---: |
| **`TitanEdge-S31-4G-NFC 6L`**<br>`86×58mm R3.0` · `254` 解析件（**`243/243 = 100%` 真实 3D**）· `JLC06161H-3313`<br>`ESP32-S31` + `EG800AK` 4G/GNSS + `PN532` NFC + `LAN8720A` 百兆网口 + 三路大功率 Buck + `3×` 光学 Mark<br>`189/189 (100%)` · 伴生插件 **`94 A`** · 原生 **`pcb_drc=0`（126 项）** · `S4=0` · `solder=0E/0W` · `shadow=0` · **6L 实铜 LVS `PASS`（1,093 孔）** | <img src="docs/assets/showcase_v78/titanedge_3d_iso.jpg" width="240" alt="TitanEdge 3D Iso"> | <img src="docs/assets/showcase_v78/titanedge_3d_top.jpg" width="210" alt="TitanEdge 3D Top"><br><img src="docs/assets/showcase_v78/titanedge_3d_bottom.jpg" width="210" alt="TitanEdge 3D Bottom"> | <img src="docs/assets/showcase_v78/titanedge_2d.jpg" width="220" alt="TitanEdge 2D Copper"> |
| **`CoreH7-SDRAM-RF 6L`**<br>`72×50mm` · `116` 件 · `JLC06161H-3313`<br>`STM32H743IIT6` + 背面 32MB TSOP-54 SDRAM + `W25Q128` + `SX1262` LoRa 50Ω SMA + 双 CAN-FD + 40P RGB565<br>原生 `sch_drc=0/0` · **`pcb_drc=0`** · `5/5` 铜皮 `0` 死铜 · `solder=0E/0W` · `shadow=0` · **6L 实铜 LVS `PASS`** · 3 段双屏实机录屏 | <img src="docs/assets/showcase_v761/coreh7_3d_iso.jpg" width="240" alt="CoreH7 3D Iso"> | <img src="docs/assets/showcase_v761/coreh7_3d_top.jpg" width="210" alt="CoreH7 3D Top"><br><img src="docs/assets/showcase_v761/coreh7_3d_bottom.jpg" width="210" alt="CoreH7 3D Bottom"> | <img src="docs/assets/showcase_v761/coreh7_2d.png" width="220" alt="CoreH7 2D Copper"> |
| **`ESP32-P4+C6 Media 6L v3`**<br>`76×52mm` · `225` 件 / `8` 页<br>`171/171 (100%)` · `11` 对高速差分（`P18=0E/0W`, `78.3%`）· `7/7` 护栏满铺铜 `0` 死铜 / `0` 碎铜 · `300` GND 孔<br>原生 `sch_drc=0/0/0` · **`pcb_drc=0`** · `solder=0E/0W` · `shadow=0` · **6L 实铜 LVS `PASS (full)`** · `Gerber 770.9 KB` | <img src="docs/assets/showcase_v761/esp32p4_3d_iso.jpg" width="240" alt="ESP32-P4 3D Iso"> | <img src="docs/assets/showcase_v761/esp32p4_3d_top.jpg" width="210" alt="ESP32-P4 3D Top"><br><img src="docs/assets/showcase_v761/esp32p4_3d_bottom.jpg" width="210" alt="ESP32-P4 3D Bottom"> | <img src="docs/assets/showcase_v761/esp32p4_2d.png" width="220" alt="ESP32-P4 2D Copper"> |
| **`PocketEdge-S3-Mini v2 candis`**<br>`40×30mm R2.2` · `88` 件（含 **`57×0201`**）<br>2.4GHz 陶瓷天线 + IPEX `±135°` Y 型切换 · 6L 全净空 `28` 孔围栏 · Candis 纯净红铜（`GND=null`）<br>原生 `sch_drc=0/0/0` · **`pcb_drc=0`** · `5/5` 铜皮 `0` 死铜 · `P21=0E/2W` · `solder=0E/0W` · `shadow=0` · **6L 实铜 LVS `0` 错** | <img src="docs/assets/showcase_v761/pocketedge_3d_iso.jpg" width="240" alt="PocketEdge 3D Iso"> | <img src="docs/assets/showcase_v761/pocketedge_3d_top.jpg" width="210" alt="PocketEdge 3D Top"><br><img src="docs/assets/showcase_v761/pocketedge_3d_bottom.jpg" width="210" alt="PocketEdge 3D Bottom"> | <img src="docs/assets/showcase_v761/pocketedge_2d.png" width="220" alt="PocketEdge 2D Copper"> |
| **`MiniPSU-PD65 4L`**<br>`68×46mm` · `99` 件 · `JLC04161H-7628`<br>65W USB-C PD + 双同步 Buck `TPS54560`/`MP2451` + `11` 块实心 `FILL` 功率铜块 + Amass XT30<br>`P21=0E/0W` · `solder=0E/0W` · `shadow=0` · `pcb-audit 0E/5W` · `8/8` 铜皮 `0` 死铜 · **4L 实铜 LVS `PASS`** · 3D `VERIFIED` | <img src="docs/assets/showcase_v761/minipsu_3d_iso.jpg" width="240" alt="MiniPSU 3D Iso"> | <img src="docs/assets/showcase_v761/minipsu_3d_top.jpg" width="210" alt="MiniPSU 3D Top"><br><img src="docs/assets/showcase_v761/minipsu_3d_bottom.jpg" width="210" alt="MiniPSU 3D Bottom"> | <img src="docs/assets/showcase_v761/minipsu_2d.png" width="220" alt="MiniPSU 2D Copper"> |

> **Wave 7.6 护栏外层 GND 满铺铜实图（`ESP32-P4+C6 Media 6L`）**：`18 mil` 高速差分护栏 + `20 mil` 晶振护栏 + 全 6 层 RF 净空与 `RJ45` 隔离。
>
> <img src="docs/assets/showcase_v761/esp32p4_guarded_pour.jpg" width="760" alt="ESP32-P4+C6 L1 Guarded Outer GND Pour">

### 全量板卡诚实边界表（含基线与进行中 12L 压测）

| 板卡 / 复杂度 | 规模 | 实测核心指标 | 诚实边界 |
| :--- | :---: | :--- | :--- |
| **`TitanEdge-S31-4G-NFC 6L`** | `6L` · `254` 解析件 | `189/189 (100%)`、`243/243` 真实 3D、伴生插件 `94 A`、原生 `pcb_drc=0`（126 项）、`S4=0`、`3×` Mark、`solder=0E/0W`、6L 实铜 LVS `PASS`（1,093 孔） | 沿用 v1 两处自动网名 `$1N79`/`$1N80`（Buck SW，P26 warn 不影响 LVS）；背面 `L4` 6 组独立丝印设 `mirror:false` 保 3D 正读；待打样上电 |
| **`CoreH7-SDRAM-RF 6L`** | `6L` · `116` 件 | 原生 `sch_drc=0/0`、`pcb_drc=0`、`5/5` 铜皮、`solder=0E/0W`、`shadow=0`、6L 实铜 LVS `PASS` | `P18` 留 1 条分立 RX 警告（USB `86.4%` PASS）；`P20` 余 6 处 EPAD `off_45` / 2 `staircase` / 5 `detour`；待 VNA 与回板实测 |
| **`ESP32-P4+C6 Media 6L v3`** | `6L` · `225` 件 | `171/171 (100%)`、`11/11` 差分 `P18=0E/0W`、`7/7` 护栏满铺铜 `0` 死铜、原生双零 + 6L 实铜 LVS `PASS (full)` | 完整生产包（`Gerber.zip 770.9 KB`）已导出；待打样回板验证 |
| **`PocketEdge-S3-Mini v2 candis`** | `6L` · `88` 件 | `57×0201`、`±135°` RF Y 型切换、原生双零 + `5/5` 铜皮、`solder=0E/0W`、`shadow=0`、6L 实铜 LVS `0` 错 | 离线 `eprj3` 提示 38 个未标 `NC` 悬空脚与 `FILL_VBUS_PROT_IN_L1` 说明 |
| **`MiniPSU-PD65 4L`** | `4L` · `99` 件 | `11` 块实心 `FILL`、`P21=0E/0W`、`solder=0E/0W`、`shadow=0`、4L 实铜 LVS `PASS`、3D `VERIFIED` | `cp4_verify.json` 报告 4 条 `layerId:12` M3 cutout 重复 `Hole` 提示（`GKO`/3D 核实四角各 1 孔）；上游 `sch/s5` 余 19 脚未标 `NC` |
| **`EdgeGate-S3-4L`**（基线板） | `4L` · `96` 件 | 原生 `sch_drc 0/0/0` + `pcb_drc 0` + `12/12` 铜皮；USB/RS485/CAN `skew=0.00 mil`；`98.4 MASTER` | 端到端闭环基线板 |
| **`泰山派 4M RK3588 12L`**（极限压测） | `12L` · `1,497` 件 / `47` 页 | 满板原理图 `s13_modular_verified`（`6,032` 脚，`0` 错 `0` 悬空，`G_SCH18` `282→0`、`G_SCH19` 绕环 `18→0`）；阶段 3A **`683/1,010`** 网；阶段 3B **`688/1,010`** 网（`-372` 领口孔、`16/16` 铜皮、`ARTWORK_SHORT=0`、`67/67` 差分全绿） | **进行中，未宣称整板完结投板**：纯 `14/8 mil` 通孔体系下仍余 `327`（3A）/ `322`（3B）网分阶段推进中 |

---

## 三、深度演进、源码地图与全量工具明细（按需展开）

<details>
<summary><b>展开查看：Wave 7.5 → 7.9 核心技术跃升 & Candis 纯净红铜规范</b></summary>

<br>

| 里程碑 | 核心能力跃升 | 实证与回归结果 |
| :--- | :--- | :--- |
| **`Wave 7.5`** (`8518b9c`) | **三层包络与边缘防悬空**：焊盘 + 白框 + 装配/本体三层包络根治 `P21` / `D013` 实体撞车；圆角板框边缘连接器 `P22` / `D014` 防悬空；2D 审查图红框标错；翻底面自动 `mirror=True`；`D004 fpVias` 识别；`P23–P25` 工艺/布局健康画像；原生 `net_attrs` 分色。 | 根除 2D 框不撞但 3D 实体撞壳/悬空盲区。 |
| **`Wave 7.5.1`** (`a29ff7b`) | **真机 WebGPU 3D 与 9 标杆校准**：4 视角真机 WebGPU 3D 截图（`mil` 视距 + 自动裁边 `review_3d: VERIFIED`）；OBB SAT / 空心连接器腔体豁免 / `L11` 闭合与 `P17`/`P22` 对齐 **9 块开源标杆板**（主标杆 `立创·Candis-ESP32S31`）；新增工匠原语 `via_tented`（`-1000`）/`fills`/`silk_texts`/`hide_designators` 与 `place_relative`。 | 3D 视角稳定可读，复杂连接器腔体零误报。 |
| **`Wave 7.6`** (`58d0394`) | **跨板尺子、护栏铺铜与止损铁律**：`via_pockets` / `prune_redundant` / `qfn_escape` + P4 阻焊坝守卫；`outer_layer_gnd_pour: "guarded"` 护栏外层 GND 铺铜（`PROHIBIT ["COPPER","POUR"]` 退让高速差分 `18 mil` / 晶振 `20 mil`，`keep_island: false`）；修复 `eprj3` `L010`/`L008`/`D010`；确立**连续 3 轮 `<1%` 平台期止损铁律**。 | `ESP32-P4+C6` 满铺铜达成 `0` 死铜 / `0` 碎铜 / `0` 孤岛。 |
| **`Wave 7.6.1`** (`bb43ad1`) | **双面可焊性硬门禁与高件焊接阴影**：双面逐焊盘 OBB **`solderability_pad_clearance`**（跨面 `L12` TH ↔ 背面 SMD `<6.0 mil` 硬错，豁免 ±135° RF Y 型共享焊盘）与 **`tall_connector_solder_shadow`**（`<8.0 mil` 告警）。 | **9/9 开源标杆板对比 `58d0394` 全部 `delta = +0` 零回归**（`sp=0E`, `sh=0`）。 |
| **`Wave 7.7`** (`48623eb`) | **100% 器件 3D 标准化、`P26`、独立 `STRING` 丝印硬门禁、白框防粘连与两阶段丝印/纯净红铜规范**：① `passive-3d.js` 绑定 13 套开源标杆板实证官方 3D 模型（`0201–1206` R/C 与 `L0201/L0402/L0603`），`--live` 优先走 `SYS_LIB` 水化阻容感；② 新增 **`P26_PART_STANDARDIZATION_AND_3D`**（`--strict-3d` 硬拦缺失 3D、BOM 封装碎片化与 `$1N*`/`$2N*` 匿名电源/开关网）；③ 升级 `S4`（`P21` + `signoff_engine`）将全部 `layer_id in {3,4}` 独立功能 `STRING` 纳入压盘/压孔/压框/互撞检查（豁免板外图例与 `JLCJLC*`）；④ `P21` 补齐白框 `silk_bbox` 贴死/微交叠分级告警；⑤ 固化**两阶段丝印流程（Stage A→B→C）**与 **`Candis` 纯净红铜双色高亮规范**。 | 5 块满 3D 标杆板全部 **`100.0%` 命中**；真机 `V4.1.128` WebGPU 实拍验证 **`0402/0603/0805` `8/8` 真实 3D 实体（零空焊盘）**；`eprj3 153/153 + 90/90`。 |
| **`Wave 7.8`** | **洁净室吸收官方开源 `easyeda-enhanced-pcb-skill` / `easyeda-enhanced-schematic-skill` 精华（零黑盒 · 47 MCP 冻结 · `pcb-ruler` 14→19 模式）**：① **`hs_diff_geometry.py`**：同心圆弧 45° 拐角与差分对（共享圆心）、真圆顶相切圆弧绕线（禁平顶）+ 并行通道联合调长、有序路径双向局部窗口采样（`via_stagger`/`station_delta`）、同组同层/Type-C `A6-B6` 桥接检查、`<90°` 锐角切线审计；② **`fanout_channel_gate.py`**：解析圆弧/椭圆盘精确铜距、1:1 离线镜像原生 `ClearanceError`（`11.8 mil` 板边 + `PROHIBIT` 重叠 + `Track↔Via`）、非累加连续净宽尺子、贴盘避障扇出门禁、`<=26 mil` 回流地孔优选；③ **`corridor_power_audit.py`**：RS-274X 实铜参考层投影回流走廊（接 `tapeout_signoff`）、IPC-2221 支路电流/IR 压降预算、四线开尔文防劫持审查；④ **`sch_links_guard.py`**：`sch-compose/v1` 声明式 `links` 引脚支路扩展 + 滤波顺序/Type-C 双 CC/USB `VBUS` 浪涌/晶振负载拓扑防呆（接 `sch-audit`）。 | `ruff 0`、`MCP=47`、新增 4 模块 AST 零黑盒、`+66` 新单测与集成测全绿，全量 `pytest` 零失败。 |
| **`Wave 7.9`** | **嘉立创打样省钱红线体检、30 秒 5 客户端零门槛接入与便携分发**：① **`fab_cost_audit.py`（`agent-eda fab-cost`）**：核查 2L/4L/6L 免费打样券红线（尺寸/盘中孔/最小钻孔/盲埋孔/异形加价）、SMT 扩展库 1:1 换基础库省费与单/双面贴片成本，导出零 CDN 瑞士工程风 HTML 体检单；② **`mcp_quickstart.py`（`agent-eda init-mcp`）**：环境体检 + Claude Code / Cursor / Codex / Antigravity / Windsurf 5 客户端 JSON/TOML 预览与 `.bak` 原子合并；③ **`SKILL.md` / `docs/JUDGES_GUIDE.md` / `packaging/`**：`npx skills add` 标准化 Skill、3 分钟评委剧本与 PyInstaller 便携打包方案（严守 47 MCP 冻结）。 | `case2 faulty_board FAIL ¥355~644→¥80~110` vs `fixed_board PASS 5片¥0`；`MCP=47/47/47` 严格冻结；Pages 展台新增交互接入器与实测对比卡，零 CDN 门禁 0 违规。 |

**`Candis-ESP32S31` 纯净红铜双色高亮标准**：顶层铺地与功率 `FILL` 铜皮默认保持原生红铜（`specialColor = null`），全板仅给高速差分（`#00FF00`）与 `50Ω` RF 走线（`#FFFF00`）双色高亮。

</details>

<details>
<summary><b>展开查看：核心绘改入口与 6 阶段源码编码地图（<code>docs/AGENT_PATH_MAP.md</code>）</b></summary>

<br>

完整路径图见 [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md)，历史演进与宪章见 [`docs/PLUGIN_AND_BASE_CHARTER.md`](docs/PLUGIN_AND_BASE_CHARTER.md)。

| 目标 | CLI / MCP 入口 | 核心源码（`src/agent_eda_flow/`） |
| :--- | :--- | :--- |
| 追引脚、跨网串联与支路 | `signal --path INPUT --pin REF.PIN`（`eda_signal`） | `signal_trace.py` |
| 0-Token 原理图模块化排布 | `sch-compose --spec SPEC --out NEW`（`eda_sch_compose`） | `sch_ruler.py`、`sch_links_guard.py` |
| 探原理图脚尖，显式落笔 | `draw-sch --design design.json --geometry` / `--out NEW`（`eda_draw_sch`） | `manual_design.py` |
| 显式 19 模式 PCB 制图尺子 | `pcb-ruler --spec SPEC`（`eda_pcb_ruler`） | `pcb_ruler.py`、`pcb_ruler_render.py`、`hs_diff_geometry.py`、`fanout_channel_gate.py` |
| 显式移动、走线、过孔、铺铜、板槽、丝印与分色 | `draw-pcb --path SRC --patch actions.json --out NEW`（`eda_draw_pcb`） | `manual_design.py`、`pcb_writer.py` |

| 所属阶段 | 源码路径（`src/agent_eda_flow/`） | 负责什么 |
| :--- | :--- | :--- |
| **总入口与路线图** | `cli.py`、`mcp_server.py`（`47` 现役工具）、`mcp_installer.py` | CLI/MCP 分发、多宿主原子安装、工作区建档发布与阶段导航 |
| **Phase 0 · 查脚与叠层** | `env_paths.py`、`spec_gate.py`、`parts_catalog.py`、`eda_client_bridge.py`、`si_pi_engine.py` | 五表冻结、真引脚/自动补水（禁用客户端自动布线）、`22` 套嘉立创叠层阻抗 |
| **Phase 1 · 先画原理图** | `sch_ruler.py`、`sch_links_guard.py`、`sch_builder.py`、`carbon_decomposer.py`、`carbon_topologies.py`、`sch_topology_layout.py`、`sch_engine.py`、`power_graph.py`、`blocks.py`、`mcu_pinmux_validator.py`、`audit.py`、`physics_solver.py`、`spice_gen.py`、`spice_verify.py`、`module_contracts.py`、`live_sch_sdk.py`、`lib_builder.py` | 0-Token `sch-compose`、声明式 `links`、自适应 A4/A3 Carbon 原理图、零漂移 ECO、24 积木、PinMux 自愈、$g_{m,\text{crit}}$/LDO 物理检查、受控 `ngspice`（W4）、四类模块契约（W6）、`G_SCH1..19` |
| **Phase 2–4 · Agent 自主 PCB 落笔与度量化** | `manual_design.py`、`signal_trace.py`、`pcb_ruler.py`、`pcb_ruler_render.py`、`hs_diff_geometry.py`、`fanout_channel_gate.py`、`board_plan.py`、`pcb_macros.py`、`pcb_metrics.py`、`board_views.py`、`pcb_inspector.py`、`workflow_compiler.py` | 显式坐标/走线/过孔/护栏外层铺铜/实心 `FILL`/禁布/板槽/丝印/底面镜像与分色、写后重开回读、19 模式制图尺子、只读几何/差分/健康画像 |
| **Phase 5 · 审计与签核** | `verdict.py`、`evidence.py`、`gerber_ir.py`、`drill_ir.py`、`copper_geometry.py`、`artwork_lvs.py`、`corridor_power_audit.py`、`native_batch.py`、`plane_verification.py`、`review_runner.py`、`quality_gate.py`、`pcb_audit.py`、`signoff_engine.py`、`tapeout_signoff.py`、`native_board.py`、`lens.py`、`ibom.py`、`diff_engine.py`、`handoff.py` | 三态裁决与证据链（W1）、实铜矢量 LVS（W2）与回流走廊、原生制造包（W3）、缝合地孔、`P1..P26`（`--strict-3d`）+ 独立 `STRING` `S4` + 白框防粘连 + `solderability` + `shadow`、原生 `pcb-drc` + 4 视角 3D `VERIFIED`、ECO Diff 与 C11 固件交接 |
| **专业版伴生扩展（`.eext`）** | [`extension/`](extension/README.md)、[`scripts/build_extension.py`](scripts/build_extension.py) | `v4.0.0` 离线硬件工具箱与可选本地 Studio/MCP 反向 RPC 加速桥 |
| **底层 V4 数据读写** | `eprj3_parser.py`、`pcb_writer.py`、`eprj3_bridge.py`、`bom_optimizer.py` | 零依赖解析与事务写回 `.eprj3` / `.epro2` |

</details>

<details>
<summary><b>展开查看：4 套可运行开源 <code>.eprj3</code> 测试案例与 Case 2 埋坑对照明细</b></summary>

<br>

全部案例位于 `examples/`，均为 100% 开源原创 `.eprj3` 工程，可直接用嘉立创 EDA 专业版打开编辑。

- **案例 1 · Type-C 5V / 锂电 555 呼吸灯板**（[`examples/case1-555-typec-breath-led/board_eprj3`](examples/case1-555-typec-breath-led/board_eprj3)）：`stackup_50ohm_cpwg_mil = 13.26`、`signal_start_net = "PWM_OUT"`、`added_pours = 1`、`passed = true`，产出 `case1_pcb_audit.svg` 与零 CDN `case1_ibom.html`。
- **案例 2 · 四层 MCU 通信控制板**（[`faulty_board`](examples/case2-4layer-mcu-emc-audit/faulty_board) / [`fixed_board`](examples/case2-4layer-mcu-emc-audit/fixed_board)）：

| 审计维度 | `faulty_board`（埋坑版实测） | `fixed_board`（修复版实测） |
| :--- | :--- | :--- |
| **综合签核 `passed`** | `false`（精准拦截） | `false`（诚实拦截剩余 `5` 处 `S4_SILK_OVER_PAD`） |
| **反向物理 `ADC` 分压** | `1` Error：`MCU_ADC0 = 12.0V` 烧毁 IO | **`0` Error**：`2.182V <= 3.35V` |
| **立创 SMT 基础库省费** | 提示可省换料费 **`¥80.0`** | **`¥0.0`** |
| **免费打样券与 5 片整单（`fab-cost`）** | **`FAIL`**（2 处 4L 信号盘中孔 + `0.203mm` 小孔 + 4 种扩展料换基础库省 `¥60`，整单 `¥355~¥644 → 优化 ¥80~¥110`） | **`PASS`（4L 免费券 5 片 `¥0`）**（`0` 信号盘中孔、`0.307mm` 过孔、基础库 `6` 种，整单 `¥120~¥179`） |
| **PCB 红圈审计** | **`8` Error + `6` Warning** | **`0` Error** |
| **IPC-2152 电源完整性** | **`1` Warning**：`VDD24V` `8.0mil` 咽喉 | **`0` Warning** |
| **官方 `eprj3` 4 门禁** | `false` | **`true`** |

- **案例 3 · 开源 STM32F407 工业 IO 模块**：导出 `3` 元件局部 RC 滤波 `.cir` 网表；检出新增 `R3`（`120Ω`）、`C1`（`100nF -> 1uF`）与 `5` 条新增铜皮；导出 `STM32F407ZET6` `board_pins.h` 并过 `gcc -std=c11 -Werror`。
- **案例 4 · 开源四层工业 IoT 射频/安规板**：`before_signoff` 拦下 `9` 项硬伤；`ground-stitch` 补齐 `60` 颗免费地孔并显式修正丝印后 **`after_passed = true`（`0 Error / 0 Warning`）**。

</details>

<details>
<summary><b>展开查看：47 现役 MCP 工具能力分类总览与多模型实测</b></summary>

<br>

| 核心引擎 / 命令 | 所属阶段与解决的硬件工程痛点 |
| :--- | :--- |
| **`roadmap` / `detect` / `init` / `impedance`** | `Phase 0` 进度分流、`22` 套嘉立创真实叠层电磁阻抗求解（对齐 Si9000 `±0.2 mil`）+ `IPC-2152` 电源压降审计 `pi-audit` |
| **`parts` / `lcsc-pins` / `sch-build` / `sch-patch`** | 立创基础库与官方 `SYS_LIB` 真实物理引脚、自适应 A4/A3 Carbon 原理图构建与零漂移增量 ECO |
| **`sch-compose` / `sch-audit` / `sch-panel` / `sch-annotate`** | 0-Token 模块化排布 + **`G_SCH1..19`**（空白框/穿虚线框/交叉绕环）+ 右侧图外红框 PCB 建议面板与教材级标注 |
| **`signal` / `draw-sch` / `draw-pcb` / `pcb-ruler`** | 自主画板主链路 + **19 模式确定性 PCB 制图尺子** + 护栏外层铺铜与工匠原语 |
| **`pinmux-check` / `pin-swap` / `workflow-check`** | 手册真值表 PinMux 自愈、`EXTI`/AF 等价类安全换脚与 11 阶防呆状态机 |
| **`review` / `audit` / `physics` / `bom-optimize` / `fab-cost` / `pcb-audit`** | 轨压传播与耐压验算、四类模块契约（W6）、**嘉立创免费打样券红线 + SMT 基础库换料省费 + 零 CDN HTML 报告**、**`P1..P26`（`--strict-3d`）+ 独立 `STRING` `S4` + 白框防粘连 + 双面可焊性** |
| **`signoff` / `ground-stitch` / `lens` / `tapeout-signoff`** | 六重签核、缝合地孔、局部显微接触表、**RS-274X/Excellon 实铜矢量 LVS（W2）+ 24 变异体基准 + 三态裁决（`0/1/2`）** |
| **`client-verify` / `client-project` / `client-open`** | 原生 `sch-drc` / `pcb-drc`、重铺铜回存、**4 视角 WebGPU 3D `VERIFIED`**、`--export-fab` 导出真 Gerber/BOM/CPL |
| **`spice` / `diff` / `ibom` / `handoff`** | 受控 `ngspice` 验收（W4）、红绿 PR Diff + `ECO.md`、零 CDN `ibom.html`、`BOARD_PINS_SPEC_SHA256` C11 契约 |
| **`mcp` / `init-mcp` / `mcp-install`**（`47` 工具 JSON-RPC stdio 冻结） | 环境体检 + Claude Code / Cursor / Codex / Antigravity / Windsurf / WorkBuddy 30 秒预览与 `.bak` 原子合并 |

- **现行 `Wave 7.8` 契约**：`validate-schemas`（OpenAI / Anthropic / Gemini **`47/47/47`** 零违例），`deterministic-mcp`（**`6/6 PASS`**），**9/9 开源标杆板校准**（5 块满 3D 板 `100.0%`、白框防粘连 `+0` 新增 `ERROR`）。
- **历史 `v1.9.0` 真实 API 基线**：保留 5 家旗舰模型原始 JSON 证据，详见 [evals/RESULTS.md](evals/RESULTS.md)。

</details>

---

## 四、伴生扩展、开源硬件手册、CI 门禁与坦诚边界

- **嘉立创 EDA 专业版伴生扩展（`.eext v4.0.1`）**：完整说明见 [`extension/README.md`](extension/README.md)，本地构建：`uv run python scripts/build_extension.py`（输出 `extension/dist/agent-eda-flow-companion-4.0.1.eext`）。
- **开源硬件工程与四层板 EMC 实战宝典（16 篇手册 + Agent Skill）**：仓根标准化 Skill 见 [`SKILL.md`](SKILL.md)，完整中文红线与 16 篇手册见 [`skills/agent-eda-flow/SKILL.md`](skills/agent-eda-flow/SKILL.md)（`SCH-00..07` + `PCB-01..06` + [布局布线工作流](skills/agent-eda-flow/references/pcb-design-workflow.md) + [官方资料索引](skills/agent-eda-flow/references/pcb-design-sources.md)）。
- **双平台质量门禁（[`.github/workflows/ci.yml`](.github/workflows/ci.yml) · Ubuntu + Windows）**：
  - `uv run ruff check src tests evals scripts packaging/pyinstaller_entry.py`：**`All checks passed!`**
  - `uv run pytest -q`：**`777 passed, 2 skipped, 0 failed`**（`779` 总用例；双平台 CI 含 Ubuntu + Windows）
  - `(cd vendor/easyeda-eprj3 && npm test)`：`smoke.js` **`153/153`** · `dfm.js` **`90/90`**（[`vendor/easyeda-eprj3`](vendor/easyeda-eprj3)）
  - `validate-schemas`：**`47/47/47`** · `deterministic-mcp`：**`6/6 PASS`** · `AGENTS.md`：`7,444 B`（`<= 8,192 B`）

### 现有限制（坦诚边界）
1. **刻意不做一键黑盒自动布线**：复杂多层板需工程师或 Agent 配合 `sch-compose` / `pcb-ruler` 分步决策与审图，并遵守连续 3 轮 `<1%` 平台期止损铁律。
2. **真机与纯离线分工**：实时 `SYS_LIB` 真引脚内省、重铺铜、WebGPU 3D/2D 截图与原生 `sch-drc` / `pcb-drc` 需本机安装嘉立创 EDA 专业版（`lceda-pro`）；纯离线环境可完整使用 `.eprj3` 读写、`G_SCH` / `P` 审计、SPICE、Diff 与 `board_pins.h` 交接。
3. **可选几何依赖**：RS-274X/Excellon 实铜矢量 LVS 需可选 `geometry`（Shapely）依赖；未安装时诚实返回 `UNMEASURED`（退出码 `2`）。
4. **12 层泰山派 RK3588 压测进展**：47 页原理图已满板零错，12L PCB 阶段 3B `688/1,010`，纯通孔体系剩余 `322` 网分阶段推进中，**尚未宣称整板完结投板**。

---

`#嘉立创EDA AI生态热身赛`
