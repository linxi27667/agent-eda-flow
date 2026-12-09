# 多模型厂商同任务卡 MCP 兼容性实测台账

> 严格遵守赛事评审规则：使用**同一作品版本（`v1.1.0`）**与**同一组 5 项标准化任务卡**（[`evals/tasks.json`](tasks.json)）通过 `agent-eda mcp`（48 工具 JSON-RPC stdio MCP Server）实测不同模型厂商。仅统计真实运行并留存可复现日志（`evals/results/*.json`）的通过记录，绝不虚构未实测数据。

## 一、统一评测任务卡（`benchmark_version = 1.1.0`）

| 任务 ID | 目标工程 | 必调 MCP 工具 | 量化通过判据 |
| :--- | :--- | :--- | :--- |
| `T1_stackup_and_autolayout` | `examples/case1-555-typec-breath-led/board_eprj3` | `eda_calc_impedance` + `eda_auto_layout` | 7628 50Ω CPWG ≈ `13.26 mil`、`18/18` 布通、官方 DRC `100/100` |
| `T2_faulty_vs_fixed_emc_audit` | `examples/case2-4layer-mcu-emc-audit/{faulty,fixed}_board` | `eda_review_snapshot` | 抓出 `12.0V` ADC 超压、`¥80` 基础库省费、2 项 PCB 红圈错误，并验证 `fixed_board` 全通 |
| `T3_spice_diff_and_handoff` | `examples/case3-industrial-io-spice-handoff/{rev_a,rev_b}` | `eda_export_spice` + `eda_diff_revisions` + `eda_export_handoff` | 导出 3 元件 `.cir`、检出新增 `R3` 与 `C1: 100nF->1uF`、导出 `STM32F407ZET6` C11 头文件 |
| `T4_agent_sch_build_pinmux_self_heal` | `out/eval_t4_h750` | `eda_lcsc_pins` + `eda_sch_build` + `eda_pinmux_check` + `eda_sch_patch` | 查出 `C404010` 真实 `100` 引脚与 `PA12=Pin71`，检出 `PC15` 非法 USB AF（`G7_ILLEGAL_PINMUX_AF`），增量 ECO 自愈且保留既有 PCB 坐标 |
| `T5_clean_board_zero_false_positive` | `examples/case2-4layer-mcu-emc-audit/fixed_board` | `eda_pcb_audit` | 完好四层板 10 项 PCB 审计门禁通过，`error_count == 0` 零误报反幻觉对照 |

## 二、实测验证总表

| 厂商 | 模型名称及版本 | 协议 / 宿主 | 作品版本 | T1 | T2 | T3 | T4 | T5 | 总体状态 | 证据日志 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **MCP 契约基线（离线）** | `deterministic-stdio-v1.1.0` | `mcp-jsonrpc-stdio`（48 Tools） | `v1.1.0` | PASS | PASS | PASS | PASS | PASS | **已验证** | [`evals/results/mcp-stdio-contract__deterministic-stdio-v1.1.0.json`](results/mcp-stdio-contract__deterministic-stdio-v1.1.0.json) |
| Anthropic | *待运行实测* | `anthropic` / MCP | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| Google | *待运行实测* | `gemini` / Antigravity MCP | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| OpenAI | *待运行实测* | `openai` / Codex MCP | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| DeepSeek | *待运行实测* | `openai` | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| 阿里云通义千问 | *待运行实测* | `openai` | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| 智谱AI | *待运行实测* | `openai` | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| 月之暗面 | *待运行实测* | `openai` | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| 字节豆包 | *待运行实测* | `openai` | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| MiniMax | *待运行实测* | `openai` | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |
| 腾讯混元 | *待运行实测* | `openai` | — | — | — | — | — | — | 待实测 | 运行下方命令补录 |

## 三、一键复现与新增厂商实测命令

```bash
# 0. 离线验证 48 工具 stdio MCP 协议与 5 项任务卡契约（免 API Key，CI 自动跑）
uv run python evals/multi_model_bench.py --mode deterministic-mcp --save

# 1. OpenAI 兼容厂商示例（DeepSeek / 通义千问 / 智谱 / Kimi / 豆包 / MiniMax / 腾讯混元 / OpenAI）
# PowerShell: $env:DEEPSEEK_API_KEY="你的Key"
uv run python evals/multi_model_bench.py \
  --vendor DeepSeek --model deepseek-chat \
  --protocol openai --base-url https://api.deepseek.com/v1 \
  --api-key-env DEEPSEEK_API_KEY --save

# 2. Anthropic Claude 示例
uv run python evals/multi_model_bench.py \
  --vendor Anthropic --model claude-sonnet-4-20250514 \
  --protocol anthropic --api-key-env ANTHROPIC_API_KEY --save

# 3. Google Gemini 示例
uv run python evals/multi_model_bench.py \
  --vendor Google --model gemini-2.5-pro \
  --protocol gemini --api-key-env GEMINI_API_KEY --save
```
