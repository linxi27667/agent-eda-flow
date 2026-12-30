# 立项目标逐项验收表（AgentEDA-Flow）

**当前验收边界**：[W0–W1 离线回归](docs/W01_VERIFICATION.md) 分开统计 24 个既有对象变异与 G01–G24 文件/几何对照；[W2 实铜验证](docs/W02_ARTWORK_LVS.md) 覆盖 RS-274X 铜区、清除极性与孔壁连通（缺 Shapely 时返 `UNMEASURED` / 退出码 `2`）；[W3](docs/W03_NATIVE_VERIFICATION.md) 验证 4L/6L 原生制造包与参考面核查；[W4](docs/W04_SPICE_VERIFICATION.md) 落地受控 `ngspice` 数值仿真验收；[W5](docs/W05_CANDIDATE_OPTIMIZER.md) 记录历史多候选优化对照；[W6](docs/W06_MODULE_CONTRACTS.md) 落地四类可复用模块契约。`all_cases_verified: true` 表示 4 套案例均达到预期断言（含故意埋坑版被准确拦截）。

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（插件 / CLI / SDK / MCP）** ｜ 当前基线：**`Wave 7.6.1`（`bb43ad1` · 协议 `v2.0.0` · `47` 现役 MCP 工具 · `.eext v4.0.0`）**
> 本表严格对应立项申报核心目标与提交要求，所有状态均以可复现命令与真实输出证据为准。

## 一、核心工程目标完成度对照表

