# 立项目标逐项验收表（AgentEDA-Flow）

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（插件 / CLI / SDK / 脚本）**  
> 本表严格一一对应官网立项申报的四段核心目标，所有状态均以可复现命令与真实输出证据为准，供 AI 评审、大众评审与专家评审逐项核验。

## 一、核心工程目标完成度对照表

| 编号 | 立项目标项 | 对应模块与复现命令 | 量化验收标准 | 当前状态 | 实测证据 |
| :---: | :--- | :--- | :--- | :---: | :--- |
| **G1** | **零依赖 `.eprj3`/`.epro2` 离线底座 + 官方 `easyeda-eprj3`/桌面 CLI 融合** | `eprj3_parser.py`、`eprj3_bridge.py`、`env_paths.py`<br>`uv run agent-eda detect`<br>`uv run agent-eda eprj3 validate -- --dir examples/case1-555-typec-breath-led/board_eprj3` | `dependencies=[]` 零外部运行时依赖；融合官方 MIT `easyeda-eprj3@2.2.11` 与 V4 Schema；`<0.5s` 离线解析写回 | **已完成** | `pyproject.toml` 零运行依赖；CI `pytest` + 官方 `validate/erc/lint-layout/drc` 全通 |
| **G2** | **6 套嘉立创真实叠层电磁阻抗求解与 IPC-2152 电源完整性压降审计** | `si_pi_engine.py`<br>`uv run agent-eda impedance --stackup JLC04161H-7628`<br>`uv run agent-eda pi-audit --path examples/case2-4layer-mcu-emc-audit/faulty_board` | 支持 `7628/3313/1080/2L/6L` 叠层 `50Ω/90Ω/100Ω` 反演（对齐 Si9000 `±0.2mil`）；精准抓出 `8mil` 电源轨咽喉与压降 | **已完成** | `7628` `50Ω CPWG = 13.26 mil`、`3313 = 6.31 mil`；Case 2 检出 `VDD24V` `8.0mil`（`1.02A < 2.5A`，`84.5mV`） |
| **G3** | **双引擎自动布局布线 + 一键 `auto-layout` 达官方 DRC 100/100** | `pcb_placer.py`、`pcb_router.py`、`specctra_dsn.py`、`auto_layout.py`<br>`uv run agent-eda auto-layout --path examples/case1-555-typec-breath-led/board_eprj3 --out out/case1_routed --stackup JLC04161H-7628` | 引脚四向旋转 SA 布局 + 共线零残桩 TVS + Prim-Steiner 45° A* + 135° 差分等长 + Freerouting `.dsn/.ses`；一键成板官方 DRC `100/100` | **已完成** | Case 1 HPWL `4910.8 -> 1393.1 mil`（-71.6%）、`18/18` 布通、10 门禁 0 Error、**官方 DRC `100/100`** |
| **G4** | **10 门禁红圈 DFM/物理/BOM 审计 + 13 工业 EMC 积木库** | `audit.py`、`physics_solver.py`、`bom_optimizer.py`、`pcb_audit.py`、`blocks.py`、`review_runner.py`<br>`uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty` | 13 个 EMC 积木 100% 合法 LCSC；抓出 ADC 超压、扩展库换料费、内层违规走线、晶振误挖 `L2_GND`、微孔与 SMD 阻焊堤，生成编号红圈 SVG | **已完成** | Case 2 `faulty_board` 抓出 `12.0V` 超压、`¥80` 省费、`2` PCB Error + `6` Warning；`fixed_board` 全通（`passed: true`） |
| **G5** | **SPICE `.cir` 局部仿真、红绿 PR Diff、离线 iBOM 与 C11 固件交接** | `spice_gen.py`、`diff_engine.py`、`ibom.py`、`handoff.py`<br>`uv run python scripts/run_competition_cases.py` | 一键导出局部 `.cir`、红绿铜皮 Diff SVG、零 CDN `ibom.html` 与 `hardware_spec.json` + C11 `board_pins.h` | **已完成** | Case 3 实测导出 `3` 元件 `.cir`、检出 `R3` 新增与 `C1 100nF->1uF`、导出 `STM32F407ZET6` 5 引脚头文件 |
| **G6** | **30 工具零依赖 stdio MCP Server 与多模型同任务卡兼容实测** | `mcp_server.py`、`evals/tasks.json`、`evals/multi_model_bench.py`<br>`uv run python evals/multi_model_bench.py --mode deterministic-mcp` | 暴露 30 个 MCP 工具（含 `eda_signoff_audit`、`eda_ground_stitch`、`eda_pin_swap`）；通过统一 3 项任务卡脚本实测多家全球主流模型厂商并留存可复现日志 | **进行中** | 30 工具 stdio MCP 契约 3/3 全通（见 [`evals/RESULTS.md`](evals/RESULTS.md)）；**下一步补跑 8–10 家真实模型 API 实测日志** |
| **G7** | **至少 3 套（现已升级至 4 套）可运行开源 `.eprj3` 案例、中文 README 与项目演示视频** | `examples/case1..case4`、`README.md`、`scripts/run_competition_cases.py` | ≥3 个一键可复现案例（含正常流 + 异常埋坑对照 + 改版交接 + 四阶量产签核）、完整中文文档、带 `#嘉立创EDA AI生态热身赛` 演示视频 | **进行中** | 4 套开源 `.eprj3` 案例、一键复现脚本、21 项 CI 回归与中文 README 均已落地；**V1 全自动双样片已生成待审定发布** |
| **G8** | **实战沉淀扩展：四阶 RF/3W/绿油桥/缝合地孔签核、多环丝印求解与 MCU 四边零交叉换脚（`v0.6.0`–`v0.7.0` 加分项）** | `signoff_engine.py`、`pcb_placer.py`、`pin_swap.py`<br>`uv run agent-eda signoff ...`<br>`uv run agent-eda pin-swap ...` | 检出 RF 开路残桩、3W 平行串扰、收费微孔、`0-via` 浮空铺铜与 6 项丝印违规；一键注入 `24.2/12.1 mil` 缝合地孔 + 丝印归零 + 4 层逐层 SVG + MCU 四边零交叉换脚（交叉数归 0 并同步 `board_pins.h`） | **已完成** | Case 4 `before` 抓出 `9` Error；`ground-stitch` 补 `19` 孔 + `pcb-silk` 归 `0`，复检 `0E/0W`；16 脚四边换脚交叉 `100%` 归零并产出红绿 SVG 与 `board_pins.h` |

