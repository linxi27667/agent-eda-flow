---
name: agent-eda-flow
description: "面向 AI Agent 与嘉立创 EDA 专业版 (.eprj3 & .epro2) 的全流程硬件工程与验证 MCP 技能 (v2.0.0, 51 CLI / 53 MCP + 16 篇实战手册): AI-First 零束缚协同与商业大厂级 SI/PI/走线美学底座（v3.21），提供 AI 指导并行总线河道与矩阵干线（bus_rivers）、无 H/V 锁死自由 45° 层向与高过孔惩罚（layer_directions/via_cost_bias）、多轨内层电源/AGND 直落过孔免蛛网（skip_poured_power_nets）、0-DRC 布后修光器（gloss_tracks）、真耦合差分对预布与 3W 护城河、PCB 空间/时序/美学 X 光透视（pcb-inspect --view power|timing|aesthetics）、任意 N 顶点多轨分块电源平面、Carbon-A4 紧凑细实线水平流原理图、双面高密圆角板框与 2L–12L 叠层，严格禁止嘉立创自带自动布局/自动布线。"
---

# `agent-eda-flow` — Agent 主导「纯 A4 水平流原理图 → 双面紧凑圆角/异形多叠层 PCB → 规则布线 → 丝印 → 终调签核」全流程技能（`v2.0.0`）

> **架构红线、先看进度与双模式规则**：
> 1. **Step 0 开局先看进度（三路分流）**：先运行 `uv run agent-eda roadmap --path <PROJ>` 或 `workflow-check --path <PROJ>`。**若已有原理图（`from_existing_schematic`），禁止推倒重画原理图！仅做只读体检（`pinmux-check`/`audit`/`physics`）无误后直接进 Phase 2 Layout**；半成品 PCB 则从当前缺失关口续跑；空白项目才从 Phase 1 画起。
> 2. **⛔ 严禁调用嘉立创自带自动布局 / 自动布线**：所有布局（`pcb-place`）与布线（`pcb-route --engine builtin|freerouting|hybrid`）**全权由 Agent + 本项目确定性物理引擎完成**；`client-verify` / `eda_client_verify` 仅用于只读导出、原生 `sch-drc` / `pcb-drc`、制板 Gerber/BOM/CPL 导出与截图验收。
> 3. **有知识库 vs 无知识库双模式**：运行在带外部知识库的环境时，结合知识库经验 + 本技能 `references/`（16 篇实战手册）制定电路与规则；**没有外部知识库（如纯开源/跨模型评测环境）时，仅凭本仓库 `AGENTS.md` + `docs/AGENT_PATH_MAP.md` + `skills/agent-eda-flow/` + `board-plan.json` + 立创真引脚内省即可独立跑完 6 阶段全闭环**。
> 4. **全路径图与代码地图**：开始任何改版、编码或画板前，先看 [全链路路径总图与代码地图](../../docs/AGENT_PATH_MAP.md) 或执行 `uv run agent-eda roadmap`。

本技能坚持**「架构决策归 AI Agent 大脑，空间透视、外科手术执行与严苛物理护栏归 MCP/CLI，绝不以死板规则束缚强模型发挥」**的正统架构，提供 **`agent-eda` 工程引擎（51 CLI 子命令 / 53 stdio MCP 工具，直读写 V4 `.eprj3` 与 `.epro2` 并联动嘉立创客户端 `V4.1.94+`）** 与 **16 篇工业四层板实战手册**。

---

从已核对的原理图独立布局布线时，先读 [Agent PCB 设计与复核流程](references/pcb-design-workflow.md)。核对工艺阈值或签核判据时，按问题查 [PCB 来源指南](references/pcb-design-sources.md)，在结论中记录适用条件和出处。

## 一、六阶段标准工作路径（CLI / MCP 零猜参数速抄区）