| 编号 | 立项目标项 | 对应模块与复现命令 | 量化验收标准 | 当前状态 | 实测证据 |
| :---: | :--- | :--- | :--- | :---: | :--- |
| **G1** | **零依赖 `.eprj3`/`.epro2` 离线底座 + 官方 `easyeda-eprj3`/桌面 CLI 融合** | `eprj3_parser.py`、`eprj3_bridge.py`、`env_paths.py`<br>`uv run agent-eda detect`<br>`uv run agent-eda eprj3 gates examples/case2-4layer-mcu-emc-audit/fixed_board` | `pyproject.toml` `dependencies=[]`；融合官方 MIT `easyeda-eprj3@2.2.11`（Wave 7.6 修复 `L010`/`L008`/`D010`）；`<0.5s` 离线解析写回 | **已完成** | 零运行依赖；Ubuntu + Windows 双平台 CI 通过官方 `npm test`、`validate/erc/lint/drc` |
| **G2** | **22 套嘉立创真实叠层电磁阻抗求解与 IPC-2152 电源压降审计** | `si_pi_engine.py`<br>`uv run agent-eda impedance --stackup JLC04161H-7628`<br>`uv run agent-eda pi-audit --path examples/case2-4layer-mcu-emc-audit/faulty_board` | 支持 `7628/3313/1080/2116` 等 **22 套**嘉立创叠层 `50Ω/90Ω/100Ω` 反演（对齐 Si9000 `±0.2 mil`）；检出电源轨咽喉与压降 | **已完成** | `JLCPCB_STACKUPS = 22`；`JLC04161H-7628` `50Ω CPWG = 13.26 mil`；Case 2 检出 `VDD24V` `8.0 mil` 咽喉压降 |
| **G3** | **（架构演进）去黑盒自主画板与 14 模式确定性 CAD 制图尺子** | `manual_design.py`、`sch_ruler.py`、`pcb_ruler.py`、`signal_trace.py`<br>`uv run agent-eda draw-sch ...`<br>`uv run agent-eda draw-pcb ...` | **`v7.0` 物理移除 12 个旧黑盒自动求解器（`-70,820` 行）**；以 0-Token `sch-compose` + 14 模式 `pcb-ruler`（含 `place_array`/`place_relative`/`via_pockets`/`prune_redundant`/`qfn_escape`）+ `draw-pcb` 闭环成板 | **已演进完成** | 历史 `auto-layout`/`pcb-place`/`pcb-route` 固定退出码 `2`；4 块实板达成原生双零或 4L/6L 实铜 LVS `PASS` |
| **G4** | **红圈 DFM/物理/BOM 审计 + 四阶轨压传播 + 24 积木库** | `audit.py`、`physics_solver.py`、`bom_optimizer.py`、`pcb_audit.py`、`blocks.py`、`review_runner.py` | 检出分压超压、扩展库换料费、内层违规走线、晶振挖地、收费微孔与电源咽喉；支持离线 `ibom.html` 与 `ECO.md` | **已完成** | Case 2 `faulty_board` 抓出 `12.0V` 超压、`¥80.0` 省费、`8` PCB Error + `6` Warning；`fixed_board` PCB `0` Error（诚实报 `5` 处 `S4_SILK_OVER_PAD`） |
| **G5** | **SPICE `.cir` 局部仿真、PR 改版 Diff、离线 iBOM 与双向 C11 固件交接** | `spice_gen.py`、`spice_verify.py`、`diff_engine.py`、`ibom.py`、`handoff.py` | 导出局部 `.cir` 与受控 `ngspice` 验收、红绿 Diff SVG + `ECO.md`、零 CDN `ibom.html`、`BOARD_PINS_SPEC_SHA256` C11 契约 | **已完成** | Case 3 实测导出 `3` 元件 `.cir`、检出 `R3` 与 `C1` 改版、`5` 条新增铜皮、`STM32F407ZET6` C11 头文件过 `gcc -std=c11 -Werror` |
| **G6** | **47 现役工具 stdio MCP Server、三端 Schema 与多模型兼容套件** | `mcp_server.py`、`mcp_installer.py`、`evals/tasks.json`、`evals/multi_model_bench.py` | 暴露 **47** 个精简原子 MCP 工具（OpenAI/Anthropic/Gemini Schema 全过）；全量 `pytest` 零失败 | **已完成（历史 API 留档）** | `validate-schemas` **`47/47/47`**（0 违例）、`deterministic-mcp` **`6/6 PASS`**、`ruff` **`All checks passed!`**、`pytest` **`669 passed, 2 skipped, 0 failed`**；`evals/RESULTS.md` 留存 `v1.9.0` 5 家真实模型 API 历史基线 |
| **G7** | **≥3 套可运行开源 `.eprj3` 案例、中英文 README、官网展台与实机录屏** | `examples/case1..case4`、`README.md`、`README_EN.md`、`docs/index.html`、`docs/assets/showcase_v761/` | 4 套一键可复现案例、Wave 7.6.1 交互官网（17 张 `<=350 KB` 无 EXIF 实图）、CI 双平台全绿、实机演示视频 | **已完成主体（持续完善总片）** | 4 套案例实测 `"all_cases_verified": true`；中英文 README 与 GitHub Pages 已升至 Wave 7.6.1；`CoreH7-SDRAM-RF 6L` 已同步完成 3 段 `2560×1600` 双屏实机录屏 |
| **G8** | **六重 RF/3W/绿油桥/缝合地孔/跨分割回流（`Gate S6`）与 PinMux 安全换脚** | `signoff_engine.py`、`pin_swap.py` | 检出 RF 残桩、3W 串扰、收费微孔、`0-via` 浮空铺铜、6 项丝印违规与跨分割回流；合法 PinMux/EXTI 换脚 | **已完成** | Case 4 `before` 抓出 `9` Error；`ground-stitch` 补 `60` 孔 + `draw-pcb` 修正丝印后 **`0E/0W` 通过** |
| **G9** | **投板四源物理签核（`Gerber + Drill + BOM + CPL`）与 24 变异体基准** | `tapeout_signoff.py`、`artwork_lvs.py`、`lens.py` | RS-274X/Excellon 实铜重建与三态裁决（`PASS=0/FAIL=1/UNMEASURED=2`）；24 项故障变异体 100% 召回 | **已完成** | 24 项变异体全召回；`CoreH7` / `ESP32-P4+C6` / `PocketEdge v2` / `MiniPSU-PD65` 均经 Shapely 2.2.0 实铜 LVS 核验 |
| **G10** | **真器件 `SYS_LIB` 引脚库、实时补水、产物溯源防假绿灯与工作区桥接** | `eda_client_bridge.py`、`provenance.py`、`sch_builder.py`、`mcu_pinmux_validator.py` | 精确 `deviceUuid`/LCSC 核验、`agent_build_manifest.json` 溯源与原生 `client-verify` | **已完成** | 单测/CI 脱离本机缓存全绿 |
| **G11** | **嘉立创 EDA 专业版伴生扩展 `.eext v4.0.0`** | `extension/`、`scripts/build_extension.py` | 零外部权限离线 5 工作台 + 可选本地 `127.0.0.1` Studio/MCP 反向 RPC 桥 | **已完成** | `extension/extension.json` `4.0.0`；经 `lceda-pro V4.1.128` 实机验证 |
| **G12** | **Wave 7.5–7.6.1 实体/边缘/3D/护栏/可焊性硬门禁与 4+1+1 真实板卡实证** | `pcb_audit.py`、`pcb_metrics.py`、`pcb_ruler.py`、`eda_client_bridge.py`、`vendor/easyeda-eprj3/scripts/lib/drc.js` | 三层包络 `P21/D013`、圆角 `P22/D014`、真机 3D `VERIFIED`、`outer_layer_gnd_pour: "guarded"`、双面 **`solderability_pad_clearance`** + **`tall_connector_solder_shadow`**；**9/9 标杆板 `delta=+0`** | **已完成（泰山派 12L 持续收官）** | ① **`CoreH7-SDRAM-RF 6L`**（116 件双零 + 6L LVS PASS）；② **`ESP32-P4+C6 Media 6L v3`**（225 件双零 + 7/7 护栏铜 + 6L LVS PASS）；③ **`PocketEdge-S3-Mini v2 candis`**（88 件含 57×0201 双零 + 6L LVS 0 错）；④ **`MiniPSU-PD65 4L`**（99 件 11 铜块 + 4L LVS PASS + 3D VERIFIED，4 条重复 M3 提示与 19 NC 诚实标注）；⑤ **`EdgeGate-S3-4L`**（96 件 `98.4 MASTER`）；⑥ **泰山派 4M 12L**（47 页原理图 `0` 错 `0` 悬空；PCB 3A `683/1,010` / 3B `688/1,010`，进行中未宣称完结） |

