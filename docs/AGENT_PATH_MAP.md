# AgentEDA-Flow 全链路执行路径图与源码架构蓝图（`v3.7` · 协议基线 `v2.0.0` · 50 CLI / 53 MCP + `.eext` 扩展）

**检查结果读取顺序**　先核对 `scope / source_kind / input_hashes`，再读取 `verdict / missing / checks`。`verdict.py` 汇总必测项，`evidence.py` 保留输入摘要及完整报告。不能从子项、目录存在或展示页生成成功推断制造通过。先核对 [W0、W1 基线](W01_VERIFICATION.md)，再跑 [W2 文件级实铜对照](W02_ARTWORK_LVS.md)。 原生导出绑定用 `native_batch.py`，参考面用 `plane_verification.py`，见 [W3](W03_NATIVE_VERIFICATION.md)；受控 SPICE 数值验收用 `spice_verify.py`，见 [W4](W04_SPICE_VERIFICATION.md)；多候选布局优化与回退守卫用 `candidate_optimizer.py`，见 [W5](W05_CANDIDATE_OPTIMIZER.md)；可复用模块契约与变更影响分析用 `module_contracts.py`，见 [W6](W06_MODULE_CONTRACTS.md)。

For new release candidates, start with [the datasheet and assembly quality contract](DESIGN_QUALITY.md). This profile uses the same CLI and MCP path.

> **致所有接入本项目的 AI Agent（无论是否挂载外部知识库）与开发者：**  
> 1. **⛔ 严禁使用嘉立创 EDA 自带的自动布局与自动布线**（代码层已彻底禁用 `pcb_Document.autoRouting` 与 `--engine client`；桌面客户端仅用于真器件 `SYS_LIB` 引脚内省、`sch-drc`/`pcb-drc`、截图与制造文件导出）。  
> 2. **开局先看项目进度（Progress-First 三路分流）**：先调用 `eda_get_roadmap(project_path=...)` 或 `eda_workflow_check` 扫描当前工程处于哪一关。**已有原理图就跳过重画，只做 `pinmux-check`/`audit`/`physics` 体检后直接进 `Phase 2 规则 Layout`**；半成品 PCB 则从当前缺失环节续跑；空白项目才从 `Phase 1` 画起！
> 3. **双模式知识适应 & 6 阶段黄金顺向路径**：有知识库/技能时结合知识库与本仓规则画；没有外部知识库时，**100% 依据本仓规范 + 真实 LCSC 引脚查表 + `roadmap` 返回的紧凑 JSON 契约独立完成**：`Phase 0 规则/进度/查脚` → `Phase 1 画原理图(已有则仅体检)` → `Phase 2 规则 Layout` → `Phase 3 规则布线` → `Phase 4 摆放丝印` → `Phase 5 终调 Layout、铺铜与签核`。

---

## 一、全链路执行路径图（给画板 Agent 与 MCP 调用看）