```bash
# Phase 0. 先看工程进度与路线图 + 环境探测 + 五表冻结 + 真器件/目录外自动补水 + 17 套叠层阻抗
uv run agent-eda roadmap         --path <EXISTING_OR_NEW_DIR>
uv run agent-eda workflow-check  --path <EXISTING_EPRJ3_OR_EPRO2>
uv run agent-eda detect
uv run agent-eda init --board <board_slug> && uv run agent-eda spec-check <WORK_DIR>/design-spec.md
uv run agent-eda parts      --query "STM32H750" --category mcu
uv run agent-eda lcsc-pins  C404010
uv run agent-eda impedance  --stackup JLC04161H-7628

# Phase 1. 【先画原理图】结构化多页棋盘建图 -> 主控 PinMux/物理自愈 -> 零漂移增量改版 -> 审图面板/双分支四色标注 -> 局部 SPICE & 原生 sch-drc
uv run agent-eda sch-build    --spec <WORK_DIR>/agent_topology.json --out-dir <OUT_DIR>/my_plc_board
uv run agent-eda pinmux-check --project <OUT_DIR>/my_plc_board
uv run agent-eda sch-patch    --path <OUT_DIR>/my_plc_board --patch <WORK_DIR>/eco_patch.json --eco-md <OUT_DIR>/ECO.md --diff-svg <OUT_DIR>/diff.svg
uv run agent-eda sch-panel    --path <OUT_DIR>/my_plc_board
uv run agent-eda sch-audit    --path <OUT_DIR>/my_plc_board --require-panel
uv run agent-eda sch-annotate --path <OUT_DIR>/my_plc_board --out-dir <OUT_DIR>/annotated_project --obsidian-dir <OUT_DIR>/hardware_guide
uv run agent-eda spice        --project <OUT_DIR>/my_plc_board --focus-net MCU_ADC0 --out <OUT_DIR>/adc_filter.cir
uv run agent-eda client-verify --path <OUT_DIR>/my_plc_board --sch-drc

# Phase 2. 【再根据规则 Layout】Carbon 分层宏布局（支持双面贴装 --dual-side、紧凑密排 --compact、圆弧倒角板框 --corner-radius-mil）
uv run agent-eda pcb-place      --path <EPRJ3_OR_EPRO2> --auto-resize-board --auto-plan --compact --dual-side --corner-radius-mil 157.5
uv run agent-eda pin-swap       --path <EPRJ3_OR_EPRO2> --mcu U1 --svg <OUT_DIR>/pin_swap.svg --handoff-dir <OUT_DIR>/handoff
uv run agent-eda clone-channels --path <EPRJ3_OR_EPRO2> --anchor-seed U6 --rows 1 --cols 10 --pitch-x 200
uv run agent-eda crystal-macro  --path <EPRJ3_OR_EPRO2>
uv run agent-eda keepout-gen    --path <EPRJ3_OR_EPRO2>

# Phase 3. 【再根据规则布线】6 波次协同计划 -> 规则驱动布线（builtin / freerouting / hybrid；⛔ 严禁 --engine client）
uv run agent-eda route-plan --path <EPRJ3_OR_EPRO2> --stackup JLC04161H-7628
uv run agent-eda pcb-route  --path <EPRJ3_OR_EPRO2> --engine builtin --stackup JLC04161H-7628

# Phase 4. 【再摆放丝印】避让焊盘、新增过孔与高压铣槽，高密 0402 板推荐 --policy dense-clean（零重叠白字噪点、保留全部 IC/接口/大件丝印）
uv run agent-eda pcb-silk --path <EPRJ3_OR_EPRO2> --style on-body-tight --policy dense-clean

# Phase 5. 【最后再 Layout 终调、铺铜与签核】先看图/总审复盘 -> 有拥挤或丝印碰撞则回 Micro-Adjust 布局/丝印 -> 铺铜缝地 -> 真客户端 PCB-DRC & 制板导出 -> S2.5 LVS 签核 -> C11 交接
uv run agent-eda review          --path <EPRJ3_OR_EPRO2> --out-dir <OUT_DIR>/review_bundle --html <OUT_DIR>/workbench.html --compact
uv run agent-eda lens            --path <EPRJ3_OR_EPRO2> --focus active_ics --out <OUT_DIR>/lens_contact_sheet.svg
uv run agent-eda pcb-inspect     --path <EPRJ3_OR_EPRO2> --view power
uv run agent-eda pcb-inspect     --path <EPRJ3_OR_EPRO2> --view timing
uv run agent-eda pcb-inspect     --path <EPRJ3_OR_EPRO2> --view aesthetics
uv run agent-eda pcb-pour        --path <EPRJ3_OR_EPRO2> --split-power --plan <BOARD_PLAN_JSON>
uv run agent-eda ground-stitch   --path <EPRJ3_OR_EPRO2>
uv run agent-eda pcb-patch       --path <EPRJ3_OR_EPRO2> --patch <SURGICAL_PATCH_JSON> --verify-drc
uv run agent-eda signoff         --path <EPRJ3_OR_EPRO2> --rf-width 13.5 --svg <OUT_DIR>/signoff_4layer.svg
uv run agent-eda client-verify   --path <EPRJ3_OR_EPRO2> --pcb-drc --export-fab <OUT_DIR>/fab --screenshot-dir <OUT_DIR>/screenshots
uv run agent-eda tapeout-signoff --path <EPRJ3_OR_EPRO2> --fab-dir <OUT_DIR>/fab --require-full-fab
uv run agent-eda handoff         --project-path <EPRJ3_OR_EPRO2> --out-dir <OUT_DIR>/handoff --project <NAME> --verify-firmware <FW_DIR>

# 辅助工具：工作区建档/发布/安全开窗 + 跨端安装 52 工具 MCP Server + 改版对比 / 24 套工业积木 / 陌生芯片建库
uv run agent-eda client-project list
uv run agent-eda client-project publish --path <EPRJ3_OR_EPRO2> --team Personal --folder Agent测试 --name <NAME>
uv run agent-eda client-open    --path <EPRJ3_OR_EPRO2> --doc pcb
uv run agent-eda mcp-install --client workbuddy
uv run agent-eda workflow-check --path <EPRJ3_OR_EPRO2>
uv run agent-eda blocks list && uv run agent-eda blocks export-eprj3 ind.io.do_24v_highside_pmos --instance 0
uv run agent-eda lib-build --spec <chip_spec.json> --dir <EPRJ3_DIR>
uv run agent-eda diff --old <REV_A> --new <REV_B> --svg <OUT_DIR>/diff.svg --eco-md <OUT_DIR>/ECO.md
```

