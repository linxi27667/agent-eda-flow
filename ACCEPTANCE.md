# 立项目标逐项验收表（AgentEDA-Flow）

**当前验收边界**：[W0–W1 离线回归](docs/W01_VERIFICATION.md) 分开统计 24 个既有对象变异与 G01–G24 文件/几何对照；[W2 实铜验证](docs/W02_ARTWORK_LVS.md) 覆盖 RS-274X 铜区、清除极性与孔壁连通（缺 Shapely 时返 `UNMEASURED` / 退出码 `2`）；[W3](docs/W03_NATIVE_VERIFICATION.md) 验证 4L/6L 原生制造包与参考面核查；[W4](docs/W04_SPICE_VERIFICATION.md) 落地受控 `ngspice` 数值仿真验收；[W5](docs/W05_CANDIDATE_OPTIMIZER.md) 记录历史多候选优化对照；[W6](docs/W06_MODULE_CONTRACTS.md) 落地四类可复用模块契约。`all_cases_verified: true` 表示 4 套案例均达到预期断言（含故意埋坑版被准确拦截）。

> 参赛话题：**`#嘉立创EDA AI生态热身赛`** ｜ 赛道：**工具生态赛道（插件 / CLI / SDK / MCP）** ｜ 当前基线：**`v4.0.1 · Wave 8.0`（`47` 现役 MCP 工具 · `19` 模式尺子 · 热拔插插件总线 & `sim` · `fab-cost` 省钱体检 · `init-mcp` 30s 接入 · `.eext v4.0.1`）**
> **完整 4K60 演示视频**：[B 站 `BV1YB2YzEEdY`](https://www.bilibili.com/video/BV1YB2YzEEdY/) ｜ **评委验收剧本**：[`docs/JUDGES_GUIDE.md`](docs/JUDGES_GUIDE.md)
> 本表严格对应立项申报核心目标与提交要求，所有状态均以可复现命令与真实输出证据为准。

## 一、核心工程目标完成度对照表

| 编号 | 立项目标项 | 对应模块与复现命令 | 量化验收标准 | 当前状态 | 实测证据 |
| :---: | :--- | :--- | :--- | :---: | :--- |
| **G1** | **零依赖 `.eprj3`/`.epro2` 离线底座 + 官方 `easyeda-eprj3`/桌面 CLI 融合** | `eprj3_parser.py`、`eprj3_bridge.py`、`env_paths.py`<br>`uv run agent-eda detect`<br>`uv run agent-eda eprj3 gates examples/case2-4layer-mcu-emc-audit/fixed_board` | `pyproject.toml` `dependencies=[]`；融合官方 MIT `easyeda-eprj3@2.2.11`（Wave 7.6 修复 `L010`/`L008`/`D010`）；`<0.5s` 离线解析写回 | **已完成** | 零运行依赖；Ubuntu + Windows 双平台 CI 通过官方 `npm test`、`validate/erc/lint/drc` |
| **G2** | **22 套嘉立创真实叠层电磁阻抗求解与 IPC-2152 电源压降审计** | `si_pi_engine.py`<br>`uv run agent-eda impedance --stackup JLC04161H-7628`<br>`uv run agent-eda pi-audit --path examples/case2-4layer-mcu-emc-audit/faulty_board` | 支持 `7628/3313/1080/2116` 等 **22 套**嘉立创叠层 `50Ω/90Ω/100Ω` 反演（对齐 Si9000 `±0.2 mil`）；检出电源轨咽喉与压降 | **已完成** | `JLCPCB_STACKUPS = 22`；`JLC04161H-7628` `50Ω CPWG = 13.26 mil`；Case 2 检出 `VDD24V` `8.0 mil` 咽喉压降 |
| **G3** | **（架构演进）去黑盒自主画板与 19 模式确定性 CAD 制图尺子** | `manual_design.py`、`sch_ruler.py`、`pcb_ruler.py`、`hs_diff_geometry.py`、`fanout_channel_gate.py`、`signal_trace.py`<br>`uv run agent-eda draw-sch ...`<br>`uv run agent-eda draw-pcb ...` | **`v7.0` 物理移除 12 个旧黑盒自动求解器（`-70,820` 行）**；以 0-Token `sch-compose`（含 Wave 7.8 声明式 `links`）+ **19 模式 `pcb-ruler`**（含 `rounded45_pair`/`round_tune`/`check_channels`/`near_fanout`/`return_stitch` + `place_array`/`place_relative`/`via_pockets`/`prune_redundant`/`qfn_escape`）+ `draw-pcb` 闭环成板 | **已演进完成** | 历史 `auto-layout`/`pcb-place`/`pcb-route` 固定退出码 `2`；5 块实板达成原生双零或 4L/6L 实铜 LVS `PASS` |
| **G4** | **红圈 DFM/物理/BOM 审计 + 四阶轨压传播 + 24 积木库** | `audit.py`、`physics_solver.py`、`bom_optimizer.py`、`pcb_audit.py`、`blocks.py`、`review_runner.py` | 检出分压超压、扩展库换料费、内层违规走线、晶振挖地、收费微孔与电源咽喉；支持离线 `ibom.html` 与 `ECO.md` | **已完成** | Case 2 `faulty_board` 抓出 `12.0V` 超压、`¥80.0` 省费、`8` PCB Error + `6` Warning；`fixed_board` PCB `0` Error（诚实报 `5` 处 `S4_SILK_OVER_PAD`） |
| **G5** | **SPICE `.cir` 局部仿真、PR 改版 Diff、离线 iBOM 与双向 C11 固件交接** | `spice_gen.py`、`spice_verify.py`、`diff_engine.py`、`ibom.py`、`handoff.py` | 导出局部 `.cir` 与受控 `ngspice` 验收、红绿 Diff SVG + `ECO.md`、零 CDN `ibom.html`、`BOARD_PINS_SPEC_SHA256` C11 契约 | **已完成** | Case 3 实测导出 `3` 元件 `.cir`、检出 `R3` 与 `C1` 改版、`5` 条新增铜皮、`STM32F407ZET6` C11 头文件过 `gcc -std=c11 -Werror` |
| **G6** | **47 现役工具 stdio MCP Server、三端 Schema 与多模型兼容套件** | `mcp_server.py`、`mcp_installer.py`、`mcp_quickstart.py`、`evals/tasks.json`、`evals/multi_model_bench.py` | 暴露 **47** 个精简原子 MCP 工具（OpenAI/Anthropic/Gemini Schema 全过）+ 5 客户端 30 秒接入向导；全量 `pytest` 零失败 + 现役国产模型实测 | **已完成（现役 + 历史双代实测）** | `validate-schemas` **`47/47/47`**（0 违例）、`deterministic-mcp` **`6/6 PASS`**、`ruff` **`All checks passed!`**、CI `#53257161407` 3/3 全绿（`777 passed`）；`Wave 8.0` 实测 `deepseek-v4.1-flash` 与 `kimi-k3.2-flash` **独立磁盘工程 6/6 全过 + 必调工具 6/6 全清**、`glm-5.3-flash` 4/6（详见 `evals/RESULTS.md`） |
| **G7** | **≥3 套可运行开源 `.eprj3` 案例、中英文 README、官网展台与实机录屏** | `examples/case1..case4`、`README.md`、`README_EN.md`、`docs/JUDGES_GUIDE.md`、`docs/index.html`、`docs/assets/showcase_v761/`、`docs/assets/showcase_v78/` | 4 套一键可复现案例、Wave 7.9 交互官网（5 板 27,529 段走线透视台 + 35 张 `<=350 KB` 无 EXIF 实图）、CI 双平台全绿、4K60 公开演示视频 | **已完成** | 4 套案例实测 `"all_cases_verified": true`；中英文 README 与 GitHub Pages 已升至 Wave 7.9；B 站 4K60 完整演示视频 [`BV1YB2YzEEdY`](https://www.bilibili.com/video/BV1YB2YzEEdY/) 与抖音 V10 已公开发布且带官方话题 |
| **G8** | **六重 RF/3W/绿油桥/缝合地孔/跨分割回流（`Gate S6`）与 PinMux 安全换脚** | `signoff_engine.py`、`pin_swap.py` | 检出 RF 残桩、3W 串扰、收费微孔、`0-via` 浮空铺铜、6 项丝印违规与跨分割回流；合法 PinMux/EXTI 换脚 | **已完成** | Case 4 `before` 抓出 `9` Error；`ground-stitch` 补 `60` 孔 + `draw-pcb` 修正丝印后 **`0E/0W` 通过** |
| **G9** | **投板四源物理签核（`Gerber + Drill + BOM + CPL`）与 24 变异体基准** | `tapeout_signoff.py`、`artwork_lvs.py`、`lens.py` | RS-274X/Excellon 实铜重建与三态裁决（`PASS=0/FAIL=1/UNMEASURED=2`）；24 项故障变异体 100% 召回 | **已完成** | 24 项变异体全召回；`CoreH7` / `ESP32-P4+C6` / `PocketEdge v2` / `MiniPSU-PD65` 均经 Shapely 2.2.0 实铜 LVS 核验 |
| **G10** | **真器件 `SYS_LIB` 引脚库、实时补水、产物溯源防假绿灯与工作区桥接** | `eda_client_bridge.py`、`provenance.py`、`sch_builder.py`、`mcu_pinmux_validator.py` | 精确 `deviceUuid`/LCSC 核验、`agent_build_manifest.json` 溯源与原生 `client-verify` | **已完成** | 单测/CI 脱离本机缓存全绿 |
| **G11** | **嘉立创 EDA 专业版伴生扩展 `.eext v4.0.1`** | `extension/`、`scripts/build_extension.py` | 零外部权限离线 5 工作台 + DRC 分组树展平与 Courtyard 分级 + 132 条常用基础库三态核验 + 可选本地 `127.0.0.1` Studio/MCP 反向 RPC 桥 | **已完成** | `extension/extension.json` `4.0.1`（修复 Issue #1，通过 `build_extension.py` 全部合规校验）；经 `lceda-pro V4.1.128/4.1.148` 实机与单测验证 |
| **G12** | **Wave 7.5–7.9 实体/3D 标准化/`P26`/圆弧差分/原生清障/回流走廊/`fab-cost` 省钱体检与五板实证** | `passive-3d.js`、`hs_diff_geometry.py`、`fanout_channel_gate.py`、`corridor_power_audit.py`、`sch_links_guard.py`、`fab_cost_audit.py`、`mcp_quickstart.py`、`pcb_audit.py`、`signoff_engine.py` | 13 套官方阻容感 3D 绑定 + `P26 --strict-3d` + 独立 `STRING` `S4` + 同心圆弧差分/真圆顶等长/1:1 原生 `11.8 mil` 清障对齐/RS-274X 回流走廊/声明式 `links` + 嘉立创免费打样红线与 SMT 省费体检（6 板实弹压测） | **已完成（泰山派 12L 持续收官）** | ① **`TitanEdge-S31-4G-NFC 6L`**（`254` 解析件 / `243/243` 100% 3D / `94 A` / 原生 `0-DRC` / 6L LVS `PASS`）+ `CoreH7` / `ESP32-P4+C6` / `PocketEdge v2` / `MiniPSU-PD65` 五板实证；② `fab-cost` 6 块 4L–6L 旗舰板压测修清 10 项边界 Bug，5/5 光绘包与 `.eprj3` 达 `EXACT` 0 漂移（见 [`evals/FAB_COST_BENCHMARK.md`](evals/FAB_COST_BENCHMARK.md)）；③ 泰山派 12L 阶段 3B `688/1,010` 进行中 |

---

## 二、4 套测试案例一键复现核验清单

运行 `uv run python scripts/run_competition_cases.py --out-dir out/competition_demo` 后，核对 `competition_cases_summary.json` 中以下确定性断言（受 `tests/test_competition_cases.py` 与双平台 CI 保护）：

1. **案例 1（`case1-555-typec-breath-led` · 自主路径闭环）**：`passed == true`、`stackup_50ohm_cpwg_mil == 13.26`、`signal_start_net == "PWM_OUT"`、`added_pours == 1`。
2. **案例 2（`case2-4layer-mcu-emc-audit` · 埋坑对照）**：`faulty_passed == false`（`12.0V` 超压、`8` PCB Err、`¥80.0` 省费）；`fixed_passed == false`（`0` PCB Err，诚实报 `5` 处 `S4_SILK_OVER_PAD`），`fixed_eprj3_gates_passed == true`。
3. **案例 3（`case3-industrial-io-spice-handoff`）**：`spice_elements == 3`、`diff_added_components == ["R3"]`、`diff_added_tracks == 5`、`handoff_mcu == "STM32F407ZET6"`。
4. **案例 4（`case4-4layer-industrial-signoff`）**：`before_errors == 9`、`stitch_vias_added == 60`、`silk_issues_after_remediation == 0`、`after_passed == true`（`0E/2W`：诚实检出旧夹具 `J3<->RLY1` 白框 `0.00 mil` 贴合与 `9/9` 缺 3D 模型）。

---

## 三、Wave 8.0 + `.eext v4.0.1` 推送前实跑门禁记录

- `ruff check src tests evals scripts packaging/pyinstaller_entry.py`：`All checks passed!`
- `pytest -q`（Ubuntu + Windows 双平台 CI）：`777 passed, 2 skipped, 0 failed`（`779` total）
- `vendor/easyeda-eprj3`：`smoke.js 153/153` · `dfm.js 90/90`（`0` third-party deps）
- `MCP_TOOLS`：`47` · `validate-schemas`：`47/47/47`（`0` violations）· `deterministic-mcp`：`6/6 PASS`
- `build_extension.py`：`.eext v4.0.1` `ok: true`（`22` stackups · `132` curated basic parts · `0` errors）· `check-ui-slop --offline-strict`：`0 violations`
- `AGENTS.md`：`7,444 B`（`<= 8,192 B`）
- 真机 3D 验证：`TitanEdge-S31-4G-NFC v1 W77 Final` `243/243 (100%)` 真实 3D、原生 `126` 项 `0-DRC`、伴生插件 `94 A`、`EasyEDA Pro V4.1.128` WebGPU `review_3d: VERIFIED`。
