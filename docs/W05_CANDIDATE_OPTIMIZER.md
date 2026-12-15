# W5 多候选布局布线优化、冲突保护与同预算对照

`candidate_optimizer.py` 在隔离副本上运行多组布局布线候选，重读磁盘结果后按词典序硬约束优先裁决，通过独立重放和写入前漂移守卫后再落盘。复用既有 `builtin / freerouting / hybrid` 与拆线重布引擎，严禁调用嘉立创原生自动布局布线。

## 运行入口

CLI 与 MCP 共用 `optimize_board_candidates`（不增加 MCP 工具数量，仍保持 53 个）：

```powershell
$env:AGENT_EDA_OFFLINE = '1'
uv run --no-sync pytest tests/test_candidate_optimizer.py -v
uv run --no-sync agent-eda auto-layout --path examples/case1-555-typec-breath-led/board_eprj3 `
  --out out/w5/case1_opt --stackup JLC04161H-7628 --optimize-candidates --max-rounds 2
```

可选传入独立 `--verification-plan <json>`（schema `agent-eda-flow/verification-plan/v1`），声明不可变约束（`locked_refs`、`locked_nets`、`required_connected_nets`、`preserve_outline`）、关键路径、去耦回路及轮次/墙钟预算。入口严格拒绝非有限/负值/布尔限值；路径必须命中冻结基线端点且实际布通（不存在网报 `PATH_NET_MISSING`、未布通报 `PATH_NET_UNROUTED`、纯铺铜无法测线长报 `UNMEASURED_PLANE_ONLY`）；凡声明限值却缺 `limit_source` 的项记 `UNMEASURED_NO_LIMIT_SOURCE` 并强制总判与 `selected.passed` 统一为 `UNMEASURED / false`（退出码 `2`）；缺失 `power_loops` 位号或网不匹配报 `POWER_LOOP_REF_MISSING` / `POWER_LOOP_NET_MISMATCH`。

MCP `eda_auto_layout` 支持对应参数：`optimize_candidates / verification_plan / max_rounds / max_wall_seconds`。

## 核心保护机制

- **硬约束词典序支配**：淘汰违反不可变约束（含 `locked_refs` 位移、`locked_nets` 铜皮变更、板框与焊盘网表变化）或新增硬错误（含 `eprj3` DRC/ERC/Netcheck、`board_plan`、PCB 10 门禁与四阶签核）的候选；任何线长/美观改善均无法抵消单条硬错。双方均通过时按「关键路径超限 → 回流风险 → 关键过孔 → 线长（`5.0 mil` 容差带）→ 警告数」逐级比较，并列保留基线。
- **故障起点渐进允许**：起点存在故障时，仅接受零新增错误码且严格减少目标故障的候选，结果仍保持 `verdict="FAIL"`（`deliverable=false`），绝不冒充交付版；基线阶段异常阻断时返回结构化 `BASELINE_FAILED` 而不崩溃。
- **局部补丁冲突守卫**：`guard_local_patch` 禁止普通候选启用 `PcbPatch` 全量清空开关（`clear_existing_tracks/vias/regions/cutouts/pours`），禁止移动 `locked_refs` 或篡改 `locked_nets`/板框。
- **早停、重放与漂移熔断**：连续 2 轮无改善、重复 `geometry_sha256` 或墙钟超限时自动停止；胜出候选在全新目录重放验证几何摘要及全部错误计数一致；落盘前复查源工程摘要，若外部已改动则直接中止写回（`status="DRIFT_ABORTED"`）并保留基线。
- **修复域归类**：`classify_remediation` 按违规类型归类到源设计/局部重布/布局/PinMux/电路选型域，硬编码禁止直接修改生产 Gerber 或下游放宽上游约束。

## 2026 年 12 月 15 日 27 组同预算 A/B/C 对照实测

样本集：`blink_2l`（2 层官方夹具）、`case1_4l`（4 层 555 呼吸灯）、`coupon_6l`（6 层公开样板），每组每板固定 3 颗种子（`42 / 43 / 44`），共 27 次实验，同一测试机与验收器，保留全部失败于分母，分别统计墙钟与计算耗时。

| 实验组 | 通过数 / 总次数 | 错误放行 | 平均线长 (mil) | 平均警告 | 墙钟总耗时 (s) | 计算总耗时 (s) |
|---|---:|---:|---:|---:|---:|---:|
| `arm_a_single`（单策略基线） | 8 / 9 (88.9%) | 0 | 2580.1 | 1.0 | 5.93 | 5.46 |
| `arm_b_multi_seed`（同网格纯多种子） | 9 / 9 (100.0%) | 0 | 2741.4 | 1.0 | 16.81 | 16.07 |
| `arm_c_guided`（同预算细网格+缝合引导） | 9 / 9 (100.0%) | 0 | **2368.9 (-8.2%)** | 1.0 | 16.97 | 16.25 |

分板均值（`arm_a -> arm_c`）：`blink_2l` `708.6 -> 652.8 mil`（且修复单策略 1 颗失败种子）、`case1_4l` `6024.2 -> 5658.9 mil`、`coupon_6l` `1007.4 -> 795.1 mil`；`arm_c_guided` 较纯多种子 `arm_b_multi_seed` 平均线长再降 `13.6%`。小样本对照仅验证多策略选优与引导机制在本仓有效，不外推行业成功率；生产使用仍依赖 W3 原生制造包复验。