### 主线必跑 vs 按需加跑速查（`workflow-check` 也会按电路特征自动推送 `conditional_gates_recommended`）

| 类别 | 命令组合 | 何时必跑 |
| :--- | :--- | :--- |
| **主线必跑**（缺一不可） | `roadmap` → `sch-build` → `pinmux-check` → `plan-init` → `pcb-place` → `pcb-route` → `pcb-silk` → `pcb-pour` → `tapeout-signoff`（或一键 `auto-layout --with-ground-stitch` → `tapeout-signoff --report-md SIGNOFF_SUMMARY.md`） | 任何板子（`tapeout-signoff` 默认做全栈真签核：ERC + LINT + DRC + Netcheck + PCB 10 门禁 + 4-source/3D Copper LVS + 产物版本/Spec 哈希溯源） |
| **大电流 / 24V / 继电器必加** | `pi-audit` | 有 `>= 2A` 电源轨、`24V` 工业供电或继电器回路 |
| **射频 / 高速必加** | `impedance` → `signoff --rf-width <mil>` | 有 `50Ω` RF / USB / CAN / RS485 / RMII / 差分或高速晶振 |
| **量产打板必加** | `ground-stitch` → `bom-optimize` → `handoff` | 准备嘉立创下单打板与固件引脚交接 |
| **改版 ECO 必加** | `diff --old <A> --new <B> --eco-md ECO.md` | 存在前版工程、需核对高危器件/网表变更 |
| **排障 / 审图按需** | `lens` / `ibom` / `spice` / `review` | 局部高倍显微查焊盘极性、人工装配核对或 SPICE 仿真 |

---

## 二、不可违背的核心硬件与四层板 EMC 红线