```mermaid
flowchart TD
    START([AI Agent 接手硬件设计/改版任务]) --> CHECK_KB{是否挂载外部知识库<br/>或本地 Skills?}
    CHECK_KB -- 有知识库 --> KB_LOAD[读取外部知识库 + skills/agent-eda-flow/SKILL.md<br/>及 references/sch-00..07, pcb-01..06]
    CHECK_KB -- 无知识库 --> PROJ_LOAD[纯靠本仓规则: 读取 AGENTS.md + 本图<br/>+ pcb-design-workflow.md + design-spec.md]

    KB_LOAD --> PROG
    PROJ_LOAD --> PROG

    PROG[Step 0 · 先查项目当前进度与规范<br/>eda_get_roadmap project_path + eda_workflow_check] --> ENTRY{当前工程进度?}
    ENTRY -- "greenfield_from_zero<br/>(空白项目/无原理图)" --> P0
    ENTRY -- "from_existing_schematic<br/>(已有原理图)" --> SCH_CHK[只读体检现有原理图: eda_pinmux_check<br/>+ eda_audit_netlist + eda_solve_physics<br/>跳过 sch-build，仅错才调 sch-patch]
    SCH_CHK --> P2
    ENTRY -- "resume_partial_pcb<br/>(已有半成品 PCB)" --> RESUME[按 recommended_next_command<br/>直入当前卡住的 Phase 2/3/4/5]
    RESUME --> BAN

    subgraph P0 [Phase 0 · 规则装填与立创真器件查脚]
        P0A[eda_init_workspace + eda_spec_check<br/>冻结五表/接口/耐压总账] --> P0C[eda_parts_search + eda_lcsc_pins<br/>查官方 SYS_LIB 真实物理引脚与焊盘<br/>严禁编造 1..K 假引脚]
        P0C --> P0D[eda_calc_impedance<br/>计算目标叠层 50Ω/90Ω/100Ω 线宽]
    end

    P0 --> P1

    subgraph P1 [Phase 1 · 先画原理图与自愈 Schematic First]
        P1A[Agent 输出结构化多页拓扑 JSON<br/>eda_sch_build 库外料号自动 SYS_LIB 补水] --> P1B[eda_pinmux_check + eda_audit_netlist<br/>+ eda_solve_physics 确定性门禁]
        P1B -- 发现引脚/AF/VCAP/耐压错误 --> P1C[Agent 调用 eda_sch_patch<br/>增量改线自愈 PCB 坐标 0.0 mil 漂移]
        P1C --> P1B
        P1B -- 全绿通过 --> P1D[eda_sch_panel 右侧红字面板<br/>+ eda_sch_audit 6门禁<br/>+ eda_client_verify 原生 sch-drc]
    end

    P1 --> BAN[⛔ 禁止调用嘉立创自带自动布局/自动布线<br/>全权由 Agent 按规则编写约束并驱动确定性引擎]
    BAN --> P2

    subgraph P2 [Phase 2 · 再根据规则 Layout Rule-Driven Placement]
        P2A[eda_plan_init 宏观分区/同构多通道识别] --> P2B[eda_pin_swap<br/>MCU 四边零交叉顺向换脚]
        P2B --> P2C[Agent 编写 board-plan.json 锚点/邻近/规则<br/>+ eda_pcb_place 工业子电路宏布局]
        P2C --> P2D[eda_crystal_macro AN2867 直穿夹心<br/>+ eda_clone_channels 铜皮矩阵克隆<br/>+ eda_keepout_gen L2_GND禁挖+220V铣槽]
    end

    P2 --> P3

    subgraph P3 [Phase 3 · 再根据规则布线 Rule-Driven Routing]
        P3A[eda_route_plan 6波次规则拆解] --> P3B[eda_pcb_route engine=builtin 或 freerouting/hybrid<br/>前置内电腹底扇出 -> PAVA逃逸 -> PathFinder<br/>-> 7.5mil零短路救援 -> 135°差分等长]
    end

    P3 --> P4

    subgraph P4 [Phase 4 · 再摆放丝印 Silkscreen After Vias]
        P4A[eda_pcb_silk_align style=on-body-tight<br/>避开焊盘/新打过孔/铣槽/装配本体<br/>Rule #7 禁跨邻头 · Rule #8 距铜>=5mil]
    end

    P4 --> P5

    subgraph P5 [Phase 5 · 最后再 Layout 终调、铺铜与签核 Final Polish & Sign-Off]
        P5A[eda_review_snapshot + eda_render_lens<br/>+ eda_signoff_production 视觉与6门禁体检] --> P5_CHK{是否存在拥挤 /<br/>跨分割 Gate S6 /<br/>丝印或 DRC 告警?}
        P5_CHK -- 是: 回调重排 --> P5_FIX[Agent 微调局部器件位置/过孔/走线<br/>重跑 Phase 4 丝印重摆]
        P5_FIX --> P5A
        P5_CHK -- 否: 全绿定稿 --> P5B[eda_pcb_pour_and_fanout + eda_ground_stitch<br/>四层正片 POUR + 24.2/12.1mil 缝合地孔]
        P5B --> P5C[eda_client_verify pcb_drc=True export_fab<br/>+ eda_tapeout_signoff S2.5+四源光绘 PASS<br/>+ eda_export_handoff 导出 C11 board_pins.h]
    end
```

---

## 二、仓库源码分层结构图（给要修改/扩展代码的 Agent 看）

