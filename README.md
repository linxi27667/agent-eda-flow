# AgentEDA-Flow（`agent-eda-flow`）

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（CLI / SDK / MCP）** ｜ 协议：**MIT 开源**  
> 英文文档见 [README_EN.md](README_EN.md) ｜ 立项目标逐项验收见 [ACCEPTANCE.md](ACCEPTANCE.md) ｜ 多模型兼容实测台账见 [evals/RESULTS.md](evals/RESULTS.md)

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-27_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

**面向嘉立创 EDA 专业版（`.eprj3` / `.epro2`）的零依赖离线硬件工程引擎、SI/PI 叠层阻抗求解器、双引擎自动布局布线编译器、10 门禁红圈 DFM 审计平台与 27 工具 stdio MCP Server。**

- **零外部 Python / npm 运行时依赖**：纯 Python 3.11+ 直接解析与事务写回嘉立创 V4 `.eprj3` 工程目录与 `.epro2` 归档（`<0.5s` 离线运行，无浏览器 WebSocket 超时），深度融合官方 MIT `easyeda-eprj3-skill@2.2.11` 与 `easyeda-format-skill` V4 Schema，并自动探测联动本机最新版嘉立创 EDA 桌面 CLI（`lceda-pro` / `easyeda-pro`）、`Freerouting 2.5.0` 与 `ngspice`。
- **兼顾两种真实研发范式**：既支持中小板 **`auto-layout` 一键全自动布局布线并达官方 DRC `100/100` 满分**，也支持复杂四层工业板的 **「人画图 / AI 毫秒级 10 门禁红圈 SVG 体检 + BOM 省费 + SPICE 仿真 + PR 铜皮 Diff + C11 固件交接」** 闭环。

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

