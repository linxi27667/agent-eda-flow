# Agent 自主绘改

从现有资料出发。Agent 负责选料、分区、位置、走向、换层与返工。工具只执行明确几何并核对结果。旧版自动布局、布线、寻路、优化和自动修复均不用于此流程。既有工程只读，保留设计源文件，每次写到新的同级目录。撤回时回到上一份输入。

## 只查正在处理的信号

先看整板和功能页，再追供电、使能、复位、启动与接口。从端点或精确网名开始，二选一。命令在仓根运行，Python 3.11+ 优先导入本仓 `src`，写工程另需 Node 18+，PCB 局部图需 NumPy。以下 PowerShell 片段使用当前环境的 Python。

```powershell
$env:PYTHONPATH = (Resolve-Path ./src).Path
$env:PYTHONUTF8 = '1'
$work = Join-Path ([System.IO.Path]::GetTempPath()) ('eda-' + [guid]::NewGuid().ToString('N'))
$demo = 'examples/manual-link/design.json'
python -m agent_eda_flow.cli parts --resolve C25804
python -m agent_eda_flow.cli draw-sch --design $demo --geometry
python -m agent_eda_flow.cli draw-sch --design $demo --out "$work/s1"
python -m agent_eda_flow.cli signal --path "$work/s1" --pin R1.2 --views "$work/s1-view"
python -m agent_eda_flow.cli sch-audit --path "$work/s1" --strict-opc --strict-visual
```

这是[两颗电阻的离线练习](../examples/manual-link/design.json)。新项目自行定义器件和画法。已有工程可直接把 `--path` 指向单板工程或压缩工程，也可指向含 `electrical_topology.json` 的目录。只有原理图时仍能读引脚。题包按同源标识关联 `bom_and_variants.json`、`symbols_local.json` 和 `footprints_local.json`，仅有局部毫米坐标时省略 `--views`。PowerShell 中带美元符号的网络用单引号，防止变量替换。

- `nets` 按网络分别列端点，`links` 给出跨网元件、另一脚与供电支路。题包声明串联与根据双脚无源件推测的串联分开显示。无源件候选不证明功能或导通。遇到电源、地、未装件和冲突不再穿越；工程电源角色依网名推测，逐项确认。以 `--hops 0` 限当前网，默认 3、最高 8；最多 32 网，每网 32 端点，留意 `omitted` 和 `warnings`。
- `symbols[].tip` 是原理图页脚尖，`pads[].xy_mil` 是工程板上焊盘，`pad_centres_local_mm` 是封装局部中心。工程实装未知时不能据 BOM 收录推定实装。对照料号、原厂手册页、脚号、焊盘编号、封装本体、方向和工艺。固定输入不换料、不换脚。自由设计可用 `parts --query 10k --package 0603` 和 `lcsc-pins` 复查。目录命中不证明现货或官方实时核验。
- 当原理图和 PCB 网名不同，只有板上自动生成名与原理图的完整引脚集合一一对应、至少两端且无同号焊盘冲突时，查看器才推断 `pcb_net`，并标记 `pcb_match`。可从原理图名称、该板网名或脚号查询。读图不会改网，写入分色与铜线仍使用核对后的 PCB 原名。
- `board.line_total_mil` 只加总解析到的直线段，含支路，不含孔深。分组是几何估计，复杂网络或重复焊盘可能未测。查看层、未接组、线段和过孔 ID，再追实际收发路径与参考面。前 32 个 ID 用完后，用 SDK 的 `parse_pcb_from_docs(load_project_docs(path))` 查看完整列表。
- `--views` 写到工程外的新目录。SVG 以真实线段、符号包围框和脚尖着色定位，PNG 是局部多层叠加。颜色仅为本次观察。检查实际间距、层叠和阻抗时分层复核，禁止将定位视图当作原生截图或审图结论。

## 原理图风格与实际动作

优先看用户认可的整页和一处放大图，沿用分区、线序、标注与密度。按实际电路左进右出。串联件直接放在通路上，保护、滤波与上拉靠近作用点，电源和信号分区。默认紧凑中文 `carbon-a4` 视觉风格，1170×825、黑色 `SHORT_DASH`、分区留 10 个图纸单位。大封装物理超幅才用 A3。多排退耦错开旗标，两脚测试排针取 0° 左出，密脚 IC 远端合并电源干道。**模块化边界与走线清爽度铁律（`G_SCH18` / `G_SCH19`）**：① **同框短实连、跨框语义标签不穿墙**：同一黑色 `SHORT_DASH` 功能分区框内用短直正交实导线直接相连；**严禁拉长绿线穿透黑色虚线框边界**（含左框穿右框、下框穿顶框或横穿无关中间框），同信号链优先合并进同一框，跨模块信号必须在两端引脚外侧引出整洁短线（20–30 单位）+ 语义网络标签解耦；② **连接器与穿通型 ESD 禁绕背画大绿环**：对 Type-C 24P / HDMI 等左右双排连接器与 `ESD5304D` 等穿通型 ESD，严禁围绕器件上下左右画 `>= 3` 层同心大绿环或制造单页 `> 12` 次无节点十字交叉，应通过顺引脚排序、符号镜像或左右分侧短线语义标签独立出签。

