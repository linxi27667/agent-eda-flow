# AgentEDA-Flow（`agent-eda-flow`）

> **先看检查范围。** `review` 汇总设计检查和四阶签核。`auto-layout` 只说明布局布线，`workflow-check` 只说明进度。`tapeout-signoff --require-full-fab` 缺证据返回 `2`，发现硬错误返回 `1`。离线通过和 SPICE 文件生成都不提供投板授权。外部光绘检查需安装 `geometry`。见 [W2 实铜验证和局部对照图](docs/W02_ARTWORK_LVS.md) 与 [W0、W1 基线](docs/W01_VERIFICATION.md)。 [W3 原生制造包与放行复核](docs/W03_NATIVE_VERIFICATION.md)、[W4 有指标 SPICE 仿真](docs/W04_SPICE_VERIFICATION.md)、[W5 多候选优化对照](docs/W05_CANDIDATE_OPTIMIZER.md) 与 [W6 可复用模块契约](docs/W06_MODULE_CONTRACTS.md) 分别记录原生包、仿真、候选优化与模块契约验收。

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（CLI / SDK / MCP）** ｜ 协议：**MIT 开源**  
> **在线交互展台**：[linxi27667.github.io/agent-eda-flow](https://linxi27667.github.io/agent-eda-flow/)（`agent-eda showcase` 生成）｜ 英文文档见 [README_EN.md](README_EN.md) ｜ 立项目标逐项验收见 [ACCEPTANCE.md](ACCEPTANCE.md) ｜ 多模型兼容实测台账见 [evals/RESULTS.md](evals/RESULTS.md)

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-53_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

> **所有 AI Agent 进仓先读**：[`AGENTS.md`](AGENTS.md) ｜ **设计契约**：[`DESIGN.md`](DESIGN.md) ｜ **全链路路径图与源码编码地图**：[`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md) ｜ **或直接调用 `uv run agent-eda roadmap` / MCP `eda_get_roadmap`**

**面向 AI Agent 与嘉立创 EDA 专业版（`.eprj3` / `.epro2`）的全流程硬件工程、物理验证 MCP 平台与专业版伴生扩展（`v3.9.1 + W0–W6` 物理签核升级 · 协议基线 `v2.0.0` · 50 CLI / 53 MCP + `v3.9.0` `.eext` 伴生扩展）：**
- **统一三态裁决与真实实铜签核（W0–W3）**：全入口统一 `PASS / FAIL / UNMEASURED`（退出码 `0 / 1 / 2`）与输入哈希证据链，离线通过绝不授予投板放行权限；可选 `geometry`（Shapely）后端按序矢量重建 RS-274X 铜区/极性清除/补画与 Excellon 镀/非镀孔连通，实现独立实铜 LVS、原生 4L/6L 制造包批次防篡改校验与参考面回流缺口审计；
- **受控 SPICE 数值验收、多候选优化与模块契约（W4–W6）**：隔离批处理 `ngspice` 仿真（防旧输出复用、严格数值/单位核对、负载对照与最坏情况/蒙特卡洛容差扫描）；基于独立验证计划与词典序不可变约束的隔离多候选布局布线优化（`auto-layout --optimize-candidates`）；以及电源、数字接口、模拟通道与精确二部图同构重复通道四类可复用模块契约（联动 `audit` / `diff` / `ECO.md`）；
- **自适应 A4/A3 零重叠原理图与双裸片/工业宏布局引擎（`v3.0–v3.9.1`）**：默认启用实时 `SYS_LIB` 真符号/真封装 + `112/112` 实核器件库，支持 `preset="carbon"` / `paper="A4-A3"` 自动选纸与全局 `ATTR` 零碰撞自愈；PCB 侧内置工业 PLC 8 区与双裸片 SoC 6 区宏布局、`STM32H743ZIT6` 6 层全链路与 `PinMux` 冲突自愈；在线展台（[linxi27667.github.io/agent-eda-flow](https://linxi27667.github.io/agent-eda-flow/)）主台展示由 `Google Gemini (Carbon)` 主导设计的 `IndCtrl-F407-4G`（`454` 器件 `4` 层量产工业板）；
- **嘉立创 EDA 专业版伴生扩展（`v3.9.0` · [`extension/`](extension/README.md)）**：零外部权限、零 CDN 的本地离线五大工作台 `.eext` 扩展，内置 17 套嘉立创叠层与 50Ω RF CPWG 铺铜扫频规则一键灌入、免费打样/过孔墙/反焊盘连槽/BOM 省费、尺规缝合地孔与丝印医生、跨页防呆与 `board_pins.h` 及签核定位，与 Python 引擎单源同步并经 `lceda-pro V4.1.128` 实机接口验证；开局先查工程进度三路分流、⛔ 严禁使用嘉立创自带的自动布局与自动布线。

- **双模式知识自适应**：已挂载外部/内置知识库（[`skills/agent-eda-flow/`](skills/agent-eda-flow/SKILL.md) 16 篇手册）时按知识库+项目规则画；**无知识库时全权依据项目文档（[`AGENTS.md`](AGENTS.md) / [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md) / `board-plan.json`）+ `eda_lcsc_pins` 真引脚查表独立画！**
- **工程读写无需额外运行时依赖**：纯 Python 3.11+ 直接读写 V4 `.eprj3` 与 `.epro2`（`<0.5s`），原生嘉立创专业版 CLI（`lceda-pro`）**仅用于** `SYS_LIB` 器件引脚内省、原件同步、高清截图、`sch-drc`/`pcb-drc` 与 Gerber 导出，绝不调用客户端自动布局/自动布线。

---

## 零、全链路路径总图与代码结构地图（Agent 编码与画板第一入口）

> 完整模块分层、常见改码对照表与双模式细节见 [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md)。

```mermaid
flowchart TD
    A[AI Agent 接手任务<br/>调 agent-eda roadmap --path PROJ / workflow-check] --> B{有无知识库?}
    B -- 有知识库 --> KB[读知识库 + skills/agent-eda-flow/SKILL.md<br/>与 16 篇实战手册]
    B -- 无知识库 --> NO_KB[全权按本项目 AGENTS.md + docs/AGENT_PATH_MAP.md<br/>+ design-spec.md / board-plan.json]
    KB --> C{先查项目进度?}
    NO_KB --> C
    C -- 从零开始 --> P0[Phase 0 · 查脚与叠层<br/>init / spec-check / lcsc-pins / impedance] --> P1[Phase 1 · 先画原理图与自愈<br/>sch-build -> pinmux-check/audit/physics -> sch-patch -> sch-drc]
    C -- 已有原理图 --> R1[读现有原理图并只读体检<br/>pinmux-check / audit / physics -> 直接画板!]
    C -- 已有半成品PCB --> RS[按 recommended_next_command 直入当前阶段]
    P1 --> P2
    R1 --> P2
    RS --> P2
    P2[Phase 2 · 再根据规则 Layout<br/>plan-init -> pin-swap -> board-plan -> pcb-place --plan -> crystal-macro/clone -> keepout-gen<br/>⛔ 严禁嘉立创自带自动布局]
    P2 --> P3[Phase 3 · 再根据规则布线<br/>route-plan -> pcb-route --engine builtin / freerouting / hybrid<br/>前置内电扇出 + 逃逸 + PathFinder + 7.5mil救援 + 135°等长<br/>⛔ 严禁嘉立创自带自动布线]
    P3 --> P4[Phase 4 · 再摆放丝印<br/>pcb-silk --style on-body-tight<br/>避焊盘/过孔/铣槽/本体 · Rule#7禁骑邻头 · Rule#8 >=5mil]
    P4 --> P5[Phase 5 · 最后再 Layout 终调、铺铜与签核<br/>review/lens/signoff 复查 -> 局部微调Layout与重排丝印 -> pcb-pour/ground-stitch -> 原生pcb-drc -> tapeout-signoff -> C11 handoff]
```

### 源码 6 阶段模块路由（给修改/扩展本仓代码的 Agent 看）

| 所属阶段 | 源码路径（`src/agent_eda_flow/`） | 负责什么 |
| :--- | :--- | :--- |
| **总入口与路线图** | `cli.py`（50 命令）、`mcp_server.py`（53 工具含 `eda_get_roadmap`、`eda_client_project`、`eda_client_open`、`eda_generate_showcase`）、`mcp_installer.py` | CLI/MCP 分发、多宿主安装、工作区建档发布、静态展台生成与阶段导航 |
| **Phase 0 · 查脚与叠层** | `env_paths.py`、`spec_gate.py`、`parts_catalog.py`、`eda_client_bridge.py`、`si_pi_engine.py` | 五表冻结、真引脚/自动补水（**禁用 client 自动布线**）、17 套叠层阻抗 |
| **Phase 1 · 先画原理图** | `sch_builder.py`、`carbon_decomposer.py`、`carbon_topologies.py`、`sch_topology_layout.py`、`sch_engine.py`、`power_graph.py`、`blocks.py`、`mcu_pinmux_validator.py`、`audit.py`、`physics_solver.py`、`spice_gen.py`、`spice_verify.py`、`module_contracts.py`、`live_sch_sdk.py`、`lib_builder.py` | 自适应 A4/A3 零重叠 Carbon 原理图、零漂移 ECO、24 积木（112 颗 `SYS_LIB` 实核）、封装感知 PinMux 自愈、$g_{m,\text{crit}}$/LDO 物理检查、受控 `ngspice` 数值仿真与容差扫描（W4）、四类可复用模块契约与图同构检查（W6） |
| **Phase 2 · 规则 Layout** | `board_plan.py`、`pin_swap.py`、`workflow_compiler.py`、`pcb_placer.py`、`pcb_macros.py`、`candidate_optimizer.py` | 工业 PLC 8 区 & 双裸片多核 SoC 6 区自动宏布局、非对称封装零出板钳位、`proximity`/`VCAP` 强制紧贴、晶振夹心、同构克隆、四层禁布与铣槽、隔离多候选优化与漂移回退（W5） |
| **Phase 3 · 规则布线** | `pcb_router.py`、`specctra_dsn.py` | 前置腹底扇出、PAVA 逃逸、早停 PathFinder、`7.5 mil` 救援、`135°` 差分等长、`Freerouting` |
| **Phase 4 · 摆放丝印** | `pcb_placer.py`（`solve_pcb_silkscreen`）、`signoff_engine.py`（`audit_silkscreen_quality`） | 避过孔/避本体/防骑邻头丝印编排与 `Gate S4.7` 审计 |
| **Phase 5 · 终调/铺铜/签核** | `verdict.py`、`evidence.py`、`gerber_ir.py`、`drill_ir.py`、`copper_geometry.py`、`artwork_lvs.py`、`native_batch.py`、`plane_verification.py`、`auto_layout.py`、`review_runner.py`、`quality_gate.py`、`pcb_audit.py`、`signoff_engine.py`、`tapeout_signoff.py`、`native_board.py`、`lens.py`、`ibom.py`、`diff_engine.py`、`handoff.py` | 统一三态裁决与证据链（W1）、RS-274X/Excellon 实铜矢量 LVS（W2）、原生 4L/6L 制造包与参考面核查（W3）、四层 `POUR` 缝合地孔、原生 `pcb-drc`、模块变更影响 ECO 与 C11 固件交接 |
| **专业版伴生扩展（`.eext`）** | [`extension/`](extension/README.md)、[`scripts/build_extension.py`](scripts/build_extension.py) | 零外部权限、零 CDN 嘉立创专业版伴生扩展（17 叠层阻抗/IPC-2152 速算、基础库省费定位、PCB 轻量 DFM、签核报告点击定位），与 Python 单源同步 |
| **底层 V4 数据读写** | `eprj3_parser.py`、`pcb_writer.py`、`eprj3_bridge.py`、`bom_optimizer.py` | 无依赖解析与事务写回 `.eprj3` / `.epro2` |

---

## 一、快速安装（1 分钟零门槛复现）

前置环境：**Python >= 3.11**、**Node.js >= 18**（用于调用内置官方 `easyeda-eprj3` 校验与 DRC 脚本）、推荐包管理器 [`uv`](https://docs.astral.sh/uv/)（也支持标准 `pip`）。

```bash
# 1. 克隆仓库
git clone https://github.com/linxi27667/agent-eda-flow.git
cd agent-eda-flow

# 2. 安装（方式 A：uv 推荐；方式 B：pip editable）
uv sync --extra dev
# 或：pip install -e ".[dev]"

# 3. 体检环境、查看 Agent 6 阶段路径图、查真引脚并确认 50 CLI / 53 MCP 就绪
uv run agent-eda roadmap
uv run agent-eda detect
uv run agent-eda parts --query "STM32H750"
uv run agent-eda lcsc-pins C404010
uv run agent-eda mcp-install --client workbuddy --dry-run
uv run agent-eda --help
```

### 一条命令验证全部 4 套官方参赛测试案例 + 24 变异体投板签核基准（约 2 秒完成）

```bash
uv run python scripts/run_competition_cases.py
uv run agent-eda tapeout-signoff --path examples/case1-555-typec-breath-led/board_eprj3 --benchmark-mutations
```

运行后会在 `out/competition_demo/` 下自动生成全部可核验产物（红圈审计 SVG、离线交互式 iBOM HTML、SPICE `.cir` 网表、红绿改版 Diff SVG、C11 `board_pins.h`、四层逐层签核对比 SVG 与汇总 JSON），终端最后一行输出 `"all_cases_verified": true`。

---

## 二、4 套可运行开源 `.eprj3` 测试案例与预期结果

> 全部案例位于 `examples/`，均为 100% 开源原创 `.eprj3` 工程，可直接用嘉立创 EDA 专业版打开编辑。

### 案例 1：Type-C 5V / 锂电 555 呼吸灯板（正常流 · 一键全自动成板与 100/100 DRC 签核）

- **工程路径**：[`examples/case1-555-typec-breath-led/board_eprj3`](examples/case1-555-typec-breath-led/board_eprj3)（呼应赛事官方 555 呼吸灯入门练习）
- **运行命令**：
  ```bash
  uv run agent-eda auto-layout \
    --path examples/case1-555-typec-breath-led/board_eprj3 \
    --out out/case1_routed \
    --stackup JLC04161H-7628 \
    --svg out/case1_audit.svg \
    --ibom out/case1_ibom.html
  ```
- **预期结果**：
  - 自动反演 `JLC04161H-7628` 叠层参数（`50Ω CPWG = 13.26 mil`，`90Ω USB = 13.60 mil`，`100Ω ETH/CAN = 11.53 mil`）；
  - SA 自动布局将半周线长（HPWL）从 `4910.8 mil` 压缩至 `2177.7 mil`（缩短 **55.7%**），自动解开引脚旋转交叉；
  - Steiner 45° A* 完成 **`18/18`（100%）** 连接布通、铺铜与 8 槽丝印对齐；
  - 10 门禁 PCB 审计通过（`0` Error），官方 `easyeda-eprj3` 4 门禁（`validate / erc / lint-layout / drc`）全部通过且 **DRC `100/100` 满分**；
  - 输出 `out/case1_audit.svg` 与零 CDN 离线 `out/case1_ibom.html`。

---

### 案例 2：四层 MCU 通信控制板（正常 + 异常埋坑对照 · 红圈 DFM/EMC 审计与 BOM 省费）

- **工程路径**：
  - 异常埋坑版：[`examples/case2-4layer-mcu-emc-audit/faulty_board`](examples/case2-4layer-mcu-emc-audit/faulty_board)（故意埋设 5 类典型硬件/工艺硬伤）
  - 局部修复版：[`examples/case2-4layer-mcu-emc-audit/fixed_board`](examples/case2-4layer-mcu-emc-audit/fixed_board)（按门禁修复并由内置引擎布通）
- **运行命令**：
  ```bash
  uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty
  uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/fixed_board  --out-dir out/case2_fixed
  ```
- **预期结果对照**：

| 审计维度 | `faulty_board`（埋坑版实测） | `fixed_board`（修复版实测） |
| :--- | :--- | :--- |
| **综合签核 `passed`** | `false`（精准拦截） | **`false`（四阶签核仍有 2 个时钟过孔和 5 处丝印压焊盘）** |
| **反向物理 `ADC` 分压** | `1` Error：`R1/R2=10k/10k` 导致 `MCU_ADC0 = 12.0V` 烧毁 IO | **`0` Error**：`100k/10k` 分压 `2.182V <= 3.35V` |
| **立创 SMT 基础库省费** | 识别 4 颗扩展库阻容，提示可省换料费 **`¥80.0`** 并给出 1:1 基础库料号 | **`¥0.0`** 可省项（全部替换为基础库料号） |
| **10 门禁 PCB 红圈审计** | **`8` Error + `6` Warning**（内层违规走线、`X1` 误挖 `L2_GND`、`18/8mil` 收费微孔、SMD 无阻焊堤、`22mil` 错宽 50Ω 射频线与间距/扇出硬伤） | **`0` Error**（信号全在外层、`L2_GND` 完整实心、全免费 `24/12mil` 过孔、`13.5mil` 50Ω 线） |
| **IPC-2152 电源完整性** | **`1` Warning**：`VDD24V` `8.0mil` 咽喉（`1.02A < 2.5A`，压降 `84.5mV`） | **`0` Warning**：宽主干压降降至 `33.2mV` 内 |
| **官方 `eprj3` 4 门禁** | `false` | **`true`（`validate/erc/lint/drc` 全通）** |

---

### 案例 3：开源 STM32F407 工业 IO 模块（局部 SPICE 仿真 + PR 铜皮 Diff + C11 固件交接）

- **工程路径**：[`examples/case3-industrial-io-spice-handoff/rev_a`](examples/case3-industrial-io-spice-handoff/rev_a) 与 [`rev_b`](examples/case3-industrial-io-spice-handoff/rev_b)
- **运行命令**：
  ```bash
  # 1. 原理图局部两跳切片直出 ngspice/LTspice .cir 网表
  uv run agent-eda spice --project examples/case3-industrial-io-spice-handoff/rev_a \
    --focus-net MCU_ADC0 --stim-net VDD24V --out out/case3_adc_filter.cir

  # 2. 硬件 Git PR 改版差异分析 + 红绿铜皮可视化 Diff SVG
  uv run agent-eda diff --old examples/case3-industrial-io-spice-handoff/rev_a \
    --new examples/case3-industrial-io-spice-handoff/rev_b --svg out/case3_diff.svg

  # 3. 硬件定版一键导出 C11 board_pins.h + hardware_spec.json 固件交接包
  uv run agent-eda handoff --project-path examples/case3-industrial-io-spice-handoff/rev_b \
    --out-dir out/case3_handoff --project open_io_node
  ```
- **预期结果**：
  - `spice`：从 `.eprj3` 自动切片导出 `3` 元件局部 RC 滤波网表（`R1=100k`, `R2=10k`, `C1=100nF`）并自动合成 `VDD24V` DC/AC 激励；
  - `diff`：精准检出新增器件 `R3`（`120Ω` CAN 终端电阻）、`C1` 属性变更（`100nF -> 1uF`，`C14663 -> C15849`）、`U1` 引脚 `4/5` 接入 `MCU_CAN1_RX/TX` 与 `5` 条新增铜皮，生成红绿对照 `out/case3_diff.svg`；
  - `handoff`：识别主控 `STM32F407ZET6` 及 `5` 根有效业务引脚，输出 `hardware_spec.json`、`board_pins.h` 与 `pcb_constraints.json`。

---

### 案例 4：开源四层工业 IoT 射频/安规板（四阶量产签核 + 一键缝合地孔 + 多环丝印求解）

- **工程路径**：[`examples/case4-4layer-industrial-signoff/before_signoff`](examples/case4-4layer-industrial-signoff/before_signoff) 与 [`after_signoff`](examples/case4-4layer-industrial-signoff/after_signoff)
- **运行命令**：
  ```bash
  # 1. 对签核前四层板执行五重四阶物理签核，并生成 L1/L2/L3/L4 四联逐层体检图
  uv run agent-eda signoff --path examples/case4-4layer-industrial-signoff/before_signoff \
    --rf-width 13.5 --svg out/case4_before_4layer.svg

  # 2. 一键注入免费规格 (24.2/12.1 mil) 缝合地孔与高速伴随回流孔 + 多环零碰撞丝印求解 + 二次签核
  uv run agent-eda ground-stitch --path out/case4_after_remediated
  uv run agent-eda pcb-silk --path out/case4_after_remediated
  uv run agent-eda signoff --path out/case4_after_remediated --rf-width 13.5 --svg out/case4_after_4layer.svg
  ```
- **预期结果**：
  - `before_signoff` 精准拦下 **`9` 项四阶硬伤**：`1` 处 `70 mil` 射频开路残桩（`S1_RF_OPEN_STUB`）、`1` 组长距离 `< 3W` 平行串扰（`S2_3W_CROSSTALK`）、`1` 颗 `16/8 mil` 收费微孔（`S3_PAID_MICROVIA`）、`11` 处丝印压盘/出框/倒置（`S4`）与 `1` 块 `0-via` 浮空铺铜（`S5_FLOATING_POUR_ZERO_VIA`）；
  - `ground-stitch` + `pcb-silk` 自动补齐 **`17` 颗免费规格 `24.2/12.1 mil` 地孔**（含高速时钟伴随回流孔、铺铜锚点与板边法拉第围栏，自动避让内层窄电源脖颈）并将丝印问题 **`11 -> 0`** 清零，复检实现 **`passed: true`（`0` Error / `0` Warning）** 并输出 `case4_before_4layer.svg` / `case4_after_4layer.svg`。

---

## 三、核心架构与 50 CLI / 53 MCP 能力总览（按 6 阶段顺序）

| 核心引擎 / 命令 | 所属阶段与解决的硬件工程痛点 |
| :--- | :--- |
| **`roadmap` / `detect` / `init` / `impedance`** (`v1.2.0`) | **`Phase 0` 路径引导与规则装填（`eda_get_roadmap`）**：识别有/无知识库环境并输出 `Phase 0 -> 5` 标准链路、源码编码地图与 `⛔ 禁用嘉立创自带自动布局/布线` 约束；完成五表冻结与 17 套嘉立创叠层阻抗求解 |
| **`parts` / `lcsc-pins` / `sch-build` / `sch-patch`** (`v1.1.0`–`v1.2.0`) | **Agent 主导真器件原理图构建、实时立创自动补水与零漂移增量改版（`eda_parts_search` / `eda_lcsc_pins` / `eda_sch_build` / `eda_sch_patch`）**：查询立创基础库与官方 `SYS_LIB` 真实物理引脚号+焊盘几何（绝不伪造 `1..K` 顺序假引脚）；`v1.2.0` 新增目录外立创 `Cxxxx` 器件实时 `SYS_LIB` 自动补水并持久缓存至 `~/.cache/agent-eda-flow/hydrated_pinouts.json`；支持局部改线/换料/增删模块的增量 ECO 改版且未改动器件 PCB 坐标 `0.0 mil` 零漂移 |
| **`pinmux-check` / `client-verify` / `mcp-install`** (`v1.1.0`–`v1.2.0`) | **主控 PinMux 严苛自愈、嘉立创桌面原生 `pcb-drc` / 制板导出与跨端一键挂载（`eda_pinmux_check` / `eda_client_verify` / `eda_mcp_install`）**：按 `STM32F103/F407/H750` 与 `ESP32-S3` 数据手册真值表拦截非法外设/引脚/AF/`VCAP` 并返回 `legal_candidates` 自愈；联动嘉立创专业版跑原生 `sch-drc` / **`pcb-drc`**、高清 PNG 渲染与 **`--export-fab` 真 Gerber/BOM/CPL 导出**；`mcp-install` 原子安全合并 `WorkBuddy / Cursor / Claude / Codex / Antigravity` 配置（保留既有 MCP 服务） |
| **`sch-audit` / `sch-panel` / `sch-annotate`** (`v1.0.0` 新增) | **原理图绘制、图外布局面板与双分支教材标注闭环**：6 门禁 V4 `.esch2` 画布几何审计（零 `NetPort`、零命名导线、零 `#000000` 虚线框溢出、跨页符闭合、标准四脚晶振对角 4×独立 `GND`）+ 右侧图框外 `x = sheet_w + 60` `#D60000` 鲜红位号级 PCB 布局面板合成 + 双分支物理隔离锁 `A2/A1` 四色教材精讲卡片引擎（`electrical_changes == 0`、`100nF` A/B 分流与零碰撞门禁） |
| **`workflow-check` / `plan-init`** (`v0.9.0`–`v1.0.0`) | 11 阶全栈（原理图→PCB→光绘签核）弱模型防呆状态机门禁（拦截跳步与反向晶振残桩，直出下一条确定性 CLI）+ 图着色同构多通道自动识别、人工黄金种子识别、对称巴伦/干接点交叉检测与二维 ASCII 宏观分区表 |
| **`clone-channels` / `crystal-macro`** (`v0.9.0` 新增) | 第 0 路黄金种子微布局与**手布工整铜皮/过孔**一键克隆至 `1×N / N×1 / 2×3` 阵列（自动跨网映射）+ ST `AN2867` 晶振对向内信号外地直穿夹心宏（`IC -> C_L1/C_L2 -> X`）与 `10 mil` `45°` `L1` 零残桩走线 |
| **`keepout-gen` / `route-plan`** (`v0.9.0` 新增) | 四层 `AN2867`（整簇包络）/`SLVA477`（内缩腹底）/`RJ45`/`220VAC` 禁布区 + 分段带加强筋/L 型 `1.60 mm` 物理铣槽（严保实心 `L2_GND`）+ 6 波次人机协同锁定布线流水线 |
| **`auto-layout`** (`eda_auto_layout`, W5) | 一键闭环编译器：叠层 SI 反演 → 引脚旋转 SA 布局 + 共线 TVS → Steiner/Freerouting 布线 + 135° 差分等长 → 铺铜 → 丝印 → 10 门禁 + 官方 DRC；支持 `--optimize-candidates` 与 `--verification-plan` 隔离多候选词典序选优、不可变约束守卫、重放校验与源工程漂移中止 |
| **`tapeout-signoff`** (`eda_tapeout_signoff`, W1–W3) | 默认 `S2.5` 设计级近似连通检查；提供外部制造包时通过 `geometry` 按序重建 RS-274X 区域/清除/补画与 Excellon 孔壁连通做实铜 LVS，缺后端或未支持图元显式返 `UNMEASURED`。支持 `--native-batch`、`--plane-plan` 与 `--release-check`（批次防篡改、参考面回流缺口与外部受控审批隔离），统一 `PASS=0/FAIL=1/UNMEASURED=2` |
| **`lens` / `review --html`** (`eda_render_lens`, `v0.8.0`–`v0.9.0`) | 局部视觉显微接触表 SVG（支持 `--focus-group crystals` 晶振整簇+紫色禁布区+青色铣槽切片、底层自动镜像 `BOT (MIRRORED)`、`1.0 mm` 比例尺、`+3 mil` 阻焊环）+ 零 CDN 单页签核工作台 HTML |
| **`signoff` / `ground-stitch`** (`v0.6.0`–`v0.8.0`) | 六重量产物理签核（50Ω RF 零残桩、3W 平行串扰、嘉立创免费过孔与绿油桥、6 项丝印审计、`0-via` 浮空铺铜、**高速线跨参考面分割槽回流断裂与 IC 去耦回路 `Gate S6`**）+ 一键 `24.2/12.1 mil` 缝合地孔 + L1～L4 四联逐层 SVG |
| **`pin-swap`** (`v0.7.0`–`v0.8.0`) | PinMux 安全约束的四边零交叉换脚编译器：锁定电源/SWD/晶振/ESP32 Strapping/STM32 特殊脚，强制 `GPIO/ADC/同组 AF` 等价类与 `EXTI_n` 中断线互斥，支持 `--apply-copy` 副本重写并同步 `board_pins.h` |
| **`impedance` / `pi-audit`** | **17 套嘉立创真实叠层**（`7628/3313/1080/2116` 跨 `0.8~1.6mm` 及 `2oz` 重铜）电磁阻抗求解（对齐 Si9000 `±0.2 mil`）+ `IPC-2152` 实布电源轨载流与直流压降 $\Delta V$ 审计 |
| **`pcb-place` / `pcb-route` / `pcb-silk`** (`v1.2.0` 零飞线升级) | **`Phase 2~4` 规则驱动 Layout -> 规则布线 -> 丝印编排（严禁调用嘉立创自带自动布局/布线）**：**工业子电路宏布局**（`Buck` 功率环、`INA226` 开尔文采样、水平 `LV-left -> HV-right` 继电器与端子列、`105 mil` 细间距 MCU 扇出护城河、`25 mil` 阻容齐排）、**前置四层内电腹底优先扇出（`100%` 平面焊盘连通）+ PAVA `45°` 逃逸 + 早停 PathFinder + `7.5 mil` 零短路救援（99 件四层 `OpenPLC-H750` 实现 `121/121 = 100.0%` 零飞线与 `0` 短路）**、开源混合级联（`Freerouting -> Builtin`）与 `on-body-tight` 避孔/防骑邻头丝印 |
| **`pcb-pour` / `ground-stitch` / `review` / `signoff`** | **`Phase 5` 最后再 Layout 终调、铺铜与签核**：结合 `review` / `lens` 体检微调布局与重排丝印，生成四层 `POUR` 与 `24.2/12.1 mil` 缝合地孔，通过六重物理签核与原生 `pcb-drc` |
| **`review` / `audit` / `physics` / `bom-optimize`** | 单次解析 `<1s` 全栈体检：网表防呆、跨 `0Ω/电感/磁珠/保险丝` 四阶轨压传播与电容耐压/Type-C `CC 5.1kΩ` 反向物理验算、**`audit --module-contracts` 四类可复用模块契约（含精确图同构重复通道，W6）**、嘉立创基础库省 `¥20/种` 优化与一键购物车 CSV（`--cart-csv`） |
| **`pcb-audit` / `ibom` / `diff` / `spice` / `handoff`** | 10 门禁编号红圈 SVG、零 CDN 交互式 `ibom.html`、带高危风险分级与模块契约变更影响的 `ECO.md` 改版 Diff（`diff --module-contracts`）、**`spice --verify-spec` 受控 `ngspice` 数值断言/负载对照/角点与蒙特卡洛容差扫描（W4）**、**C/`.ioc` 双向固件引脚契约与 `BOARD_PINS_SPEC_SHA256` 防漂移反向校验**（`--verify-firmware`）、I2C 上拉/地址译码与机械包络辅助 `export_mechanical_envelope` |
| **`mcp` / `mcp-install`**（53 工具 JSON-RPC stdio） | 一键原子挂载 WorkBuddy、Antigravity、Claude Code、Codex、Cursor 及嘉立创专用 Agent，实现多模型厂商同任务卡协同 |

---

## 四、MCP 一键接入与多模型同任务卡实测

### 1. 一键安全配置（推荐）或手动启动 53 工具 stdio MCP Server

```bash
# 一键原子合并配置（保留原有 MCP 服务；支持 workbuddy / cursor / claude / codex / antigravity / all）
uv run agent-eda mcp-install --client workbuddy
uv run agent-eda mcp-install --client cursor --dry-run
```

手动配置示例：

```json
{
  "mcpServers": {
    "agent-eda-flow": {
      "command": "uv",
      "args": ["--directory", "/path/to/agent-eda-flow", "run", "agent-eda", "mcp"]
    }
  }
}
```

### 2. 多模型同任务卡实测与运行命令（详见 [evals/RESULTS.md](evals/RESULTS.md)）

- `v1.9.0` 已实测（2026 旗舰档）：`DeepSeek (deepseek-v4-pro)` **`6/6 PASS`** · `Qwen (qwen4-max)` **`6/6 PASS`** · `GLM (glm-5.4)` **`6/6 PASS`** · `MiniMax (minimax-m4)` **`6/6 PASS`** · `Kimi (kimi-k3.1-pro)` `5/6`（T4 漏调 `eda_sch_build`）。
- 在线交互展台（[`agent-eda showcase`](https://linxi27667.github.io/agent-eda-flow/)）：当前聚焦展示由 `Google Gemini (Carbon)` 主导设计的 `IndCtrl-F407-4G`（`454` 器件 4L 量产工业控制板）实机检验台与光绘/BOM/CPL 制板包。

```bash
# 离线验证 53 工具 stdio MCP 契约与标准任务卡（免 API Key）
uv run python evals/multi_model_bench.py --mode deterministic-mcp --save

# 运行任意 OpenAI 兼容 / Anthropic / Gemini 模型厂商实测（Key 仅从环境变量读取）
uv run python evals/multi_model_bench.py --vendor DeepSeek --model deepseek-v4-pro \
  --protocol openai --base-url https://api.deepseek.com/v1 --api-key-env DEEPSEEK_API_KEY --save
```

---

## 五、嘉立创 EDA 专业版伴生扩展（`extension/` · `v3.9.0` `.eext` 一键构建与扩展广场上架）

面向在嘉立创 EDA 专业版（`V2.2.0+` / `V4.x`）内直接灌规则、做免费打样前检、打地孔/禁布区/理丝印与复核签核的硬件工程师，本仓开源一套**零外部权限、零外部 CDN、与 Python 引擎单源同步、经 `lceda-pro V4.1.128` 实机接口验证**的五大工作台伴生扩展 [`extension/`](extension/README.md)：

| 工作台页签 | 扩展内核心实用能力（顶部菜单 `AgentEDA-Flow` 一键呼出） | 与主引擎同步 & 实机接口 |
| :--- | :--- | :--- |
| **1. 叠层阻抗 & 规则一键灌入** | 离线查 17 套嘉立创叠层 `50Ω/90Ω/100Ω` 线宽、**50Ω RF `6/8/10/12/15 mil` 顶层铺铜间隙阻抗联动预警（CPWG Gap Sweep）**与 `IPC-2152` 载流压降 ΔV；**按四梯队分类并扫描整板网名（USB 90Ω、ETH/CAN/MIPI 100Ω、RF 50Ω、RMII/QSPI 连续参考与 Buck `_FB` 开尔文反馈），勾选后一键灌入当前 PCB** | `scripts/build_extension.py` 同步 `si_pi_engine.py` + `eda.pcb_Drc.create*` |
| **2. 免费打样前检 & BOM 省费** | 核查 **`<= 100×100mm` 免费打样券门槛**、铜层数、收费微孔（支持**一键替换全部小孔为免费 `24.2/12.1 mil` 过孔**）、**不同网过孔孔壁距（`< 0.254mm` 红线）与内层反焊盘连槽（邮票孔效应）扫描**、差分/等长组实测线长偏斜 ΔL，以及立创基础库 BOM 省费（`¥20/种` + CSV 导出 + 点击定位） | 同步 `data/standard_parts.json` 51 款基础库 + `eda.pcb_PrimitiveVia.modify` / `pcb_Net.getNetLength` |
| **3. 地孔 / 禁布区 / 丝印工具** | 读取真实焊盘尺寸、全部禁布区、板槽与内层电源铜皮窄颈护航，**一键免费尺规正交/交错缝合地孔**；自动识别晶振/功率电感生成 `TopLayer` 锁定 `no-pours` 框（**严保 `L2_GND` 实心不挖**）；**丝印医生**（含 `180°->0°` 锚点防压盘补偿与 `L4` 错误镜像修复）+ **双面端子丝印一键放大对中** | `eda.pcb_PrimitiveVia.create` + `pcb_PrimitiveRegion` / `Fill` / `Pour` + `pcb_PrimitiveAttribute` / `String` |
| **4. 原理图防呆 & `board_pins.h`** | 跨页读取完整网表 JSON，抓出单端悬空网、**编辑距离 `<= 2` 疑似网名拼错（如 `UART1_TX` vs `UART1_TXD`）**、Type-C `CC 5.1kΩ` 与 I2C 上拉；选择主控一键生成并导出 **C11 `board_pins.h` + Markdown 引脚总表** | `eda.sch_Netlist.getNetlist()` / `eda.pcb_Net.getNetlist()` + `eda.sys_FileSystem.saveFile` |
| **5. 签核报告定位 & AI 桥接** | 导入 `agent-eda review / signoff / tapeout-signoff` 产出的 JSON 报告，在专业版画布中点击居中选中并绘制指示标记；**一键提取当前板 AI 诊断上下文**粘贴给 MCP Agent | 与 CLI/MCP 签核 Schema 100% 互通 + `eda.dmt_EditorControl.generateIndicatorMarkers` |

```bash
# 1. 从 Python 引擎单源同步数据、生成 256×256 图标、校验规范并打包 .eext
uv run python scripts/build_extension.py

# 2. 本地导入或上架扩展广场：
#    - 本地导入：嘉立创 EDA 专业版 -> 顶部菜单「高级(A)」->「扩展管理器(E)...」->「导入」，选择 extension/dist/agent-eda-flow-companion-3.9.0.eext（导入后重启客户端生效）
#    - 扩展广场上架：上传同一 .eext 至 https://jlc-ext.com/（零 externalInteractions 权限，满足安全审核要求）
```

---

## 六、开源硬件工程与四层板 EMC 实战宝典（16 篇实战手册 + Agent Skill）

除可执行 CLI / MCP 引擎外，本仓库在 [`skills/agent-eda-flow/`](skills/agent-eda-flow/SKILL.md) 中完整开源了从 `450+` 器件四层工业控制板（`STM32F407 + 4G Cat.1/GNSS + 百兆以太网 + NFC + 10路光耦 + 6路24V高边输出 + 3路220VAC继电器`，双轮 `0-DRC` 量产定版）实战炼化出的 **16 篇硬件工程与嘉立创 EDA 自动化实战手册**（下表列 14 篇原理图与四层板核心专题，另附 2 篇[布局布线工作流](skills/agent-eda-flow/references/pcb-design-workflow.md)与[官方资料索引](skills/agent-eda-flow/references/pcb-design-sources.md)）——既可供硬件工程师直接精读，也可挂载给任意 AI Agent 按需加载：

- **Skill 总入口**：[`skills/agent-eda-flow/SKILL.md`](skills/agent-eda-flow/SKILL.md)（零猜参数速抄 + 原理图/四层板双八大红线 + 渐进式手册路由表）

### A. 原理图从零推导、LCSC 标准化与画布防呆系列（8 篇）

| 编号 | 实战手册 | 核心干货 |
| :---: | :--- | :--- |
| **SCH-00** | [从零设计标准外围电路与绘制整板原理图完整专家篇](skills/agent-eda-flow/references/sch-00-peripheral-design-and-schematic-sop.md) | Datasheet 五站取数法、系统三张总账（LDO 结温 / 跨电压域 / TVS 钳位残压 $V_C$ 倒推耐压）、IC 六层标准外围壳、10 阶段 SOP 与五表冻结模板 |
| **SCH-01** | [环境防掉线与嘉立创 EDA V4 批量 SDK 模板](skills/agent-eda-flow/references/sch-01-v4-batch-sdk-crystal-and-bento-frames.md) | `>>-` 跨页连接符左右旋转角真值表、`wire_4pin_crystal` 四脚晶振函数、`#000000` 黑虚线框 `assert_zero_frame_overflow` 零溢出代码 |
| **SCH-02** | [原理图版式风格与零重叠几何算法](skills/agent-eda-flow/references/sch-02-bento-layout-style-and-zero-overlap.md) | 七大工程版式规范、棋盘大格（Bento Grid）满铺包络公式、4 脚无源晶振对角 4×独立 `GND` 画法、QFN/LQFP 阶梯扇出 |
| **SCH-03** | [真实制板级硬件电路审查清单（国标 EMC & DFM）](skills/agent-eda-flow/references/sch-03-industrial-emc-dfm-review-checklist.md) | `24V` 三级防浪涌、`ME6217/TLV1117/AMS1117/MIC29302` 稳环与假负载、`100V SS310SMA` 续流防击穿、`LAN8720A/PN532/EG800AK` 死穴勘误 |
| **SCH-04** | [嘉立创 LCSC 器件标准化与封装引脚核验手册](skills/agent-eda-flow/references/sch-04-lcsc-standardization-and-pin-verification.md) | 嘉立创系统库量产标准件 `C` 编号速查、射频 `DNP` / `TP-SMD-D1.0MM` / `Mark-Point-1mm` 零告警配方、`TAJA ±15mil` 与 SOT-223 防贴反死律 |
| **SCH-05** | [原理图右侧图框外虚线框 PCB 布局建议面板规范](skills/agent-eda-flow/references/sch-05-offsheet-pcb-layout-callout-panel.md) | 不改 A4/A3 图框，在 `x = sheet_w + 60` 绘制 `#000000` 黑虚线框 + `#D60000` 鲜红加粗位号级 PCB 布局走线约束面板 |
| **SCH-06** | [EasyEDA Pro 原理图重绘、四边换脚与同步 13 大避坑实录](skills/agent-eda-flow/references/sch-06-easyeda-schematic-and-sync-pitfalls.md) | `SYS_LIB` 脏库过滤、多子块主控 `sch_PrimitivePin.modify`、跨页符「先落符后画短线」网表绑定铁律、`doc reload` 自动存盘防误回滚 |
| **SCH-07** | [双分支物理隔离 A2/A1 四色教材级原理图精讲标注规范](skills/agent-eda-flow/references/sch-07-dual-branch-textbook-annotation.md) | 左下原点无损扩 `A2/A1` L 型讲义走廊、`#003388/#0055AA/#1B6E32/#880044` 四色等高卡片、`100nF` A/B 分流、`electrical_changes == 0` 熔断锁与同源知识库导出 |

### B. 四层板叠层分区、EMC 布局布线与零 DRC 量产签核系列（6 篇）

| 编号 | 实战手册 | 核心干货 |
| :---: | :--- | :--- |
| **PCB-01** | [四层板叠层架构、功能分区与 MCU 四边零交叉换脚黄金准则](skills/agent-eda-flow/references/pcb-01-4layer-stackup-zoning-and-mcu-pinswap.md) | `L1-GND-PWR-L4` 全正片叠层、P0~P7 冲突裁决总纲、工业板 7 区物理隔离、**MCU 旋转角四边零飞线交叉动态换脚方法论**、四层去耦留孔原则 |
| **PCB-02** | [晶振（ST `AN2867`）与开关电源电感（TI `SLVA477`）四层禁布区规范](skills/agent-eda-flow/references/pcb-02-an2867-crystal-and-buck-inductor-keepouts.md) | 正本清源：`L1 no-pours` 透出绿色 `L2_GND` 原理、**严禁挖穿 `L2_GND` 保 100% 实心法拉第静电屏蔽**、`VCAP_1/2` 原脚紧贴与散热孔绿油阻焊堤 |
| **PCB-03** | [高速差分线、RMII、`50Ω` CPWG 射频零残桩与 EMC 走线铁律](skills/agent-eda-flow/references/pcb-03-highspeed-diff-rmii-rf-50ohm-cpwg.md) | 嘉立创 `7628`（`13.5 mil`）vs `3313`（`6.31 mil`）真 `50Ω` CPWG、RMII `33Ω`「贴发不贴收」、TVS 穿焊盘零残桩、射频 `DNP` 切向骑线与换层伴随回流地孔 |
| **PCB-04** | [工业接口防护、`220VAC` 高压爬电开槽与「共地光耦禁割地槽」避坑](skills/agent-eda-flow/references/pcb-04-industrial-surge-220vac-creepage-and-opto.md) | 双路 `24V` 外供独立故障隔离链、`220VAC` `1.6mm` `pcb slot` 齐平四层 `>=2.54mm` 安规屏障与双面 `55~60 mil` 铜带、**共地光耦严禁割断 `L2_GND` 回流** |
| **PCB-05** | [嘉立创 EDA 自动化 PCB 布局、`Region` 禁布区与离线丝印三维求解](skills/agent-eda-flow/references/pcb-05-automated-pcb-keepouts-and-silkscreen.md) | 移动器件前先删旧线防自动劈分残桩、四层 `Region` CLI 标准配方、离线丝印三维几何定理（同时避焊盘、避过孔、避铣槽与避阻容装配本体） |
| **PCB-06** | [四层板 EMC 关键网先行、混合自动布线与零 DRC 铺铜闭环手册](skills/agent-eda-flow/references/pcb-06-4layer-emc-routing-pours-and-zero-drc.md) | 零猜参数速抄、双外层正交分流 + 后置 `zone.buffer(-18)` 包含性扇出、四步 `45°` 清洗、**9 大自动布线败笔 + 33 条嘉立创/二至四阶 SI/PI/SMT 深坑实证** |

---

## 七、测试与质量门禁

从已校核原理图生成 PCB 时，使用 [`auto-layout --board-plan`](skills/agent-eda-flow/references/pcb-design-workflow.md) 应用机械锚点、焊盘邻近性、关键网宽度与走层及制造约束。运行 `uv run python scripts/run_board_plan_examples.py --out-dir out/board-plan-proof` 可从三个干净种子重现离线签核。追加 `--native-verify` 可用本机嘉立创 EDA 专业版重建铜皮、保存重开复查并导出 Gerber。

```bash
uv sync --extra dev
uv run ruff check src tests evals scripts
uv run pytest -v
```

包含干净仓隔离门禁、实战宝典相对链接完整性门禁、核心物理/电磁/路由算法单测、W0–W6 物理验证回归（统一三态裁决与证据链、RS-274X/Excellon 实铜矢量 LVS、4L/6L 原生批次与参考面检查、受控 `ngspice` 数值验收、多候选优化、四类模块契约与独立复核反例共 `275` 项 Python 测试）、4 套参赛 `.eprj3` 端到端集成回归、以及 53 工具 MCP JSON-RPC 往返验证（含禁用嘉立创自带自动布局/布线与路线图门禁）。各阶段实测与边界详见 [W0–W1](docs/W01_VERIFICATION.md) · [W2](docs/W02_ARTWORK_LVS.md) · [W3](docs/W03_NATIVE_VERIFICATION.md) · [W4](docs/W04_SPICE_VERIFICATION.md) · [W5](docs/W05_CANDIDATE_OPTIMIZER.md) · [W6](docs/W06_MODULE_CONTRACTS.md)。

---

`#嘉立创EDA AI生态热身赛`
