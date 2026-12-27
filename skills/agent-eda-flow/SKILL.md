---
name: agent-eda-flow
description: "嘉立创 EDA 专业版 Agent 自主设计与核验 (v2.0.0, 53 MCP + 16 篇实战手册)。查真实料号、逐脚追信号、指定原理图与 PCB 几何、重开看图量测、返修和签核。"
---

# Agent 自主画板（`v2.0.0`）

默认由 Agent 读电路并决定每一个位置和折点。先读 [自主绘改短指南](../../docs/AGENT_DRAWING.md)。旧工作流与自动引擎仅保留兼容性，禁用自动排版、布局、布线、寻路、优化和代修。禁止擅自覆盖、改网、联网、发布或下单。

## 一、用当前需要的入口

1. 已有工程先保留，按 `roadmap --path` 了解进度。进度记录不能代替审核。题包从 `signal` 开始，先追电源、使能、复位和启动，再查接口两端和支路。以手册、实物与真实库核对线序、额定值和装配约束。
2. 先看用户认可页的全图与局部。按本板功能分区，紧凑中文 A4、黑色短虚线框、间隔 10、左进右出。串联件在线上，支路跟随作用点。先探实际脚尖，再手填位置、转角、旗标、跨页符与连线。在新目录重开比对 BOM 和逐脚网表。
3. 整板满足下文全部原理图硬门禁并经用户确认后，才可在单板副本指定 PCB 几何。按组复核板框、叠层、参考面、间距、铜线、过孔和未通端点；重开看图、量测、返工。失败退回父副本，保留实测与未测的界限。
4. 命令在仓根执行。下例是独立双电阻开发夹具。选择新输出路径，`--views` 生成定位图。需原生图时先取得客户端授权。

```sh
python -m agent_eda_flow.cli parts --resolve C25804
python -m agent_eda_flow.cli draw-sch --design examples/manual-link/design.json --geometry
python -m agent_eda_flow.cli draw-sch --design examples/manual-link/design.json --out ../manual-sch
python -m agent_eda_flow.cli signal --path ../manual-sch --pin R1.2 --views ../manual-views
python -m agent_eda_flow.cli sch-audit --path ../manual-sch --strict-opc --strict-visual
```

在本工作树运行时让 Python 优先导入仓内 `src`。无 CLI 的 MCP 会话可先查器件和审图，明确指出尚未绘制的步骤。实操字段、PCB 示例与局限见[短指南](../../docs/AGENT_DRAWING.md)。

| 主线必跑与按需加跑 | 核对项 |
| --- | --- |
| 原理图 | ERC、pinmux-check、physics、严格 sch-audit、原生 DRC、全页及密区肉眼确认 |
| PCB | 物理与制造门禁、原生 DRC、参考面、Gerber/Drill、BOM/CPL 与 tapeout-signoff |
| 变更 | `diff --old A --new B --eco-md ECO.md`，查意外改网与波及范围 |
| 按电路 | 大电流用 `pi-audit`，高速用 `impedance`，备料用 `bom-optimize`；手工规划地孔并核对回流，历史 `ground-stitch` 不用来代画 |

## 二、不可违背的核心硬件与四层板 EMC 红线

