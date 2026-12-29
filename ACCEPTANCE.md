# 立项目标逐项验收表（AgentEDA-Flow）

**当前验收边界**：[W0–W1 离线回归](docs/W01_VERIFICATION.md) 分开统计 24 个既有对象变异与 G01–G24 文件/几何对照；[W2 实铜验证](docs/W02_ARTWORK_LVS.md) 覆盖 RS-274X 铜区、清除极性与孔壁连通（缺 Shapely 时返 `UNMEASURED` / 退出码 `2`）；[W3](docs/W03_NATIVE_VERIFICATION.md) 验证 4L/6L 原生制造包与参考面核查；[W4](docs/W04_SPICE_VERIFICATION.md) 落地受控 `ngspice` 数值仿真验收；[W5](docs/W05_CANDIDATE_OPTIMIZER.md) 记录历史多候选优化对照；[W6](docs/W06_MODULE_CONTRACTS.md) 落地四类可复用模块契约。`all_cases_verified: true` 表示 4 套案例均达到预期断言（含故意埋坑版被准确拦截）。

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（插件 / CLI / SDK / MCP）** ｜ 当前基线：**`Wave 7.4`（协议 `v2.0.0` · `47` 现役 MCP 工具 · `.eext v4.0.0`）**
> 本表严格对应立项申报核心目标与提交要求，所有状态均以可复现命令与真实输出证据为准。

## 一、核心工程目标完成度对照表