如果你打开本仓库是为了**编码迭代工具本身**，禁止直接堆在 `cli.py` 或写新外挂脚本；先对照下表锁定归属模块：

```text
agent-eda-flow/
├── AGENTS.md                        # 所有 AI Agent 进仓第一读（硬规矩 + 快速入口）
├── docs/AGENT_PATH_MAP.md           # 本文件：6 阶段执行路径图 + 源码编码地图
├── extension/                       # v3.7 嘉立创 EDA 专业版零权限伴生扩展（extension.json / src / dist / iframe）
├── scripts/build_extension.py       # Python -> 扩展单源同步、图标生成、.eext 打包与 jlc-ext.com 合规校验
├── skills/agent-eda-flow/           # 内嵌硬件工程专家知识库（SKILL.md + 16 篇实战手册 + pcb-design-workflow.md）
├── evals/                           # 多模型同任务卡兼容评测（tasks.json / multi_model_bench.py / RESULTS.md）
├── examples/                        # 4 套开源 .eprj3 测试基准 + board-plan 样例
├── tests/                           # 全量回归门禁（含 test_v370_extension_and_schematic_layout.py 等）
└── src/agent_eda_flow/
    ├── [入口与宿主接入层]
    │   ├── cli.py                   # 50 子命令 `agent-eda` CLI 统一路由
    │   ├── mcp_server.py            # 53 工具 JSON-RPC stdio MCP 服务（首工具 eda_get_roadmap）
    │   └── mcp_installer.py         # 安全原子安装 MCP 到 WorkBuddy/Cursor/Claude/Codex/Antigravity
    │
    ├── [Phase 0 · 环境/规范/器件真值/叠层]
    │   ├── env_paths.py             # 探测 lceda-pro、Freerouting、Fastroute、ngspice
    │   ├── spec_gate.py             # 外部工作区初始化与五表 design-spec.md 冻结校验
    │   ├── parts_catalog.py         # 立创基础库/扩展库标准件检索
    │   ├── eda_client_bridge.py     # SYS_LIB 引脚内省、原生 DRC/重建铺铜/截图/导出、工作区建档发布（client-project）与安全开窗（client-open）（禁用自动布线）
    │   └── si_pi_engine.py          # 17 套嘉立创叠层 50/90/100Ω 阻抗反演 + IPC-2152 载流/压降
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
    │   ├── spice_gen.py             # 局部两跳切片直出 ngspice/LTspice .cir
    │   ├── live_sch_sdk.py          # 客户端分片放件/防反转文本/虚线框 JS 生成器
    │   └── lib_builder.py           # 陌生芯片自定义 Symbol + Footprint 构建
    │
    ├── [Phase 2 · 规则驱动 Layout、宏布局、换脚与禁布区]
    │   ├── board_plan.py            # `board-plan.json` 合同校验、锚点/焊盘邻近性/线层/制造阈值验算
    │   ├── pin_swap.py              # PinMux 安全约束 MCU 四边零交叉换脚编译器
    │   ├── workflow_compiler.py     # `roadmap`、9 阶状态机 `workflow-check`、ASCII 分区、同构克隆、6 波次规划
    │   ├── pcb_macros.py            # 工业 PLC 8 区 & 双裸片多核 SoC 6 区自动宏布局与 `layout_score` 评分器
    │   └── pcb_placer.py            # SA 布局 + 工业宏（Buck/INA226/水平继电器/MCU护城河）+ AN2867晶振 + 铣槽 + 丝印求解
    │
    ├── [Phase 3 · 规则驱动四层布线与差分等长]
    │   ├── pcb_router.py            # 前置内电腹底扇出 + PAVA逃逸 + 早停PathFinder + 7.5mil零短路救援 + 135°差分等长
    │   └── specctra_dsn.py          # Specctra .dsn/.ses 导出导入 + 开源 Freerouting/Fastroute 调用
    │
    ├── [Phase 4 · 丝印]
    │   ├── pcb_placer.py            # `solve_pcb_silkscreen`（Rule #7 防骑邻头 + Rule #8 黄框轻贴与 >=5mil 铜净空）
    │   └── signoff_engine.py        # `audit_silkscreen_quality` 7 项丝印审计（含 S4_SILK_MISATTRIBUTED）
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