### A. 原理图设计与选型四条红线
1. **未算清三张总账禁碰画布**：先通过 `design-spec.md` 冻结 **① 电源树与 LDO 结温账 $P_D \times R_{\theta JA}$、② 跨电压域电平隔离账、③ TVS 最大钳位残压 $V_C$ 倒推后级耐压账**（如 `24V` 电磁阀 `SMBJ33CA` 钳位 `53.3V`，续流管必选 `100V SS310SMA` 禁选 `40V SS34`；保险丝必选 `>=33V/36V` 禁选 `16V`）。
2. **严防片内自生电源误灌与特殊脚锁死**：`STM32 VCAP_1/2`、`LAN8720A VDDCR`、`PN532 Pin39 DVDD` 均为片内稳压输出脚，严禁外灌 `3.3V`；双运放空闲半边必接成接地跟随器防自激；MCU 上电高阻期所有驱动基极/使能脚必配默认安全态下拉。
3. **电容介质与电阻功率严格降额**：常通限流电阻功耗 $\le 50\%$ 额定功率（`24V/5.1kΩ` 必上 `1206 1/4W`）；晶振/射频/补偿 pF 电容强制 `50V C0G`；`24V` `uF` 级 MLCC 升 `1206 50V X7R` 防直流偏压暴跌；射频并联预留匹配电容与 `Mark-Point-1mm`（`MARK1..4`）设 `addIntoBom=false, addIntoPcb=true`。
4. **版式、解耦与完美交付死律（未达完美效果禁止交付或进 PCB）**：模块间信号 100% 用 `>>-` `Off-Page-Connector`（`netports == 0, named_wires == 0`）；未使用引脚打 `noConnected` 蓝 `X`；4 脚无源晶振用「对角反对称 4×独立 `GND`」；2 脚排针测试点固定 `rot = 0`（左出双脚零穿体）；直穿 ESD（`USBLC6-2SC6`）必须过顶/过底连续桥接（零冗余 `<->` 端口）；推荐 `"preset": "carbon-a4"` 纯 A4 `#000000` 虚线分区框（`SHORT_DASH` + 10-mil 干净模块间隙；如需细实线共享边框可显式传 `"preset": "a4-solid"` / `frame.zoneStroke: "SOLID"`）与左→右水平解耦拓扑（中文项目采用简洁中文页名，如 `01_USB入口与数字电源`）。**交付或发布云端前必须同时满足：`ERC 0/0`、`pinmux/physics PASS`、原生 `sch-drc 0/0/0`、`sch-audit --strict-opc --strict-visual` 全绿（`delivery_ready: true`，文字/符号/框线/端口/电源地旗标碰撞全为 `0`，`client-project publish` 自动拦截不完美原理图），并导出全页 PNG 对高密区做放大裁剪逐张视觉验净；有任何 1 处重叠、压字、穿体或强耦合乱线一律先修再交！**

> 常规阻容先用 `parts` 查库，显式写入已核实的 MPN、LCSC 编号、容值或阻值与封装。严禁伪造料号、引脚、坐标或检测结论。裸芯片需逐项核验核心供电、射频匹配、USB-C CC1/CC2 独立下拉、浪涌保护和额定值。