| 操作 | 显式输入 |
| --- | --- |
| 选件 | `parts[].id/symbol/footprint/mpn/lcsc/value/pins`。**能联真机时，所有芯片、LDO、隔离电源、光耦、连接器、二极管、保险丝、按键开关优先用 `ic` + `lcsc` + `--live` 拉取立创官方 `SYS_LIB` 标准化符号与真封装**；离线无客户端时，2 脚分立器件须用内置标准图形预设（`RES`/`CAP`/`IND`/`DIODE`/`LED`/`FUSE`/`SWITCH`/`TEST_POINT`），自定义多脚块也绝不允许隐藏引脚号/引脚名的无字空白红框（受 `G_SCH17` 与 `sch-compose` 严格模式硬拦）。缺库时说明缺口，禁造引脚与假 `C99*` 编号。 |
| 位置与转角 | `sch.place[位号] = [x,y,逆时针角度]`，90° 整倍数。左下原点，Y 向上，1 图纸单位为 10 mil。先用 `--geometry` 看本地 `at` 和绝对 `sheetAt`。 |
| 分页与框 | `sheets` 为页数，`sheetNames` 为中文页名，`blocks[].sheet` 从 1 起。按块序号填 `sch.frames` 的左下和右上边界。标题默认下移 14，可设 `frame.zoneTitleInset`。 |
| 导线 | `sch.wires[]` 填 `net`、正交 `points`，多页写明 `sheet`。每个接点、脚尖和 T 结都要显式分段。整 10 格点对齐（禁 `<=2.5` 单位微短断头线），**同模块分区框内关联器件必须用短直实导线直连，跨黑色 `SHORT_DASH` 模块框严禁长绿线穿墙（`G_SCH18`），改用两端引脚外侧 20–30 单位短线 + `label: true` 语义网络标签解耦**；左右双排连接器与穿通 ESD 左右分侧短线出签、零绕背大绿环（`G_SCH19`）。**禁止用同框 OPC 断线贴纸（`G_SCH14`）或裸 `RES`/`CAP`/`IND` 占位值（`G_SCH16`）冒充完整原理图**。 |
| 端口与旗标 | `sch.ports[]` 填 `net, sheet, at, kind, direction`，**仅用于真正的跨页信号**；左侧端口本体朝外用 `[-1,0]`，右侧用 `[1,0]`；`kind` 另选 IN/OUT/BI。同页跨模块信号优先用短线语义网络标签（`label: true`），不滥用 `>>-` OPC。所有地网（`GND`/`GND_ISO` 等）与电源轨必须用原生 `sch.flags[]` 的 up/down 旗标符号，**禁止用 OPC 冒充接地/供电符号（`G_SCH15`）**。热点落在线端。 |

### 0-Token 原理图确定性排布尺子（`sch-compose` / `eda_sch_compose`）

当多页工业板包含大量串联链、退耦梳、分压网络与多脚 IC 外围时，不必手工反复试算上百组坐标。可使用 `agent-eda sch-compose`（MCP 工具 `eda_sch_compose`）作为与 `draw-sch` 协作的**确定性坐标排布尺子**——它**绝非黑盒自动设计器**，不选料、不造脚、不改网名，只严格按 Agent 在 `agent-eda-flow/sch-compose/v1` JSON 中显式声明的器件清单、分页 Bento 子框与子电路图元，通过两遍真实 `draw-sch --geometry` 引脚尖查询，一次输出整 10 格点对齐、T 结拆段、避让 A4/A3 标题栏、原生 `POWER`/`GND` 旗标与真实可见参数值的标准 `draw-sch` JSON（`--emit-design` 可随时审查或手改微调，传 `--out` 同步建图并跑 `sch-audit --strict-opc --strict-visual`）：

- 支持的子电路图元：`series_chain`（水平串联链+竖直旁路）、`cap_comb` / `shunt_array`（退耦电容梳）、`divider`（竖直分压/按键上拉/LED 串接+可选并联滤波电容）、`ic_fanout`（多脚 IC 真实几何外引+局部 `bridge`/`series`/`shunt`/`pull` 附挂件+同侧电源合并+左右分侧短线出签 `dual_side_net_labels: true`）、**`esd_column`**（教材级独立 ESD 防护分栏：纵向堆叠多颗 `ESD5304D`/`USBLC6`/`SRV05-4`，左右双侧对称短签 + 双侧本地 GND 旗标，彻底消除 ESD 绕环）、**`butterfly_fanout`**（高密双排连接器/PHY 双侧蝴蝶扇出：左右分侧短签+可选 `stagger_step` 错位+双侧本地供电汇流，`G_SCH19 = 0`）、`cell_row` / `cell_grid`（多通道规则克隆行/网格）、`place` + `connect` / `wires` / `flags` / `ports`（显式摆位与避障正交格点连线）。单段可见 `NET` 短签精确锚定自由线端（`L010 = 0`，开箱即得 `Lint 100/100`）。
- **模块化边界自动解耦**：支持 `modules`（与 `blocks` 等价）声明黑色 `SHORT_DASH` 功能分区框，默认启用 `cross_module_net_labels: true`（可显式设 `cross_module_mode: "net_label" | "opc"`）——**同模块框内强制短直实导线相连，跨模块框边界自动在两端引脚外侧引出 20–30 单位整洁短线 + 清晰 `NET` 语义标签（零穿墙线 `G_SCH18 = 0`），跨页信号自动升格为 `>>-` OPC，电源/地永远用原生旗标**。验收时可追加 `sch-audit --strict-opc --strict-visual --strict-craftsmanship` 一次核验 `G_SCH1..G_SCH19`。

