# EasyEDA Pro 原理图重绘、四边换脚与 PCB 同步 13 大实战避坑实录

> 返回总入口：[AgentEDA-Flow Skill 总纲](../SKILL.md) ｜ 上一篇：[sch-05 右侧图框外布局建议面板](sch-05-offsheet-pcb-layout-callout-panel.md) ｜ 下一篇（PCB 篇首章）：[pcb-01 四层板叠层架构与功能分区](pcb-01-4layer-stackup-zoning-and-mcu-pinswap.md)

本文沉淀自 450+ 器件多页工业控制板重整定版、MCU 四边 60 引脚动态重分配与 PCB 网表同步过程中的 **13 个真实 CLI / CAD 内核深坑**。所有结论均已在 EasyEDA Pro `V4.1.100 ~ 4.1.123` 实机复现并验证通过。

---

## 坑 1：`lib by-lcsc` 返回脏用户建库记录 → 必须改用 `lib search` 锁定 `SYS_LIB`

- **踩坑现象**：用 `easyeda lib by-lcsc --lcsc Cxxxx` 查询常见阻容/LDO（如 `TLV1117LV33DCYR`、`TAJA106K016RNJ`）时，常命中社区用户自建的无规范封装或引脚乱序的脏条目。
- **正解**：一律调用 `easyeda lib search --query "<型号或C编号>" --json`，在结果中过滤 **`libraryUuid == "0819f05c4eef4c71ace90d822a990e87"`（立创系统标准库 `SYS_LIB`）** 且 `footprintName`、`symbolName` 匹配官方命名后再记录 32 位 UUID 缓存。

## 坑 2：`sch replace` 报 `INVALID_STATE` 且破坏 `270° -> 90°` 极性朝向 → 改用删旧重放链

- **踩坑现象**：直接调用 `sch replace` 遇到部分多属性/旧库器件会报错 `INVALID_STATE`；同时内部 `replacement-restore` 逻辑在部分对称阻容上会把原来的 `rotation = 270°` 悄悄翻成 `90°`，极易让钽电容 `Pin 1 (+)` 上下颠倒、直插 `GND`！
- **正解**：封装统一 `sch_replace()` 助手：
  1. 先读取原图元的 `(x, y, rotation, mirror, designator, uniqueId, addIntoBom)`；
  2. 执行 `easyeda sch prim-delete --ids <id> --no-cascade`（保住周围导线）；
  3. 执行 `easyeda sch place --lib <SYS_LIB> --uuid <new_uuid> --x ... --y ... --rotation ...`；
  4. 调用 `sch modify` 写回 `uniqueId` 与 `addIntoBom`；
  5. 对所有垂直极性元件（钽电容、稳压管、TVS）实测 `--include-pins` 断言 `Pin1.y > Pin2.y`（若倒置则旋转 `+180°`）。

## 坑 3：`TAJA` 钽电容引脚 `±15 mil` vs MLCC `±20 mil` → 原地替换造成 `5 mil` 隐性开路

- **踩坑现象**：系统库 `TAJA106K016RNJ`（`C7171`）符号两脚距原点为 `±15 mil`，而 `0603/0805` MLCC 符号为 `±20 mil`。替换后原导线端点仍停在 `±20 mil` 处，图纸缩小时肉眼几乎看不出，`DRC` 立即报单端悬空！
- **正解**：每次封装族跨越替换（如 MLCC -> TAJA、或大电感换封装）后，强制调用 `compute_pin_gap_bridges` 比对新旧引脚坐标差，并自动向两端补齐 `5 mil` 短线。

## 坑 4：`sch modify` 不支持 `offPageConnector` → 改用 `setState_* + done()` 原地更新或删旧重放

