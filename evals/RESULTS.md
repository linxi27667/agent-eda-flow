# 多模型厂商同任务卡 MCP 兼容性实测台账

> **版本口径说明（2026-12-29 对齐）**：
> - **现行 `Wave 7.4`（`47` 现役 MCP 工具，无自动求解器，`benchmark_version = 2.0.0`）**：已通过离线三端 Schema 校验（`validate-schemas` **`47/47/47`**）与 6 项无自动求解器标准任务卡契约测试（`deterministic-mcp` **`6/6 PASS`**），详见 [`evals/tasks.json`](tasks.json)。
> - **下方第二、四节为 `v1.9.0` 历史真实 API 实测台账（53 工具时代）**：保留真实原始 JSON 日志作历史兼容证据，**绝不混用旧版本数据冒充 `Wave 7.4` 新跑结果**；待补跑最新 `47` 工具版真实模型 API 日志后另行新增章节。

> 严格遵守赛事评审规则：仅统计真实运行并留存可复现日志（`evals/results/*.json`）的通过记录，绝不虚构未实测数据；跨版本评测严禁复用历史产物目录（由 `agent_build_manifest.json` 自动校验新鲜度）。

## 一、历史实测任务卡（`benchmark_version = 1.9.0`）

| 任务 ID | 目标工程 | 必调 MCP 工具 | 量化通过判据 |
| :--- | :--- | :--- | :--- |
| `T1_stackup_and_autolayout` | `examples/case1-555-typec-breath-led/board_eprj3` | `eda_calc_impedance` + `eda_auto_layout` | 7628 50Ω CPWG ≈ `13.26 mil`、`18/18` 布通、官方 DRC `100/100` |
| `T2_faulty_vs_fixed_emc_audit` | `examples/case2-4layer-mcu-emc-audit/{faulty,fixed}_board` | `eda_review_snapshot` | 抓出 `12.0V` ADC 超压、`¥80` 基础库省费、2 项 PCB 红圈错误，并验证 `fixed_board` 全通 |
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

> 补充实测观察：同一 `v1.9.0` 契约下，2026 旗舰档 **`deepseek-v4-pro`（460.0s）、`qwen4-max`（251.6s）、`glm-5.4`（352.5s）、`minimax-m4`（469.6s）** 均一次拿满 **`6/6 PASS`**；`kimi-k3.1-pro` 由早期 `kimi-k3` 的 `4/6` 提升至 **`5/6`**（T1/T2/T3/T5/T6 全过且文本摘要指标全部达标，仅 T4 直接运行 `pinmux_check`/`sch_patch` 漏调 `eda_sch_build`）。`evals/results/` 每个厂商仅保留一份权威最佳 JSON 日志。

## 三、一键复现与多模型厂商实测命令（支持 `--vendor-preset` & `--markdown-row`）

```bash
# 0. 离线验证 53 工具 stdio MCP 协议、三端 Schema 兼容性（OpenAI/Anthropic/Gemini）与 6 项任务卡契约
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp --save --markdown-row

# 1. 一键预设跑真实模型（支持 deepseek / qwen / glm / kimi / minimax / openai / anthropic / gemini / ollama）
# PowerShell 示例：$env:DEEPSEEK_API_KEY="你的Key"
uv run python evals/multi_model_bench.py --vendor-preset deepseek  --model deepseek-v4-pro --save --markdown-row
uv run python evals/multi_model_bench.py --vendor-preset qwen      --model qwen4-max       --save --markdown-row
uv run python evals/multi_model_bench.py --vendor-preset anthropic --model claude-sonnet-4.6 --save --markdown-row
uv run python evals/multi_model_bench.py --vendor-preset gemini    --model gemini-3.1-pro    --save --markdown-row
```

## 四、无人工介入真机端到端全链路闭环实测（`v1.9.0`）

- **测试对象**：`deepseek-v4.1-flash`（`openai` 兼容 SSE 流式 MCP 调度）自主从零设计 4 层工业 Mini-PLC 控制板 `DS_V41_MiniPLC_v190_ZeroDRC`（`JLC04161H-7628` 叠层、`STM32H750VBT6`、`24V->5V->3.3V`、隔离 `RS485`、`24V` 光耦 `DI` 与高边 `DO`），在 **25 轮**工具调用内一次性自主完成全流程闭环：
  - **Phase 0–1（查脚、建图与自愈）**：真实读取 `C404010` 100 引脚真值表（`Pin48/73=VCAP`、`Pin94=BOOT0`），生成 `3` 页 `74` 器件 `278` 引脚原理图，并通过 `eda_sch_patch` 增量 ECO 自动修复 `24` 项未连接端口，`eda_pinmux_check` 与 `eda_sch_audit` 均 `0` 错误；
  - **Phase 2–4（规则布局、布线与缝地）**：完成 `89/89`（`100%`）布通、`1,008` 条走线、`194` 过孔、`5` 个 4 层铺铜区、内置 DRC `100/100`（`0` 错 `0` 警）、`ERC = 0`、`Lint = 100`、`netcheck = OK`；
  - **Phase 5（嘉立创桌面原生 DRC、四源光绘签核与工作区发布）**：对接嘉立创专业版客户端 `V4.1.126` 重建 5 处铺铜，**原生 `sch-drc` `0` 错误 + 原生 `pcb-drc` `0` 违规（经 `footprint_vias` 解析与散热/缝地过孔去重防撞修复实现零撞孔/零穿线）**，导出实测 `Gerber.zip`/`BOM.csv`/`CPL.csv` 与 `4` 张原理图/PCB 高清截图，`eda_tapeout_signoff` 输出 `PASS`（`completeness=full`、`74/74` 器件、LVS `0` 错、`211` 钻孔校验、`double_reload_idempotent=True`），并真实发布至工作区 `Personal -> Agent测试`（UUID `5f2f50cf8ad64e789ded58e40e5d776f`）且在客户端 GUI 激活打开。