```powershell
python -m agent_eda_flow.cli sch-compose --spec board_compose.json --emit-design board_design.json --out "$work/s1" --json
```

```json
{
  "schema": "agent-eda-flow/sch-compose/v1",
  "name": "power-entry",
  "sheets": 1,
  "sheetNames": ["01_24V输入保护"],
  "power_rails": ["24V_PROT"],
  "gnd_rails": ["GND"],
  "parts": [
    {"id": "F1", "symbol": "FUSE", "footprint": "R0603", "value": "3A", "pins": {"1": "24V_RAW", "2": "24V_PROT"}},
    {"id": "C1", "symbol": "CAP", "footprint": "C0603", "value": "10uF/50V", "pins": {"1": "24V_PROT", "2": "GND"}}
  ],
  "blocks": [{
    "sheet": 1, "title": "24V输入防反与滤波",
    "items": [{
      "type": "series_chain", "refs": ["F1"],
      "shunts": [{"net": "24V_PROT", "ref": "C1", "to": "GND", "dir": "down"}]
    }]
  }]
}
```

同一电路返工，修改自己的设计源 `rev.json` 后执行 `python -m agent_eda_flow.cli draw-sch --design rev.json --base "$work/s1" --out "$work/s2"`。此命令重建独立原理图，不原地修改任意原生工程，不带回既有 PCB 或手写旁注。`--base` 从磁盘重开对照可解析的逐脚网名与 BOM 属性，连同整网改名也拒绝。缺源文件时先用 `signal` 审图，保留原工程。不要把旧 `sch-build` 的规格文件直接当作显式绘图输入。

明确不连接的脚要先查器件定义和项目要求，再写成 `NC`。空串不能代替正式的不连接标记。构建因 ERC 失败时，命令会列出前 12 条错误，按器件和脚号修复后再建副本。原生库可在重导入时分配新封装编号，`--base` 比较能解析出的封装标题、记录内容和原有 BOM 属性。遇到同名异形或无法定位的封装，回到原生库核对，禁止靠改名放行。

**进 PCB 前必须逐项确认。** 整板 BOM 和逐脚网表一致、ERC 0/0、PinMux 与 physics PASS、原生 sch-drc 0/0/0、严格 sch-audit 的 passed 和 delivery_ready 均为真，零 Netport、碰撞、压字和穿体。授权后用 `client-verify --path PROJECT --doc sch --no-rebuild-pours --screenshot-dir NEW_DIR`，重开看全页并逐一放大密集区。全部通过并经用户确认才可进 PCB。夹具、离线检查和进度字段不提供这种确认。

## PCB 副本、量测与返修

以下仅验证独立夹具上的编辑动作。正式工程先核实批准的原理图版本、板框、固定件、实际叠层和工厂规则。单板解包目录中应有一个 `.eprj3` 和一个 `pcb/*.epcb2`。保留原文件。

```powershell
python -m agent_eda_flow.cli eprj3 build --design $demo --dir "$work/p0"
python -m agent_eda_flow.cli draw-pcb --path "$work/p0" --patch examples/manual-link/actions.json --out "$work/p1"
python -m agent_eda_flow.cli signal --path "$work/p1" --net LINK --views "$work/p1-view"
python -m agent_eda_flow.cli pcb-inspect --path "$work/p1" --view nets --net LINK --no-split-preview
python -m agent_eda_flow.cli eprj3 netcheck --dir "$work/p1" --json
```

[动作示例](../examples/manual-link/actions.json)有意只画两段线和一个通孔，保留两条 D004 未通报告。实际落笔按网络逐组画，必要时脚本批量生成明示坐标。