### A. 原理图设计与选型四条红线
1. **未算清三张总账禁碰画布**：先通过 `design-spec.md` 冻结 **① 电源树与 LDO 结温账 $P_D \times R_{\theta JA}$、② 跨电压域电平隔离账、③ TVS 最大钳位残压 $V_C$ 倒推后级耐压账**（如 `24V` 电磁阀 `SMBJ33CA` 钳位 `53.3V`，续流管必选 `100V SS310SMA` 禁选 `40V SS34`；保险丝必选 `>=33V/36V` 禁选 `16V`）。
2. **严防片内自生电源误灌与特殊脚锁死**：`STM32 VCAP_1/2`、`LAN8720A VDDCR`、`PN532 Pin39 DVDD` 均为片内稳压输出脚，严禁外灌 `3.3V`；双运放空闲半边必接成接地跟随器防自激；MCU 上电高阻期所有驱动基极/使能脚必配默认安全态下拉。
3. **电容介质与电阻功率严格降额**：常通限流电阻功耗 $\le 50\%$ 额定功率（`24V/5.1kΩ` 必上 `1206 1/4W`）；晶振/射频/补偿 pF 电容强制 `50V C0G`；`24V` `uF` 级 MLCC 升 `1206 50V X7R` 防直流偏压暴跌；射频并联预留匹配电容与 `Mark-Point-1mm`（`MARK1..4`）设 `addIntoBom=false, addIntoPcb=true`。
4. **版式、解耦与完美交付死律（未达完美效果禁止交付或进 PCB）**：模块间信号 100% 用 `>>-` `Off-Page-Connector`（`netports == 0, named_wires == 0`）；未使用引脚打 `noConnected` 蓝 `X`；4 脚无源晶振用「对角反对称 4×独立 `GND`」；2 脚排针测试点固定 `rot = 0`（左出双脚零穿体）；直穿 ESD（`USBLC6-2SC6`）必须过顶/过底连续桥接（零冗余 `<->` 端口）；推荐 `"preset": "carbon-a4"` 纯 A4 `#000000` 虚线分区框（`SHORT_DASH` + 10-mil 干净模块间隙；如需细实线共享边框可显式传 `"preset": "a4-solid"` / `frame.zoneStroke: "SOLID"`）与左→右水平解耦拓扑（中文项目采用简洁中文页名，如 `01_USB入口与数字电源`）。**交付或发布云端前必须同时满足：`ERC 0/0`、`pinmux/physics PASS`、原生 `sch-drc 0/0/0`、`sch-audit --strict-opc --strict-visual` 全绿（`delivery_ready: true`，文字/符号/框线/端口/电源地旗标碰撞全为 `0`，`client-project publish` 自动拦截不完美原理图），并导出全页 PNG 对高密区做放大裁剪逐张视觉验净；有任何 1 处重叠、压字、穿体或强耦合乱线一律先修再交！**

> **零浪费选型与理性 BOM（`v3.2–v3.14`）**：常规 2 脚阻容/二极管/LED（`0Ω~1MΩ` **`0402`/`0603`**、`18pF~22uF` **`0402`/`0603`/`0805`**、`SS34`/`1N4148WS`/`S8050`）在 `agent_topology.json` 中直接写 `value` 与 `footprint`（或设顶层 `"passive_package": "0402"`，6 层及以上板自动默认 `0402`）、**留空 `lcsc`** 由 `sch-build` 自动绑定内置 JLCPCB Basic 基础库，严禁逐个对电阻电容调 `eda_parts_search(live=True)` 或 `eda_lcsc_pins`；严禁选用 `C99*` 私有编码；禁止多通道驱动芯片浪费重复；裸芯片 SoC 必须核验核心轨 DC-DC、射频 `ANT` CLC π 匹配、USB-C `CC1/CC2` 独立 `5.1kΩ` 下拉。