- **踩坑现象**：尝试用 `easyeda sch modify` 直接改名或移动已放置的 `offPageConnector` 会报错 `"仅当器件类型为元件时允许使用该函数进行修改"`。
- **正解**：
  - 方法 A（推荐，原地批量瞬移/改名）：通过 `debug exec` 调 SDK `const obj = await eda.sch_PrimitiveComponent.get(id); obj.setState_X(ox); obj.setState_Y(py); obj.setState_Rotation(rot); obj.setState_Name(netName); await obj.done();`（并同步修改其 `Name` `sch_PrimitiveAttribute` 文本值）；
  - 方法 B：`sch prim-delete --no-cascade` 删旧 + `sch place` 在目标坐标重放新跨页符。

## 坑 5：先画水平短线再移 `offPageConnector` 导致导线漏绑网络名（`pin/net mismatch`）

- **踩坑现象**：批量重排 MCU 引脚时，若先在空白坐标 `(ox, py)` 与芯片引脚 `(px, py)` 之间调用 `sch wire` 画水平短线，随后才把 `offPageConnector` 移动到 `(ox, py)`，嘉立创内核不会为先前画在空地上的导线重算网络归属，导致 `sch gate` 报数十处 `pin/net mismatch`！
- **正解**：**严格遵守「先落跨页符、后画连接线」顺序**——先将所有 `offPageConnector` 创建或移动到最终 `(ox, py)` 并保存刷新，最后再绘制 `(px, py) -> (ox, py)` 水平连接短线，一次达成 `0 mismatch, 0 orphan-stub`！

## 坑 6：多子部件芯片（`U3.0 / U3.1 / U3.2`）调用 `sch no-connect` 漏脚报错

- **踩坑现象**：像 `STM32F407ZET6`（144 脚拆为 `U3.0` 电源块 + `U3.1/U3.2` GPIO 块）这类多子部件主控，调用 `easyeda sch no-connect --designator U3 --pin 11` 时，CLI 仅检索第一个子块 `U3.0`，对位于 `U3.1/U3.2` 上的引脚直接报错 `"U3" has no pin(s): 11`。
- **正解**：使用 `debug exec` 遍历本页全部子块（匹配 `designator.split('.')[0] === 'U3'`），通过 `eda.sch_PrimitivePin.getAllPrimitiveId(compId)` 找到目标 `pinNumber` 的 `pinPrimitiveId`，直接调用 **`await eda.sch_PrimitivePin.modify(pinId, { noConnected: true/false })`**，144 脚毫秒级精准改完！

## 坑 7：局部拆线只限单向边界 → 误删同高度远处模块（如晶振/巴伦）连线

- **踩坑现象**：清理某颗器件周边的旧导线时，如果筛选脚本只判断 `x < X_max` 或 `y` 范围过宽，极易把同一水平带内邻近模块的导线一并删掉。
- **正解**：删除局部导线**必须同时给定 `minX <= x <= maxX` AND `minY <= y <= maxY` 闭合矩形盒**（例如围绕 MCU 左右引脚短线仅框定 `[px - 35, px + 5]`），或直接基于精确端点坐标匹配导线 ID；删线后当页立即跑 `sch check + sch bridge-check` 确认无额外断网。

## 坑 8：`doc reload` 会先保存再重开 —— 严禁当作 "放弃未保存修改 / git checkout"！

- **踩坑现象**：嘉立创客户端无原生撤销重读机制，`easyeda doc reload` 内部流程为 **`saved -> closed -> reopened`**！如果删错了线指望靠 `doc reload` 回滚，反而会把错误瞬间永久存盘！
- **正解**：任何自动化大幅改动**动手前第一件事**必先执行 `easyeda project export --project-uuid <UUID> --out backups/before-<timestamp>.epro2` 留存快照。

## 坑 9：自定义器件引脚旋转与 `bom` 标志（如 `TP-SMD-D1.0MM`）

- **踩坑现象**：创建单端自定义测试点符号时，若引线端点放在 `(-20, 0)` 而引脚朝向设了默认 `0°`，电气热点会指向符号中心内侧，导致 `wire` 连上符号边缘却不接通！
- **正解**：引脚永远**背离符号体朝外**：左端 `(-20, 0)` 配 `rotation=180`、右 `(20, 0)` 配 `0`、上 `(0, 20)` 配 `90`、下 `(0, -20)` 配 `270`；并在放置测试点后设 `addIntoBom = false`（仅入 PCB，不进采购 BOM）。

