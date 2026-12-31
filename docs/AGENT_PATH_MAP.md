# AgentEDA-Flow 操作入口与源码地图

先读 [Agent 自主绘改](AGENT_DRAWING.md)。定位信号用 `signal_trace.py`，手工落笔用 `manual_design.py`。沿原理图与 PCB 查事实，先读 [设计质量约定](DESIGN_QUALITY.md)。项目进度仅供定位。严禁自动布局、自动布线、路径搜索和自动优化代画。

**检查结果读取顺序**　先核对 `scope / source_kind / input_hashes`，再读取 `verdict / missing / checks`。`verdict.py` 汇总必测项，`evidence.py` 保留输入摘要及完整报告。不能从子项、目录存在或展示页生成成功推断制造通过。先核对 [W0、W1 基线](W01_VERIFICATION.md)，再跑 [W2 文件级实铜对照](W02_ARTWORK_LVS.md)。 原生导出绑定用 `native_batch.py`，参考面用 `plane_verification.py`，见 [W3](W03_NATIVE_VERIFICATION.md)；受控 SPICE 数值验收用 `spice_verify.py`，见 [W4](W04_SPICE_VERIFICATION.md)；多候选布局优化与回退守卫用 `candidate_optimizer.py`，见 [W5](W05_CANDIDATE_OPTIMIZER.md)；可复用模块契约与变更影响分析用 `module_contracts.py`，见 [W6](W06_MODULE_CONTRACTS.md)。

For new release candidates, start with [the datasheet and assembly quality contract](DESIGN_QUALITY.md). This profile uses the same CLI and MCP path.

## 一、自主绘改顺序

读需求和现有工程 → 查器件与实际引脚 → 追主干和支路 → 从实际脚尖绘图 → 新副本重开，逐脚与 BOM 对照 → 整板电气、原生 DRC、严格视觉及逐区肉眼复核 → 用户确认 → 手定板上坐标、转角和铜线 → 重开查间距、回流、时序与制造签核。

下方为模块检索资料，包含历史实现。历史引擎与示例不作为默认操作步骤。

## 二、仓库源码分层结构图（给要修改/扩展代码的 Agent 看）

如果你打开本仓库是为了**编码迭代工具本身**，禁止直接堆在 `cli.py` 或写新外挂脚本；先对照下表锁定归属模块：