- PCB 使用源工程绝对 mil，1 mil = 0.0254 mm。顶层可选 `units`（默认 `"mil"`，也可设为 `"mm"`）；不带 `_mil` 后缀的新增几何坐标与尺寸（`pours[].polygon`、`regions[].polygon`、`cutouts[].polygon/vertices`、`outline.size/polygon/corner_radius`、`placements.<REF>.silk.x/y/font_size`）按 `units` 换算为 mil，显式带 `_mil` 后缀字段始终按 mil 解析。位置为封装原点，角度逆时针。板面 1/2 对应顶/底，内层用工程的活动铜层 ID。坐标保留 0.001 mil、角度 0.01°。翻面后核对镜像、脚 1 和丝印。
- `placements` 支持 `pos_mil, angle, layer_id, silk, follow_silk`，省略字段保持原值。移动默认不带走铜线与丝印（**零连带破坏**，`follow_silk` 严格默认 `false`）；当某器件显式传入 `silk: {x, y, angle?, mirror?, visible?, font_size?}` 时精确设置丝印，或显式传入 `follow_silk: true`（或顶层 `"follow_silk_for_moved": true`）仅对本次显式移动的器件按 `(dx, dy)` 联动平移其 Designator 丝印并同步顶/底丝印层，绝不挪动任何未指定器件的丝印。逐段核对旧线，需要时用 `remove_track_ids`、`remove_via_ids` 精确移除未锁定对象。`tracks` 按相邻点拆段，`vias` 只写普通通孔。颜色用 `colors` 指定已有网络与 `#RRGGBB`，只改该网颜色属性。
- 全部显式物理基元均走同一套 Fail-Fast 预检 + 写后重开回读契约：
  - **`stackup`**：显式激活 2/4/6/8/10/12 层铜层并同步层名与角色：`{"copper_layers": [1, 15, ..., 2], "layer_names"?: {"15": "GND02", ...}, "layer_roles"?: {"15": "GND_PLANE", "16": "SIGNAL", ...}}`。同批次的 `tracks`/`pours`/`vias` 立即识别新激活铜层，6L+ 自动适用 `14/8 mil` 过孔工艺底线；若尝试关闭仍含未删铜线/铜皮的内层则直接拒写。
  - **`fab_rules`**：显式同步至原生 `.epcb2` `RULE` 记录（`SAFE` / `TRACK` / `RADIUS` / `OTHER` / `DIFFER_ENTAIL`），支持 `copper_clearance_mil`、`min_track_mil`、`min_drill_mil`、`min_annular_ring_mil`、`min_hole_gap_mil` 与可选 `diff_rules`（支持单对象更新默认差分规则，或**对象列表**写入多组命名阻抗规则，如 `80Ω/85Ω/90Ω/100Ω`：`[{"name": "LPDDR5_80R", "impedance_ohm": 80, "min_width_mil": 3.5, "default_width_mil": 4.4, "min_gap_mil": 3.6, "default_gap_mil": 3.6, "max_skew_mil": 10.0}, ...]`），写后重开回读断言 `fab_rules_readback`。
  - **`pours` / `remove_pour_ids`**：显式铺铜多边形。每条必选 `net`（须在源板焊盘网表中存在）、`layer_id`（须在活动铜层 ID 内）、`polygon`（≥3 有限点且面积 > 0）、`name`（非空字符串）；可选 `order`（默认 0）、`fineness`（≥1，默认 3）、`keep_island`（默认 `false`）、`force_rect`（默认 `false`）。`remove_pour_ids` 校验源板 `POUR` 记录存在、无重复且未锁定。
  - **`outer_layer_gnd_pour`（Wave 7.6 · 大厂 6L–12L 护栏式顶底层防翘曲/散热 GND 铺铜）**：传 `"guarded"` 或配置对象 `{"mode": "guarded", "net": "GND", "layers": [1, 2], "edge_inset_mil": 16, "hs_clearance_mil": 18, "crystal_clearance_mil": 20, "slot_pullback_mil": 16, "keep_island": false, "inherit_keepouts": true}`。自动从板框内缩生成去死铜（`keep_island: false`）顶底 GND 铜皮，自动为表层高速差分对（默认 `18 mil`）与无源晶振（默认 `20 mil`）生成 `PROHIBIT ["COPPER", "POUR"]` 大退距护栏（实机 `V4.1.128` 必须含 `COPPER` 才真正退让外层覆铜，且不含 `TRACK`/`VIA` 故原生 DRC 0 `Region Error`），并自动继承 RF 天线/RJ45 副边/板槽全层禁铺区，兼顾 SI 与大厂防翘曲散热质感。
  - **`regions` / `remove_region_ids`**：显式禁布区 Keepout。每条必选 `layer_id`（须为源板有效层 ID）、`polygon`（≥3 有限点且面积 > 0）、`prohibit_types`（非空枚举列表：`COMPONENT`/`VIA`/`TRACK`/`FILL`/`COPPER`/`PLANE`/`POUR`/`ALL`，禁重复）；可选 `name`、`locked`（默认 `true`）。`remove_region_ids` 逐 ID 校验源板 `REGION` 存在且无重复。
  - **`cutouts` / `clear_existing_cutouts`**：显式板槽/挖空 Slot（层 12 实心挖空）。每条二选一传入 `polygon`（≥3 有限点且面积 > 0）或带圆角 `vertices`（`[x, y]` 或 `[x, y, radius>=0]`），可选 `name`、`locked`（默认 `true`）。`clear_existing_cutouts` 默认 `false`，绝不默认清源板槽。
  - **`outline`**：可选显式板框修改，不传则 100% 保持源板框不动。二选一传入 `{"polygon": [[x,y], ...], "corner_radius"?: r}` 或 `{"size_mil": [w,h], "corner_radius_mil"?: r}`（亦支持按 `units` 换算的 `size` / `corner_radius`，圆角须 `< 0.5*min(w,h)`）。
  - **工匠画笔扩展（Wave 7.5.1 · 全显式可选，绝非限制创造力的教条）**：
    - **`via_tented`（或 `fab_rules.via_tented` / `via_top_expan_mil` / `via_bot_expan_mil`）**：置 `true` 将 `["RULE","SOLDER","solderMaskExpansion"]` 的 `viaTopExpan`/`viaBotExpan` 同步为 `-1000`（9/9 商业板默认过孔全盖油防连锡），亦支持单孔 `top_solder_expan_mil` / `bot_solder_expan_mil`；
    - **`fills` / `remove_fill_ids`**：显式实心/圆角功率铜块 `FILL`（如 Buck `SW`/`VIN`/`VOUT` 短粗铜块），每条填 `net`、`layer_id`、`polygon` 或 `vertices`，可选 `name`、`fill_style`（默认 `SOLID`）、`width_mil`、`is_bridging_copper`、`locked`；
    - **`silk_texts` / `remove_silk_text_ids`**：显式放置独立粗体功能丝印 `STRING`（如 `USB`/`BOOT`/`RST`/`3V3`/`SDA`/`SCL`），填 `text`、`layer_id`（3/4）、`pos_mil`，可选 `font_size_mil`（默认 40）、`stroke_width_mil`、`bold`（默认 `true`）、`angle`、`origin`、`mirror`（默认 `false`，匹配原生 V4 行为）、`font_family`；
    - **`hide_designators`**：显式批量隐藏密集 `0201`/`0402` 碎位号，支持传入位号数组 `["C1", "R1"]` 或过滤对象 `{"packages"?: ["0201"], "refs"?: [...], "keep_refs"?: ["U1", "J1"], "all"?: false, "visible"?: false}`；
    - **手术刀式禁铜微缝**：`regions` 接受面积 `>= 0.001 mil²`（包含 `<= 5 mil` 窄微缝与直径 `<= 30 mil` 微圆 `PROHIBIT COPPER`）用于切断细长死铜颈部；
    - **泪滴（`TEARDROP`）诚实说明**：原生 EasyEDA Pro `.epcb2` 将泪滴存为绑定精确 `[pad_id, track_id]` 的预计算 `ARC` 多边形，底座暂不凭空捏造 `TEARDROP` 弧段（需要时请在原生客户端内一键添加泪滴后再导 Gerber）。