# 3. 体检环境与确认 25 子命令 CLI 就绪
uv run agent-eda detect
uv run agent-eda --help
```

### 一条命令验证全部 3 套官方参赛测试案例（约 2 秒完成）

```bash
uv run python scripts/run_competition_cases.py
```

运行后会在 `out/competition_demo/` 下自动生成全部可核验产物（红圈审计 SVG、离线交互式 iBOM HTML、SPICE `.cir` 网表、红绿改版 Diff SVG、C11 `board_pins.h` 与汇总 JSON），终端最后一行输出 `"all_cases_verified": true`。

---

## 二、3 套可运行开源 `.eprj3` 测试案例与预期结果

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
  - SA 自动布局将半周线长（HPWL）从 `4910.8 mil` 压缩至 `1393.1 mil`（缩短 **71.6%**），自动解开引脚旋转交叉；
  - Steiner 45° A* 完成 **`18/18`（100%）** 连接布通、铺铜与 8 槽丝印对齐；
  - 10 门禁 PCB 审计通过（`0` Error），官方 `easyeda-eprj3` 4 门禁（`validate / erc / lint-layout / drc`）全部通过且 **DRC `100/100` 满分**；
  - 输出 `out/case1_audit.svg` 与零 CDN 离线 `out/case1_ibom.html`。

---

### 案例 2：四层 MCU 通信控制板（正常 + 异常埋坑对照 · 红圈 DFM/EMC 审计与 BOM 省费）

- **工程路径**：
  - 异常埋坑版：[`examples/case2-4layer-mcu-emc-audit/faulty_board`](examples/case2-4layer-mcu-emc-audit/faulty_board)（故意埋设 5 类典型硬件/工艺硬伤）
  - 规范修复版：[`examples/case2-4layer-mcu-emc-audit/fixed_board`](examples/case2-4layer-mcu-emc-audit/fixed_board)（按门禁修复并由内置引擎布通）
- **运行命令**：
  ```bash
  uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty
  uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/fixed_board  --out-dir out/case2_fixed
  ```
- **预期结果对照**：

| 审计维度 | `faulty_board`（埋坑版实测） | `fixed_board`（修复版实测） |
| :--- | :--- | :--- |
| **综合签核 `passed`** | `false`（精准拦截） | **`true`（全绿通过）** |
| **反向物理 `ADC` 分压** | `1` Error：`R1/R2=10k/10k` 导致 `MCU_ADC0 = 12.0V` 烧毁 IO | **`0` Error**：`100k/10k` 分压 `2.182V <= 3.35V` |
| **立创 SMT 基础库省费** | 识别 4 颗扩展库阻容，提示可省换料费 **`¥80.0`** 并给出 1:1 基础库料号 | **`¥0.0`** 可省项（全部替换为基础库料号） |
| **10 门禁 PCB 红圈审计** | **`2` Error + `6` Warning**（内层违规走线、`X1` 误挖 `L2_GND`、`18/8mil` 收费微孔、SMD 无阻焊堤、`22mil` 错宽 50Ω 射频线） | **`0` Error**（信号全在外层、`L2_GND` 完整实心、全免费 `24/12mil` 过孔、`13.5mil` 50Ω 线） |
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

## 三、核心架构与 25 CLI / 27 MCP 能力总览

| 核心引擎 / 命令 | 解决的硬件工程痛点 |
| :--- | :--- |
| **`auto-layout`** (`eda_auto_layout`) | 一键闭环编译器：叠层 SI 反演 → 引脚旋转 SA 布局 + 共线 TVS → Steiner/Freerouting 布线 + 135° 差分等长 → 铺铜 → 丝印 → 10 门禁 + 官方 DRC 签核 |
| **`impedance` / `pi-audit`** | 嘉立创 `7628/3313/1080/2L/6L` 六套真实叠层电磁阻抗求解（对齐 Si9000 `±0.2 mil`）+ `IPC-2152` 实布电源轨载流与直流压降 $\Delta V$ 审计 |
| **`pcb-place` / `pcb-route` / `pcb-silk`** | 引脚四向旋转解交叉、`接插件→保险丝/TVS→IC` 共线零残桩、220VAC 安规隔离、Prim-Steiner 45° A*、135° 梯形差分等长与 Specctra `.dsn/.ses`（`Freerouting 2.5.0`） |
| **`review` / `audit` / `physics` / `bom-optimize`** | 单次解析 `<1s` 全栈体检：网表防呆、Buck/LDO/ADC/ESD 反向物理验算、嘉立创基础库换料省 `¥20/种` 优化 |
| **`pcb-audit` / `ibom` / `diff` / `spice` / `handoff`** | 10 门禁编号红圈 SVG、零 CDN 交互式 `ibom.html`、Git PR 红绿铜皮 Diff、`ngspice`/LTspice `.cir` 局部切片、`agent-mcu-flow` C11 固件交接 |
| **`mcp`**（27 工具 JSON-RPC stdio） | 直接挂载 Antigravity、Claude Code、Codex、Cursor 及嘉立创专用 Agent，实现多模型厂商同任务卡协同 |

---

## 四、MCP 接入与多模型同任务卡实测

### 1. 启动 27 工具 stdio MCP Server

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

### 2. 运行多模型兼容性评测（详见 [evals/RESULTS.md](evals/RESULTS.md)）

```bash
# 离线验证 27 工具 stdio MCP 契约与 3 项任务卡（免 API Key）
uv run python evals/multi_model_bench.py --mode deterministic-mcp --save

# 运行任意 OpenAI 兼容 / Anthropic / Gemini 模型厂商实测（Key 仅从环境变量读取）
uv run python evals/multi_model_bench.py --vendor DeepSeek --model deepseek-chat \
  --protocol openai --base-url https://api.deepseek.com/v1 --api-key-env DEEPSEEK_API_KEY --save
```

---

## 五、测试与质量门禁

```bash
uv run ruff check .
uv run pytest -v
```

包含干净仓隔离门禁、核心物理/电磁/路由算法单测、3 套参赛 `.eprj3` 端到端集成回归以及 27 工具 MCP JSON-RPC 往返验证。

---

`#嘉立创EDA AI生态热身赛`
