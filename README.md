# AgentEDA-Flow（`agent-eda-flow`）

**画板从 [Agent 自主绘改](docs/AGENT_DRAWING.md) 开始。** 先查真实引脚与工程事实，再由 Agent 通过确定性制图尺子与显式坐标完成原理图、PCB、铺铜、过孔与丝印，最后用离线审计、实铜 LVS 与嘉立创 EDA 专业版原生 DRC 闭环验真。

> **先看检查范围与三态裁决**：所有检查入口统一输出 `PASS / FAIL / UNMEASURED`（退出码 `0 / 1 / 2`）与输入哈希证据链。`tapeout-signoff --require-full-fab` 缺证据或未装可选 `geometry`（Shapely）后端返回 `2`，发现硬错误返回 `1`。离线通过和 SPICE 文件生成均**不自动授予投板放行权限**。详见 [W0–W1 基线](docs/W01_VERIFICATION.md) · [W2 实铜 LVS](docs/W02_ARTWORK_LVS.md) · [W3 原生制造包](docs/W03_NATIVE_VERIFICATION.md) · [W4 有指标 SPICE](docs/W04_SPICE_VERIFICATION.md) · [W5 候选对照](docs/W05_CANDIDATE_OPTIMIZER.md) · [W6 模块契约](docs/W06_MODULE_CONTRACTS.md)。

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（CLI / SDK / MCP）** ｜ 协议：**MIT 开源**
> **在线交互展台**：[linxi27667.github.io/agent-eda-flow](https://linxi27667.github.io/agent-eda-flow/) ｜ 英文文档见 [README_EN.md](README_EN.md) ｜ 立项目标逐项验收见 [ACCEPTANCE.md](ACCEPTANCE.md) ｜ 多模型兼容实测台账见 [evals/RESULTS.md](evals/RESULTS.md)

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-47_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

> **所有 AI Agent 进仓先读**：[`AGENTS.md`](AGENTS.md) ｜ **设计契约**：[`DESIGN.md`](DESIGN.md) ｜ **全链路路径图与源码编码地图**：[`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md) ｜ **或直接调用 `uv run agent-eda roadmap` / MCP `eda_get_roadmap`**

**面向 AI Agent 与嘉立创 EDA 专业版（`.eprj3` / `.epro2`）的零黑盒自主画板底座、物理验证 MCP 平台与伴生扩展（协议基线 `v2.0.0` · 当前里程碑 `Wave 7.4` · `47` 现役 MCP 工具 + `.eext v4.0.0` 伴生扩展）：**

- **去黑盒架构（「真眼 · 真尺 · 铁闸」）**：已于 `v7.0` 物理移除全部 **12 个废弃自动布局/布线/寻优求解器**（净减 **`70,820`** 行旧代码，历史 `auto-layout` / `pcb-place` / `pcb-route` 调用固定返回退出码 `2` 并引导切回自主路径）。决策权 100% 归工程师与 Agent：
  1. **真眼（感知与实机直连）**：`47` 个精简 stdio MCP 工具（OpenAI / Anthropic / Gemini Schema `47/47/47` 零违例）+ 嘉立创专业版伴生扩展 **`v4.0.0`**（[`extension/`](extension/README.md)，可选本地 Studio/MCP 反向 RPC 加速桥读板/高亮/截屏/显式微修与回滚）。
  2. **真尺（零黑盒确定性 CAD 制图尺子）**：原理图侧 `sch-compose` / `eda_sch_compose` 实现 0-Token 紧凑 Bento 子框排布、同框短直实连与跨框可见语义标签解耦；PCB 侧 `pcb-ruler` / `eda_pcb_ruler` 提供 `diff_pair`、`bga_fanout`、`corridor`、`bus_river`、`diff_bundle`、`power_fanout`、`via_fence`、`gloss`、`bundle_inspect` 与 `place_array`（IPC-7351 显式阵列排布）等确定性几何尺子。
  3. **铁闸（四重硬门禁与原生真机验收）**：原理图工艺门禁 `G_SCH1..19`（含 `G_SCH17` 空白框、`G_SCH18` 绿线穿虚线框、`G_SCH19` 交叉/绕环）→ PCB 审计与美学门禁 `P1..P21`（含 `P18` 差分耦合/偏斜、`P20` 45° 工艺美学、`P21` IPC-7351 布局净距与 M3 禁布环）→ RS-274X/Excellon 实铜矢量 LVS（需可选 `geometry` 依赖）→ 嘉立创 EDA 专业版原生 `sch-drc` / `pcb-drc` 重铺铜核验。
- **工程读写零外部运行时依赖**：`pyproject.toml` `dependencies = []`，纯 Python 3.11+ 直接读写 V4 `.eprj3` 与 `.epro2`（`<0.5s`）；`lceda-pro` 桌面 CLI 仅用于 `SYS_LIB` 真引脚内省、原件同步、重铺铜、高清截图、`sch-drc`/`pcb-drc` 与 Gerber/BOM/CPL 导出，严禁调用客户端自动布局/自动布线。
- **双模式知识自适应**：已挂载 [`skills/agent-eda-flow/`](skills/agent-eda-flow/SKILL.md)（16 篇硬件实战手册）时按知识库 + 项目规则画；无知识库时仅凭仓内文档与 `lcsc-pins` 真引脚查表即可独立作业。

---

## 零、Wave 7.4 三大真实板卡实证（公开诚实边界）

| 板卡 / 复杂度 | 层数与器件规模 | 实测验证结果 | 当前边界 |
| :--- | :---: | :--- | :--- |
| **`EdgeGate-S3-4L`**（工业边缘网关） | `4L` · `96` 件真 `SYS_LIB` | 嘉立创 `V4.1.128` 原生 **`sch_drc 0/0/0` + `pcb_drc 0` + `12/12` 铜皮重建**；USB / RS485 / CAN 三组差分 `skew = 0.00 mil`；`pcb-audit 0E/0W`、`98.4 MASTER` | 端到端完整闭环，可打板 |
| **`ESP32-P4+C6 Media 6L`**（多媒体旗舰开发板） | `6L` `76×52mm` · `225` 件 / `8` 页 | `G_SCH1..19` 全 `0`、`171/171 (100%)` 满通、`11/11` 差分 `P18=0E/0W`、`P16/P17/P20/P21=0E/0W`、`silk_over_via=0`；原生 **`sch_drc 0/0/0` + `pcb_drc 0` + `5/5` 单岛铜皮**；导出 `Gerber.zip (547 KB)` / `BOM.csv` / `CPL.csv` 与 `21` 张终审图 | 完整可投板（只读环境未装 Shapely 时离线多边形 LVS 记非阻断告警） |
| **泰山派 4M RK3588**（开源网表极限压测） | `12L` 1,088 球 BGA · `1,497` 件 / `47` 页 | 满板原理图 **`s13_modular_verified`**：`1,497/1,497` 件 `100%` 等价、`G_SCH18` 穿框 **`282→0`**、绕环 **`18→0`**、交叉 **`1,503→47`**、原生 `0` 错 `0` 悬空；12L PCB 布局白框重压 **`1,337→0`**、M3 退距 `>=72 mil`、LPDDR5 **`151/151`** 与 `67/67` 差分 `P18` 全绿、`GND 100% (1,859 孔)`、阶段 3A 断点 **`409/1,010` 网 `0` 短路** | **诚实声明**：12L 整板仍余 `1,144` 条飞线分阶段收官中，尚未宣称整板完结投板 |

### 核心绘改入口与 6 阶段源码地图

| 目标 | CLI / MCP 入口 | 核心源码（`src/agent_eda_flow/`） |
| :--- | :--- | :--- |
| 追引脚、跨网串联与支路 | `signal --path INPUT --pin REF.PIN`（`eda_signal`） | `signal_trace.py` |
| 0-Token 原理图模块化排布 | `sch-compose --spec SPEC --out NEW`（`eda_sch_compose`） | `sch_ruler.py` |
| 探原理图脚尖，显式落笔 | `draw-sch --design design.json --geometry` / `--out NEW`（`eda_draw_sch`） | `manual_design.py` |
| 显式 PCB 制图尺子（总线/差分/阵列/光滑/围栏） | `pcb-ruler --spec SPEC`（`eda_pcb_ruler`） | `pcb_ruler.py`、`pcb_ruler_render.py` |
| 显式移动、走线、过孔、铺铜、板槽、丝印与分色 | `draw-pcb --path SRC --patch actions.json --out NEW`（`eda_draw_pcb`） | `manual_design.py`、`pcb_writer.py` |

| 所属阶段 | 源码路径（`src/agent_eda_flow/`） | 负责什么 |
| :--- | :--- | :--- |
| **总入口与路线图** | `cli.py`、`mcp_server.py`（`47` 现役工具）、`mcp_installer.py` | CLI/MCP 分发、多宿主原子安装、工作区建档发布与阶段导航 |
| **Phase 0 · 查脚与叠层** | `env_paths.py`、`spec_gate.py`、`parts_catalog.py`、`eda_client_bridge.py`、`si_pi_engine.py` | 五表冻结、真引脚/自动补水（禁用客户端自动布线）、`22` 套嘉立创叠层阻抗 |
| **Phase 1 · 先画原理图** | `sch_ruler.py`、`sch_builder.py`、`carbon_decomposer.py`、`carbon_topologies.py`、`sch_topology_layout.py`、`sch_engine.py`、`power_graph.py`、`blocks.py`、`mcu_pinmux_validator.py`、`audit.py`、`physics_solver.py`、`spice_gen.py`、`spice_verify.py`、`module_contracts.py`、`live_sch_sdk.py`、`lib_builder.py` | 0-Token `sch-compose`、自适应 A4/A3 零重叠 Carbon 原理图、零漂移 ECO、24 积木、PinMux 自愈、$g_{m,\text{crit}}$/LDO 物理检查、受控 `ngspice` 验收（W4）、四类模块契约（W6）、`G_SCH1..19` |
| **Phase 2–4 · Agent 自主 PCB 落笔与度量化** | `manual_design.py`、`signal_trace.py`、`pcb_ruler.py`、`pcb_ruler_render.py`、`board_plan.py`、`pcb_macros.py`、`pcb_metrics.py`、`board_views.py`、`pcb_inspector.py`、`workflow_compiler.py` | 显式坐标/走线/过孔/铺铜/禁布/板槽/板框/丝印落笔、写后重开回读、总线/差分/阵列/光滑尺子、只读几何/差分/EMC 指标与同构克隆 |
| **Phase 5 · 审计与签核** | `verdict.py`、`evidence.py`、`gerber_ir.py`、`drill_ir.py`、`copper_geometry.py`、`artwork_lvs.py`、`native_batch.py`、`plane_verification.py`、`review_runner.py`、`quality_gate.py`、`pcb_audit.py`、`signoff_engine.py`、`tapeout_signoff.py`、`native_board.py`、`lens.py`、`ibom.py`、`diff_engine.py`、`handoff.py` | 三态裁决与证据链（W1）、实铜矢量 LVS（W2）、原生制造包与参考面核查（W3）、缝合地孔、`P1..P21`、原生 `pcb-drc`、ECO Diff 与 C11 固件交接 |
| **专业版伴生扩展（`.eext`）** | [`extension/`](extension/README.md)、[`scripts/build_extension.py`](scripts/build_extension.py) | `v4.0.0` 离线硬件工具箱与可选本地 Studio/MCP 反向 RPC 加速桥 |
| **底层 V4 数据读写** | `eprj3_parser.py`、`pcb_writer.py`、`eprj3_bridge.py`、`bom_optimizer.py` | 零依赖解析与事务写回 `.eprj3` / `.epro2` |

---

## 一、快速安装（1 分钟零门槛复现）

前置环境：**Python >= 3.11**、**Node.js >= 18**（用于调用内置官方 `easyeda-eprj3` 校验与 DRC 脚本）、推荐包管理器 [`uv`](https://docs.astral.sh/uv/)（也支持 `pip`）。

```bash
# 1. 克隆仓库
git clone https://github.com/linxi27667/agent-eda-flow.git
cd agent-eda-flow

# 2. 安装开发与可选几何验证依赖（方式 A：uv 推荐；方式 B：pip editable）
uv sync --extra dev
# 或：pip install -e ".[dev]"

# 3. 体检环境、查看路线图、查真引脚并验证 47 现役 MCP 工具 Schema
uv run agent-eda roadmap
uv run agent-eda detect
uv run agent-eda parts --query "STM32H750"
uv run agent-eda lcsc-pins C404010
uv run agent-eda mcp-install --client cursor --dry-run
uv run python evals/multi_model_bench.py --mode validate-schemas
```

### 一条命令验证全部 4 套开源参赛 `.eprj3` 测试案例（约 2 秒完成）

```bash
uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
uv run agent-eda tapeout-signoff --path examples/case1-555-typec-breath-led/board_eprj3 --benchmark-mutations
```

运行后在 `out/competition_demo/` 生成红圈审计 SVG、离线交互式 `case1_ibom.html`、SPICE `.cir` 网表、红绿改版 Diff SVG、C11 `board_pins.h`、四层逐层签核对比 SVG 与 `competition_cases_summary.json`，终端最后一行输出 `"all_cases_verified": true`。

---

## 二、4 套可运行开源 `.eprj3` 测试案例与预期结果

> 全部案例位于 `examples/`，均为 100% 开源原创 `.eprj3` 工程，可直接用嘉立创 EDA 专业版打开编辑。所有命令已与 `scripts/run_competition_cases.py` 及 CI 回归严格对齐。

### 案例 1：Type-C 5V / 锂电 555 呼吸灯板（正常流 · 阻抗求解 + 追网 + 显式落笔与离线 iBOM）

- **工程路径**：[`examples/case1-555-typec-breath-led/board_eprj3`](examples/case1-555-typec-breath-led/board_eprj3)
- **说明**：历史 `auto-layout` 已在 `v7.0` 刻意移除（调用退出码 `2`），案例 1 已切换为 `v7.0+` 现役自主路径：`impedance` → `signal` → `draw-pcb`（写分色与 `L2` 地铺铜并重开回读）→ `pcb-audit` + `ibom`。
- **运行命令**（可先通过 `run_competition_cases.py` 一键跑通，或逐条执行）：
  ```bash
  uv run agent-eda impedance --stackup JLC04161H-7628
  uv run agent-eda signal --path examples/case1-555-typec-breath-led/board_eprj3 --pin U1.3 --hops 2
  uv run agent-eda draw-pcb \
    --path examples/case1-555-typec-breath-led/board_eprj3 \
    --patch examples/case1-555-typec-breath-led/patch_demo.json \
    --out out/case1_authored
  uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
  ```
- **预期结果**（对应 `competition_cases_summary.json` 中 `case1_555_agent_authored`）：
  - `stackup_50ohm_cpwg_mil`: `13.26`（`JLC04161H-7628` `50Ω CPWG` 线宽）
  - `signal_start_net`: `"PWM_OUT"`
  - `added_pours`: `1`（显式写入 `L2` 完整 `GND` 铺铜 `POUR_L2_GND_DEMO`），并应用网络分色
  - `passed`: `true`，产出 `out/competition_demo/case1_pcb_audit.svg` 与零 CDN 离线 `out/competition_demo/case1_ibom.html`。

---

### 案例 2：四层 MCU 通信控制板（正常 + 异常埋坑对照 · 红圈 DFM/EMC 审计与 BOM 省费）

- **工程路径**：
  - 异常埋坑版：[`examples/case2-4layer-mcu-emc-audit/faulty_board`](examples/case2-4layer-mcu-emc-audit/faulty_board)（故意埋设典型烧板/烧钱硬伤）
  - 局部修复版：[`examples/case2-4layer-mcu-emc-audit/fixed_board`](examples/case2-4layer-mcu-emc-audit/fixed_board)
- **运行命令**：
  ```bash
  uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty
  uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/fixed_board  --out-dir out/case2_fixed
  ```
- **预期结果对照**（实测与 `competition_cases_summary.json` 严格一致）：

| 审计维度 | `faulty_board`（埋坑版实测） | `fixed_board`（修复版实测） |
| :--- | :--- | :--- |
| **综合签核 `passed`** | `false`（精准拦截） | `false`（诚实拦截剩余 `5` 处 `S4_SILK_OVER_PAD` 丝印压焊盘） |
| **反向物理 `ADC` 分压** | `1` Error：`R1/R2=10k/10k` 导致 `MCU_ADC0 = 12.0V` 烧毁 IO | **`0` Error**：`100k/10k` 分压 `2.182V <= 3.35V` |
| **立创 SMT 基础库省费** | 检出 4 颗扩展库阻容，提示可省换料费 **`¥80.0`** | **`¥0.0`** 可省项 |
| **10 门禁 PCB 红圈审计** | **`8` Error + `6` Warning**（内层违规走线、`X1` 误挖 `L2_GND`、`18/8mil` 收费微孔、阻焊堤/间距/扇出硬伤） | **`0` Error** |
| **IPC-2152 电源完整性** | **`1` Warning**：`VDD24V` `8.0mil` 咽喉（`1.02A < 2.5A`，`84.5mV`） | **`0` Warning** |
| **官方 `eprj3` 4 门禁** | `false` | **`true`（`validate / erc / lint / drc` 全通）** |

---

### 案例 3：开源 STM32F407 工业 IO 模块（局部 SPICE 仿真 + PR 铜皮 Diff + C11 固件交接）

- **工程路径**：[`examples/case3-industrial-io-spice-handoff/rev_a`](examples/case3-industrial-io-spice-handoff/rev_a) 与 [`rev_b`](examples/case3-industrial-io-spice-handoff/rev_b)
- **运行命令**：
  ```bash
  uv run agent-eda spice --project examples/case3-industrial-io-spice-handoff/rev_a \
    --focus-net MCU_ADC0 --stim-net VDD24V --out out/case3_adc_filter.cir
  uv run agent-eda diff --old examples/case3-industrial-io-spice-handoff/rev_a \
    --new examples/case3-industrial-io-spice-handoff/rev_b --svg out/case3_diff.svg
  uv run agent-eda handoff --project-path examples/case3-industrial-io-spice-handoff/rev_b \
    --out-dir out/case3_handoff --project open_io_node
  ```
- **预期结果**：
  - `spice`：从 `.eprj3` 自动切片导出 **`3`** 元件局部 RC 滤波网表（`R1=100k`, `R2=10k`, `C1=100nF`）并合成 `VDD24V` 激励；
  - `diff`：检出新增器件 **`R3`**（`120Ω` CAN 终端）、`C1` 属性变更（`100nF -> 1uF`）与 **`5`** 条新增铜皮，生成红绿对照 `out/case3_diff.svg`；
  - `handoff`：识别主控 **`STM32F407ZET6`** 及 **`5`** 根有效业务引脚，输出 `hardware_spec.json`、`board_pins.h` 与 `pcb_constraints.json`。

---

### 案例 4：开源四层工业 IoT 射频/安规板（四阶量产签核 + 一键缝合地孔 + 显式丝印修正）

- **工程路径**：[`examples/case4-4layer-industrial-signoff/before_signoff`](examples/case4-4layer-industrial-signoff/before_signoff) 与 [`after_signoff`](examples/case4-4layer-industrial-signoff/after_signoff)
- **运行命令**：
  ```bash
  uv run agent-eda signoff --path examples/case4-4layer-industrial-signoff/before_signoff \
    --rf-width 13.5 --svg out/case4_before_4layer.svg
  uv run agent-eda ground-stitch --path out/case4_after_stitched
  # 随后由 draw-pcb 显式传入无撞丝印坐标修正并复检（已集成在 run_competition_cases.py）
  uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
  ```
- **预期结果**：
  - `before_signoff` 精准拦下 **`9`** 项硬伤：`1` 处 `70 mil` 射频开路残桩、`1` 组长距离 `< 3W` 平行串扰、`1` 颗收费微孔、`11` 处丝印压盘/出框/倒置与 `1` 块 `0-via` 浮空铺铜；
  - `ground-stitch` 自动补齐 **`60`** 颗免费规格 `24.2/12.1 mil` 地孔（含高速伴随回流孔），经 `draw-pcb` 显式调整丝印后 **`silk_issues_after_remediation = 0`**，二次复检 **`after_passed = true`（`0 Error / 0 Warning`）** 并产出 `case4_before_4layer.svg` / `case4_after_4layer.svg`。

---

## 三、核心架构与 `47` 现役 MCP 能力总览

| 核心引擎 / 命令 | 所属阶段与解决的硬件工程痛点 |
| :--- | :--- |
| **`roadmap` / `detect` / `init` / `impedance`** | `Phase 0` 进度分流、规则装填（禁调客户端自动布局/布线）与 **`22` 套嘉立创真实叠层**电磁阻抗求解（对齐 Si9000 `±0.2 mil`）+ `IPC-2152` 电源压降审计 `pi-audit` |
| **`parts` / `lcsc-pins` / `sch-build` / `sch-patch`** | 查询立创基础库与官方 `SYS_LIB` 真实物理引脚（绝不伪造顺序假引脚）、实时自动补水缓存、自适应 A4/A3 Carbon 原理图构建与零漂移增量 ECO 改版 |
| **`sch-compose` / `sch-audit` / `sch-panel` / `sch-annotate`** | **0-Token 原理图确定性排布尺子（`Wave 7.4`）**（同框短直实连 + 跨框语义短标 + ESD/Type-C 双侧无绕环）+ **`G_SCH1..19` 工艺硬门禁**（含空白框 `G_SCH17`、穿虚线框 `G_SCH18`、交叉与绕环 `G_SCH19`）+ 右侧图外红框 PCB 建议面板与教材级双分支标注 |
| **`signal` / `draw-sch` / `draw-pcb` / `pcb-ruler`** | **新一代 Agent 自主画板主链路**：跨串联追网、显式坐标/走线/过孔/铺铜/板槽/板框/丝印落笔与回读，以及 **8+ 大确定性 PCB 制图尺子**（`diff_pair` / `bga_fanout` / `corridor` / `bus_river` / `diff_bundle` / `power_fanout` / `via_fence` / `gloss` / `bundle_inspect` / `place_array`） |
| **`pinmux-check` / `pin-swap` / `workflow-check`** | 手册真值表 PinMux 严苛自愈、`EXTI`/AF 等价类安全换脚与 11 阶防呆状态机门禁 |
| **`review` / `audit` / `physics` / `bom-optimize` / `pcb-audit`** | 单次解析 `<1s` 全栈体检：四阶轨压传播与耐压/Type-C `CC 5.1kΩ` 验算、四类可复用模块契约（W6）、基础库省 `¥20/种` 优化、**`P1..P21`（含 `P18` 差分、`P20` 45° 美学、`P21` IPC-7351 布局净距与 M3 禁布环）**编号红圈 SVG |
| **`signoff` / `ground-stitch` / `lens` / `tapeout-signoff`** | 六重量产物理签核（RF 残桩、3W 串扰、免费孔与绿油桥、丝印 6 项、浮空铜皮、`Gate S6` 跨分割回流）、缝合地孔、局部显微接触表、**RS-274X/Excellon 实铜矢量 LVS（W2）+ 24 变异体基准 + 三态诚实裁决（`PASS=0/FAIL=1/UNMEASURED=2`）** |
| **`client-verify` / `client-project` / `client-open`** | 联动嘉立创 EDA 专业版跑原生 `sch-drc` / `pcb-drc`、重铺铜回存、高清 PNG 截图、`--export-fab` 导出真 Gerber/BOM/CPL 及工作区非破坏性打开 |
| **`spice` / `diff` / `ibom` / `handoff`** | 受控 `ngspice` 数值验收/容差扫描（W4）、带模块契约影响的红绿 PR Diff + `ECO.md`、零 CDN 交互式 `ibom.html`、`BOARD_PINS_SPEC_SHA256` 双向 C11 固件契约 |
| **`mcp` / `mcp-install`**（`47` 工具 JSON-RPC stdio） | 一键原子挂载 WorkBuddy / Cursor / Claude / Codex / Antigravity；首推 `eda_signal` / `eda_draw_sch` / `eda_draw_pcb` / `eda_sch_compose` / `eda_pcb_ruler` |

> 历史自动求解器（`pcb-place` / `pcb-route` / `auto-layout`）已于 `v7.0` 按 [`docs/PLUGIN_AND_BASE_CHARTER.md`](docs/PLUGIN_AND_BASE_CHARTER.md) 物理移除，调用即退出码 `2` 并指引改用自主命令。

---

## 四、MCP 一键接入与多模型同任务卡实测

### 1. 一键安全配置（推荐）或手动启动 `47` 工具 stdio MCP Server

```bash
# 一键原子合并配置（保留原有 MCP 服务；支持 workbuddy / cursor / claude / codex / antigravity / all）
uv run agent-eda mcp-install --client cursor --dry-run
uv run agent-eda mcp-install --client workbuddy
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

### 2. 多模型兼容验证（详见 [evals/RESULTS.md](evals/RESULTS.md)）

- **现行 `Wave 7.4`（`47` 工具）离线契约**：`validate-schemas`（OpenAI / Anthropic / Gemini **`47/47/47`** 零违例）与 `deterministic-mcp`（6 项无自动求解器任务卡 **`6/6 PASS`**）均已通过。
- **历史 `v1.9.0` 真实 API 基线**：曾实测 5 家旗舰模型（`deepseek-v4-pro` / `qwen4-max` / `glm-5.4` / `minimax-m4` **`6/6 PASS`**，`kimi-k3.1-pro` `5/6`），原始 JSON 证据保留在 `evals/results/`，绝不混用版本冒充。

```bash
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp --save
```

---

## 五、嘉立创 EDA 专业版伴生扩展（`extension/` · `v4.0.0`）

定位为 Agent 的「精准可控的手 + 实时真实的眼」（[`extension/`](extension/README.md)）：默认纯离线零权限即用，支持**画布选中件透视、一键 DRC/DFM/省费体检、画布标红与安全微修、22 套嘉立创真实叠层阻抗速算写规则、避障地孔/禁铺区/排针标脚、原理图防呆与 C11 `board_pins.h` 导出（全操作可回退）**；可选配对本机 `AgentEDA Studio / MCP`（`127.0.0.1`），开启立创官方库 1 秒直连反向 RPC 加速桥与双向 `.epro2` 副本同步（同样禁用自动布线）。

```bash
# 从 Python 引擎单源同步数据、校验规范并打包 extension/dist/agent-eda-flow-companion-4.0.0.eext
uv run python scripts/build_extension.py
# 本地导入：嘉立创 EDA 专业版 -> 顶部菜单「高级(A)」->「扩展管理器(E)...」->「导入」
```

---

## 六、开源硬件工程与四层板 EMC 实战宝典（16 篇实战手册 + Agent Skill）

本仓库在 [`skills/agent-eda-flow/`](skills/agent-eda-flow/SKILL.md) 完整开源了 16 篇硬件工程与嘉立创 EDA 自动化实战手册（8 篇原理图 `SCH-00..07` + 6 篇四层板 `PCB-01..06` + [布局布线工作流](skills/agent-eda-flow/references/pcb-design-workflow.md) + [官方资料索引](skills/agent-eda-flow/references/pcb-design-sources.md)）：

- **Skill 总入口**：[`skills/agent-eda-flow/SKILL.md`](skills/agent-eda-flow/SKILL.md)

| 编号 | 实战手册 | 核心干货 |
| :---: | :--- | :--- |
| **SCH-00** | [从零设计标准外围电路与绘制整板原理图完整专家篇](skills/agent-eda-flow/references/sch-00-peripheral-design-and-schematic-sop.md) | Datasheet 五站取数法、系统三张总账、IC 六层标准外围壳、10 阶段 SOP 与五表冻结模板 |
| **SCH-01** | [环境防掉线与嘉立创 EDA V4 批量 SDK 模板](skills/agent-eda-flow/references/sch-01-v4-batch-sdk-crystal-and-bento-frames.md) | 跨页连接符左右旋转角真值表、四脚晶振函数、`#000000` 黑虚线框零溢出断言 |
| **SCH-02** | [原理图版式风格与零重叠几何算法](skills/agent-eda-flow/references/sch-02-bento-layout-style-and-zero-overlap.md) | 七大工程版式规范、棋盘大格满铺包络公式、4 脚晶振对角 4×独立 `GND` 画法 |
| **SCH-03** | [真实制板级硬件电路审查清单（国标 EMC & DFM）](skills/agent-eda-flow/references/sch-03-industrial-emc-dfm-review-checklist.md) | `24V` 三级防浪涌、LDO 稳环与假负载、续流二极管耐压、常用外设死穴勘误 |
| **SCH-04** | [嘉立创 LCSC 器件标准化与封装引脚核验手册](skills/agent-eda-flow/references/sch-04-lcsc-standardization-and-pin-verification.md) | 系统库量产标准件速查、射频 `DNP`/测试点/Mark 点零告警配方与封装防贴反规则 |
| **SCH-05** | [原理图右侧图框外虚线框 PCB 布局建议面板规范](skills/agent-eda-flow/references/sch-05-offsheet-pcb-layout-callout-panel.md) | 不改 A4/A3 图框，在 `x = sheet_w + 60` 绘制 `#D60000` 位号级 PCB 布局走线约束面板 |
| **SCH-06** | [EasyEDA Pro 原理图重绘、四边换脚与同步 13 大避坑实录](skills/agent-eda-flow/references/sch-06-easyeda-schematic-and-sync-pitfalls.md) | `SYS_LIB` 脏库过滤、多子块主控改脚、跨页符先落符后连线、`doc reload` 防回滚 |
| **SCH-07** | [双分支物理隔离 A2/A1 四色教材级原理图精讲标注规范](skills/agent-eda-flow/references/sch-07-dual-branch-textbook-annotation.md) | 无损扩 `A2/A1` 讲义走廊、四色等高卡片、`electrical_changes == 0` 熔断锁 |
| **PCB-01** | [四层板叠层架构、功能分区与 MCU 四边零交叉换脚黄金准则](skills/agent-eda-flow/references/pcb-01-4layer-stackup-zoning-and-mcu-pinswap.md) | `L1-GND-PWR-L4` 全正片叠层、P0~P7 冲突裁决、7 区隔离与 MCU 动态换脚 |
| **PCB-02** | [晶振（ST `AN2867`）与开关电源电感（TI `SLVA477`）四层禁布区规范](skills/agent-eda-flow/references/pcb-02-an2867-crystal-and-buck-inductor-keepouts.md) | `L1 no-pours` 透出绿色 `L2_GND`，严禁挖穿 `L2_GND` 保 100% 实心法拉第屏蔽 |
| **PCB-03** | [高速差分线、RMII、`50Ω` CPWG 射频零残桩与 EMC 走线铁律](skills/agent-eda-flow/references/pcb-03-highspeed-diff-rmii-rf-50ohm-cpwg.md) | `7628` vs `3313` 真 `50Ω` CPWG、RMII 串阻位置、TVS 穿焊盘与换层伴随回流地孔 |
| **PCB-04** | [工业接口防护、`220VAC` 高压爬电开槽与「共地光耦禁割地槽」避坑](skills/agent-eda-flow/references/pcb-04-industrial-surge-220vac-creepage-and-opto.md) | `24V` 隔离链、`220VAC` 四层齐平铣槽安规屏障、共地光耦禁割 `L2_GND` |
| **PCB-05** | [嘉立创 EDA 自动化 PCB 布局、`Region` 禁布区与离线丝印三维求解](skills/agent-eda-flow/references/pcb-05-automated-pcb-keepouts-and-silkscreen.md) | 移件先删旧线防劈分残桩、四层 `Region` CLI 配方与离线丝印三维避障定理 |
| **PCB-06** | [四层板 EMC 关键网先行、混合自动布线与零 DRC 铺铜闭环手册](skills/agent-eda-flow/references/pcb-06-4layer-emc-routing-pours-and-zero-drc.md) | 双外层正交分流、四步 `45°` 清洗及 SI/PI/SMT 实证避坑 |

---

## 七、测试与质量门禁

```bash
uv sync --extra dev
(cd vendor/easyeda-eprj3 && npm test)
uv run ruff check src tests evals scripts
uv run pytest -v
uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp
```

GitHub Actions CI（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）在 **Ubuntu + Windows** 双平台自动运行：官方 `easyeda-eprj3 v2.2.11` 节点测试、`ruff` 静态检查、全量 `pytest`（630+ 用例，含干净仓脱敏/相对链接/三态裁决/W0–W6/`G_SCH1..19`/`P18–P21`）、`signal`/`draw-sch`/`draw-pcb` 端到端链路、4 套参赛 `.eprj3` 案例、`gcc -std=c11 -Werror` 编译校验 `board_pins.h` 与 47 工具 MCP 三端 Schema 验证。

## 八、现有限制（坦诚边界）

1. 本工具刻意**不做一键黑盒自动布线**；复杂多层板仍需工程师或 Agent 配合 `sch-compose` / `pcb-ruler` 分步决策与审图。
2. 实时 `SYS_LIB` 真引脚内省、重铺铜、高清 PNG 与原生 `sch-drc` / `pcb-drc` 需本机安装嘉立创 EDA 专业版（`lceda-pro`）；纯离线环境下可完整使用 `.eprj3` 读写、`G_SCH` / `P` 系列审计、SPICE、Diff 与 `board_pins.h` 交接。
3. 外部 Gerber/Excellon 多边形实铜 LVS 需安装可选 `geometry`（Shapely）依赖；未安装时诚实返回 `UNMEASURED`（退出码 `2`）。
4. 12 层泰山派 RK3588 开源网表压测中，47 页原理图已满板零错，12L PCB 目前停在阶段 3A（`409/1,010` 网 `0` 短路），尚未完成整板终签。

---

`#嘉立创EDA AI生态热身赛`