- 重开比较目标记录、叠层与规则、线孔/铺铜/铜块/禁布区/挖空/板框/丝印与位号显隐几何及焊盘网络，返回 `stackup_updated`、`layer_names`、`layer_roles`、`fab_rules_updated`、`fab_rules_readback`、`added_pours`、`removed_pours`、`added_fills`、`removed_fills`、`added_regions`、`removed_regions`、`added_cutouts`、`added_silk_texts`、`hidden_designators`、`updated_silkscreens`、`outline_updated`、`board_bbox_mil` 统计；拒绝网名拼错、未授权字段、退化多边形、锁定对象、无效层、重复落笔及离线检查发现的新增异网接触（`D001 gapMil=0`）。底层会重排目标 PCB 的 ticket。原工程保持不变。返回父副本即可撤回。

### 两阶段丝印流程与 `Candis` 纯净红铜配色规范（Wave 7.7）

1. **两阶段丝印流程（Stage A → B → C，严禁边摆件边塞功能丝印）**：
   - **阶段 A（布局冻结）**：达成器件本体/焊盘/白框零重叠与防粘连（`P21` `silk_bbox` 建议净距 `>= 2.0 mil`，零 `< 0` 交叉）、双面可焊性与 **`P26` 100% 3D 标准化**（`pcb-audit --strict-3d` 校验 `MISSING_3D == 0`；带 LCSC `C` 编号阻容感在 `--live` 优先走 `SYS_LIB` 水化，离线模板通过 `passive-3d.js` 绑定官方 3D 模型），先隐藏细碎阻容位号（`hide_designators`），**暂不摆放功能丝印 `STRING`**。
   - **阶段 B（布线与铺铜）**：完成关键高速差分/50Ω RF、100% 全网连通、护栏式外层 GND 铺铜（`outer_layer_gnd_pour: "guarded"`, `keep_island: false`）、缝合地孔与功率实心 `FILL` 铜块。
   - **阶段 C（统一丝印终审）**：在真实空余蓝油/绿油区统一落位产品级独立 `STRING` 功能丝印（如 `USB-C PD`、`24V IN`、`BOOT`、`RST`），跑通升级版 **`S4`（含全部 `layer_id in {3, 4}` 独立 `STRING`）** 零压焊盘/零压过孔/零压本体白框/零互撞硬门禁，并实拍真机 3D 四视角验真。