## 坑 10：Playbook 执行命令为 `easyeda apply`，网表同步禁传 `--sync-attrs`

- **踩坑现象**：从原理图向 PCB 更新网表运行 `easyeda pcb import-changes` 时若附加 `--sync-attrs`，会把 PCB 上手工精排好的丝印可见性、线宽或注释样式冲乱；且当 PCB 标签处于后台隐藏（`pageVisibility: "hidden"`）时，`pcb import-changes` 在 400+ 器件大板上容易超时。
- **正解**：
  1. 批量脚本统一走自主显式绘改入口（按 [自主绘改指南](../../../docs/AGENT_DRAWING.md) 使用 `draw-sch` / `draw-pcb`，**禁用历史自动布局/布线引擎 `pcb-place` / `pcb-route`**）；受授权在线操作使用 `easyeda apply <file.json> --window <WIN> --doc <DOC>`；
  2. 在线导入网表先将 PCB 标签切到前台可见（或在界面按 `Alt+I` / `设计 -> 从原理图更新 PCB`），命令行调用 `easyeda pcb import-changes --doc <PCB_DOC> --window <WIN>` **绝不传 `--sync-attrs`**。

## 坑 11：PCB 含无焊盘器件（M3 机械孔 `TP1..TP4`）严禁调 `pcb silk-align` + 丝印左下标定理

- **踩坑现象**：板上只要存在 `TP1..TP4` 这类 `0` 焊盘 M3 机械定位孔，`easyeda pcb silk-align` 会内部异常崩溃！
- **正解**：
  1. **严禁调用 `pcb silk-align`**，直接使用 `uv run agent-eda pcb-silk --path <PATH>` 离线 8 槽碰撞求解器，或 `pcb.silk.set` Playbook；
  2. **实测坐标定理**：在 EasyEDA Pro PCB 中 `Rotation == 0` 的丝印文字，传入的 `(x, y)` 精确对应其 `BBox` 的**左下角 `(MinX, MinY)`**；对原旋转 `90° / 270°` 转正为 `0°` 的丝印，转正后宽 `w0 = BBox.MaxY - BBox.MinY`、高 `h0 = BBox.MaxX - BBox.MinX`；
  3. **`pcb dump` 焊盘尺寸定理**：`pcb dump` 导出的每个焊盘 `p["width"]` / `p["height"]` **已经是旋转后的世界坐标包围宽高**，碰撞检测禁止再按 `p["rotation"]` 二次交换宽高！

## 坑 12：跨页重名位号与 `5 mil` 格点硬对齐（防 `NETOBJECTONGRID`）

- **踩坑现象**：创建/移动原理图电源旗标、跨页符与连线若偏移 `1~4 mil`（例如引脚在 `815` 而跨页符放在 `805` 或 `813`），`sch drc` 会立刻报 `NETOBJECTONGRID` 或制造 `10 mil` 孤立垂直短残桩！
- **正解**：所有原理图元件、导线端点、跨页符与电源/地旗标坐标严格通过 `snap5()` 锁定 **`5` 单位整数倍**，且水平引出线的 `oy` 必须严格取自 `--include-pins` 实测的 `pin["y"]`！

## 坑 13：多浏览器标签缓存不同步 —— 禁止省略 `--window`，以导入后的 PCB 网表真值为准

- **踩坑现象**：同一工程同时开着多个浏览器标签时，未刷新的旧标签可能停留在旧内存帧；且 `project export --out` 若目标路径已存在同名 `.epro2` 会报错拒绝覆盖。
- **正解**：每条 CLI 指令显式绑定单一权威 `--window`；重新导出备份前先用带时间戳的新文件名并用 `zipfile.testzip() is None` 复核压缩包完整性。另见 [`pcb-05-automated-pcb-keepouts-and-silkscreen.md`](pcb-05-automated-pcb-keepouts-and-silkscreen.md)。
