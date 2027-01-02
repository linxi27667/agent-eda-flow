# 评委 3 分钟一键验收指南（AgentEDA-Flow `v4.0.1` · `Wave 8.0`）

> **参赛话题**：`#嘉立创EDA AI生态热身赛` ｜ **赛道**：工具生态赛道（插件 / CLI / SDK / MCP） ｜ **协议**：MIT 开源  
> **完整 4K60 演示视频**：[B 站 `BV1YB2YzEEdY`（04:15 实机全流程 + 评委异常处理复现）](https://www.bilibili.com/video/BV1YB2YzEEdY/) ｜ **在线交互展台**：[linxi27667.github.io/agent-eda-flow](https://linxi27667.github.io/agent-eda-flow/)  
> **一句话定位**：物理移除 `70,820` 行黑盒自动求解器，以 **「真眼（47 MCP + `.eext v4.0.1` 伴生扩展 + WebGPU 3D）· 真尺（19 模式确定性 CAD 尺子）· 铁闸（`G_SCH1..19` / `P1..P26` / `fab-cost` 省钱体检 / 实铜 LVS / 原生 `0-DRC`）」** 让 AI 在嘉立创 EDA 专业版中自主画出 6 层 254 器件 0-DRC 复杂板。

---

## 1. 1 分钟克隆 + 2 秒跑通 4 套开源 `.eprj3` 测试案例（复制即跑）

无需安装嘉立创桌面客户端、无需 API Key，纯离线 2 秒即可端到端跑通全部 4 套原创 `.eprj3` 工程与 24 项变异体基准：

```bash
# Step 1: 克隆并安装环境（支持 uv 或 pip）
git clone https://github.com/linxi27667/agent-eda-flow.git
cd agent-eda-flow
uv sync --extra dev          # 若未装 uv，可用：pip install -e ".[dev]"

# Step 2: 2 秒运行全部 4 套参赛 .eprj3 工程案例
uv run python scripts/run_competition_cases.py --out-dir out/competition_demo

# Step 3: 验证 24 项投板变异体基准与三态裁决（PASS=0 / FAIL=1 / UNMEASURED=2）
uv run agent-eda tapeout-signoff --path examples/case1-555-typec-breath-led/board_eprj3 --benchmark-mutations

# Step 4: 验证 47 个 MCP 工具 OpenAI/Anthropic/Gemini 三端 Schema 与无黑盒任务卡
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp

# Step 5: 10 秒实测嘉立创免费打样券红线 + SMT 基础库换料省钱对比（生成零 CDN HTML 报告）
uv run agent-eda fab-cost --path examples/case2-4layer-mcu-emc-audit/faulty_board --html out/case2_faulty_cost.html
uv run agent-eda fab-cost --path examples/case2-4layer-mcu-emc-audit/fixed_board  --html out/case2_fixed_cost.html

# Step 6 (可选): 30 秒检测本机环境并预览 5 大 AI 客户端 MCP 配置（默认 dry-run，--apply 自动 .bak 备份合并）
uv run agent-eda init-mcp --client all
```

### 预期 JSON 核心断言（`out/competition_demo/competition_cases_summary.json`）

终端末行输出 `"all_cases_verified": true`，同时在 `out/competition_demo/` 生成红圈审计 SVG、零 CDN 交互式 `case1_ibom.html`、SPICE `.cir`、红绿 Diff SVG 与 C11 `board_pins.h`：

| 案例工程 | 检验能力 | 预期确定性断言（受双平台 CI 保护） |
| :--- | :--- | :--- |
| **Case 1** · `case1-555-typec-breath-led` | 22 套嘉立创叠层阻抗求解 + `signal` 追网 + `draw-pcb` 显式落笔 + 离线 iBOM | `passed == true`、`stackup_50ohm_cpwg_mil == 13.26`、`signal_start_net == "PWM_OUT"`、`added_pours == 1` |
| **Case 2** · `case2-4layer-mcu-emc-audit` | 埋坑 vs 修复对照（反向分压物理验算 + 扩展库换料省费 + 红圈 PCB 审计 + 官方 `eprj3` 门禁） | `faulty_passed == false`（拦截 `MCU_ADC0 = 12.0V` 烧 IO、`¥80.0` 省费、`8` PCB Err）；`fixed_passed == false`（`0` PCB Err，诚实拦截剩余 `5` 处 `S4_SILK_OVER_PAD`）；`fixed_eprj3_gates_passed == true` |
| **Case 3** · `case3-industrial-io-spice-handoff` | 局部 RC `.cir` SPICE 网表 + 红绿改版 PR Diff + C11 固件交接 | `spice_elements == 3`、`diff_added_components == ["R3"]`、`diff_added_tracks == 5`、`handoff_mcu == "STM32F407ZET6"`（`board_pins.h` 通过 `gcc -std=c11 -Werror`） |
| **Case 4** · `case4-4layer-industrial-signoff` | 六重 RF/3W/微孔/浮铜/丝印签核 + `ground-stitch` 缝合地孔 + 显式丝印修正 | `before_errors == 9`、`stitch_vias_added == 60`、`silk_issues_after_remediation == 0`、`after_passed == true` |

### Step 5 实测省钱对比断言（`agent-eda fab-cost` · 10 秒可复现）

| 对比样板 | 免费打样券裁决 | 检出核心红线 & SMT 换料 | 5 片整单估算（单片） |
| :--- | :---: | :--- | :--- |
| **`case2 / faulty_board`**（埋坑版） | **`FAIL`** | 4L 检出 2 处信号焊盘盘中孔（`R2.2`, `C1.2`，`+¥150~¥300`）+ 最小钻孔 `0.203mm < 0.30mm`（`+¥40~¥120`）+ `4` 种扩展料可 1:1 换基础库省 **`¥60`**（基础 `3` / 扩展 `6` `¥90`）+ `2` 种插件改自焊省 `¥25~¥54` | **`¥355~¥644` → 优化后 `¥80~¥110`**<br>（单片 `¥71.0~¥128.8 → ¥16.0~¥22.0`，立省 **`¥275~¥534`**） |
| **`case2 / fixed_board`**（达标版） | **`PASS`（4L 免费券 5 片 `¥0`）** | 信号盘中孔 `0` 处（仅 EPAD 散热孔 `1` 颗不加价）+ 最小钻孔 `0.307mm >= 0.30mm` + 基础库 `6` 种 / 扩展库 `3` 种（`¥45`，`0` 冗余替代） | **`¥120~¥179`**（裸板 **`¥0`**；2 种插件自焊可再降至 **`¥95~¥125`**） |

> **三态裁决诚信约定**：所有验证入口统一返回 `PASS (0) / FAIL (1) / UNMEASURED (2)` 与输入文件哈希证据链。未安装可选 `geometry`（Shapely）或缺少原生制造包时返回 `2`，**绝不输出假绿灯**。

---

## 2. 立项目标验收表 & 双平台 777 项绿灯直链

- **立项目标逐项验收表（G1–G12 全对照）**：[`ACCEPTANCE.md`](../ACCEPTANCE.md)
- **GitHub Actions 双平台 CI（Ubuntu + Windows 全绿）**：[Actions Workflow (`ci.yml`)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
- **多模型 Schema 与真实 API 实测台账**：[`evals/RESULTS.md`](../evals/RESULTS.md)
- **6 块真实 4L–6L 旗舰板打样省钱压测报告（5/5 光绘包与 `.eprj3` 0 漂移）**：[`evals/FAB_COST_BENCHMARK.md`](../evals/FAB_COST_BENCHMARK.md)

| 质量门禁项 | 实测结果 | 本地复现命令 |
| :--- | :--- | :--- |
| **双平台全量单测 & 集成测** | **`777 passed, 2 skipped, 0 failed`**（`779` 总用例） | `uv run pytest -q` |
| **代码静态检查** | **`All checks passed!`**（0 警告） | `uv run ruff check src tests evals scripts packaging/pyinstaller_entry.py` |
| **内置官方 `easyeda-eprj3`** | `smoke.js` **`153/153`** · `dfm.js` **`90/90`**（0 外部运行依赖） | `(cd vendor/easyeda-eprj3 && npm test)` |
| **47 MCP 三端 Schema & 任务卡** | OpenAI / Anthropic / Gemini **`47/47/47`** · **`6/6 PASS`** | `uv run python evals/multi_model_bench.py --mode validate-schemas` |
| **Pages 展台 & 伴生扩展防 AI 腔门禁** | **`PASS`（0 违规 · 零 CDN 严格模式）** | `node scripts/check-ui-slop.cjs --offline-strict docs extension/iframe` |

---

## 3. 五块实机 `0-DRC` + 实铜 LVS 复杂板证据索引与诚实边界

全部真机 WebGPU 3D、2D 红铜与原生 DRC 实拍位于 [`docs/assets/showcase_v78/`](assets/showcase_v78/) 与 [`docs/assets/showcase_v761/`](assets/showcase_v761/)（单图 `<= 350 KB`、零 EXIF），亦可在 [在线交互展台](https://linxi27667.github.io/agent-eda-flow/) 放大比对。

| 实机验证板卡 | 规模与主控架构 | 核心量化结果 | 实拍证据路径 | 诚实边界说明 |
| :--- | :--- | :--- | :--- | :--- |
| **`TitanEdge-S31-4G-NFC 6L`** | `6L` · `86×58mm` · `254` 解析件（`ESP32-S31` + `EG800AK` 4G/GNSS + `PN532` NFC + `LAN8720A` + 三路 Buck） | **`243/243 = 100%` 真实 3D**、伴生插件 **`94 A`**、原生 **`pcb_drc=0`（126 项）**、`189/189 (100%)`、6L 实铜 LVS **`PASS`**（1,093 孔） | [`titanedge_3d_iso.jpg`](assets/showcase_v78/titanedge_3d_iso.jpg) · [`titanedge_native_0drc.jpg`](assets/showcase_v78/titanedge_native_0drc.jpg) · [`titanedge_plugin_94a.jpg`](assets/showcase_v78/titanedge_plugin_94a.jpg) · [`titanedge_before_after_3d.jpg`](assets/showcase_v78/titanedge_before_after_3d.jpg) | 沿用 v1 两处 Buck SW 自动网名（`P26` warn，不影响 LVS）；背面 `L4` 独立丝印设 `mirror:false` 保 3D 正读；待打样上电 |
| **`CoreH7-SDRAM-RF 6L`** | `6L` · `72×50mm` · `116` 件（`STM32H743IIT6` + 32MB SDRAM + `SX1262` LoRa + 双 CAN-FD + RGB565） | 原生 `sch_drc=0/0`、**`pcb_drc=0`**、`5/5` 铜皮 `0` 死铜、`solder=0E/0W`、6L 实铜 LVS **`PASS`** | [`coreh7_3d_iso.jpg`](assets/showcase_v761/coreh7_3d_iso.jpg) · [`coreh7_2d.png`](assets/showcase_v761/coreh7_2d.png) | `P18` 余 1 条分立 RX 告警（USB `86.4%` PASS）；待 VNA 与回板实测 |
| **`ESP32-P4+C6 Media 6L v3`** | `6L` · `76×52mm` · `225` 件 / `8` 页（双芯高速多媒体 · 11 对差分） | `171/171 (100%)`、`11/11` 差分 `P18=0E/0W`、`7/7` 护栏满铺铜 `0` 死铜 / `0` 碎铜、原生双零 + 6L LVS **`PASS (full)`** | [`esp32p4_3d_iso.jpg`](assets/showcase_v761/esp32p4_3d_iso.jpg) · [`esp32p4_guarded_pour.jpg`](assets/showcase_v761/esp32p4_guarded_pour.jpg) | 完整 Gerber 生产包（`770.9 KB`）已导出；待打样回板验证 |
| **`PocketEdge-S3-Mini v2`** | `6L` · `40×30mm` · `88` 件（含 **`57×0201`** · 陶瓷天线 + IPEX `±135°` Y 切） | 原生双零 + `5/5` 铜皮、`solder=0E/0W`、`shadow=0`、6L LVS **`0` 错** | [`pocketedge_3d_iso.jpg`](assets/showcase_v761/pocketedge_3d_iso.jpg) · [`pocketedge_2d.png`](assets/showcase_v761/pocketedge_2d.png) | 离线 `eprj3` 提示 38 个未标 `NC` 悬空脚与 `FILL` 说明 |
| **`MiniPSU-PD65 4L`** | `4L` · `68×46mm` · `99` 件（65W USB-C PD + 双同步 Buck + 11 块实心 `FILL`） | `P21=0E/0W`、`solder=0E/0W`、`8/8` 铜皮 `0` 死铜、4L LVS **`PASS`**、3D `VERIFIED` | [`minipsu_3d_iso.jpg`](assets/showcase_v761/minipsu_3d_iso.jpg) · [`minipsu_2d.png`](assets/showcase_v761/minipsu_2d.png) | 4 条 `layerId:12` M3 cutout 重复 `Hole` 提示（`GKO`/3D 核实四角各 1 孔） |
| **`泰山派 4M RK3588 12L`**（极限压测） | `12L` · `1,497` 件 / `47` 页（`6,032` 脚） | 47 页原理图 `0` 错 `0` 悬空；12L PCB 阶段 3B **`688/1,010`** 网、`16/16` 铜皮、`ARTWORK_SHORT=0`、`67/67` 差分绿 | — | **诚实声明：进行中，未宣称整板完结投板**（纯 `14/8 mil` 通孔体系剩余 `322` 网持续推进中） |

---

## 4. `.eext v4.0.1` 伴生扩展 30 秒离线实测指引（免 Python · 零权限）

1. **直接下载 Release 成品**：[`agent-eda-flow-companion-4.0.1.eext`](https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.1/agent-eda-flow-companion-4.0.1.eext)（`288 KB`；含 Issue #1 修复：DRC 分组树递归展平与 `Device↔Device` Courtyard 准确分级、132 条常用基础库快照与未知料号 `INFO` 零误报口径）或本地现编 `uv run python scripts/build_extension.py`。
2. **两种零门槛体验方式**：
   - **嘉立创 EDA 专业版实机**：打开顶部菜单 `高级(A) → 扩展管理器(E) → 导入` 选择 `.eext`，右侧 `410px` 无遮罩停靠即用（默认纯离线，无需勾选「允许外部交互」）。
   - **免装客户端浏览器预览**：直接用 Chrome / Edge 打开仓内 [`extension/iframe/index.html`](../extension/iframe/index.html)，点击 **「试玩示例板」** 即可体验全部 5 大离线工作台。
3. **30 秒 4 步手测清单**：
   - ① 点选器件/焊盘 → 查看实时透视卡、基础库/扩展库省费标牌与一键高亮同网；
   - ② 点 **「一键体检」** → 查看六维健康雷达图、收费微孔/丝印/省费诊断与画布标红/撤销；
   - ③ 切 **「叠层阻抗」** → 切换 22 套嘉立创真实叠层，实时预览 `50Ω/90Ω/100Ω` 横截面 SVG；
   - ④ 切 **「原理图与交接」** → 查看离线电源树 SVG 与一键导出 C11 `board_pins.h`。

---

## 5. 演示视频、高燃动图与在线交互展台入口

- **B 站 4K60 完整演示视频（含实机双零 DRC + 异常处理与复现说明）**：[https://www.bilibili.com/video/BV1YB2YzEEdY/](https://www.bilibili.com/video/BV1YB2YzEEdY/)
- **在线交互展台（支持多层走线缩放、3D 标准化前后对比滑块 & 离线 iBOM）**：[https://linxi27667.github.io/agent-eda-flow/](https://linxi27667.github.io/agent-eda-flow/)
- **Release v4.0.1 完整发布页**：[https://github.com/linxi27667/agent-eda-flow/releases/tag/v4.0.1](https://github.com/linxi27667/agent-eda-flow/releases/tag/v4.0.1)
- **15 秒项目精华循环动图（独立 `media` 分支）**：[hero_demo.webp](https://raw.githubusercontent.com/linxi27667/agent-eda-flow/media/hero_demo.webp) ｜ [4:3 高清封面 cover_hero.jpg](https://raw.githubusercontent.com/linxi27667/agent-eda-flow/media/cover_hero.jpg)
- **视频讲解脚本与工程路径图**：[`docs/DEMO_SCRIPT.md`](DEMO_SCRIPT.md) · [`docs/AGENT_PATH_MAP.md`](AGENT_PATH_MAP.md) · [`docs/PLUGIN_AND_BASE_CHARTER.md`](PLUGIN_AND_BASE_CHARTER.md)
