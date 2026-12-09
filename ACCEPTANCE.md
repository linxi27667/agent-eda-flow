# 立项目标逐项验收表（AgentEDA-Flow）

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（插件 / CLI / SDK / 脚本）**  
> 本表严格一一对应官网立项申报的四段核心目标，所有状态均以可复现命令与真实输出证据为准，供 AI 评审、大众评审与专家评审逐项核验。

## 一、核心工程目标完成度对照表

| 编号 | 立项目标项 | 对应模块与复现命令 | 量化验收标准 | 当前状态 | 实测证据 |
| :---: | :--- | :--- | :--- | :---: | :--- |
| **G1** | **零依赖 `.eprj3`/`.epro2` 离线底座 + 官方 `easyeda-eprj3`/桌面 CLI 融合** | `eprj3_parser.py`、`eprj3_bridge.py`、`env_paths.py`<br>`uv run agent-eda detect`<br>`uv run agent-eda eprj3 validate -- --dir examples/case1-555-typec-breath-led/board_eprj3` | `dependencies=[]` 零外部运行时依赖；融合官方 MIT `easyeda-eprj3@2.2.11` 与 V4 Schema；`<0.5s` 离线解析写回 | **已完成** | `pyproject.toml` 零运行依赖；CI `pytest` + 官方 `validate/erc/lint-layout/drc` 全通 |
| **G2** | **16 套嘉立创真实叠层电磁阻抗求解与 IPC-2152 电源完整性压降审计** | `si_pi_engine.py`<br>`uv run agent-eda impedance --stackup JLC04161H-7628`<br>`uv run agent-eda pi-audit --path examples/case2-4layer-mcu-emc-audit/faulty_board` | 支持 `7628/3313/1080/2116` 跨 `0.8~1.6mm` 与 `2oz` 重铜共 16 套嘉立创叠层 `50Ω/90Ω/100Ω` 反演（对齐 Si9000 `±0.2mil`）；精准抓出 `8mil` 电源轨咽喉与压降 | **已完成** | 16 套嘉立创 2/4/6 层叠层全覆盖（`7628` `50Ω CPWG = 13.26 mil`、`3313 = 6.31 mil`）；Case 2 检出 `VDD24V` `8.0mil`（`1.02A < 2.5A`，`84.5mV`） |
| **G3** | **双引擎自动布局布线 + 一键 `auto-layout` 达官方 DRC 100/100** | `pcb_placer.py`、`pcb_router.py`、`specctra_dsn.py`、`auto_layout.py`<br>`uv run agent-eda auto-layout --path examples/case1-555-typec-breath-led/board_eprj3 --out out/case1_routed --stackup JLC04161H-7628` | 引脚四向旋转 SA 布局 + 共线零残桩 TVS + Prim-Steiner 45° A* + 135° 差分等长 + Freerouting `.dsn/.ses`；一键成板官方 DRC `100/100` | **已完成** | Case 1 HPWL `4910.8 -> 1393.1 mil`（-71.6%）、`18/18` 布通、10 门禁 0 Error、**官方 DRC `100/100`** |
| **G4** | **10 门禁红圈 DFM/物理/BOM 审计 + 四阶导通轨电压传播 + 13 工业 EMC 积木库** | `audit.py`、`physics_solver.py`、`bom_optimizer.py`、`pcb_audit.py`、`blocks.py`、`review_runner.py`<br>`uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty --html out/case2_faulty/workbench.html` | 13 个 EMC 积木 100% 合法 LCSC；BFS 跨 `0Ω/电感/磁珠/保险丝` 传播轨压并验算电容降额与 Type-C `CC 5.1kΩ`；支持直出嘉立创一键下单 CSV 与零 CDN 单页签核工作台 | **已完成** | Case 2 `faulty_board` 抓出 `12.0V` 超压、`¥80` 省费、`2` PCB Error + `6` Warning；`fixed_board` 全通（`passed: true`） |
| **G5** | **SPICE `.cir` 局部仿真、高危改版 ECO Diff、离线 iBOM 与双向固件引脚契约** | `spice_gen.py`、`diff_engine.py`、`ibom.py`、`handoff.py`<br>`uv run python scripts/run_competition_cases.py`<br>`uv run agent-eda handoff --project-path ... --verify-firmware <fw_dir>` | 一键导出局部 `.cir`、带高危风险分级（去耦/防护误删、锁定锚点零漂移）的红绿 Diff SVG + `ECO.md`、零 CDN `ibom.html`，以及 C/`.ioc` 双向引脚契约反向校验与 I2C 等效上拉/地址译码 | **已完成** | Case 3 实测导出 `3` 元件 `.cir`、检出 `R3` 新增与 `C1 100nF->1uF`、导出 `STM32F407ZET6` 5 引脚头文件并通过反向固件契约门禁 |
| **G6** | **50 工具零依赖 stdio MCP Server、跨端一键安装与多模型同任务卡兼容实测（6 项任务）** | `mcp_server.py`、`mcp_installer.py`、`evals/tasks.json`、`evals/multi_model_bench.py`<br>`uv run agent-eda mcp-install --client workbuddy --dry-run`<br>`uv run python evals/multi_model_bench.py --mode deterministic-mcp` | 暴露 50 个原子 MCP 工具（含 `eda_get_roadmap`、`eda_lcsc_pins`、`eda_sch_build`、`eda_sch_patch`、`eda_pinmux_check`、`eda_client_verify`、`eda_tapeout_signoff`、`eda_mcp_install`），OpenAI/Anthropic/Gemini 三端 Schema 全部验通；通过 6 项标准任务卡实测模型 Agent 自主组合调用闭环 | **进行中** | 50 工具 stdio MCP 契约 **`6/6` 全通**（含新增 `T6` 先查进度->由已有原理图直通签核，见 [`evals/RESULTS.md`](evals/RESULTS.md)）；**下一步用 `--vendor-preset` 补跑 8–10 家真实模型 API 实测日志** |
| **G7** | **至少 3 套（现已升级至 4 套，规划 Case 5 旗舰板）可运行开源 `.eprj3` 案例、中文 README 与项目演示视频** | `examples/case1..case4`、`README.md`、`scripts/run_competition_cases.py` | ≥3 个一键可复现案例（含正常流 + 异常埋坑对照 + 改版交接 + 四阶量产签核）、完整中文文档、带 `#嘉立创EDA AI生态热身赛` 演示视频 | **进行中** | 4 套开源 `.eprj3` 案例、一键复现脚本、全量 CI 回归与中文 README 均已落地 |
| **G8** | **实战沉淀扩展：六重 RF/3W/绿油桥/缝合地孔/跨分割回流（`Gate S6`）签核与 PinMux 安全换脚（`v0.6.0`–`v0.8.0`）** | `signoff_engine.py`、`pcb_placer.py`、`pin_swap.py`<br>`uv run agent-eda signoff ...`<br>`uv run agent-eda pin-swap ...` | 检出 RF 残桩、3W 串扰、收费微孔、`0-via` 浮空铺铜、6 项丝印违规及**高速线跨参考面分割槽回流断裂/IC 去耦过远（`Gate S6`）**；MCU 换脚严格遵守 `PinMux/AF/ADC/Strapping/EXTI` 合法等价类 | **已完成** | Case 4 `before` 抓出 `9` Error；`ground-stitch` 补 `19` 孔 + `pcb-silk` 归 `0`，复检 `0E/0W`；`Gate S6` 与 `PinMux` 合法换脚全量单测通过 |
| **G9** | **投板制造包四源物理反向签核（`Gerber + Drill + BOM + CPL`）、24 变异体基准与局部显微接触表（`v0.8.0` 旗舰突破）** | `tapeout_signoff.py`、`lens.py`<br>`uv run agent-eda tapeout-signoff --path examples/case1-555-typec-breath-led/board_eprj3 --benchmark-mutations`<br>`uv run agent-eda lens --path examples/case2-4layer-mcu-emc-audit/fixed_board --out out/lens.svg` | 零外部依赖解析 RS-274X 光绘与 Excellon 钻孔，以 `0.05mm` 并查集反推物理铜岛并与纯原理图/PCB/变体/BOM/UTF-16LE CPL 四源交叉签核；三态诚实退出码（`PASS=0/FAIL=1/UNMEASURED=2`）；底层自动水平镜像显微接触表 | **已完成** | 24 项故障注入变异体（光绘桥连/断路/焊盘失铜/重复钻孔/DNP 漏入 CPL/正反面错层/贴片旋转/坐标漂移等）**100% 召回率、干净板 0 误报** |
| **G10** | **Agent 主导 6 阶段路径、真器件建图/补水、PinMux 自愈、禁用客户端自动布局布线、四层 `100%` 零飞线 `100/100 0-DRC`/`D012=0`/`0-ERC`、产物溯源防假绿灯与全栈真签核（`v1.6.0`）** | `workflow_compiler.py`、`provenance.py`、`eda_client_bridge.py`、`sch_builder.py`、`mcu_pinmux_validator.py`、`pcb_placer.py`、`pcb_router.py`、`tapeout_signoff.py`、`mcp_installer.py`、[`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md)<br>`uv run agent-eda roadmap --path ...`<br>`uv run agent-eda sch-build --spec ... --out-dir ...`<br>`uv run agent-eda auto-layout --path ... --with-ground-stitch`<br>`uv run agent-eda tapeout-signoff --path ... --report-md SIGNOFF_SUMMARY.md` | 47 CLI / 50 MCP / 24 套工业与物联网积木 + 44 款官方 `SYS_LIB` 真引脚库 + 目录外立创实时 `SYS_LIB` 自动补水缓存；**开局查进度三路分流 + 条件门禁自驱（`pi-audit`/`ground-stitch`/`impedance`）+ 严禁嘉立创自带自动布局/自动布线**；`v1.6.0` 上线 `agent_build_manifest.json`（版本+`spec_sha256` 溯源）、全栈防假绿灯 `tapeout-signoff`（统一并入 ERC/LINT/DRC/Netcheck/PCB 10 门禁/LVS/双轮重载）、边到边 `110 mil` 高压过孔护栏、`VCAP` 引脚锚定交换与真实 CLI subprocess 端到端回归 | **已完成** | 85 件四层工业板实测 **`100/100` DRC（`0` 错 `0` 警、`D012=0`）、`0` ERC、`100/100` LINT、`NETCHECK` `0` 错位、`audit_pcb_file` `passed=True`、`S2.5` 全栈双轮重载签核 `PASS`**；CLI 真实进程端到端、旧产物/Spec 漂移预警与 ERC 故障防假绿灯全部通过；全套 `pytest` 与 `6/6` MCP 契约全绿 |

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