```text
agent-eda-flow/
├── AGENTS.md                        # 所有 AI Agent 进仓第一读（硬规矩 + 快速入口）
├── docs/AGENT_PATH_MAP.md           # 本文件：6 阶段执行路径图 + 源码编码地图
├── extension/                       # v4.0.0 嘉立创 EDA 专业版零权限伴生扩展（extension.json / src / dist / iframe）
├── scripts/build_extension.py       # Python -> 扩展单源同步、图标生成、.eext 打包与 jlc-ext.com 合规校验
├── skills/agent-eda-flow/           # 内嵌硬件工程专家知识库（SKILL.md + 16 篇实战手册 + pcb-design-workflow.md）
├── evals/                           # 多模型同任务卡兼容评测（tasks.json / multi_model_bench.py / RESULTS.md）
├── examples/                        # 4 套开源 .eprj3 测试基准 + board-plan 样例
├── tests/                           # 全量回归门禁（含 test_v370_extension_and_schematic_layout.py 等）
└── src/agent_eda_flow/
    ├── [入口与宿主接入层]
    │   ├── cli.py                   # `agent-eda` CLI 统一路由
    │   ├── mcp_server.py            # 47 现役工具 JSON-RPC stdio MCP 服务（首工具 eda_get_roadmap）
    │   └── mcp_installer.py         # 安全原子安装 MCP 到 WorkBuddy/Cursor/Claude/Codex/Antigravity
    │
    ├── [Phase 0 · 环境/规范/器件真值/叠层]
    │   ├── env_paths.py             # 探测 lceda-pro、ngspice 等本机工具
    │   ├── spec_gate.py             # 外部工作区初始化与五表 design-spec.md 冻结校验
    │   ├── parts_catalog.py         # 立创基础库/扩展库标准件检索
    │   ├── eda_client_bridge.py     # SYS_LIB 引脚内省、原生 DRC/重建铺铜/4 视角 3D 截图/导出、工作区建档发布（client-project）与安全开窗（client-open）（禁用自动布线）
    │   └── si_pi_engine.py          # 22 套嘉立创叠层 50/90/100Ω 阻抗反演 + IPC-2152 载流/压降
    │
    ├── [Phase 1 · 自适应 A4/A3 零重叠原理图建图/多单元拆分/正交直连/增量改版/物理与 PinMux 校验]
    │   ├── sch_builder.py           # 结构化多页原理图构建（preset="carbon" 自适应 A4/A3）与零 PCB 漂移增量 ECO
    │   ├── carbon_decomposer.py     # 多路电源树/独立小外设/混合 HMI+Strap/去耦阵自动原子 Bento 拆解器
    │   ├── carbon_topologies.py     # Sync Buck / LDO / 晶振 / 工业光耦 / 接口原厂手册级专用微拓扑绘制
    │   ├── sch_topology_layout.py   # 自适应 A4/A3 打包（640×210 标题栏保护）、>=48 脚 Multi-Unit 拆分与无碰撞正交直连
    │   ├── sch_engine.py            # 全局 ATTR 零重叠避让引擎、6+ 门禁画布审计、图外 #D60000 布局面板与四色标注
    │   ├── power_graph.py           # 电源拓扑图分析、四阶轨压传播与去耦/耐压一致性底座
    │   ├── blocks.py                # 24 套已核验工业/物联网 EMC 积木库实例化
    │   ├── mcu_pinmux_validator.py  # STM32/ESP32 外设、封装引脚边界与 PinMux/AF 合法性门禁
    │   ├── audit.py                 # 网表电气/单端悬空/浪涌耐压倒推/LCSC 合规审查
    │   ├── physics_solver.py        # 跨导晶振 Gm_crit、片内微 LDO 容性过载、Buck/LDO/ADC/ESD 反向验算
    │   ├── sch_links_guard.py       # Wave 7.8: sch-compose/v1 声明式 links 引脚支路扩展 + 滤波/Type-C CC/USB VBUS/晶振拓扑防呆
    │   ├── spice_gen.py             # 局部两跳切片直出 ngspice/LTspice .cir
    │   ├── live_sch_sdk.py          # 客户端分片放件/防反转文本/虚线框 JS 生成器
    │   └── lib_builder.py           # 陌生芯片自定义 Symbol + Footprint 构建
    │
    ├── [Phase 2–4 · 确定性制图尺子、显式落笔与 Wave 7.8 高速/扇出几何（旧自动求解器已于 v7.0 物理移除）]
    │   ├── manual_design.py         # draw-sch / draw-pcb 显式坐标、走线、过孔、护栏铺铜、FILL、禁布、板槽、丝印与分色
    │   ├── signal_trace.py          # 追引脚、跨网串联与支路查询
    │   ├── pcb_ruler.py             # 19 模式确定性 PCB 制图尺子（含 Wave 7.8 rounded45_pair/round_tune/check_channels/near_fanout/return_stitch）
    │   ├── hs_diff_geometry.py      # Wave 7.8: 同心圆弧 45° 差分对、真圆顶联合调长、局部窗口采样、Type-C A6/B6、锐角切线审计
    │   ├── fanout_channel_gate.py   # Wave 7.8: 解析圆弧/椭圆盘精确铜距、1:1 原生 11.8 mil/PROHIBIT 对齐、非累加连续通道净宽、贴盘扇出与回流地孔
    │   ├── corridor_power_audit.py  # Wave 7.8: RS-274X 实铜回流走廊投影、IPC-2221 支路电流/IR 压降预算、四线开尔文防劫持审查
    │   ├── board_plan.py            # `board-plan.json` 合同校验、锚点/焊盘邻近性/线层/制造阈值验算
    │   ├── pin_swap.py              # PinMux 安全约束 MCU 四边零交叉换脚编译器
    │   ├── workflow_compiler.py     # `roadmap`、11 阶状态机 `workflow-check`、ASCII 分区、同构克隆、6 波次规划
    │   └── pcb_macros.py            # 工业 PLC 8 区 & 双裸片多核 SoC 6 区参考宏与 `layout_score` 评分器
    │
    ├── [Phase 5 · 终局再 Layout 微调、铺铜、DRC、LVS 与固件交接]
    │   ├── auto_layout.py           # 端到端串联编排与重试控制器（受 board-plan 约束保护）
    │   ├── review_runner.py         # 上下文经济型一键总审（review_snapshot）与 HTML 签核台
    │   ├── quality_gate.py          # 数据手册外部 PDF 溯源档案与多维质量门禁校验器
    │   ├── pcb_audit.py             # 10 门禁 4 层 PCB 红圈 SVG 审计器
    │   ├── signoff_engine.py        # 6 重物理签核（RF 残桩/3W/绿油桥/丝印/0-via/Gate S6）+ 缝合地孔 + 四联 SVG
    │   ├── tapeout_signoff.py       # 内部设计估算和外部四源核对入口
    │   ├── gerber_ir.py / drill_ir.py # 光绘指令与钻孔证据
    │   ├── copper_geometry.py        # 多边形、孔壁、实铜分量
    │   ├── artwork_lvs.py            # 期望端点比对与定位
    │   ├── native_board.py          # 调度 EasyEDA 桌面端重建铜皮、原生 PCB DRC 与 Gerber 导出
    │   ├── lens.py                  # 高倍显微接触表（底层水平镜像/Pin1/0.5mm标尺）
    │   ├── ibom.py                  # 零 CDN 离线交互式装配 HTML BOM
    │   ├── diff_engine.py           # 硬件 PR 红绿 Diff SVG + 高危 ECO 分级
    │   ├── bom_optimizer.py         # 立创基础库省费与一键购物车 CSV
    │   └── handoff.py               # C11 `board_pins.h`（含 `BOARD_PINS_SPEC_SHA256`）+ `hardware_spec.json` 导出、`export_mechanical_envelope` 机械包络与双向固件逆校验
    │
    └── [底层数据总线与解析写回底座（所有阶段共用）]
        ├── eprj3_parser.py          # 纯 Python V4 `.eprj3`/`.epro2` 高速解析（<0.5s）
        ├── pcb_writer.py            # 纯 Python V4 `.epcb2`/`.epro2` 事务写回与锁坐标保护
        └── eprj3_bridge.py          # 调 `vendor/easyeda-eprj3` Node 校验/构建/客户端脚本桥
```