2. **`Candis` 纯净红铜配色规范**：
   - 顶层铺地与功率 `FILL` 铜皮默认均保持原生红铜（`specialColor = null`），**严禁把大块电源铜皮或焊盘刷成黄/青/橙色补丁**（避免喧宾夺主、淹没真实走线层次）。
   - 全板仅保留**双色高亮**：高速差分对（`#00FF00`）与 `50Ω` RF 走线（`#FFFF00`）。

### 四个显式视觉检查点与商业板可选启发技巧

以下检查点帮你尽早发现 3D/装配/铺铜瑕疵；右侧商业技巧源自 9 块开源标杆板的量化共识，**仅为可选启发，绝非限制自主思路的死规则**：

1. **检查点 ① · 摆件后、未布线前**：先跑 `pcb-audit` + 2D 红标叠加图（`render_dfm_overlay_view`）+ 3D 顶底图（`client-verify --doc pcb --capture-3d`），核查旋转 OBB 净距、边缘连接器齐边/悬空及 M2–M4 禁布环（中空连接器如 TF-PUSH/RJ45/FPC/USB 腔体可合法容小阻容，仅须保焊盘电距）；
2. **检查点 ② · 电源铜块与主干后**：分层复查 Buck 短粗 `FILL` 铜块与多孔并联簇（如 `2×2`/`2×3` 免费孔）、地孔回流及高频/高速走线空间（允许 `45°`/`±135°` 紧凑 RF 切换与 45° 旋转 LQFP）；
3. **检查点 ③ · 外层铺铜与去碎铜后**：顶底外层大胆铺地铜（`keepIsland: false`、5–6 mil 铜皮间距），已通过地孔/焊盘牢牢接地的多块外层铜皮是正常商业工艺；仅针对真正 0 过孔悬浮死铜或细长未缝合尖刺补地孔或用 `<= 5 mil` 手术刀微缝 `PROHIBIT COPPER` 切断；
4. **检查点 ④ · 终审真机 3D 自挑刺**：全板签核前在只读副本实拍真机 3D `top`/`bottom`/`iso`/`bottom_iso`（自动裁黑边并恢复原 PCB 标签页，绝不保存修改），肉眼复核无叠压/悬空/反字，按需隐藏密集 `0201` 位号并补粗体功能丝印（`silk_texts`）与 `via_tented: true`（`-1000`）。

### 「七分布局、三分布线」IPC-7351 布局铁律（`P21`–`P26` 门禁）

布局质量直接决定可布通性、可焊性与返修性。**当没有外壳/结构硬尺寸约束时，先按功能模块聚簇并累加真实 `L48`/`L3` 封装包络（含边缘连接器与安装孔禁布环），再确定合理板框尺寸**；摆件前先用 `signal` 或 `pcb-inspect --view components` 读取真实 `body_bbox_local_mil`、`silk_bbox_local_mil` 与四边相对原点偏移（`origin_to_edge_mil` / `edge_alignment`），算准齐边/沉板坐标。高质量无碎铜且缝合孔合理的外层/顶层铺铜完全值得鼓励（底座不设僵化的“禁外层铺铜”或空白率硬阻断；布局健康度画像仅为只读诊断指标）。进入布线前，**必须先过 `P21_PLACEMENT_DFM_CRAFTSMANSHIP`（含 `P22`/`P23` 物理门禁）与 `S4` 丝印检查**：

1. **同面 SMD 异件净距 `>= 12 mil`**：同面任意两颗不同器件的焊盘/本体包络净距 `< 8.0 mil (0.20 mm)` 判 `error` 硬拦截（回流焊连锡、立碑、无法返修），`8.0–12.0 mil` 判 `warning`（豁免空心散热器框/机械定位件）。
2. **去耦/阻容排距预留 `>= 28 mil` 过孔街道**：成排 0402/0603 阻容行间预留 `>= 28 mil`（至少 `>= 24 mil`，足够落一颗 `14/8 mil` 过孔 + 双侧阻焊坝），避免 `< 24 mil` 二维“焊盘死锁”（`passive_via_channel_pitch`）。
3. **M2/M2.5/M3/M4 安装孔外扩 `>= 55 mil` 螺钉头禁布环**：双面（Top + Bottom）所有 SMD 器件必须远离安装孔/铜柱外环 `>= 55 mil`（`P21` 以 `50.0 mil / 1.27 mm` 硬门禁拦截，防拧螺钉压碎短路）。
4. **丝印位号 `0` 互撞、`0` 压本体**：同层位号文字包围盒禁止互相重叠（`S4_SILK_OVER_SILK`），禁止落入相邻器件本体或焊盘区域（`S4_SILK_OVER_BODY`），底层必须镜像对齐。
5. **批量阻容阵列优先用 `pcb-ruler place_array`**：显式指定 `refs`、`origin_mil`、`side`、`rotation_deg`、`cols`、`body_gap_mil`（默认 `14.0 mil`，硬底线 `>= 10.0 mil`）、`row_gap_mil`（默认 `28.0 mil` 过孔街道）与 `silk_side`（`N|S|E|W|auto_clear`），由尺子生成等距坐标与无碰撞丝印，并基于 `_BoardObstacleIndex` 实时核验已有器件 `>= 12 mil`、圆角板边、`11.8 mil` 槽孔与安装孔 `+50 mil` 螺钉禁布区（撞障直报坐标，绝不自动乱搬）。

