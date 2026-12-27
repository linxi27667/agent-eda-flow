# 嘉立创 EDA 自动化 PCB 布局、`Region` 禁布区与离线丝印三维几何求解手册

> 返回总入口：[AgentEDA-Flow Skill 总纲](../SKILL.md) ｜ 上一篇：[pcb-04 工业防护、220VAC 铣槽与共地光耦](pcb-04-industrial-surge-220vac-creepage-and-opto.md) ｜ 下一篇：[pcb-06 四层板 EMC 混合布线与零 DRC 签核](pcb-06-4layer-emc-routing-pours-and-zero-drc.md)

本文档沉淀自 450+ 器件高密度四层工业控制板重布局、晶振/电感/强电禁布区搭建与零压盘零压孔丝印收敛的真机实战配方。

> **2026-12-27 自主画板边界**：自主 PCB 绘改一律以 [自主绘改指南](../../../docs/AGENT_DRAWING.md) 的 `draw-pcb` 显式落位与人工/规则复核丝印为主，**禁止调用历史自动布局器 `pcb-place` 代摆**；本篇的 7 大真机避坑、四层 `Region` 配方、丝印三定理、规则 #7/#8（`S4_SILK_MISATTRIBUTED`）与 6 分区视觉验收铁律继续有效。

---

## 一、七大真机踩坑与防呆死律（动手前必看）

1. **优先走 `agent-eda` 自主显式绘改入口（`draw-pcb`）；仅授权操作在线多标签画布时锚定单一权威 `--window`**：
   - 离线直写 `.eprj3` 或 `.epro2`（`<0.5s`）天然免疫浏览器后台节流与 WebSocket 超时；
   - 若通过 `easyeda` 连接器操控在线多标签画布：当同时开着原理图页、PCB 页甚至旧备份副本时，每次写操作必须明确传递 `--window <权威WIN> --doc <DOC>`，不要省略 `--window`；导入变更后立刻对比最新 `pcb dump` 中的位号、封装与网表真值，严禁凭旧记忆硬编码位号。
2. **`easyeda pcb import-changes` 绝不传 `--sync-attrs`**：
   - 每次原理图更新导入 PCB 只运行 `easyeda pcb import-changes --doc <PCB_DOC> --window <WIN>`（或前台按 `Alt+I`），绝不传 `--sync-attrs`，避免将手工排版好的丝印可见性、线宽或封装属性冲乱；紧接着执行 `pcb save -> doc reload -> pcb dump --include-copper`。
3. **移动已连线器件前必先删旧走线（防内核自动切分残留 `0 mil` 短路残桩）**：
   - 若直接调用 `pcb modify` 移动带连线的元件使其焊盘落到既有同网导线上，嘉立创内核会在焊盘中心将原导线自动劈成两段**全新 `primitiveId`**，导致后续按旧快照 `primitiveId` 删线时漏删半截残桩撞向异网焊盘！
   - **唯一正确顺序**：**先解锁并删除关联旧走线/过孔/填充 -> 再移动并重锁器件 -> 最后创建新走线并重排丝印**。
4. **含 `0` 焊盘 M3 安装孔时严禁运行在线 `pcb silk-align`**：
   - 只要 PCB 中存在没有焊盘的 M3 固定孔（如 `TP1..TP4`），调用 `easyeda pcb silk-align` 会触发预检崩溃！**统一使用 `uv run agent-eda pcb-silk --path <PATH>` 或下方第三节离线碰撞求解器 + `pcb.silk.set` Playbook**。
   - **注意 `pcb layout-lint` 读数**：当存在 `0` 焊盘机械孔时，部分旧版 CLI 会标记 `incomplete: true / score: 0`，此时应核查实测明细字段（`overlaps == null`, `outsideOutline == null`, `ratsnestLenMil`, `crossingCount`）。
5. **连接器插头包络碰撞（`connectorPlugClearance`）与开口朝向**：
   - 标准 `2.54mm` 4P 插座（如 `XH2.54-4P`）同排或竖排相邻时，中心距必须留足 **`≥ 575~615 mil`（`14.6~15.6 mm`）**；`5.08mm` 插拔式螺钉端子（`2EDGK-2P`）中心距留 **`≥ 650~690 mil`（`16.5~17.5 mm`）**；
   - 边缘端子焊盘边缘距板边 **`≥ 20 mil`（`0.5mm`）**，通过 `pads` 与 `bbox` 实测确认插孔开口指向板外，确保 `connectorOpeningInward == 0`、`connectorPlugClearance == 0`。
6. **`Region` 禁布区切忌把 `no-wires` 框到自身焊盘上**：
   - 若把 `["no-components", "no-wires", "no-fills", "no-pours"]` 在 `L1 TOP` 直接罩住整个晶振或电感 `bbox`，元件自带的 `L1` 焊盘会直接自锁报 `Disallowed Area DRC`！
   - **唯一正确写法**：见第二节标准配方表（`TOP` 外廓只设 `no-pours`；功率电感仅在**两焊盘内侧边缘之间再内缩 `15~18 mil` 的腹底无铜间隙矩形**设 `L1/L4` `no-wires + no-fills + no-pours`）。