---

## 三、常见开发改动定位速查（Agent 改代码指南）

| 你要修改或新增的能力 | 首选改动文件 | 必须同步更新的文件与门禁命令 |
| :--- | :--- | :--- |
| 新增芯片/接插件真引脚或积木 | `data/verified_ic_pinouts.json` / `data/industrial_blocks.json` / `sch_builder.py` | 跑 `uv run pytest tests/test_v110_agent_native_workflow.py`（禁止伪造 `1..K` 假引脚） |
| 扩展 MCU PinMux / AF / 封装门禁 | `mcu_pinmux_validator.py` | 补测 `test_v110_mcu_pinmux_and_vault_bom_guardrails` |
| 增加 PCB 布局宏、区隔或禁布/铣槽规则 | `pcb_placer.py` / `board_plan.py` | 跑 `tests/test_board_plan.py` + `tests/test_v090_workflow_compiler.py` + `tests/test_v120_production_readiness.py` |
| 优化四层扇出、布线器或差分等长 | `pcb_router.py` / `specctra_dsn.py` | **严禁引入 EasyEDA `autoRouting`**；跑全量 `pytest` + 确认 `0` `ARTWORK_SHORT` |
| 调整丝印避障或新增丝印门禁 | `pcb_placer.py` + `signoff_engine.py` | 跑 `uv run pytest tests/test_silkscreen_v3.py` |
| 优化原理图紧凑拆块、选纸或零重叠标注 | `carbon_decomposer.py` / `carbon_topologies.py` / `sch_topology_layout.py` / `sch_engine.py` | 跑 `tests/test_v370_extension_and_schematic_layout.py` + `tests/test_design_quality.py` + `tests/test_v200_datasheet_sch_and_modular_pcb.py` |
| 更新嘉立创专业版伴生扩展（`.eext`） | `extension/` + `scripts/build_extension.py` | 跑 `uv run python scripts/build_extension.py` + `node scripts/check-ui-slop.cjs --offline-strict extension/iframe` + `tests/test_v370_extension_and_schematic_layout.py` |
| 新增 MCP 工具或 CLI 子命令 | 业务逻辑模块 -> `cli.py` + `mcp_server.py` | 更新 `README.md` / `AGENTS.md` / `tests/test_agent_eda_flow.py` 工具总数并跑 `evals/multi_model_bench.py --mode deterministic-mcp` |