| 编号 | 立项目标项 | 对应模块与复现命令 | 量化验收标准 | 当前状态 | 实测证据 |
| :---: | :--- | :--- | :--- | :---: | :--- |
| **G1** | **零依赖 `.eprj3`/`.epro2` 离线底座 + 官方 `easyeda-eprj3`/桌面 CLI 融合** | `eprj3_parser.py`、`eprj3_bridge.py`、`env_paths.py`<br>`uv run agent-eda detect`<br>`uv run agent-eda eprj3 gates examples/case2-4layer-mcu-emc-audit/fixed_board` | `pyproject.toml` `dependencies=[]`；融合官方 MIT `easyeda-eprj3@2.2.11`；`<0.5s` 离线解析写回 | **已完成** | 零运行依赖；Ubuntu + Windows 双平台 CI 通过官方 `npm test`、`validate/erc/lint/drc` |
| **G2** | **22 套嘉立创真实叠层电磁阻抗求解与 IPC-2152 电源压降审计** | `si_pi_engine.py`<br>`uv run agent-eda impedance --stackup JLC04161H-7628`<br>`uv run agent-eda pi-audit --path examples/case2-4layer-mcu-emc-audit/faulty_board` | 支持 `7628/3313/1080/2116` 等 **22 套**嘉立创叠层 `50Ω/90Ω/100Ω` 反演（对齐 Si9000 `±0.2 mil`）；检出电源轨咽喉与压降 | **已完成** | `JLCPCB_STACKUPS = 22`；`JLC04161H-7628` `50Ω CPWG = 13.26 mil`；Case 2 检出 `VDD24V` `8.0 mil` 咽喉压降 |
| **G3** | **（架构演进）去黑盒自主画板与确定性 CAD 制图尺子** | `manual_design.py`、`sch_ruler.py`、`pcb_ruler.py`、`signal_trace.py`<br>`uv run agent-eda draw-sch ...`<br>`uv run agent-eda draw-pcb ...` | 原计划双引擎自动布局布线已在实板检验后于 **`v7.0` 主动升级并物理移除 12 个旧黑盒自动求解器（`-70,820` 行）**；现以 0-Token `sch-compose` + 显式 `pcb-ruler` + `draw-pcb` 达成更可靠的可控成板 | **已演进完成** | 历史 `auto-layout`/`pcb-place`/`pcb-route` 固定退出码 `2`；`EdgeGate-S3-4L` 与 `ESP32-P4+C6 6L` 均达真机双零 DRC |
| **G4** | **10 门禁红圈 DFM/物理/BOM 审计 + 四阶轨压传播 + 24 积木库** | `audit.py`、`physics_solver.py`、`bom_optimizer.py`、`pcb_audit.py`、`blocks.py`、`review_runner.py`<br>`uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty` | 检出分压超压、扩展库换料费、内层违规走线、晶振挖地、收费微孔与电源咽喉；支持离线 `ibom.html` 与 `ECO.md` | **已完成** | Case 2 `faulty_board` 抓出 `12.0V` 超压、`¥80.0` 省费、`8` PCB Error + `6` Warning；`fixed_board` PCB `0` Error（诚实报 `5` 处 `S4_SILK_OVER_PAD`） |
| **G5** | **SPICE `.cir` 局部仿真、PR 改版 Diff、离线 iBOM 与双向 C11 固件交接** | `spice_gen.py`、`spice_verify.py`、`diff_engine.py`、`ibom.py`、`handoff.py`<br>`uv run python scripts/run_competition_cases.py` | 导出局部 `.cir` 与受控 `ngspice` 验收、红绿 Diff SVG + `ECO.md`、零 CDN `ibom.html`、`BOARD_PINS_SPEC_SHA256` C11 契约 | **已完成** | Case 3 实测导出 `3` 元件 `.cir`、检出 `R3` 与 `C1` 改版、`5` 条新增铜皮、`STM32F407ZET6` C11 头文件过 `gcc -std=c11 -Werror` |
| **G6** | **47 现役工具 stdio MCP Server、三端 Schema 与多模型兼容套件** | `mcp_server.py`、`mcp_installer.py`、`evals/tasks.json`、`evals/multi_model_bench.py`<br>`uv run python evals/multi_model_bench.py --mode validate-schemas`<br>`uv run python evals/multi_model_bench.py --mode deterministic-mcp` | 暴露 **47** 个精简原子 MCP 工具（OpenAI/Anthropic/Gemini Schema 全过）；通过 6 项无自动求解器标准任务卡离线契约 | **已完成（历史实测留档）** | `validate-schemas` **`47/47/47`**、`deterministic-mcp` **`6/6 PASS`**；`evals/RESULTS.md` 保留 `v1.9.0` 5 家真实模型 API 历史基线（4 家 `6/6`、1 家 `5/6`） |
| **G7** | **≥3 套可运行开源 `.eprj3` 案例、中文 README 与评审演示视频** | `examples/case1..case4`、`README.md`、`scripts/run_competition_cases.py` | 4 套一键可复现案例、中文 README/验收表、CI 双平台全绿、带 `#嘉立创EDA AI生态热身赛` 实操演示视频 | **进行中（仅差评审视频）** | 4 套 `.eprj3` 案例脚本实测 `"all_cases_verified": true`，中文 `README.md` 与 `Wave 7.4` 全对齐；待录并上传 3–5 分钟实操评审视频 |
| **G8** | **六重 RF/3W/绿油桥/缝合地孔/跨分割回流（`Gate S6`）与 PinMux 安全换脚** | `signoff_engine.py`、`pin_swap.py`<br>`uv run agent-eda signoff ...`<br>`uv run agent-eda ground-stitch ...` | 检出 RF 残桩、3W 串扰、收费微孔、`0-via` 浮空铺铜、6 项丝印违规与跨分割回流；合法 PinMux/EXTI 换脚 | **已完成** | Case 4 `before` 抓出 `9` Error；`ground-stitch` 补 `60` 孔 + `draw-pcb` 修正丝印后 **`0E/0W` 通过** |
| **G9** | **投板四源物理签核（`Gerber + Drill + BOM + CPL`）与 24 变异体基准** | `tapeout_signoff.py`、`artwork_lvs.py`、`lens.py`<br>`uv run agent-eda tapeout-signoff --path examples/case1-555-typec-breath-led/board_eprj3 --benchmark-mutations` | RS-274X/Excellon 实铜重建与三态裁决（`PASS=0/FAIL=1/UNMEASURED=2`）；24 项故障变异体 100% 召回 | **已完成** | 24 项变异体全召回、干净板 0 误报；缺证据/缺 Shapely 诚实返回 `UNMEASURED` |
| **G10** | **真器件 `SYS_LIB` 引脚库、实时补水、产物溯源防假绿灯与工作区桥接** | `eda_client_bridge.py`、`provenance.py`、`sch_builder.py`、`mcu_pinmux_validator.py` | 精确 `deviceUuid`/LCSC 核验（`Wave 7.1` 根治同名 MPN 劫持）、`agent_build_manifest.json` 溯源与原生 `client-verify` | **已完成** | `repro_mpn` 实盘验真；单测/CI 脱离本机缓存全绿 |
| **G11** | **嘉立创 EDA 专业版伴生扩展 `.eext v4.0.0`** | `extension/`、`scripts/build_extension.py` | 零外部权限离线 5 工作台（22 叠层规则、DFM/省费、缝合地孔、丝印、`board_pins.h`）+ 可选本地 `127.0.0.1` Studio/MCP 反向 RPC 桥 | **已完成** | `extension/extension.json` 升 `4.0.0`；`scripts/build_extension.py` 一键校验打包；经 `lceda-pro V4.1.128` 实机验证 |
| **G12** | **原理图与 PCB 工艺美学硬门禁（`G_SCH1..19` + `P18/P20/P21`）与 3 大真实板卡实证（`Wave 7.0–7.4`）** | `sch_engine.py`、`pcb_metrics.py`、`pcb_audit.py`、`pcb_ruler.py` | 拦空白框/穿虚线框/绕环/45° 锯齿/砖墙/M3 螺孔碰撞；以真实复杂板卡验证底座极限 | **已完成（泰山派 12L 持续收官）** | ① **`EdgeGate-S3-4L`**（96 件 4L 原生双零 `98.4 MASTER`）；② **`ESP32-P4+C6 Media 6L`**（225 件 8 页 `171/171` 满通、原生双零 + `Gerber/BOM/CPL`）；③ **泰山派 4M RK3588**（47 页 1,497 件原理图 `s13` `G_SCH18 282→0`/绕环 `18→0`/原生 0 错 0 悬空；12L PCB 白框重压 `1,337→0`、LPDDR5 `151/151`、阶段 3A `409/1,010` 网 `0` 短路，余 `1,144` 飞线推进中） |