---

## 二、4 套测试案例一键复现核验清单

运行 `uv run python scripts/run_competition_cases.py --out-dir out/competition_demo` 后，核对 `competition_cases_summary.json` 中以下确定性断言（受 `tests/test_competition_cases.py` 与双平台 CI 保护）：

1. **案例 1（`case1-555-typec-breath-led` · 自主路径闭环）**：`passed == true`、`stackup_50ohm_cpwg_mil == 13.26`、`signal_start_net == "PWM_OUT"`、`added_pours == 1`。
2. **案例 2（`case2-4layer-mcu-emc-audit` · 埋坑对照）**：`faulty_passed == false`（`12.0V` 超压、`8` PCB Err、`¥80.0` 省费）；`fixed_passed == false`（`0` PCB Err，诚实报 `5` 处 `S4_SILK_OVER_PAD`），`fixed_eprj3_gates_passed == true`。
3. **案例 3（`case3-industrial-io-spice-handoff`）**：`spice_elements == 3`、`diff_added_components == ["R3"]`、`diff_added_tracks == 5`、`handoff_mcu == "STM32F407ZET6"`。
4. **案例 4（`case4-4layer-industrial-signoff`）**：`before_errors == 9`、`stitch_vias_added == 60`、`silk_issues_after_remediation == 0`、`after_passed == true`（`0E/0W`）。

---

## 三、Wave 7.6.1 推送前实跑门禁记录

- `ruff check src tests evals scripts`：`All checks passed!`
- `pytest -q`：`669 passed, 2 skipped, 0 failed`（`671` total）
- `MCP_TOOLS`：`47` · `validate-schemas`：`47/47/47`（`0` violations）· `deterministic-mcp`：`6/6 PASS`（`bb43ad1`）
- `AGENTS.md`：`8,039 B`（`<= 8,192 B`）
- `docs/assets/showcase_v761/`：`17` 张图片，总体积 `4,500.4 KB`，最大单图 `348.2 KB`（`<= 350 KB`），全部剥离 EXIF。