### 大师级显式 PCB 制图尺子（`pcb-ruler` / `eda_pcb_ruler`，零黑盒寻路！）

**严格铁律**：**严禁在板级脚本中手写 `heapq` / A* 网格寻路器或迷宫求解器**（网格寻路会产生锯齿阶梯、非 45° 斜线与怪异绕圈，被 `P20` 工艺审计直接点名）。**防空烧平台期止损铁律（Wave 7.6）**：当连续 **3 轮**布线迭代净增全连通网 **`< 1%`** 时，**强制立即止损**——封盘当前峰值检查点，禁止在冻结布局与纯通孔叠层上继续盲目拆装重排空烧步数，立即输出物理根因诊断（布局解堵 / 盲埋孔 / 内电重划 / 层数扩容）供架构决策！批量排布阻容、画多线总线、多对高速差分、QFN 奇偶错位扇出、过孔口袋扫描、零损冗余剪枝、去耦扇出、屏蔽地孔围栏与修线光滑，**必须走标准大师级显式制图闭环**：
`place_array` / `place_relative` → `bundle_inspect` / `via_pockets` → `qfn_escape` / `diff_bundle` / `bus_river` / `power_fanout` / `via_fence` → `prune_redundant` / `gloss` → `pcb-audit --text` 复查 **`P20`–`P25`** + 2D/3D 肉眼终审！

全部 14 个确定性模式（复用于单一 CLI `pcb-ruler` 与单一 MCP 工具 `eda_pcb_ruler`，47 MCP 冻结）：

- **`via_pockets`（确定性过孔口袋空间扫描，零寻路）**：按显式 `bbox_mil`、`layers`、`stride_mil`、`via_od_mil`/`via_drill_mil`、`clearance_mil`（含 `4.0/3.5 mil`、`11.8 mil` 槽孔、板边、Keepout 与 `P4` 阻焊坝）与可选 `inside_polygon`、`near_mil`、`find_pairs: true`，秒级返回全部实证空闲单过孔口袋与差分双孔配对口袋坐标。
- **`prune_redundant`（拓扑连通守恒零损冗余剪枝）**：基于 Union-Find 严格验证每一步删除（按线长降序）100% 保持原网络焊盘连通分量与铜皮锚孔不变，自动保护命名/检测差分对、无源晶振、供电地网与锁定对象，精准吐出 `draw-pcb` 可直接应用的 `remove_track_ids` / `remove_via_ids` 瘦身补丁。
- **`qfn_escape`（QFN/LQFP 奇偶双排错位逃逸扇出）**：按芯片四边（`N/S/E/W`）线性排序外围 SMD 引脚，偶数脚走近排（默认 `26 mil`）、奇数脚走远排（默认 `46 mil`），轴向短颈直出 + 可选 45° 外扩错位打孔，内置真实板障与 `P4` 阻焊坝防呆，直接化解 `0.4 mm` 细脚 QFN 堵死痛点。
- **`place_relative`（相对锚点装配尺子，零自动布局）**：Agent 显式指定 `anchor_ref`（或 `anchor_bbox_mil`）、目标 `refs`、`side`（`N|S|E|W`）、`align`（`start|center|end`）、`rotation_deg`、`spacing_mil`（按真实旋转 OBB `L48 body_bbox` / `L3 silk_bbox` / `pad` 紧贴计算），经 `_BoardObstacleIndex` 精确校验并直报冲突坐标（绝不自动乱搬）。
- **`place_array`（IPC-7351 显式阵列排布尺子）**：Agent 显式给定 `refs`（或带 `footprint`/`body_w`/`body_h` 清单）、`origin_mil`、`side`（`"top"|"bottom"`）、`rotation_deg`、`cols`、`body_gap_mil`（默认 `14.0`，硬底线 `>= 10.0`）、`row_gap_mil`（默认 `28.0` 预留 `14/8` 过孔街道）与 `silk_side`（`"N"|"S"|"E"|"W"|"auto_clear"`），按真实器件尺寸生成整齐等距 `draw-pcb` `placements` + 无碰撞 `silk`，并基于 `_BoardObstacleIndex` 实时核验已有器件 `>= 12 mil`、板边、`11.8 mil` 槽孔与 M3 安装孔 `+50 mil` 机械禁布区（冲突精确上报，绝不自动搬动）。