7. **PCB 标签切前台与防陈旧截图**：
   - 在线 `pcb drc`、`pcb check`、`pcb snapshot` 在标签后台隐藏（`pageVisibility: "hidden"`）时可能超时或返回旧帧。跑重门禁前将目标窗口切前台可见，截图必传 `--previous-sha256` 校验并紧接视觉检视；每次提交后**连跑两轮 `pcb save -> doc reload`** 消除缓存漂移。

---

## 二、EasyEDA Pro 四层板 `Region` 禁布区标准配方

先读取真实铜层 ID（典型 4 层板：`TOP=1`, `BOTTOM=2`, `Inner1=15 (GND)`, `Inner2=16 (PWR)`）。全部禁布区统一加锁（`locked`）。

### 1. 高频无源晶振簇（如 `X3 + C33 + C34`、`X5 + C97 + C98`）

| 铜层 | 命令模板（矩形 `x0,y0,x1,y1` 取簇合集 `cluster_bbox` 外扩） | 规则含义与原因 |
| :--- | :--- | :--- |
| **`TOP (1)`** | `easyeda pcb region create --layer 1 --rect <x0-15>,<y0-15>,<x1+15>,<y1+15> --rule no-pours --locked` | 只禁外部铺铜灌入，放行晶振两焊盘直连 MCU 走线（2D 正常透出绿色 `L2_GND`） |
| **`Inner1 (15, GND)`** | **不创建任何 Region！** | **保留 100% 完整参考地法拉第屏蔽层（ST `AN2867` §7.2）** |
| **`Inner2 (16, PWR)`** | 电源多边形退避至外围法拉第地孔环外侧 `25~35 mil`（或建外扩 `no-pours` 框包入地孔环） | 禁止内层开关电源铜皮穿行晶振下方，且防止 `L3` 兜底地铜悬空谐振 |
| **`BOTTOM (2)`** | `easyeda pcb region create --layer 2 --rect <x0-30>,<y0-30>,<x1+30>,<y1+30> --rule no-components --rule no-wires --rule no-fills --rule no-pours --locked` | 彻底禁止底层贴件、走线与铺铜 |

### 2. 有源晶振（如 `50MHz`）与 Buck 屏蔽功率电感（如 `FXL0630-8R2-M`）

- **有源晶振**：`TOP (1)` 本体设 `no-pours`（**不挖 `Inner1=15`！**），`Inner2 (16)` 外扩 `20 mil` 退避电源铜皮，`BOTTOM (2)` 建 `[no-components, no-wires, no-pours]`。
- **屏蔽功率电感 `L1`**：
  1. `TOP (1)` 本体 bbox 建 `--rule no-pours`（防顶层地铜渗入高压 `SW` 焊盘边界，**不挖 `Inner1=15`！**）；
  2. 计算两焊盘内侧无铜缝隙（如横向放置时 `gx0 = leftPad.maxX + 18`, `gx1 = rightPad.minX - 18`, `gy0 = body.minY + 5`, `gy1 = body.maxY - 5`），在 **`TOP (1)`** 与 **`BOTTOM (2)`** 均建 `--rect <gx0>,<gy0>,<gx1>,<gy1> --rule no-wires --rule no-fills --rule no-pours --locked`（死锁任何敏感反馈/信号线钻电感腹底，且与焊盘保持 `18 mil` 零冲突退距）。

---

## 三、离线丝印求解与坐标数学三定理（100% 清零 `silkOverPad / silk_over_via / 本体遮挡`）

离线精确包围盒求解（`agent-eda pcb-silk` 或 `pcb.silk.set` Playbook）必须遵守以下实测几何定理：

1. **三项实测几何定理（抄写勿改！）**：
   - **定理 A（世界宽高免二次交换）**：`pcb dump` 导出的焊盘字段 `p["width"]` 与 `p["height"]` **已经是旋转后的世界坐标包围宽高**！构建禁碰焊盘框 `all_pads` 时**严禁再根据 `p["rotation"]` 互换 `width/height`**，直接 `px ± pw/2`, `py ± ph/2` 即可。
   - **定理 B（`Rotation=0` 锚点在左下角）**：在 `pcb.silk.set` 中（必填 `"primitiveIds": [s["ID"]]`），当设定 `"rotation": 0` 时，传入的 `(x, y)` 精确对应正立文字 `BBox` 的 **左下角 `(MinX, MinY)`**。
   - **定理 C（`90°/270°` 转正宽高互换）**：读取当前 `Rotation == 90` 或 `270` 的位号丝印时，将其转正为 `0°` 后的正立宽高为 `w0 = BBox.MaxY - BBox.MinY`、`h0 = BBox.MaxX - BBox.MinX`（注意：板边有意竖排的功能性引脚丝印应保留原 `s["Rotation"]`，切勿一刀切掰横）。
