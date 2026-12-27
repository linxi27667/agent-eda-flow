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

优先看用户认可的整页和一处放大图，沿用分区、线序、标注与密度。按实际电路左进右出。串联件直接放在通路上，保护、滤波与上拉靠近作用点，电源和信号分区。默认紧凑中文 `carbon-a4` 视觉风格，1170×825、黑色 `SHORT_DASH`、分区留 10 个图纸单位。大封装物理超幅才用 A3。多排退耦错开旗标，两脚测试排针取 0° 左出，直穿 ESD 保持连续，密脚 IC 远端合并电源干道。

| 操作 | 显式输入 |
| --- | --- |
| 选件 | `parts[].id/symbol/footprint/mpn/lcsc/value/pins`。核准客户端后可用 `ic` 加 `lcsc` 与 `--live` 取 SYS_LIB 真件。缺库时说明缺口，禁造引脚。 |
| 位置与转角 | `sch.place[位号] = [x,y,逆时针角度]`，90° 整倍数。左下原点，Y 向上，1 图纸单位为 10 mil。先用 `--geometry` 看本地 `at` 和绝对 `sheetAt`。 |
| 分页与框 | `sheets` 为页数，`sheetNames` 为中文页名，`blocks[].sheet` 从 1 起。按块序号填 `sch.frames` 的左下和右上边界。标题默认下移 14，可设 `frame.zoneTitleInset`。 |
| 导线 | `sch.wires[]` 填 `net`、正交 `points`，多页写明 `sheet`。每个接点、脚尖和 T 结都要显式分段。默认隐藏线名，禁止用同名断线冒充实连。 |
| 端口与旗标 | `sch.ports[]` 填 `net, sheet, at, kind, direction`。左侧端口本体朝外用 `[-1,0]`，右侧用 `[1,0]`；`kind` 另选 IN/OUT/BI。电源地用 `sch.flags[]` 的 up/down。热点落在线端。 |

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

- PCB 使用源工程绝对 mil，1 mil = 0.0254 mm。位置为封装原点，角度逆时针。板面 1/2 对应顶/底，内层用工程的活动铜层 ID。坐标保留 0.001 mil、角度 0.01°。翻面后核对镜像、脚 1 和丝印。
- `placements` 支持 `pos_mil, angle, layer_id`，省略字段保持原值。移动不带走铜线与丝印。逐段核对旧线，需要时用 `remove_track_ids`、`remove_via_ids` 精确移除未锁定对象。`tracks` 按相邻点拆段，`vias` 只写普通通孔。颜色用 `colors` 指定已有网络与 `#RRGGBB`，只改该网颜色属性。
- 重开比较目标记录、线孔几何和焊盘网络，拒绝网名拼错、未授权字段、锁定对象、无效层、重复落笔及离线检查发现的新增异网接触。底层会重排目标 PCB 的 ticket。原工程保持不变。返回父副本即可撤回。
- 每次写入后读 `offline_drc`。它用简化几何和默认工艺，不能证明真实铜连接、底层镜像、铺铜或回流安全。CLI 成功只表示动作完成。原理图严格检查或 ERC 警告返回 1 并保留待修副本，非法输入或构建、重开失败返回 2。检查未通、间距、参考平面、换层和时序后重开再测，最终保留 P0–P18、原生 DRC、实际 Gerber/钻孔、BOM/CPL 与完整签核，见[质量约定](DESIGN_QUALITY.md)。
