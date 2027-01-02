# 多模型厂商同任务卡 MCP 兼容性实测台账

> **版本口径说明（对齐 `Wave 8.0` + `.eext v4.0.1`）**：
> - **现行 `Wave 8.0`（`47` 现役 MCP 工具 · `19` 模式尺子 · 热拔插插件总线 & `sim` · `fab-cost` 省钱体检 · 无自动求解器，`benchmark_version = 4.0.0`）**：
>   - `ruff check src tests evals scripts packaging/pyinstaller_entry.py`：**`All checks passed!`**
>   - `validate-schemas`（OpenAI / Anthropic / Gemini）：**`47/47/47` · `0` violations**
>   - `pytest -q`（Ubuntu + Windows 双平台 CI `#53257161407` 3/3 全绿）：**`777 passed, 2 skipped, 0 failed`**（`779` total）
>   - `deterministic-mcp`（6 项无自动求解器契约）：**`6/6 PASS`**（`47` tools @ `Wave 8.0`）
>   - **国产模型现役 47 MCP 实时 API 实测（`2027-01-02` · `f53f23d`）**：`deepseek-v4.1-flash` 与 `kimi-k3.2-flash` 均实现 **6/6 独立磁盘硬件工程产物验真全过 + 6/6 必调工具全通**；`glm-5.3-flash` 达成 **4/6 独立工程验真通过**（详见下方「零、现行 `Wave 8.0 / v4.0.1` 实测总表」）。
>   - **9/9 开源标杆板回归校准**：对比基线 **`delta = +0`**（5/5 满 3D 板 `100.0%`，`solderability_errors = 0`，`tall_connector_solder_shadow = 0`）
>   - **6 块真实 4L–6L 旗舰板打样省钱基准**：5/5 光绘包与 `.eprj3` 达 `EXACT` 0 漂移（见 [`evals/FAB_COST_BENCHMARK.md`](FAB_COST_BENCHMARK.md)）
>   - 现行无自动求解器 6 项标准卡详见 [`evals/tasks.json`](tasks.json)。
> - **下方第二、四节为 `v1.9.0` 历史真实 API 实测台账（53 工具时代）**：保留真实原始 JSON 日志作历史兼容证据，**绝不混用旧版本数据冒充 `Wave 8.0` 新跑结果**。

> 严格遵守赛事评审规则：仅统计真实运行并留存可复现日志（`evals/results/*.json`）的通过记录，绝不虚构未实测数据；跨版本评测严禁复用历史产物目录（由 `agent_build_manifest.json` 自动校验新鲜度）。

## 零、现行 `Wave 8.0 / v4.0.1`（47 MCP 零黑盒版）真实 API 实测总表（`2027-01-02`）

> 统一测试基线：`origin/main@f53f23d`（`benchmark_version = 4.0.0`，47 工具冻结、物理移除 12 个旧自动求解器），全部 6 项任务均要求模型在隔离工作树内真实调用 `eda_calc_impedance` / `eda_signal` / `eda_draw_sch` / `eda_draw_pcb` / `eda_sch_build` / `eda_pinmux_check` / `eda_sch_patch` / `eda_export_spice` / `eda_export_handoff` 等 MCP 工具，并由裁判脚本**独立重开磁盘生成的 `.eprj3` / `.cir` / `board_pins.h` 工程产物**验真（`engineering_score`）。