- **`bundle_inspect`（规划“眼”）**：只读分析目标 `nets` / `pairs` 的物理端点、自然无交叉线序（`natural_crossing_count` + `recommended_net_order`）、区域内真实板障（焊盘/过孔/同层线/禁布区/原生 `11.8 mil` 槽孔/内层电源分割线），传入 `render_png` 时零依赖渲染带 `200 mil` 坐标网格、清晰 `REF.PIN` 标签与分色高亮的高清规划 PNG。
- **`bus_river`（多线并行总线丝带）**：按显式 `waypoints`、有序 `nets`、`layer`、`track_mil`、`gap_mil`、可选 `starts`/`ends` 与 `match_bay`（135° 私密通道无碰撞等长湾），生成同心 45° 弯折、单调对称 45° 扇入扇出与逐网长度/偏斜表 + 真板障碰撞明细。
- **`diff_bundle`（多对高速差分高速公路）**：按显式 `waypoints`、有序 `pairs`（2–12+ 对）、`track_mil`、`pair_gap_mil`、`bundle_gap_mil`（如 3W 隔离）、可选 `starts`/`ends`、`return_vias` 与 `phase_comp`，同步生成紧耦合平行差分公路、逐对耦合率/对内与对间偏斜指标及真板障碰撞明细。
- **`power_fanout`（去耦/电源/地短扇出）** & **`via_fence`（屏蔽地孔围栏）**：`power_fanout` 仅检查显式罗盘方向（`auto_clear|N|S|E|W|NE|NW|SE|SW`）的短出线+打孔，无法落孔如实列 `blocked`；`via_fence` 沿显式折线或封闭多边形按 `pitch_mil`/`offset_mil`/`side` 放置屏蔽缝合地孔并跳过阻挡点。
- **`gloss`（纯几何 45° 光滑与去阶梯，零重布）**：对显式 `nets`/`layers` 合并共线碎片、消除 `< 10 mil` 网格锯齿阶梯与锐角抖动（仅当替换弦段经真板障 `>= clearance_mil` & `>= 11.8 mil` 槽孔精确核验通过且拓扑 100% 不变时替换），输出可直接交给 `draw-pcb` 的 `replace_nets` 替换片段。
- **`diff_pair` / `bga_fanout` / `corridor`**：单对耦合差分 + 135° 调相/等长蛇形 + 回流地孔；BGA 4quad/explicit/VIPPO 扇出（支持 `CIRCLE`/`ELLIPSE` 真圆盘与异向双轴节距）；只读局部走廊容量与通道中心查询（均内置原生 `11.8 mil` 槽孔与板边安全距校验）。

```powershell
python -m agent_eda_flow.cli pcb-ruler place_array --path "$work/p1" --spec decouple_array.json --out "$work/array_patch.json"
python -m agent_eda_flow.cli pcb-ruler bundle_inspect --path "$work/p1" --nets D0,D1,D2,D3 --layer 16 --render-png "$work/plan_d0_d3.png"
python -m agent_eda_flow.cli pcb-ruler diff_bundle --path "$work/p1" --spec hs_highway.json --out "$work/hs_bundle.json"
python -m agent_eda_flow.cli pcb-ruler bus_river --path "$work/p1" --spec emmc_bus.json --out "$work/emmc_river.json"
python -m agent_eda_flow.cli pcb-ruler power_fanout --path "$work/p1" --spec decaps.json --out "$work/decap_fanout.json"
python -m agent_eda_flow.cli pcb-ruler via_fence --path "$work/p1" --spec fence.json --out "$work/gnd_fence.json"
python -m agent_eda_flow.cli pcb-ruler gloss --path "$work/p2" --nets D0,D1 --out "$work/gloss_patch.json"
python -m agent_eda_flow.cli pcb-audit --path "$work/p2" --check-diff-coupling --text
```

```json
{
  "units": "mil",
  "placements": { "R2": { "pos_mil": [370, 180], "angle": 90, "silk": { "x": 370, "y": 235, "angle": 0, "visible": true, "font_size": 36 } } },
  "pours": [{ "net": "RETURN", "layer_id": 2, "name": "POUR_L2_RET", "polygon": [[20, 20], [480, 20], [480, 330], [20, 330]], "order": 0, "fineness": 3 }],
  "regions": [{ "layer_id": 1, "name": "KEEP_ANT", "prohibit_types": ["TRACK", "COPPER"], "polygon": [[400, 250], [470, 250], [470, 320], [400, 320]], "locked": true }],
  "cutouts": [{ "name": "HV_SLOT", "vertices": [[220, 60, 10], [260, 60, 10], [260, 110, 10], [220, 110, 10]] }],
  "outline": { "size_mil": [520, 360], "corner_radius_mil": 20 }
}
```
- 每次写入后读 `offline_drc`。它用简化几何和默认工艺，不能证明真实铜连接、底层镜像、铺铜或回流安全。CLI 成功只表示动作完成。原理图严格检查或 ERC 警告返回 1 并保留待修副本，非法输入或构建、重开失败返回 2。检查未通、间距、参考平面、换层和时序后重开再测，最终保留 P0–P18、原生 DRC、实际 Gerber/钻孔、BOM/CPL 与完整签核，见[质量约定](DESIGN_QUALITY.md)。