---

## 二、4 套测试案例一键复现核验清单

运行 `uv run python scripts/run_competition_cases.py` 后，核对以下 4 组确定性断言（同时受 `tests/test_competition_cases.py` 与 `tests/test_signoff_engine.py` CI 保护）：

1. **案例 1（`case1-555-typec-breath-led` · 正常闭环）**：
   - `case1_555_auto_layout.passed == true`
   - `case1_555_auto_layout.routed == "18/18"`
   - `case1_555_auto_layout.official_drc_score == 100`
   - `out/competition_demo/case1_pcb_audit.svg` 与 `out/competition_demo/case1_ibom.html` 均生成且非空
2. **案例 2（`case2-4layer-mcu-emc-audit` · 正常+异常对照）**：
   - `faulty_board`: `passed == false`，`physics_errors >= 1`（`12.0V` 超压），`pcb_errors >= 2`（内层走线 + 晶振挖 `L2_GND`），`bom_potential_savings_cny == 80.0`，`pi_warnings >= 1`
   - `fixed_board`: `passed == true`，`physics_errors == 0`，`pcb_errors == 0`，`bom_potential_savings_cny == 0.0`，`eprj3_gates_passed == true`
3. **案例 3（`case3-industrial-io-spice-handoff` · 仿真+改版+固件交接）**：
   - `spice_ok == true` 且 `spice_elements == 3`（`.cir` 含 `VDD24V` 激励与 `MCU_ADC0` RC 节点）
   - `diff`: 精准检出 `added_components == ["R3"]`、`C1` 属性变更与 `5` 条新增铜皮，产出红绿 `case3_pr_diff.svg`
   - `handoff`: 精准识别 `STM32F407ZET6`，产出 `hardware_spec.json`、`board_pins.h` 与 `pcb_constraints.json`
4. **案例 4（`case4-4layer-industrial-signoff` · 四阶量产签核 + 缝合地孔 + 多环丝印求解）**：
   - `before_signoff`: `passed == false`，精准捕获 `1` 处 RF 开路残桩、`1` 组 3W 平行串扰、`1` 颗收费微孔、`1` 块 `0-via` 浮空铺铜与 `10` 处丝印违规，输出 `case4_before_4layer.svg`
   - `after_signoff` + `ground-stitch` + `pcb-silk`: 自动补齐 `19` 颗 `24.2/12.1 mil` 缝合/回流地孔，丝印违规清零（`0`），复检 `passed == true`（`0E / 0W`）并通过官方 `easyeda-eprj3 validate & erc`，输出 `case4_after_4layer.svg`