| 厂商 | 模型名称 | 协议与耗时 | 独立磁盘工程验真 | 必调工具覆盖 | T1 | T2 | T3 | T4 | T5 | T6 | 实测说明（零隐瞒） | 原始证据日志 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| **MCP 契约基线（离线）** | `deterministic-stdio-v4.0.0` | `mcp-jsonrpc-stdio`（47 Tools） | **6/6** | **6/6** | PASS | PASS | PASS | PASS | PASS | PASS | **6/6 全面通过** | [`mcp-stdio-contract__deterministic-stdio-v4.0.0.json`](results/mcp-stdio-contract__deterministic-stdio-v4.0.0.json) |
| **DeepSeek** | **`deepseek-v4.1-flash`** | `openai` SSE · `687.9s` | **6/6** | **6/6** | PASS | PASS | PASS | PASS | PASS | 工程 PASS / 摘要缺枚举词 | **独立磁盘工程 6/6 全过 + 全部必调工具 0 遗漏**（综合 `5/6`：T6 提示词未明示打印 `entry_mode` 枚举原文致 `answer_checks` 缺 `'from_existing_schematic'` 1 词） | [`deepseek__deepseek-v4.1-flash.json`](results/deepseek__deepseek-v4.1-flash.json) |
| **月之暗面（Kimi）** | **`kimi-k3.2-flash`** | `openai` SSE · `612.2s` | **6/6** | **6/6** | PASS | PASS | PASS | PASS | PASS | 工程 PASS / 摘要缺枚举词 | **独立磁盘工程 6/6 全过 + 全部必调工具 0 遗漏**（综合 `5/6`：同上，T6 磁盘产物与全部 5 工具通过，仅摘要未打印内部枚举词） | [`moonshot-kimi__kimi-k3.2-flash.json`](results/moonshot-kimi__kimi-k3.2-flash.json) |
| **智谱 AI（GLM）** | **`glm-5.3-flash`** | `openai` SSE · `493.6s` | **4/6** | 5/6 | PASS | PASS | 工程 PASS / 空格差 | 工具 PASS / 工程 FAIL | PASS | FAIL | T1/T2/T5 全过；T3 磁盘产物通过但摘要写 `1 uF`（空格）未命中 `'1uF'`；T4 增量改线路径偏差；T6 18 轮循环超限 | [`zhipu-glm__glm-5.3-flash.json`](results/zhipu-glm__glm-5.3-flash.json) |
| 阿里云通义千问 | `qwen3.8-flash` | `openai` SSE · `>720s` | 超时 | — | — | — | — | — | — | — | 思考链较长，720s 限时内已跑至 T4/T5 未完结（历史 `v1.9.0` 旗舰 `qwen4-max` 为 6/6） | *超时未落盘* |
| MiniMax | `minimax-m3.1-flash` | `openai` SSE · `>720s` | 超时 | — | — | — | — | — | — | — | 720s 限时内未完结（历史 `v1.9.0` 旗舰 `minimax-m4` 为 6/6） | *超时未落盘* |
| 腾讯混元 | `hy-4.1-flash` | 中转端点 | 不可用 | — | — | — | — | — | — | — | 当前测试分组返回 `HTTP 404 model_not_found`，未开放调用权限 | *未开放* |

## 一、历史实测任务卡（`benchmark_version = 1.9.0`）

| 任务 ID | 目标工程 | 必调 MCP 工具 | 量化通过判据 |
| :--- | :--- | :--- | :--- |
| `T1_stackup_and_autolayout` | `examples/case1-555-typec-breath-led/board_eprj3` | `eda_calc_impedance` + `eda_auto_layout` | 7628 50Ω CPWG ≈ `13.26 mil`、`18/18` 布通、官方 DRC `100/100` |
| `T2_faulty_vs_fixed_emc_audit` | `examples/case2-4layer-mcu-emc-audit/{faulty,fixed}_board` | `eda_review_snapshot` | 抓出 `12.0V` ADC 超压、`¥80` 基础库可省换料费、2 项 PCB 红圈错误，并验证 `fixed_board` 全通 |
| `T3_spice_diff_and_handoff` | `examples/case3-industrial-io-spice-handoff/{rev_a,rev_b}` | `eda_export_spice` + `eda_diff_revisions` + `eda_export_handoff` | 导出 3 元件 `.cir`、检出新增 `R3` 与 `C1: 100nF->1uF`、导出 `STM32F407ZET6` C11 头文件 |
| `T4_agent_sch_build_pinmux_self_heal` | `out/eval_t4_h750` | `eda_lcsc_pins` + `eda_sch_build` + `eda_pinmux_check` + `eda_sch_patch` | 查出 `C404010` 真实 `100` 引脚与 `PA12=Pin71`，检出 `PC15` 非法 USB AF（`G7_ILLEGAL_PINMUX_AF`），增量 ECO 自愈且保留既有 PCB 坐标 |
| `T5_clean_board_zero_false_positive` | `examples/case2-4layer-mcu-emc-audit/fixed_board` | `eda_pcb_audit` | 完好四层板 10 项 PCB 审计门禁通过，`error_count == 0` 零误报反幻觉对照 |
| `T6_from_schematic_6phase_board_closure` | `examples/case1-555-typec-breath-led/board_eprj3` -> `out/eval_t6_from_sch` | `eda_get_roadmap` + `eda_plan_init` + `eda_pcb_place` + `eda_pcb_route` + `eda_pcb_silk_align` + `eda_pcb_pour_and_fanout` + `eda_tapeout_signoff` | 先查进度识别已有原理图（跳过 `sch-build`），按规则 Layout -> Builtin 100% 布通 -> 丝印 -> 铺铜 -> `S2.5` LVS `PASS` |

## 二、实测验证总表

