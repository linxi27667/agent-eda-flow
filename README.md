# AgentEDA-Flow（`agent-eda-flow`）

**画板从 [Agent 自主绘改](docs/AGENT_DRAWING.md) 开始。** 先查真实引脚与工程事实，再由 Agent 通过确定性制图尺子与显式坐标完成原理图、PCB、铺铜、过孔与丝印，最后用离线审计、双面可焊性硬门禁、实铜 LVS、真机 WebGPU 3D 与嘉立创 EDA 专业版原生 DRC 闭环验真。

> **先看检查范围与三态裁决**：所有检查入口统一输出 `PASS / FAIL / UNMEASURED`（退出码 `0 / 1 / 2`）与输入哈希证据链。`tapeout-signoff --require-full-fab` 缺证据或未装可选 `geometry`（Shapely）后端返回 `2`，发现硬错误返回 `1`。离线通过和 SPICE 文件生成均**不自动授予投板放行权限**。详见 [W0–W1 基线](docs/W01_VERIFICATION.md) · [W2 实铜 LVS](docs/W02_ARTWORK_LVS.md) · [W3 原生制造包](docs/W03_NATIVE_VERIFICATION.md) · [W4 有指标 SPICE](docs/W04_SPICE_VERIFICATION.md) · [W5 候选对照](docs/W05_CANDIDATE_OPTIMIZER.md) · [W6 模块契约](docs/W06_MODULE_CONTRACTS.md)。

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（CLI / SDK / MCP）** ｜ 协议：**MIT 开源**
> **在线交互展台**：[linxi27667.github.io/agent-eda-flow](https://linxi27667.github.io/agent-eda-flow/) ｜ 英文文档见 [README_EN.md](README_EN.md) ｜ 立项目标逐项验收见 [ACCEPTANCE.md](ACCEPTANCE.md) ｜ 多模型兼容实测台账见 [evals/RESULTS.md](evals/RESULTS.md)

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-47_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)
[![Milestone](https://img.shields.io/badge/Milestone-Wave_7.8-0E6B47.svg)](#一wave-75--78-六大关键跃升)

> **所有 AI Agent 进仓先读**：[`AGENTS.md`](AGENTS.md) ｜ **设计契约**：[`DESIGN.md`](DESIGN.md) ｜ **全链路路径图与源码编码地图**：[`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md) ｜ **或直接调用 `uv run agent-eda roadmap` / MCP `eda_get_roadmap`**

**面向 AI Agent 与嘉立创 EDA 专业版（`.eprj3` / `.epro2`）的零黑盒自主画板底座、物理验证 MCP 平台与伴生扩展（协议基线 `v2.0.0` · 当前里程碑 **`Wave 7.8`** · `47` 现役 MCP 工具 + `.eext v4.0.0` 伴生扩展）：**

- **去黑盒架构（「真眼 · 真尺 · 铁闸」）**：已于 `v7.0` 物理移除全部 **12 个废弃自动布局/布线/寻优求解器**（净减 **`70,820`** 行旧代码，历史 `auto-layout` / `pcb-place` / `pcb-route` 调用固定返回退出码 `2` 并引导切回自主路径）。决策权 100% 归工程师与 Agent：
  1. **真眼（感知与真机 WebGPU 3D 直连）**：`47` 个精简 stdio MCP 工具（OpenAI / Anthropic / Gemini Schema **`47/47/47`** 零违例）+ 嘉立创专业版伴生扩展 **`v4.0.0`**（[`extension/`](extension/README.md)）+ **Wave 7.5.1 真机 WebGPU 4 视角 3D 截图（`mil` 视距 + 自动裁边 `review_3d: VERIFIED`）**。
  2. **真尺（零黑盒 19 模式确定性 CAD 制图尺子）**：原理图侧 `sch-compose` / `eda_sch_compose` 实现 0-Token 紧凑 Bento 子框排布、跨框语义标签解耦与 Wave 7.8 声明式 `links` 引脚挂接；PCB 侧 `pcb-ruler` / `eda_pcb_ruler` 提供 `place_array`、`place_relative`、`via_pockets`、`qfn_escape`、`diff_pair`、`diff_bundle`、`bga_fanout`、`corridor`、`bus_river`、`power_fanout`、`via_fence`、`prune_redundant`、`gloss`、`bundle_inspect` 及 Wave 7.8 新增 `rounded45_pair`、`round_tune`、`check_channels`、`near_fanout`、`return_stitch`。
  3. **铁闸（四重硬门禁与原生真机验收）**：原理图 `G_SCH1..19`（含 `G_SCH17` 空白框、`G_SCH18` 穿虚线框、`G_SCH19` 交叉/绕环）→ PCB **`P1..P26`**（含三层包络/白框防粘连与独立 `STRING` `S4` 碰撞 `P21`、圆角边缘连接器 `P22`、工艺健康画像 `P23–P25`、**100% 3D 标准化/BOM 碎片化/匿名电源网 `P26 --strict-3d`** 与双面可焊性 + 高件焊接阴影）→ RS-274X/Excellon 实铜矢量 LVS（需可选 `geometry` 依赖）→ 嘉立创 EDA 专业版原生 `sch-drc` / `pcb-drc` 重铺铜核验。
- **工程读写零外部运行时依赖**：`pyproject.toml` `dependencies = []`，纯 Python 3.11+ 直接读写 V4 `.eprj3` 与 `.epro2`（`<0.5s`）；`lceda-pro` 桌面 CLI 仅用于 `SYS_LIB` 真引脚内省、原件同步、重铺铜、3D/2D 高清截图、`sch-drc`/`pcb-drc` 与 Gerber/BOM/CPL 导出，严禁调用客户端自动布局/自动布线。
- **双模式知识自适应**：已挂载 [`skills/agent-eda-flow/`](skills/agent-eda-flow/SKILL.md)（16 篇硬件实战手册）时按知识库 + 项目规则画；无知识库时仅凭仓内文档与 `lcsc-pins` 真引脚查表即可独立作业。

---

## 一、Wave 7.5 → 7.8 六大关键跃升

| 里程碑 | 核心能力跃升 | 实证与回归结果 |
| :--- | :--- | :--- |
| **`Wave 7.5`** (`8518b9c`) | **三层包络与边缘防悬空**：焊盘 + 白框 + 装配/本体三层包络根治 `P21` / `D013` 实体撞车；圆角板框边缘连接器 `P22` / `D014` 防悬空；2D 审查图红框标错；翻底面自动 `mirror=True`；`D004 fpVias` 识别；`P23–P25` 工艺/布局健康画像；原生 `net_attrs` 分色。 | 根除 2D 框不撞但 3D 实体撞壳/悬空盲区。 |
| **`Wave 7.5.1`** (`a29ff7b`) | **真机 WebGPU 3D 与 9 标杆校准**：4 视角真机 WebGPU 3D 截图（`mil` 视距 + 自动裁边 `review_3d: VERIFIED`）；OBB SAT / 空心连接器腔体豁免 / `L11` 闭合与 `P17`/`P22` 对齐 **9 块开源标杆板**（主标杆 `立创·Candis-ESP32S31`）；新增工匠原语 `via_tented`（`-1000`）/`fills`/`silk_texts`/`hide_designators` 与 `place_relative`。 | 3D 视角稳定可读，复杂连接器腔体零误报。 |
| **`Wave 7.6`** (`58d0394`) | **跨板尺子、护栏铺铜与止损铁律**：`via_pockets` / `prune_redundant` / `qfn_escape` + P4 阻焊坝守卫；`outer_layer_gnd_pour: "guarded"` 护栏外层 GND 铺铜（`PROHIBIT ["COPPER","POUR"]` 退让高速差分 `18 mil` / 晶振 `20 mil`，`keep_island: false`）；修复 `eprj3` `L010`/`L008`/`D010`；确立**连续 3 轮 `<1%` 平台期止损铁律**。 | `ESP32-P4+C6` 满铺铜达成 `0` 死铜 / `0` 碎铜 / `0` 孤岛。 |
| **`Wave 7.6.1`** (`bb43ad1`) | **双面可焊性硬门禁与高件焊接阴影**：双面逐焊盘 OBB **`solderability_pad_clearance`**（跨面 `L12` TH ↔ 背面 SMD `<6.0 mil` 硬错，豁免 ±135° RF Y 型共享焊盘）与 **`tall_connector_solder_shadow`**（`<8.0 mil` 告警）。 | **9/9 开源标杆板对比 `58d0394` 全部 `delta = +0` 零回归**（`sp=0E`, `sh=0`）。 |
| **`Wave 7.7`** (`48623eb`) | **100% 器件 3D 标准化、`P26`、独立 `STRING` 丝印硬门禁、白框防粘连与两阶段丝印/纯净红铜规范**：① `passive-3d.js` 绑定 13 套开源标杆板实证官方 3D 模型（`0201–1206` R/C 与 `L0201/L0402/L0603`），`--live` 优先走 `SYS_LIB` 水化阻容感；② 新增 **`P26_PART_STANDARDIZATION_AND_3D`**（`--strict-3d` 硬拦缺失 3D、BOM 封装碎片化与 `$1N*`/`$2N*` 匿名电源/开关网）；③ 升级 `S4`（`P21` + `signoff_engine`）将全部 `layer_id in {3,4}` 独立功能 `STRING` 纳入压盘/压孔/压框/互撞检查（豁免板外图例与 `JLCJLC*`）；④ `P21` 补齐白框 `silk_bbox` 贴死/微交叠分级告警；⑤ 固化**两阶段丝印流程（Stage A→B→C）**与 **`Candis` 纯净红铜双色高亮规范**。 | 5 块满 3D 标杆板全部 **`100.0%` 命中**；真机 `V4.1.128` WebGPU 实拍验证 **`0402/0603/0805` `8/8` 真实 3D 实体（零空焊盘）**；`eprj3 153/153 + 90/90`。 |
| **`Wave 7.8`** | **洁净室吸收官方开源 `easyeda-enhanced-pcb-skill` / `easyeda-enhanced-schematic-skill` 精华（零黑盒 · 47 MCP 冻结 · `pcb-ruler` 14→19 模式）**：① **`hs_diff_geometry.py`**：同心圆弧 45° 拐角与差分对（共享圆心）、真圆顶相切圆弧绕线（禁平顶）+ 并行通道联合调长、有序路径双向局部窗口采样（`via_stagger`/`station_delta`）、同组同层/Type-C `A6-B6` 桥接检查、`<90°` 锐角切线审计；② **`fanout_channel_gate.py`**：解析圆弧/椭圆盘精确铜距、1:1 离线镜像原生 `ClearanceError`（`11.8 mil` 板边 + `PROHIBIT` 重叠 + `Track↔Via`）、非累加连续净宽尺子、贴盘避障扇出门禁、`<=26 mil` 回流地孔优选；③ **`corridor_power_audit.py`**：RS-274X 实铜参考层投影回流走廊（接 `tapeout_signoff`）、IPC-2221 支路电流/IR 压降预算、四线开尔文防劫持审查；④ **`sch_links_guard.py`**：`sch-compose/v1` 声明式 `links` 引脚支路扩展 + 滤波顺序/Type-C 双 CC/USB `VBUS` 浪涌/晶振负载拓扑防呆（接 `sch-audit`）。 | `ruff 0`、`MCP=47`、新增 4 模块 AST 零黑盒、`+66` 新单测与集成测全绿，全量 `pytest` 零失败。 |

### `Candis-ESP32S31` 纯净红铜双色高亮标准（Wave 7.7）

摒弃大块黄/青/橙补丁，顶层铺地与功率 `FILL` 铜皮默认保持原生红铜（`specialColor = null`），全板仅给高速差分与 `50Ω` RF 走线双色高亮：

| 网络类别 | `specialColor` | 用途说明 |
| :--- | :---: | :--- |
| **`GND` 与功率 `FILL` 铜皮** | **`null`** | 保持外层红/蓝原生铜皮，避免黄/青/橙色补丁淹没层次 |
| 高速差分对 | `#00FF00` | USB / MIPI / ETH 等高速差分走线 |
| `50Ω` RF 走线 | `#FFFF00` | 天线馈线与 π 匹配射频走线 |

---

## 二、Wave 7.8 五块真实量产验证板图文画廊（+ 基线与极限压测诚实边界）

> 全部实图源自嘉立创 EDA 专业版 `V4.1.128` 真机 3D WebGPU、2D 红铜与插件/DRC 实拍，已等比缩放压缩至单图 `<= 350 KB` 并剥离全部 EXIF 元数据（位于 [`docs/assets/showcase_v761/`](docs/assets/showcase_v761/) 与 [`docs/assets/showcase_v78/`](docs/assets/showcase_v78/)，交互放大体验见 [在线展台](https://linxi27667.github.io/agent-eda-flow/)）。

| 板卡与核心参数 | 真机 3D 斜视 | 真机 3D 顶视 / 底视 | 原生 2D 红铜 |
| :--- | :---: | :---: | :---: |
| **`TitanEdge-S31-4G-NFC 6L`**<br>`86×58mm R3.0` · `254` 解析件（**`243/243 = 100%` 真实 3D**）· `JLC06161H-3313`<br>`ESP32-S31` + `EG800AK` 4G/GNSS + `PN532` NFC + `LAN8720A` 百兆网口 + 三路大功率 Buck + `3×` 光学 Mark<br>`189/189 (100%)` · 伴生插件 **`94 A`** · 原生 **`pcb_drc=0`（126 项）** · `S4=0` · `solder=0E/0W` · `shadow=0` · **6L 实铜 LVS `PASS`（1,093 孔）** | <img src="docs/assets/showcase_v78/titanedge_3d_iso.jpg" width="240" alt="TitanEdge 3D Iso"> | <img src="docs/assets/showcase_v78/titanedge_3d_top.jpg" width="210" alt="TitanEdge 3D Top"><br><img src="docs/assets/showcase_v78/titanedge_3d_bottom.jpg" width="210" alt="TitanEdge 3D Bottom"> | <img src="docs/assets/showcase_v78/titanedge_2d.jpg" width="220" alt="TitanEdge 2D Copper"> |
| **`CoreH7-SDRAM-RF 6L`**<br>`72×50mm` · `116` 件 · `JLC06161H-3313`<br>`STM32H743IIT6` + 背面 32MB TSOP-54 SDRAM + `W25Q128` + `SX1262` LoRa 50Ω SMA + 双 CAN-FD + 40P RGB565<br>原生 `sch_drc=0/0` · **`pcb_drc=0`** · `5/5` 铜皮 `0` 死铜 · `solder=0E/0W` · `shadow=0` · **6L 实铜 LVS `PASS`** · 3 段 `2560×1600` 双屏实机录屏 | <img src="docs/assets/showcase_v761/coreh7_3d_iso.jpg" width="240" alt="CoreH7 3D Iso"> | <img src="docs/assets/showcase_v761/coreh7_3d_top.jpg" width="210" alt="CoreH7 3D Top"><br><img src="docs/assets/showcase_v761/coreh7_3d_bottom.jpg" width="210" alt="CoreH7 3D Bottom"> | <img src="docs/assets/showcase_v761/coreh7_2d.png" width="220" alt="CoreH7 2D Copper"> |
| **`ESP32-P4+C6 Media 6L v3`**<br>`76×52mm` · `225` 件 / `8` 页<br>`171/171 (100%)` · `11` 对高速差分（`P18=0E/0W`, `78.3%`）· `7/7` 护栏满铺铜 `0` 死铜 / `0` 碎铜 · `300` GND 孔<br>原生 `sch_drc=0/0/0` · **`pcb_drc=0`** · `solder=0E/0W` · `shadow=0` · **6L 实铜 LVS `PASS (full)`** · `Gerber 770.9 KB` | <img src="docs/assets/showcase_v761/esp32p4_3d_iso.jpg" width="240" alt="ESP32-P4 3D Iso"> | <img src="docs/assets/showcase_v761/esp32p4_3d_top.jpg" width="210" alt="ESP32-P4 3D Top"><br><img src="docs/assets/showcase_v761/esp32p4_3d_bottom.jpg" width="210" alt="ESP32-P4 3D Bottom"> | <img src="docs/assets/showcase_v761/esp32p4_2d.png" width="220" alt="ESP32-P4 2D Copper"> |
| **`PocketEdge-S3-Mini v2 candis`**<br>`40×30mm R2.2` · `88` 件（含 **`57×0201`**）<br>2.4GHz 陶瓷天线 + IPEX `±135°` Y 型切换 · 6L 全净空 `28` 孔围栏 · Candis 4 色（`GND=null`, 16 关键网）<br>原生 `sch_drc=0/0/0` · **`pcb_drc=0`** · `5/5` 铜皮 `0` 死铜 · `P21=0E/2W` · `solder=0E/0W` · `shadow=0` · **6L 实铜 LVS `0` 错** | <img src="docs/assets/showcase_v761/pocketedge_3d_iso.jpg" width="240" alt="PocketEdge 3D Iso"> | <img src="docs/assets/showcase_v761/pocketedge_3d_top.jpg" width="210" alt="PocketEdge 3D Top"><br><img src="docs/assets/showcase_v761/pocketedge_3d_bottom.jpg" width="210" alt="PocketEdge 3D Bottom"> | <img src="docs/assets/showcase_v761/pocketedge_2d.png" width="220" alt="PocketEdge 2D Copper"> |
| **`MiniPSU-PD65 4L`**<br>`68×46mm` · `99` 件 · `JLC04161H-7628`<br>65W USB-C PD + 双同步 Buck `TPS54560`/`MP2451` + `11` 块实心 `FILL` 功率铜块 + Amass XT30<br>`P21=0E/0W` · `solder=0E/0W` · `shadow=0` · `pcb-audit 0E/5W` · `8/8` 铜皮 `0` 死铜 · **4L 实铜 LVS `PASS`** · 3D `VERIFIED` | <img src="docs/assets/showcase_v761/minipsu_3d_iso.jpg" width="240" alt="MiniPSU 3D Iso"> | <img src="docs/assets/showcase_v761/minipsu_3d_top.jpg" width="210" alt="MiniPSU 3D Top"><br><img src="docs/assets/showcase_v761/minipsu_3d_bottom.jpg" width="210" alt="MiniPSU 3D Bottom"> | <img src="docs/assets/showcase_v761/minipsu_2d.png" width="220" alt="MiniPSU 2D Copper"> |

> **Wave 7.7 3D 标准化前后对比 & EasyEDA Pro V4.1.128 实机 `0-DRC` / 伴生插件 `94 A` 实拍（`TitanEdge-S31-4G-NFC v1`）**
>
> <img src="docs/assets/showcase_v78/titanedge_before_after_3d.jpg" width="760" alt="TitanEdge 3D Standardization Before vs After">
>
> <img src="docs/assets/showcase_v78/titanedge_native_0drc.jpg" width="372" alt="TitanEdge Native 0-DRC"> <img src="docs/assets/showcase_v78/titanedge_plugin_94a.jpg" width="372" alt="TitanEdge Companion Plugin 94 A">

> **Wave 7.6 护栏外层 GND 满铺铜实图（`ESP32-P4+C6 Media 6L V2`）**：`18 mil` 高速差分护栏 + `20 mil` 晶振护栏 + `ESP32-C6` 全 6 层 RF 净空与 `RJ45` 隔离。
>
> <img src="docs/assets/showcase_v761/esp32p4_guarded_pour.jpg" width="760" alt="ESP32-P4+C6 L1 Guarded Outer GND Pour">

### 全量板卡诚实边界表（含基线与进行中压测）

| 板卡 / 复杂度 | 规模 | 实测核心指标 | 诚实边界 |
| :--- | :---: | :--- | :--- |
| **`TitanEdge-S31-4G-NFC 6L`** | `6L` · `254` 解析件 | `189/189 (100%)`、`243/243` 真实 3D、伴生插件 `94 A`、原生 `pcb_drc=0`（126 项）、`S4=0`、`3×` Mark、`solder=0E/0W`、6L 实铜 LVS `PASS`（1,093 孔） | 沿用 v1 两处自动网名 `$1N79`/`$1N80`（Buck SW，P26 warn 不影响 LVS）；背面 `L4` 6 组独立丝印设 `mirror:false` 保证 3D 正读；待打样上电 |
| **`CoreH7-SDRAM-RF 6L`** | `6L` · `116` 件 | 原生 `sch_drc=0/0`、`pcb_drc=0`、`5/5` 铜皮、`solder=0E/0W`、`shadow=0`、6L 实铜 LVS `PASS` | `P18` 留 1 条分立 RX 警告（USB `86.4%` PASS）；`P20` 余 6 处 EPAD `off_45` / 2 `staircase` / 5 `detour`；待 VNA 与回板实测 |
| **`ESP32-P4+C6 Media 6L v3`** | `6L` · `225` 件 | `171/171 (100%)`、`11/11` 差分 `P18=0E/0W`、`7/7` 护栏满铺铜 `0` 死铜、原生双零 + 6L 实铜 LVS `PASS (full)` | 完整生产包（`Gerber.zip 770.9 KB`）已导出；待打样回板验证 |
| **`PocketEdge-S3-Mini v2 candis`** | `6L` · `88` 件 | `57×0201`、`±135°` RF Y 型切换、原生双零 + `5/5` 铜皮、`solder=0E/0W`、`shadow=0`、6L 实铜 LVS `0` 错 | 离线 `eprj3` 提示 38 个未标 `NC` 悬空脚与 `FILL_VBUS_PROT_IN_L1` 说明 |
| **`MiniPSU-PD65 4L`** | `4L` · `99` 件 | `11` 块实心 `FILL`、`P21=0E/0W`、`solder=0E/0W`、`shadow=0`、4L 实铜 LVS `PASS`、3D `VERIFIED` | `cp4_verify.json` 报告 4 条 `layerId:12` M3 cutout 重复 `Hole` 提示（`GKO`/3D 核实四角各 1 孔）；上游 `sch/s5` 余 19 脚未显式标 `NC` |
| **`EdgeGate-S3-4L`**（基线板） | `4L` · `96` 件 | 原生 `sch_drc 0/0/0` + `pcb_drc 0` + `12/12` 铜皮；USB/RS485/CAN `skew=0.00 mil`；`98.4 MASTER` | 端到端闭环基线板 |
| **`泰山派 4M RK3588 12L`**（极限压测） | `12L` · `1,497` 件 / `47` 页 | 满板原理图 `s13_modular_verified`（`6,032` 脚，`0` 错 `0` 悬空，`G_SCH18` `282→0`、`G_SCH19` 绕环 `18→0`）；阶段 3A **`683/1,010`** 网、`14/14` 铜皮、`Clearance=0`、`67/67` 差分 `P18` 全绿；阶段 3B **`688/1,010`** 网（`-372` 领口孔、`16/16` 铜皮、`ARTWORK_SHORT=0`） | **进行中，未宣称整板完结投板**：纯 `14/8 mil` 通孔体系下仍余 `327`（3A）/ `322`（3B）网分阶段推进中 |

### 核心绘改入口与 6 阶段源码地图

| 目标 | CLI / MCP 入口 | 核心源码（`src/agent_eda_flow/`） |
| :--- | :--- | :--- |
| 追引脚、跨网串联与支路 | `signal --path INPUT --pin REF.PIN`（`eda_signal`） | `signal_trace.py` |
| 0-Token 原理图模块化排布 | `sch-compose --spec SPEC --out NEW`（`eda_sch_compose`） | `sch_ruler.py` |
| 探原理图脚尖，显式落笔 | `draw-sch --design design.json --geometry` / `--out NEW`（`eda_draw_sch`） | `manual_design.py` |
| 显式 19 模式 PCB 制图尺子 | `pcb-ruler --spec SPEC`（`eda_pcb_ruler`） | `pcb_ruler.py`、`pcb_ruler_render.py`、`hs_diff_geometry.py`、`fanout_channel_gate.py` |
| 显式移动、走线、过孔、铺铜、板槽、丝印与分色 | `draw-pcb --path SRC --patch actions.json --out NEW`（`eda_draw_pcb`） | `manual_design.py`、`pcb_writer.py` |

| 所属阶段 | 源码路径（`src/agent_eda_flow/`） | 负责什么 |
| :--- | :--- | :--- |
| **总入口与路线图** | `cli.py`、`mcp_server.py`（`47` 现役工具）、`mcp_installer.py` | CLI/MCP 分发、多宿主原子安装、工作区建档发布与阶段导航 |
| **Phase 0 · 查脚与叠层** | `env_paths.py`、`spec_gate.py`、`parts_catalog.py`、`eda_client_bridge.py`、`si_pi_engine.py` | 五表冻结、真引脚/自动补水（禁用客户端自动布线）、`22` 套嘉立创叠层阻抗 |
| **Phase 1 · 先画原理图** | `sch_ruler.py`、`sch_builder.py`、`carbon_decomposer.py`、`carbon_topologies.py`、`sch_topology_layout.py`、`sch_engine.py`、`power_graph.py`、`blocks.py`、`mcu_pinmux_validator.py`、`audit.py`、`physics_solver.py`、`spice_gen.py`、`spice_verify.py`、`module_contracts.py`、`live_sch_sdk.py`、`lib_builder.py` | 0-Token `sch-compose`、自适应 A4/A3 零重叠 Carbon 原理图、零漂移 ECO、24 积木、PinMux 自愈、$g_{m,\text{crit}}$/LDO 物理检查、受控 `ngspice` 验收（W4）、四类模块契约（W6）、`G_SCH1..19` |
| **Phase 2–4 · Agent 自主 PCB 落笔与度量化** | `manual_design.py`、`signal_trace.py`、`pcb_ruler.py`、`pcb_ruler_render.py`、`hs_diff_geometry.py`、`fanout_channel_gate.py`、`board_plan.py`、`pcb_macros.py`、`pcb_metrics.py`、`board_views.py`、`pcb_inspector.py`、`workflow_compiler.py` | 显式坐标/走线/过孔/护栏外层铺铜/实心 `FILL`/禁布/板槽/丝印/底面镜像与分色、写后重开回读、19 模式制图尺子（含同心圆弧差分、真圆顶调长、通道净宽、贴盘扇出与回流缝合）、只读几何/差分/健康画像 |
| **Phase 5 · 审计与签核** | `verdict.py`、`evidence.py`、`gerber_ir.py`、`drill_ir.py`、`copper_geometry.py`、`artwork_lvs.py`、`native_batch.py`、`plane_verification.py`、`review_runner.py`、`quality_gate.py`、`pcb_audit.py`、`signoff_engine.py`、`tapeout_signoff.py`、`native_board.py`、`lens.py`、`ibom.py`、`diff_engine.py`、`handoff.py` | 三态裁决与证据链（W1）、实铜矢量 LVS（W2）、原生制造包与参考面核查（W3）、缝合地孔、`P1..P26`（`--strict-3d`）+ 独立 `STRING` `S4` + 白框防粘连 + `solderability` + `shadow`、原生 `pcb-drc` + 4 视角 3D `VERIFIED`、ECO Diff 与 C11 固件交接 |
| **专业版伴生扩展（`.eext`）** | [`extension/`](extension/README.md)、[`scripts/build_extension.py`](scripts/build_extension.py) | `v4.0.0` 离线硬件工具箱与可选本地 Studio/MCP 反向 RPC 加速桥 |
| **底层 V4 数据读写** | `eprj3_parser.py`、`pcb_writer.py`、`eprj3_bridge.py`、`bom_optimizer.py` | 零依赖解析与事务写回 `.eprj3` / `.epro2` |

---

## 三、快速安装（1 分钟零门槛复现）

前置环境：**Python >= 3.11**、**Node.js >= 18**（用于调用内置官方 `easyeda-eprj3` 校验与 DRC 脚本）、推荐包管理器 [`uv`](https://docs.astral.sh/uv/)（也支持 `pip`）。

```bash
# 1. 克隆仓库
git clone https://github.com/linxi27667/agent-eda-flow.git
cd agent-eda-flow

# 2. 安装开发与可选几何验证依赖（方式 A：uv 推荐；方式 B：pip editable）
uv sync --extra dev
# 或：pip install -e ".[dev]"

# 3. 体检环境、查看路线图、查真引脚并验证 47 现役 MCP 工具 Schema
uv run agent-eda roadmap
uv run agent-eda detect
uv run agent-eda parts --query "STM32H750"
uv run agent-eda lcsc-pins C404010
uv run agent-eda mcp-install --client cursor --dry-run
uv run python evals/multi_model_bench.py --mode validate-schemas
```

### 一条命令验证全部 4 套开源参赛 `.eprj3` 测试案例（约 2 秒完成）

```bash
uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
uv run agent-eda tapeout-signoff --path examples/case1-555-typec-breath-led/board_eprj3 --benchmark-mutations
```

运行后在 `out/competition_demo/` 生成红圈审计 SVG、离线交互式 `case1_ibom.html`、SPICE `.cir` 网表、红绿改版 Diff SVG、C11 `board_pins.h`、四层逐层签核对比 SVG 与 `competition_cases_summary.json`，终端最后一行输出 `"all_cases_verified": true`。

---

## 四、4 套可运行开源 `.eprj3` 测试案例与预期结果

> 全部案例位于 `examples/`，均为 100% 开源原创 `.eprj3` 工程，可直接用嘉立创 EDA 专业版打开编辑。所有命令已与 `scripts/run_competition_cases.py` 及 CI 回归严格对齐。

### 案例 1：Type-C 5V / 锂电 555 呼吸灯板（阻抗求解 + 追网 + 显式落笔与离线 iBOM）

- **工程路径**：[`examples/case1-555-typec-breath-led/board_eprj3`](examples/case1-555-typec-breath-led/board_eprj3)
- **运行命令**：
  ```bash
  uv run agent-eda impedance --stackup JLC04161H-7628
  uv run agent-eda signal --path examples/case1-555-typec-breath-led/board_eprj3 --pin U1.3 --hops 2
  uv run agent-eda draw-pcb \
    --path examples/case1-555-typec-breath-led/board_eprj3 \
    --patch examples/case1-555-typec-breath-led/patch_demo.json \
    --out out/case1_authored
  uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
  ```
- **预期结果**：`stackup_50ohm_cpwg_mil = 13.26`、`signal_start_net = "PWM_OUT"`、`added_pours = 1`、`passed = true`，产出 `case1_pcb_audit.svg` 与零 CDN `case1_ibom.html`。

### 案例 2：四层 MCU 通信控制板（正常 + 异常埋坑对照 · 红圈 DFM/EMC 审计与 BOM 省费）

- **工程路径**：[`faulty_board`](examples/case2-4layer-mcu-emc-audit/faulty_board) / [`fixed_board`](examples/case2-4layer-mcu-emc-audit/fixed_board)
- **预期结果对照**：

| 审计维度 | `faulty_board`（埋坑版实测） | `fixed_board`（修复版实测） |
| :--- | :--- | :--- |
| **综合签核 `passed`** | `false`（精准拦截） | `false`（诚实拦截剩余 `5` 处 `S4_SILK_OVER_PAD`） |
| **反向物理 `ADC` 分压** | `1` Error：`MCU_ADC0 = 12.0V` 烧毁 IO | **`0` Error**：`2.182V <= 3.35V` |
| **立创 SMT 基础库省费** | 提示可省换料费 **`¥80.0`** | **`¥0.0`** |
| **PCB 红圈审计** | **`8` Error + `6` Warning** | **`0` Error** |
| **IPC-2152 电源完整性** | **`1` Warning**：`VDD24V` `8.0mil` 咽喉 | **`0` Warning** |
| **官方 `eprj3` 4 门禁** | `false` | **`true`** |

### 案例 3：开源 STM32F407 工业 IO 模块（局部 SPICE + PR 铜皮 Diff + C11 固件交接）

- 导出现场 `3` 元件局部 RC 滤波 `.cir` 网表（`R1=100k`, `R2=10k`, `C1=100nF`）；检出新增 `R3`（`120Ω`）、`C1`（`100nF -> 1uF`）与 `5` 条新增铜皮；导出 `STM32F407ZET6` `board_pins.h` 并过 `gcc -std=c11 -Werror`。

### 案例 4：开源四层工业 IoT 射频/安规板（四阶签核 + 缝合地孔 + 显式丝印修正）

- `before_signoff` 拦下 `9` 项硬伤（RF 残桩、`<3W` 串扰、收费微孔、`11` 处丝印、`1` 块浮空铜皮）；`ground-stitch` 补齐 `60` 颗免费地孔并显式修正丝印后 **`after_passed = true`（`0 Error / 0 Warning`）**。

---

## 五、核心架构与 `47` 现役 MCP 能力总览

| 核心引擎 / 命令 | 所属阶段与解决的硬件工程痛点 |
| :--- | :--- |
| **`roadmap` / `detect` / `init` / `impedance`** | `Phase 0` 进度分流、`22` 套嘉立创真实叠层电磁阻抗求解（对齐 Si9000 `±0.2 mil`）+ `IPC-2152` 电源压降审计 `pi-audit` |
| **`parts` / `lcsc-pins` / `sch-build` / `sch-patch`** | 立创基础库与官方 `SYS_LIB` 真实物理引脚、自适应 A4/A3 Carbon 原理图构建与零漂移增量 ECO |
| **`sch-compose` / `sch-audit` / `sch-panel` / `sch-annotate`** | 0-Token 模块化排布 + **`G_SCH1..19`**（空白框/穿虚线框/交叉绕环）+ 右侧图外红框 PCB 建议面板与教材级标注 |
| **`signal` / `draw-sch` / `draw-pcb` / `pcb-ruler`** | 自主画板主链路 + **19 模式确定性 PCB 制图尺子**（`place_array` / `place_relative` / `via_pockets` / `qfn_escape` / `diff_pair` / `diff_bundle` / `bga_fanout` / `corridor` / `bus_river` / `power_fanout` / `via_fence` / `prune_redundant` / `gloss` / `bundle_inspect` + Wave 7.8 `rounded45_pair` / `round_tune` / `check_channels` / `near_fanout` / `return_stitch`）+ 护栏外层铺铜与工匠原语 |
| **`pinmux-check` / `pin-swap` / `workflow-check`** | 手册真值表 PinMux 自愈、`EXTI`/AF 等价类安全换脚与 11 阶防呆状态机 |
| **`review` / `audit` / `physics` / `bom-optimize` / `pcb-audit`** | 轨压传播与耐压验算、四类模块契约（W6）、基础库省费、**`P1..P26`（`--strict-3d`）+ 独立 `STRING` `S4` + 白框防粘连 + `solderability_pad_clearance` + `tall_connector_solder_shadow`** 2D 红框审计 |
| **`signoff` / `ground-stitch` / `lens` / `tapeout-signoff`** | 六重签核、缝合地孔、局部显微接触表、**RS-274X/Excellon 实铜矢量 LVS（W2）+ 24 变异体基准 + 三态裁决（`0/1/2`）** |
| **`client-verify` / `client-project` / `client-open`** | 原生 `sch-drc` / `pcb-drc`、重铺铜回存、**4 视角 WebGPU 3D `VERIFIED`**、`--export-fab` 导出真 Gerber/BOM/CPL |
| **`spice` / `diff` / `ibom` / `handoff`** | 受控 `ngspice` 验收（W4）、红绿 PR Diff + `ECO.md`、零 CDN `ibom.html`、`BOARD_PINS_SPEC_SHA256` C11 契约 |
| **`mcp` / `mcp-install`**（`47` 工具 JSON-RPC stdio） | 一键原子挂载 WorkBuddy / Cursor / Claude / Codex / Antigravity |

> 历史自动求解器（`pcb-place` / `pcb-route` / `auto-layout`）已于 `v7.0` 按 [`docs/PLUGIN_AND_BASE_CHARTER.md`](docs/PLUGIN_AND_BASE_CHARTER.md) 物理移除，调用即退出码 `2`。

---

## 六、MCP 一键接入与多模型实测

```bash
uv run agent-eda mcp-install --client cursor --dry-run
uv run agent-eda mcp-install --client workbuddy
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp --save
```

- **现行 `Wave 7.8`（`47` 工具）离线契约**：`validate-schemas`（OpenAI / Anthropic / Gemini **`47/47/47`** 零违例），`deterministic-mcp`（6 项无自动求解器任务卡 **`6/6 PASS`**），**9/9 开源标杆板回归校准**（5 块满 3D 板 `100.0%`、白框防粘连 `+0` 新增 `ERROR`、`S4` 精准拦截板内真压盘 `STRING`）。
- **历史 `v1.9.0` 真实 API 基线**：保留 5 家旗舰模型原始 JSON 证据（`deepseek-v4-pro` / `qwen4-max` / `glm-5.4` / `minimax-m4` **`6/6 PASS`**，`kimi-k3.1-pro` `5/6`），详见 [evals/RESULTS.md](evals/RESULTS.md)。

---

## 七、嘉立创 EDA 专业版伴生扩展（`extension/` · `v4.0.0`）

定位为 Agent 的「精准可控的手 + 实时真实的眼」（[`extension/`](extension/README.md)）：默认纯离线零权限即用，支持选件透视、一键 DRC/DFM/省费体检、画布标红与安全微修、22 套叠层阻抗规则、避障地孔/禁铺区/排针标脚、原理图防呆与 `board_pins.h` 导出；可选配对本机 `127.0.0.1` Studio/MCP 反向 RPC 加速桥。

```bash
uv run python scripts/build_extension.py
# 输出：extension/dist/agent-eda-flow-companion-4.0.0.eext
```

---

## 八、开源硬件工程与四层板 EMC 实战宝典（16 篇实战手册 + Agent Skill）

完整开源于 [`skills/agent-eda-flow/`](skills/agent-eda-flow/SKILL.md)（`SCH-00..07` + `PCB-01..06` + [布局布线工作流](skills/agent-eda-flow/references/pcb-design-workflow.md) + [官方资料索引](skills/agent-eda-flow/references/pcb-design-sources.md)）。

---

## 九、测试与质量门禁（Wave 7.8 实跑）

```bash
uv sync --extra dev
(cd vendor/easyeda-eprj3 && npm test)
uv run ruff check src tests evals scripts
uv run pytest -v
uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp
```

- `ruff check src tests evals scripts`：**`All checks passed!`**
- `pytest -q`（GitHub Actions `Ubuntu + Windows` 双平台 CI **`52969559788`**）：**`735 passed, 7 skipped, 0 failed`**（`742` total）
- `vendor/easyeda-eprj3`：`smoke.js` **`153/153`** · `dfm.js` **`90/90`**
- `validate-schemas`：**`47/47/47` · `0` violations**；`deterministic-mcp`：**`6/6 PASS`**（`47` tools）
- `AGENTS.md` 体积：**`7,444 B`（`<= 8,192 B` 约束以内）**
- GitHub Actions CI（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）在 **Ubuntu + Windows** 双平台自动运行全量测试、端到端链路、`gcc -std=c11 -Werror` 编译校验与 47 工具 MCP 三端 Schema 验证。

## 十、现有限制（坦诚边界）

1. 本工具刻意**不做一键黑盒自动布线**；复杂多层板仍需工程师或 Agent 配合 `sch-compose` / `pcb-ruler` 分步决策与审图，并遵守连续 3 轮 `<1%` 平台期止损铁律。
2. 实时 `SYS_LIB` 真引脚内省、重铺铜、WebGPU 3D/2D 截图与原生 `sch-drc` / `pcb-drc` 需本机安装嘉立创 EDA 专业版（`lceda-pro`）；纯离线环境可完整使用 `.eprj3` 读写、`G_SCH` / `P` 系列审计、SPICE、Diff 与 `board_pins.h` 交接。
3. 外部 Gerber/Excellon 多边形实铜 LVS 需安装可选 `geometry`（Shapely）依赖；未安装时诚实返回 `UNMEASURED`（退出码 `2`）。
4. 12 层泰山派 RK3588 压测中，47 页原理图已满板零错，12L PCB 阶段 3A `683/1,010`（阶段 3B `688/1,010`），纯通孔体系下剩余 `327` / `322` 网分阶段推进中，**尚未宣称整板完结投板**。

---

`#嘉立创EDA AI生态热身赛`