### B. 多层板（4L/6L/8L+）布局、布线与 SMT 量产十一条红线
1. **全层 `SIGNAL` 正片 + 多轨分块电源平面 + 零孤岛 `POUR` + 全域缝地（`v3.18–v3.19`）**：4 层默认 `L1 Top / L2 GND / L3 PWR / L4 Bottom`；6 层及以上（如 `JLC06161H-3313`：`L1_SIG / L2_GND / L3_SIG(+GND) / L4_PWR / L5_GND / L6_SIG`）亦支持在 `board_plan.json` 中自由覆写 `routing_layers` / `plane_layers` 与单网自定义 `via_od_mil` / `via_drill_mil`。用 `pcb-inspect --view power --no-split-preview` 审核电源分布。手定分区、回流和过孔，按层检查孤岛与跨缝风险。严禁内层翻负片 `PLANE`。
2. **晶振与屏蔽电感保留 100% 实心 `L2_GND`（ST `AN2867` §7.2 & TI `SLVA477`）**：顶层 `L1` 设 `no-pours`（2D 露出绿色 `L2_GND` 属标准现象），**严禁挖穿晶振或屏蔽电感正下方的 `L2_GND`**；晶振 `L3` 挖空窗外扩包入整圈法拉第地孔环，消除 `~806 MHz` $\lambda/4$ 悬浮谐振条。
3. **`220VAC` 全四层安规挖空 + `pcb slot` 物理铣槽，共地光耦禁割地槽**：仅 `220VAC` 强电继电器触点与 `1500Vrms` 网变次级执行全四层挖空（`RLY` 初次级加开 `1.2~1.6mm` `pcb slot` 齐平四层屏障，四层强弱电净距 `>= 100 mil / 2.54 mm`，过孔距槽壁 `>= 28 mil`）；**无独立隔离电源的共地光耦下方严禁割断 `L2_GND`**！
4. **获准换脚时核对 MCU 四边走向 + `VCAP` 原脚紧贴**：按 PCB 上主控实际旋转角（`Pin 1` 方位）将可换外设（`SPI2<->SPI3`、`USART`、`GPIO`）核对至面朝目标象限的物理边，固定题包不换脚；`VCAP_1/2` 贴死原引脚（`<3.5~9mm` 禁左右互换）。
5. **叠层受控阻抗、TVS 穿焊盘零残桩与 `135°` 差分等长**：用 `agent-eda impedance` 反演真实叠层线宽（如 `JLC04161H-7628` `50Ω` CPWG = `13.26~13.5 mil`；`3313` = `6.31 mil`）；射频并联 `DNP` 电容切向骑线（`Stub = 0.0 mil`）；端口走线直穿 TVS 焊盘中心，直连走廊禁蛇形，芯片侧用纯 `135°` 梯形波配平至 `<= 10 mil`。
6. **后置包含性扇出顺序铁律**：**严禁信号布线前盲打全板去耦过孔笼堵死 QFP**！必须先 100% 闭合双外层普通信号并完成四步 `45°` 美学清洗（`nonOrthogonal=0, acuteAngles=0, singleLayerVias=0`），最后执行满足 `l3_zone.buffer(-18).contains(via)` 的纯 `0°/45°` `>=20 mil` Dog-Bone 扇出。
7. **嘉立创免费工艺、100% 真实 `SYS_LIB` 与 SMT 绿油阻焊堤**：2–4 层板统一 **`>= 24.0 / 12.0 mil`（`0.61/0.305 mm`）**；**6 层及以上高密板（如 `JLC06161H-3313`）直接解锁嘉立创 6 层免费标准工艺 `14.0 / 8.0 mil`（`0.35/0.20 mm`）过孔与 `4.0~4.5 mil` 线宽/线距**，优先采用 `0402` 阻容 + 双面贴装（`--dual-side --compact`）+ 圆角弧形板框（`--corner-radius-mil` / `corner_radius_mm`）；本机嘉立创客户端在线时核准使用客户端后，通过 `ic` 与 `--live` 放 100% 官方 `SYS_LIB` 标准符号与 3D 封装（64/100/144/176 脚四边芯片自动对称阶梯扇出，`client-project publish` 自动按 `450 KB` 分片上传 `.epro2` 突破 1 MB IPC 限制）；普通 2 脚 SMD 焊盘边缘到同网过孔边缘保留绿油阻焊堤防回流焊偷锡立碑。
8. **终局避孔丝印与高密 3D 美学红线（`v3.16`）**：异面避让按**真实通孔焊盘/安装孔**计算（释放电位器/编码器脚间背面洁净区）；按实际电路分组，手定阻容矩阵的位置与间隔。过孔定稿后核对丝印避让，保留 IC、接口、开关、旋钮、TP 和关键阻容标识。正反面放大检查，零碰撞。
9. **调试/烧录口（SWD + UART）左中边缘就近分区**：调试与串口接口优先成组排在 **PCB 左中边带（贴近 MCU 调试脚，远离左下大电流 Buck 热环与右侧强电/射频区）**。
10. **M3 机械安装孔 `r >= 145 mil` 禁铜/螺母圈**：无铜固定孔（`TP1..TP4` / `M3*`）在布局中强制于顶底层预留 `±145 mil`（`r >= 145 mil`）防压碎区，内层同步留 `±115 mil` 去毛刺退距。
11. **双轮磁盘重载幂等与 8 项美学门禁签核（`doc reload` 防误操作）**：`tapeout-signoff` 验证双轮盘面重读拓扑与 DRC 一致（`double_reload_idempotent: true`）；牢记客户端 `doc reload` 内部等价 `save -> close -> reopen`，大改动前必先独立备份。

---

## 三、16 篇实战工程参考手册按需加载路由表（`references/`）

按事实与核查项选读。历史命令与阶段安排不替代上面的自主绘改约束。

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
