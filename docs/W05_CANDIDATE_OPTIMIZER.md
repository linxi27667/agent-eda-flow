# W5 多候选布局布线优化、冲突保护与同预算对照

`candidate_optimizer.py` 在隔离副本上运行多组布局布线候选，重读磁盘结果后按词典序硬约束优先裁决，通过独立重放和写入前漂移守卫后再落盘。复用既有 `builtin / freerouting / hybrid` 与拆线重布引擎，严禁调用嘉立创原生自动布局布线。

## 运行入口

CLI 与 MCP 共用 `optimize_board_candidates`（不增加 MCP 工具数量，仍保持 53 个）：

```powershell
$env:AGENT_EDA_OFFLINE = '1'
uv run --no-sync pytest tests/test_candidate_optimizer.py tests/test_w5_candidate_connectivity.py -v
uv run --no-sync agent-eda auto-layout --path examples/case1-555-typec-breath-led/board_eprj3 `
  --out out/w5/case1_opt --stackup JLC04161H-7628 --optimize-candidates --max-rounds 2
```

可选传入独立 `--verification-plan <json>`（schema `agent-eda-flow/verification-plan/v1`），声明不可变约束（`locked_refs`、`locked_nets`、`required_connected_nets`、`preserve_outline`）、关键路径、去耦回路及轮次/墙钟预算。入口严格拒绝非有限/负值/布尔限值；路径必须命中冻结基线端点并通过磁盘真实铜连通校验（不存在网报 `PATH_NET_MISSING`、断线报 `PATH_NET_OPEN`、无铜报 `PATH_NET_UNROUTED`、跨网短接报 `PATH_NET_SHORT`、几何不可确认报 `UNMEASURED_CONNECTIVITY`、纯铺铜无法测线长报 `UNMEASURED_PLANE_ONLY`）；凡声明限值却缺 `limit_source` 的项记 `UNMEASURED_NO_LIMIT_SOURCE` 并强制总判与 `selected.passed` 统一为 `UNMEASURED / false`（退出码 `2`）；缺失 `power_loops` 位号或网不匹配报 `POWER_LOOP_REF_MISSING` / `POWER_LOOP_NET_MISMATCH`。

MCP `eda_auto_layout` 支持对应参数：`optimize_candidates / verification_plan / max_rounds / max_wall_seconds`。

## 核心保护机制

- **落盘真实铜连通统一校验（`verify_candidate_copper_connectivity`）**：每个已布线候选与独立重放副本均按冻结基线端点做逐层精确 2D 欧氏铜连通重建（焊盘、走线、电镀过孔与多边形铺铜；严禁按网名有线即判通、严禁豁免 `GND`、严禁信任声称 `unrouted=[]` 的错误路由报告、不受 `pcb_audit` 的 `>20` 条走线布局前启发式阈值影响）。确定断路报 `COPPER_OPEN` + 断开端点分组，跨网桥接报 `COPPER_SHORT`，端点缺失报 `REQUIRED_NET_MISSING_ENDPOINTS`，几何异常或无法确认连通时标 `UNMEASURED` 并禁止交付或击败已确认通过的基线。设计级 `.eprj3` 铺铜轮廓仍不替代 W2/W3 外部 Gerber+Drill 实铜签核。
- **版本化规范几何指纹与统一锁网比较（`aef-pcb-geom-v2`）**：整板几何指纹（`describe_pcb_geometry` / `_pcb_geometry_fingerprint`）与锁定网络签名（`_net_copper_signature`）共用同一套规范化逻辑与量化精度（坐标 `0.001 mil` 整数微 mil、半格边界 `0.0005 mil`；角度 `0.01°` 模 `360°`），并独立保留原始文件字节摘要（`project_files_sha256` / `selected_files`）。线段按完整 `(x, y)` 端点对排序（反序等价、对角线互换必变）；过孔保留位置、孔径、外径与可证实层跨度；铺铜与板框按净网、层与单环真实边界比较（去重复闭合点后在循环移位与正反向表示中取最小序列，保留相邻关系与重复对象数量，绝不以名称、点数或全局打散点集代替形状）。对不支持的盲埋孔/未用内层/孔环异常、多环/曲线铺铜或损坏自交轮廓显式披露（`geometry_unsupported_items` / `unmeasured_geometry`），影响必测或锁网时返回 `UNMEASURED`（已有确定硬错时保持 `FAIL` 且保留缺项披露），严禁当作相同或通过。
- **硬约束词典序支配**：淘汰违反不可变约束（含 `locked_refs` 位移/翻层、`locked_nets` 走线/过孔/铺铜变更、板框与焊盘网表变化）、未通过铜连通、引入缺测（`UNMEASURED_REGRESSION` / `UNMEASURED_CANDIDATE` / `INTRODUCED_UNMEASURED_CHECKS`）或新增硬错误（含 `eprj3` DRC/ERC/Netcheck、`board_plan`、PCB 10 门禁非连通错与四阶签核）的候选；任何线长/美观改善或纯几何变动均无法抵消单条硬错、断路或缺测。双方均通过且连通确认时按「关键路径超限 → 回流风险 → 关键过孔 → 线长（`5.0 mil` 容差带）→ 警告数」逐级比较，并列保留基线。
- **故障起点渐进允许**：起点存在故障时，仅接受零新增错误码且严格减少目标故障的候选，结果仍保持 `verdict="FAIL"`（`deliverable=false`），绝不冒充交付版；基线阶段异常阻断时返回结构化 `BASELINE_FAILED` 而不崩溃。
- **局部补丁冲突守卫**：`guard_local_patch` 禁止普通候选启用 `PcbPatch` 全量清空开关（`clear_existing_tracks/vias/regions/cutouts/pours`），禁止移动 `locked_refs` 或篡改 `locked_nets`/板框（当前已单测覆盖，待下一轮接入真实局部修线循环）。
- **早停、重放与漂移熔断**：连续 2 轮无改善、重复 `geometry_sha256` 或墙钟超限时自动停止；胜出候选在全新目录重放验证几何摘要、全部铜连通结果、路径状态及错误计数一致；落盘前复查源工程摘要，若外部已改动则直接中止写回（`status="DRIFT_ABORTED"`）并保留基线。
- **修复域归类**：`classify_remediation` 按违规类型归类到源设计/局部重布/布局/PinMux/电路选型域，硬编码禁止直接修改生产 Gerber 或下游放宽上游约束。

## 2026 年 12 月 15 日 27 组同单次时间上限 A/B/C 对照实测

样本集：`blink_2l`（2 层官方夹具）、`case1_4l`（4 层 555 呼吸灯）、`coupon_6l`（6 层公开样板），每组每板固定 3 颗种子（`42 / 43 / 44`），共 27 次实验，单次运行时间上限相同（非等总计算预算：A 每轮 1 策略，B/C 最多 3 策略），保留全部失败于分母，分别统计墙钟与计算耗时。

| 实验组 | 通过数 / 总次数 | 内部判定矛盾 | 平均线长 (mil) | 平均警告 | 墙钟总耗时 (s) | 计算总耗时 (s) |
|---|---:|---:|---:|---:|---:|---:|
| `arm_a_single`（单策略基线） | 8 / 9 (88.9%) | 0 | 2580.1 | 1.0 | 5.93 | 5.46 |
| `arm_b_multi_seed`（同网格纯多种子） | 9 / 9 (100.0%) | 0 | 2741.4 | 1.0 | 16.81 | 16.07 |
| `arm_c_guided`（固定细网格+缝合预设） | 9 / 9 (100.0%) | 0 | **2368.9 (-8.2%)** | 1.0 | 16.97 | 16.25 |

分板均值（`arm_a -> arm_c`，含 A 组 1 颗失败样本；仅共同通过 8 对为 `2846.0 -> 2572.1 mil`，`-9.6%`）：`blink_2l` `708.6 -> 652.8 mil`、`case1_4l` `6024.2 -> 5658.9 mil`、`coupon_6l` `1007.4 -> 795.1 mil`；`arm_c_guided` 较纯多种子 `arm_b_multi_seed` 平均线长再降 `13.6%`。启用默认选优前仍需补等总计算预算留出板与 W3 原生制造包独立复验。
