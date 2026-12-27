# Agent PCB 设计与复核流程

默认读 [自主绘改指南](../../../docs/AGENT_DRAWING.md)。以下保留历史工艺对照与工具用法。可复用约束和审核方法，禁止调用历史引擎代画。

适用于常规低压两层、四层板的离线布局布线。输入为已校核的原理图、带器件和网络的单板 `.eprj3`、矩形板框和 `board-plan.json`。`auto-layout --board-plan` 保留板框和焊盘网络，在新目录试排并布通所有多焊盘网络，再读回 PCB 出具签核报告。首期验证覆盖顶面装配、外层走线与金属化通孔。

## 1. 从需求得到可画的电路

1. 把供电范围、负载和峰值电流、接口电平/速率、驱动与保护、机械安装及生产工艺记入 `design-spec.md`，运行 `agent-eda spec-check <spec>`。确认接口的工作条件和实际信号名，尤其是接到线缆、电源或机壳的端口。
2. 按器件完整料号和封装核对物理脚、符号、焊盘、电源脚和明确的 NC。验证电路功能后，逐网核对实际连接。现有 `audit --project <path> --spec <spec>`、`physics` 和原理图 ERC 可以提供相应证据。需要从原理图生成板时，在 EasyEDA 专业版同步原理图到 PCB，或用 `eprj3 build` 从明确了器件、引脚和网络的设计数据生成仅布局的种子。 [专业版原理图同步 PCB 规则](https://prodocs.lceda.cn/cn/schematic/design-pcb-design-rule/) · [离线设计格式](../../../vendor/easyeda-eprj3/docs/ai-layout.md)
3. 建立连接器、安装件和外壳的机械基准。确定 PCB 原点、方向、配接面、插拔空间和端子朝向。约束使用 PCB 坐标和 mil。依据优先级与术语见 [PCB 布局布线与签核来源指南](pcb-design-sources.md)。

## 2. 将资料转成约束

| 设计决策 | Agent 要做的事 | 可用证据与实现 |
| --- | --- | --- |
| 选择叠层与制造余量 | 确认下单叠构和完成铜厚。从制造表确认可制造下限，再按板密度、返修和良率确定项目值。按订单条件核查线宽、铜距、孔径、孔环和板边退距。 | `stackup`、`fabrication`。`source.basis` 明确这是订单下限还是项目裕量。 [嘉立创工艺能力总览](https://www.jlc.com/portal/vtechnology.html) · [板厂叠构](https://m.jlc.com/portal/server_guide_36372.html) |
| 固定机械位置 | 先放连接器和尺寸有要求的部件，再按原理图功能划分电源、信号与接口。对照焊盘 1、配接方向和 PCB 原点。 | `anchors` 使用实际位号、坐标和旋转角。排布后回读位置及角度，壳体和插拔空间用外形或 3D 复查。 [嘉立创 PCB 设计学习](https://wiki.lceda.cn/zh-hans/contest/e-contests/basic-training/pcb-design.html) |
| 摆晶振、去耦和稳压外围 | 将器件脚与对应的电容、晶体或反馈分压网络配对。Buck 按拓扑画出两个开关状态的电流路径，优先缩短高频输入旁路与功率开关组成的热环路。分别核查 SW 铜面积、反馈取样点与地回路。 | 用 `proximity` 对指定同网焊盘记录中心距和同层性。实际回路长度及经过的层需读回走线。热环路和 EMC 结论需要对应器件资料及样机证据。 [TI Buck 布局](https://www.ti.com/lit/an/snva721a/snva721a.pdf) · [ADI AN-136](https://www.analog.com/en/resources/app-notes/an-136.html) · [ST AN2867](https://www.st.com/resource/en/application_note/cd00221665.pdf) |
| 关键网络排序及走层 | 先布易受干扰、影响时序或受走层限制的网。按电流、压降或接口目标定宽度，给定允许走层。四层板检查快沿信号下的参考地是否连续，换层时另核对返回路径。 | `nets` 的 `priority`、`min_width_mil`、`layers` 直接影响布线。现阶段成对等长、差分间距和阻抗需要按接口另做检查。 [Altium 路由规则](https://www.altium.com/documentation/altium-designer/pcb/routing) · [TI 快速信号布局](https://www.ti.com/lit/an/scaa082a/scaa082a.pdf) |
| 铜、阻焊、丝印和装配 | 先按层查看铜和回流连接，再用开窗数据检查阻焊桥，检查极性、位号、钢网和装配间距。 | 生成的覆铜边框需在专业版重建。用实际 Gerber 的铜层、阻焊层和钻孔文件交叉验证。 [专业版导出 Gerber](https://prodocs.lceda.cn/cn/pcb/export-pcb-fabrication-file-gerber/index.html) |

### `board-plan.json` 合同

- `schema` 固定为 `agent-eda-flow/board-plan/v1`。`stackup` 使用仓库支持的两层或四层叠构编号，且必须与目标文件的铜层一致。
- `fabrication` 包含 `min_track_mil`、`copper_clearance_mil`、`edge_clearance_mil`、`min_drill_mil`、`min_hole_gap_mil`、`min_annular_ring_mil` 和 `source`。孔边间距由孔中心距减去两个孔半径得到，同网的钻孔也分别检查。`source` 包含真实的 `url`、`section`、`basis`。若数值来自项目取舍，在 `basis` 写明决策及依据。
- `anchors` 可选。每项用 `ref`、`x`、`y`、`angle`。角度为逆时针的 0、90、180 或 270 度。只填有机械或安装理由需要锁住的坐标。
- `proximity` 可选。`moving`、`reference` 用 `位号.焊盘号`，两个焊盘需位于不同器件且同网。`max_distance_mil` 是同层焊盘中心直线距离；穿孔焊盘可与同网表层焊盘配对。实际走线可能比中心距更长。每条带 `source`。
- `nets` 可选。每项用 `name`、`min_width_mil`、`priority`、`source`，可加 `layers`。`[1]` 为只走顶铜，`[2]` 为只走底铜，缺省为 `[1, 2]`。层号按 EasyEDA 数据。用于分配走线层，四层板的内层留给平面。网络必须有至少两个兼容焊盘。

完整样例见 [四层模拟采样](../../../examples/board-plan/analog-sense-plan.json)、[四层 MCU 晶振](../../../examples/board-plan/mcu-oscillator-plan.json) 和 [双层 555](../../../examples/board-plan/555-plan.json)。

## 3. 运行、阅读报告和修复

```text
uv run agent-eda auto-layout --path work/seed --board-plan work/board-plan.json --out work/routed
```

MCP 使用 `eda_auto_layout` 的 `project_path`、`board_plan_path` 与 `out_path`。输出目录须为与输入分开的新路径。每个候选都从原始板生成，最多尝试四次。程序保留一个候选的 `.eprj3`、`layout-report.json` 和 `pcb-audit.svg`，报告记录历次种子、网格、未布通数和 DRC 得分。

| 报告发现 | 处理方法 |
| --- | --- |
| 板框或焊盘网络改变 | 回到原始种子核对 PCB、设计器件及导入脚号，重新生成。 |
| `pad_proximity` 失败 | 查看报告记录的两个焊盘、中心距和位置。检查锚点、封装方向与元件碰撞，然后在新目录重跑。先证实器件的几何可达性，再调整项目指定的预算。 |
| D004 未连通或 `routing.unrouted` 非空 | 先定位网络和端点，检查器件摆放、允许走层、障碍和网格，再选择有依据的布线调整。复跑必须覆盖所有断网。 |
| D001/D002 或孔径、孔距、孔环失败 | 用报告定位并检查单位、制造规则和封装实际几何。同网过孔铜环可以互相接触，钻孔仍须留出板厂要求的孔边间距。增加空间或调整摆位后，以新的输出目录重试。 |
| P10 覆铜未重建 | 核对当前板的铺铜网络和参考层，在专业版副本中重建，随后运行客户端 DRC 并回读报告。 [重建铺铜 API](https://prodocs.lceda.cn/cn/api/reference/pro-api.pcb_primitivepour.rebuildallcopperregions.html) · [客户端 DRC](https://prodocs.lceda.cn/cn/pcb/design-check-drc/) |

默认 `ok` 表示读回 PCB 验证板级约束、原理图与 PCB 逐脚网表，以及离线 DRC。装有兼容的嘉立创 EDA 专业版时，可加 `--native-verify`，MCP 传 `native_verify: true`。命令会在临时副本先核对并同步网表，再对已通过离线验收的候选重建铺铜、运行客户端 DRC、保存、重新打开复查，通过后将 `board-plan-gerber.zip` 一并输出。

```text
uv run agent-eda auto-layout --path work/seed --board-plan work/board-plan.json --out work/native-routed --native-verify
```

原生同步后会重新对比板框和逐脚网络。网表或板框变化需要先核查，客户端失败会反映在 `signoff.native` 和命令退出码中。最终制造交付继续核对 `pending_evidence`，包括订单工艺、实物输出的铜与阻焊几何以及硬件性能。复杂板型、高速差分、射频、安规与特殊制程按项目专项处理。

## 4. 用干净输入重跑验收

```text
uv run python scripts/run_board_plan_examples.py --out-dir out/board-plan-proof
```

三块参考板从无走线状态出发。检查双层 555 的 18 个连接、四层采样板的 7 个连接、四层 MCU 示例的 22 个连接。完整运行要求三份离线 DRC 均为 `routed` 且 100 分，板框和焊盘网络未变，方案检查全部通过。MCU 示例还检查了晶振、两颗负载电容的摆位和两条晶振网只走顶层。