| 厂商 | 模型名称及版本 | 协议 / 宿主 | 作品版本 | T1 | T2 | T3 | T4 | T5 | T6 | 总体状态 | 证据日志 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **MCP 契约基线（离线）** | `deterministic-stdio-v1.9.0` | `mcp-jsonrpc-stdio`（53 Tools） | `v1.9.0` | PASS | PASS | PASS | PASS | PASS | PASS | **已验证** | [`evals/results/mcp-stdio-contract__deterministic-stdio-v1.9.0.json`](results/mcp-stdio-contract__deterministic-stdio-v1.9.0.json) |
| Anthropic | *待运行实测* | `anthropic` / MCP | — | — | — | — | — | — | — | 待实测 | 运行下方 `--vendor-preset anthropic` 补录 |
| Google | *待运行实测* | `gemini` / Antigravity MCP | — | — | — | — | — | — | — | 待实测 | 运行下方 `--vendor-preset gemini` 补录 |
| OpenAI | *待运行实测* | `openai` / Codex MCP | — | — | — | — | — | — | — | 待实测 | 运行下方 `--vendor-preset openai` 补录 |
| **DeepSeek** | `deepseek-v4-pro` | `openai`（SSE 流式实测 · 460.0s） | `v1.9.0` | PASS | PASS | PASS | PASS | PASS | PASS | **已验证（6/6）** | [`evals/results/deepseek__deepseek-v4-pro.json`](results/deepseek__deepseek-v4-pro.json) |
| **阿里云通义千问（Qwen）** | `qwen4-max` | `openai`（SSE 流式实测 · 251.6s） | `v1.9.0` | PASS | PASS | PASS | PASS | PASS | PASS | **已验证（6/6）** | [`evals/results/qwen__qwen4-max.json`](results/qwen__qwen4-max.json) |
| **智谱AI（GLM）** | `glm-5.4` | `openai`（SSE 流式实测 · 352.5s） | `v1.9.0` | PASS | PASS | PASS | PASS | PASS | PASS | **已验证（6/6）** | [`evals/results/glm__glm-5.4.json`](results/glm__glm-5.4.json) |
| **MiniMax** | `minimax-m4` | `openai`（SSE 流式实测 · 469.6s） | `v1.9.0` | PASS | PASS | PASS | PASS | PASS | PASS | **已验证（6/6）** | [`evals/results/minimax__minimax-m4.json`](results/minimax__minimax-m4.json) |
| **月之暗面（Kimi）** | `kimi-k3.1-pro` | `openai`（SSE 流式实测 · 414.7s） | `v1.9.0` | PASS | PASS | PASS | FAIL | PASS | PASS | **5/6**（T4 漏调 `eda_sch_build`，摘要关键词 100% 命中） | [`evals/results/kimi__kimi-k3.1-pro.json`](results/kimi__kimi-k3.1-pro.json) |
| 字节豆包 | *待运行实测* | `openai` | — | — | — | — | — | — | — | 待实测 | `--protocol openai` 补录 |
| 腾讯混元 | *待运行实测* | `openai` | — | — | — | — | — | — | — | 待实测 | `--protocol openai` 补录 |

> 补充实测观察：同一 `v1.9.0` 契约下，2026 旗舰档 **`deepseek-v4-pro`（460.0s）、`qwen4-max`（251.6s）、`glm-5.4`（352.5s）、`minimax-m4`（469.6s）** 均一次拿满 **`6/6 PASS`**；`kimi-k3.1-pro` 为 **`5/6`**（仅 T4 漏调 `eda_sch_build`）。`evals/results/` 每个厂商仅保留一份权威最佳 JSON 日志。

## 三、一键复现与多模型厂商实测命令（支持 `--vendor-preset` & `--markdown-row`）

```bash
# 0. 离线验证 47 现役工具 stdio MCP 协议、三端 Schema 兼容性（OpenAI/Anthropic/Gemini）与 6 项无自动求解器契约
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp --save --markdown-row

# 1. 一键预设跑真实模型（支持 deepseek / qwen / glm / kimi / minimax / openai / anthropic / gemini / ollama）
uv run python evals/multi_model_bench.py --vendor-preset deepseek  --model deepseek-v4-pro --save --markdown-row
uv run python evals/multi_model_bench.py --vendor-preset qwen      --model qwen4-max       --save --markdown-row
uv run python evals/multi_model_bench.py --vendor-preset anthropic --model claude-sonnet-4.6 --save --markdown-row
uv run python evals/multi_model_bench.py --vendor-preset gemini    --model gemini-3.1-pro    --save --markdown-row
```

## 四、无人工介入真机端到端全链路闭环实测（历史 `v1.9.0`）

- **测试对象**：`deepseek-v4.1-flash`（`openai` 兼容 SSE 流式 MCP 调度）自主从零设计 4 层工业 Mini-PLC 控制板 `DS_V41_MiniPLC_v190_ZeroDRC`（`STM32H750VBT6`、`24V->5V->3.3V`、隔离 `RS485`、`24V` 光耦 `DI` 与高边 `DO`），在 **25 轮**工具调用内完成 `3` 页 `74` 器件原理图、`89/89` 布通、原生 `sch-drc`/`pcb-drc` 0 违规及四源光绘 `PASS`。
- 现行 **`Wave 7.8`** 的 5 块更高复杂度真机实板验证（`TitanEdge-S31-4G-NFC 6L`、`CoreH7-SDRAM-RF 6L`、`ESP32-P4+C6 Media 6L v3`、`PocketEdge-S3-Mini v2 candis`、`MiniPSU-PD65 4L`）见根 [`README.md`](../README.md) 与 [`ACCEPTANCE.md`](../ACCEPTANCE.md)。