2. **布线后终局全障碍集合（不仅避焊盘，更要避过孔与元件腹底！）**：
   - 必须在**全部扇出过孔与缝合地孔定稿之后**跑终局丝印重排！硬障碍集合同时纳入：
     - `pad.buffer(9.2 mil)`（含约 `8 mil` 笔宽 + 阻焊开窗外扩）；
     - **`via.buffer(r + 3.8 mil)`**（彻底清零丝印压过孔孔洞 `silk_over_via == 0`，防止板厂孔口断字）；
     - **`cutout.buffer(14 mil)`**（避开 `pcb slot` 铣槽与板边 `25 mil`）；
     - **分立 `0402/0603/0805/SMA` 阻容与二极管的物理装配本体矩形**（防止丝印钻入两焊盘中间空隙，SMT 贴片后被元件本体 `100%` 遮死！）；
     - 多通道并排器件（如 `F2..F7`、10 路光耦阻容）位号按同列/同行网格对齐，避免视觉串位。
3. **自由引脚丝印补充模板（外部端子防接反）**：
   - 在外部端子**本体 bbox 外侧**加注极性与信号脚标（例如 `+24V / GND`、`1:GND 2:CLK 3:DIO 4:3V3`、`1:GND 2:RX 3:TX 4:3V3`），装配胶壳后依旧一眼可读。

---

## 四、装配级丝印八大铁律、错位归属门禁与 6 分区视觉验收（v1.2 实战升级）

> 对应已内置代码：`src/agent_eda_flow/pcb_placer.py`（`solve_pcb_silkscreen`）、`src/agent_eda_flow/signoff_engine.py`（Gate S4 七项体检含 `S4_SILK_MISATTRIBUTED`）及在线桥接 CLI 脚本 `scripts/pcb_silk_master.py`。

1. **EasyEDA Pro 两类锚点真值（严禁混用）**：
   - **组件位号**（`Key="Designator"`）：`rot=0°` 锚点在 **左下角**（`[X, Y .. X+W, Y+H]`）；`rot=90°` 锚点在 **右下角**（`[X-H, Y .. X, Y+W]`）；字符宽估算 `W ≈ max(0.64*fs, len*0.62*fs) + lw`。
   - **自由文字**（`Kind="string"`）：`Layer 3 (Top)` 锚点在 **左上角**；`Layer 4 (Bottom)` 自动水平镜像、锚点在 **右上角**，修改 `Layer 4` 时必传 `--mirror=true`。
2. **三档统一字号 + `95%+` 正立朝向**：
   - 小贴片阻容/二极管/SOT-23 统一 **`24/4.2 mil`**（极窄通道回退 `22/4.0` 或 `20/3.8`）；中件/IC/端子/晶振/TO-252 用 **`28~30/5.0 mil`**；大件/模块/继电器用 **`34/5.5 mil`**，彻底清零默认 `45 mil` 巨字；
   - `0°` 正立优先，仅水平窄缝贴片允许 `90°` 紧贴自身左侧外框（如 `R68/R10/R74`、`R142/R171/R172`），严禁 `180°/270°`。
3. **规则 #7 · 严禁错位归属骑邻头（`S4_SILK_MISATTRIBUTED` 硬门禁）**：
   - 严禁通过大跨度横向平移（如 `±30~50 mil`）避障导致某器件位号滑到隔壁器件正上方（例如 `C72` 骑到 `C71` 头上）；放上/下方时文字中心必须落在自身 X 跨度内，放左/右方时必须落在自身 Y 跨度内。
4. **规则 #8 · 密集贴片以红焊盘净空为硬界、允许轻贴外框黄线（`Pad-Corridor Yellow-Arc Kiss`）**：
   - 在密集阻容行间（如 `C110 / R165 / C116`、`C72 / C71`），外围黄色丝印框外缘往往距真实红色焊盘还有 `12~15 mil` 余量。只要距所有 `Layer 1 + Layer 12`（含通孔 Multi-Layer）焊盘保持 **`>= 5.0 mil`**，允许位号底边轻贴自身黄色外框弧线（`gap = -4..0 mil`），从而实现同行正立一条直线齐平，而不是被迫甩去 `90°` 或角落。
5. **严禁只信 `pcb check silkOverPad == 0`，必做 6 分区切片视觉验收**：
   - 自动化改完丝印并 `pcb save -> doc reload` 后，必须运行 `uv run python scripts/pcb_silk_master.py --dump <dump.json> --audit-only --render-dir out/silk_tiles` 检查七项指标（`pad_hits=0 / silk_over_silk=0 / off_board=0 / too_far=0 / misattributed=0`）并肉眼核查 6 分区切片图与实机 `pcb snapshot`。