### B. 多层板（4L/6L/8L+）布局、布线与 SMT 量产十一条红线
1. **全层 `SIGNAL` 正片 + 多轨分块电源平面 + 零孤岛 `POUR` + 全域缝地（`v3.18–v3.19`）**：4 层默认 `L1 Top / L2 GND / L3 PWR / L4 Bottom`；6 层及以上（如 `JLC06161H-3313`：`L1_SIG / L2_GND / L3_SIG(+GND) / L4_PWR / L5_GND / L6_SIG`）亦支持在 `board_plan.json` 中自由覆写 `routing_layers` / `plane_layers` 与单网自定义 `via_od_mil` / `via_drill_mil`。先用 `pcb-inspect --view power`（或 MCP `eda_plan_init(inspect_view="power")`）透视全板各电源轨焊盘分布与跨缝风险，再用 `pcb-pour --split-power`（或 `board_plan.auto_split_power=true` / 任意 N 顶点自定义多边形 `pours` / `custom_pours`）利用嘉立创 V4 原生 `POUR.order` 优先级自动减法实现多轨分块电源岛（如 `L4` 主背景 `VDD_3V3` + 切角次级岛 `VBUS_5V` / `AVCC_5V` / `VDDA_3V3`，可选 `--agnd-island` 隔离模拟地岛），自动为每块分块电源岛打垂直低阻电源过孔并审计相邻层高速线跨缝；`ground-stitch` 默认按层数选免费孔（6L+ `14/8 mil` / 2–4L `24.2/12.1 mil`）执行板边+内部全域矩阵+重建孤岛精准缝地；CLI `pcb-patch` 与 MCP `eda_pcb_pour_and_fanout(surgical_patch=...)` 开放无限制外科手术修改（支持 `locked: true` 关键线先手走线保护）；**严禁内层翻负片 `PLANE`**。
2. **晶振与屏蔽电感保留 100% 实心 `L2_GND`（ST `AN2867` §7.2 & TI `SLVA477`）**：顶层 `L1` 设 `no-pours`（2D 露出绿色 `L2_GND` 属标准现象），**严禁挖穿晶振或屏蔽电感正下方的 `L2_GND`**；晶振 `L3` 挖空窗外扩包入整圈法拉第地孔环，消除 `~806 MHz` $\lambda/4$ 悬浮谐振条。
3. **`220VAC` 全四层安规挖空 + `pcb slot` 物理铣槽，共地光耦禁割地槽**：仅 `220VAC` 强电继电器触点与 `1500Vrms` 网变次级执行全四层挖空（`RLY` 初次级加开 `1.2~1.6mm` `pcb slot` 齐平四层屏障，四层强弱电净距 `>= 100 mil / 2.54 mm`，过孔距槽壁 `>= 28 mil`）；**无独立隔离电源的共地光耦下方严禁割断 `L2_GND`**！
4. **MCU 四边零交叉顺向换脚 + `VCAP` 原脚紧贴**：按 PCB 上主控实际旋转角（`Pin 1` 方位）将可换外设（`SPI2<->SPI3`、`USART`、`GPIO`）顺向重分配至面朝目标象限的物理边；`VCAP_1/2` 贴死原引脚（`<3.5~9mm` 禁左右互换）。
5. **叠层受控阻抗、TVS 穿焊盘零残桩与 `135°` 差分等长**：用 `agent-eda impedance` 反演真实叠层线宽（如 `JLC04161H-7628` `50Ω` CPWG = `13.26~13.5 mil`；`3313` = `6.31 mil`）；射频并联 `DNP` 电容切向骑线（`Stub = 0.0 mil`）；端口走线直穿 TVS 焊盘中心，直连走廊禁蛇形，芯片侧用纯 `135°` 梯形波配平至 `<= 10 mil`。
6. **后置包含性扇出顺序铁律**：**严禁信号布线前盲打全板去耦过孔笼堵死 QFP**！必须先 100% 闭合双外层普通信号并完成四步 `45°` 美学清洗（`nonOrthogonal=0, acuteAngles=0, singleLayerVias=0`），最后执行满足 `l3_zone.buffer(-18).contains(via)` 的纯 `0°/45°` `>=20 mil` Dog-Bone 扇出。
7. **嘉立创免费工艺、100% 真实 `SYS_LIB` 与 SMT 绿油阻焊堤**：2–4 层板统一 **`>= 24.0 / 12.0 mil`（`0.61/0.305 mm`）**；**6 层及以上高密板（如 `JLC06161H-3313`）直接解锁嘉立创 6 层免费标准工艺 `14.0 / 8.0 mil`（`0.35/0.20 mm`）过孔与 `4.0~4.5 mil` 线宽/线距**，优先采用 `0402` 阻容 + 双面贴装（`--dual-side --compact`）+ 圆角弧形板框（`--corner-radius-mil` / `corner_radius_mm`）；本机嘉立创客户端在线时**必须**默认 `use_client_lib="auto"` 放 100% 官方 `SYS_LIB` 标准符号与 3D 封装（64/100/144/176 脚四边芯片自动对称阶梯扇出，`client-project publish` 自动按 `450 KB` 分片上传 `.epro2` 突破 1 MB IPC 限制）；普通 2 脚 SMD 焊盘边缘到同网过孔边缘保留绿油阻焊堤防回流焊偷锡立碑。
8. **终局避孔丝印与高密 3D 美学红线（`v3.16`）**：异面避让按**真实通孔焊盘/安装孔**计算（释放电位器/编码器脚间背面洁净区）；在 `board-plan.json` 中用声明式 `passive_banks` / `arrays` 或引擎结构化排阵实现**横平竖直、等距同向**的阻容矩阵；全部过孔定稿后运行 `pcb-silk --style on-body-tight --policy dense-clean`（高密 `0402` 板自动隐藏放不下的微小阻容位号、保留所有 IC/接口/开关/旋钮/TP/`>=0805` 清晰零碰撞丝印，实现 `silk_issues == 0`），通过 `agent-eda review` + 正反面高清渲染图肉眼核验后交付。
9. **调试/烧录口（SWD + UART）左中边缘就近分区**：调试与串口接口优先成组排在 **PCB 左中边带（贴近 MCU 调试脚，远离左下大电流 Buck 热环与右侧强电/射频区）**。
10. **M3 机械安装孔 `r >= 145 mil` 禁铜/螺母圈**：无铜固定孔（`TP1..TP4` / `M3*`）在 `keepout-gen` 与布局中强制于顶底层预留 `±145 mil`（`r >= 145 mil`）防压碎区，内层同步留 `±115 mil` 去毛刺退距。
11. **双轮磁盘重载幂等与 8 项美学门禁签核（`doc reload` 防误操作）**：`tapeout-signoff` 验证双轮盘面重读拓扑与 DRC 一致（`double_reload_idempotent: true`）；牢记客户端 `doc reload` 内部等价 `save -> close -> reopen`，大改动前必先独立备份。