---

## 二、4 套测试案例一键复现核验清单

运行 `uv run python scripts/run_competition_cases.py --out-dir out/competition_demo` 后，核对 `competition_cases_summary.json` 中以下确定性断言（受 `tests/test_competition_cases.py` 与双平台 CI 保护）：

1. **案例 1（`case1-555-typec-breath-led` · 自主路径闭环）**：
   - `case1_555_agent_authored.passed == true`
   - `case1_555_agent_authored.stackup_50ohm_cpwg_mil == 13.26`
   - `case1_555_agent_authored.signal_start_net == "PWM_OUT"`
   - `case1_555_agent_authored.added_pours == 1`
   - `out/competition_demo/case1_pcb_audit.svg` 与 `out/competition_demo/case1_ibom.html` 均生成且非空
2. **案例 2（`case2-4layer-mcu-emc-audit` · 正常 + 异常埋坑对照）**：
   - `faulty_board`: `faulty_passed == false`，`faulty_physics_errors >= 1`（`12.0V` 超压），`faulty_pcb_errors == 8`，`faulty_pcb_warnings == 6`，`faulty_bom_potential_savings_cny == 80.0`，`faulty_pi_warnings >= 1`
   - `fixed_board`: `fixed_passed == false`（诚实拦截），`fixed_signoff_errors == 5`（全部为 `S4_SILK_OVER_PAD`），`fixed_physics_errors == 0`，`fixed_pcb_errors == 0`，`fixed_bom_potential_savings_cny == 0.0`，`fixed_eprj3_gates_passed == true`
3. **案例 3（`case3-industrial-io-spice-handoff` · 仿真 + 改版 + 固件交接）**：
   - `spice_ok == true` 且 `spice_elements == 3`
   - `diff_added_components == ["R3"]`、`diff_property_changes == 1`、`diff_added_tracks == 5`
   - `handoff_mcu == "STM32F407ZET6"`、`handoff_active_pins == 5`
4. **案例 4（`case4-4layer-industrial-signoff` · 四阶量产签核 + 缝合地孔 + 显式丝印修正）**：
   - `before_passed == false`，`before_errors == 9`，`before_rf_stubs == 1`，`before_3w_crosstalk == 1`，`before_paid_microvias == 1`，`before_floating_pours == 1`，`before_silk_issues == 11`
   - `ground-stitch` + `draw-pcb` 修正后：`stitch_vias_added == 60`（含 `1` 颗伴随回流孔），`silk_issues_after_remediation == 0`，`after_passed == true`，`after_errors == 0`，`after_warnings == 0`