---

## 三、16 篇实战工程参考手册按需加载路由表（`references/`）

### 流程总览与设计资料来源（`pcb-design-*` · `2` 篇）

| 手册文件 | 何时必读 / 解决的核心工程问题 |
| :--- | :--- |
| [`references/pcb-design-workflow.md`](references/pcb-design-workflow.md) | 独立从已有原理图切入布局布线时的输入输出定义、规则边界与阶段复核要点 |
| [`references/pcb-design-sources.md`](references/pcb-design-sources.md) | 核对嘉立创、Altium、芯片原厂应用笔记与海外案例阈值时的权威出处检索表 |

### 原理图外围设计、标准化与画布自动化系列（`sch-00` ～ `sch-07` · `8` 篇）

| 手册文件 | 何时必读 / 解决的核心工程问题 |
| :--- | :--- |
| [`references/sch-00-peripheral-design-and-schematic-sop.md`](references/sch-00-peripheral-design-and-schematic-sop.md) | **【总纲必读】** 从零读陌生芯片 Datasheet 五站取数、算清系统三张总账（热耗散/跨压域/TVS 残压级差）、套入 IC 六层标准外围壳与 10 步绘制 SOP + 五表冻结模板 |
| [`references/sch-01-v4-batch-sdk-crystal-and-bento-frames.md`](references/sch-01-v4-batch-sdk-crystal-and-bento-frames.md) | `>>-` 跨页连接符左右旋转角真值表、`wire_4pin_crystal` 四脚晶振标准模板、`#000000` 黑色虚线框 `assert_zero_frame_overflow` 零溢出校验代码 |
| [`references/sch-02-bento-layout-style-and-zero-overlap.md`](references/sch-02-bento-layout-style-and-zero-overlap.md) | 工程级原理图七大版式规范、棋盘大格（Bento Grid）满铺包络公式、4 脚无源晶振对角 4×独立 `GND` 几何死律、QFN/LQFP 阶梯扇出 |
| [`references/sch-03-industrial-emc-dfm-review-checklist.md`](references/sch-03-industrial-emc-dfm-review-checklist.md) | 国标 EMC（`GB/T 17626`）量产审查清单：`24V` 三级防浪涌、`ME6217/TLV1117/AMS1117/MIC29302` 稳环与假负载、`100V SS310SMA` 续流、`LAN8720A/PN532/EG800AK` 死穴勘误 |
| [`references/sch-04-lcsc-standardization-and-pin-verification.md`](references/sch-04-lcsc-standardization-and-pin-verification.md) | 嘉立创系统库已验证量产标准件立创 `C` 编号速查表、射频 `DNP` / `TP-SMD-D1.0MM` / `Mark-Point-1mm` 零告警设法、`TAJA ±15mil` 与 SOT-223 脚序防贴反死律 |
| [`references/sch-05-offsheet-pcb-layout-callout-panel.md`](references/sch-05-offsheet-pcb-layout-callout-panel.md) | 在原理图右侧图框外空白区（`x = sheet_w + 60`）绘制 `#000000` 黑虚线框 + `#D60000` 鲜红重点位号级 PCB 布局建议面板规范与幂等写入模板 |
| [`references/sch-06-easyeda-schematic-and-sync-pitfalls.md`](references/sch-06-easyeda-schematic-and-sync-pitfalls.md) | 原理图重绘、多子块主控四边换脚与 PCB 同步 **13 大真实深坑**：`SYS_LIB` 过滤、跨页符原地 `setState_*` 与「先落跨页符后画短线」规则、`doc reload` 自动存盘真相 |
| [`references/sch-07-dual-branch-textbook-annotation.md`](references/sch-07-dual-branch-textbook-annotation.md) | **【双分支四色教学标注与同源知识库】** `sch-annotate` 生产分支隔离锁（`electrical_changes == 0`）、左下原点无损扩 `A2/A1` 画幅、L 型走廊四色等高精讲卡零碰撞排版与 `100nF` A/B 分流讲解 |

### 四层板叠层分区、EMC 布局布线与零 DRC 量产签核系列（`pcb-01` ～ `pcb-06` · `6` 篇）

| 手册文件 | 何时必读 / 解决的核心工程问题 |
| :--- | :--- |
| [`references/pcb-01-4layer-stackup-zoning-and-mcu-pinswap.md`](references/pcb-01-4layer-stackup-zoning-and-mcu-pinswap.md) | `L1-GND-PWR-L4` 全正片叠层、P0~P7 冲突裁决优先级、单面高密度工业板 7 区物理规划、**MCU 旋转角四边零飞线交叉换脚方法论**、四层去耦留孔原则 |
| [`references/pcb-02-an2867-crystal-and-buck-inductor-keepouts.md`](references/pcb-02-an2867-crystal-and-buck-inductor-keepouts.md) | ST `AN2867` 晶振与 TI `SLVA477` 屏蔽电感四层禁布区正本清源（`L1 no-pours` + **`L2_GND` 100% 实心法拉第屏蔽禁挖空**）、`VCAP_1/2` 贴脚与散热孔阻焊堤规范 |
| [`references/pcb-03-highspeed-diff-rmii-rf-50ohm-cpwg.md`](references/pcb-03-highspeed-diff-rmii-rf-50ohm-cpwg.md) | 嘉立创 `7628` vs `3313` 受控阻抗速查、RMII `33Ω` 源端匹配「贴发不贴收」分组、TVS 穿焊盘零残桩、射频并联 `DNP` 切向骑线（`Stub=0`）与换层伴随回流地孔 |
| [`references/pcb-04-industrial-surge-220vac-creepage-and-opto.md`](references/pcb-04-industrial-surge-220vac-creepage-and-opto.md) | 对外双路 `24V` 分级故障隔离链、`220VAC` 继电器 `pcb slot` 齐平全四层 `>=2.54mm` 高压屏障与双面 `55~60 mil` 宽铜带、**「共地光耦严禁割断 `L2_GND` 地槽」重大避坑** |
| [`references/pcb-05-automated-pcb-keepouts-and-silkscreen.md`](references/pcb-05-automated-pcb-keepouts-and-silkscreen.md) | 在线/离线自动化 PCB 7 大防呆规则（移动器件前先删旧线、禁 `--sync-attrs`）、四层 `Region` CLI 标准配方、**离线丝印求解三维坐标定理与避孔/避元件本体算法** |
| [`references/pcb-06-4layer-emc-routing-pours-and-zero-drc.md`](references/pcb-06-4layer-emc-routing-pours-and-zero-drc.md) | **【布线签核总册】** 零猜参数速抄、6 阶段混合布线与后置包含性扇出 SOP、四步 `45°` 走线美学清洗、**9 大自动布线败笔 + 33 条嘉立创 EDA/二至四阶 SI/PI/SMT 量产深坑实证**与 454 器件 `0-DRC` 基线 |
