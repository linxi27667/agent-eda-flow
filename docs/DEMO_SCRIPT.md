# 项目演示视频分镜脚本与社区发布模板

> 必填参赛话题：**`#嘉立创EDA AI生态热身赛`**（视频简介/话题栏与 GitHub README 均须完整保留）  
> 录制原则：不要求露脸或花哨剪辑，清晰录屏 + 字幕/口播即可；务必展示**真实输入、执行过程、可核验输出，以及异常场景纠偏**。

---

## 一、4 分钟高转化演示视频分镜脚本（可直接照着录屏）

| 时间段 | 镜头画面 | 演示命令 / 操作 | 口播核心要点 |
| :---: | :--- | :--- | :--- |
| **0:00 – 0:30**<br>开场定位 | 打开 GitHub 仓库主页 `README.md` 与架构图 | 展示 `25 CLI + 27 MCP` 与零外部运行依赖 | 「普通 AI 画板子经常踩 4 个坑：阻抗线宽错配、晶振误挖地层、扩展库多花换料费、硬件和固件引脚脱节。我用纯 Python 零依赖做了 `AgentEDA-Flow`，直接读写嘉立创 `.eprj3` 工程，提供 25 条 CLI 和 27 个 MCP 工具。」 |
| **0:30 – 1:15**<br>案例 1 · 正常闭环 | 终端执行 `auto-layout` + 浏览器打开生成的 `case1_pcb_audit.svg` 与 `case1_ibom.html` | `uv run agent-eda auto-layout --path examples/case1-555-typec-breath-led/board_eprj3 --out out/case1_routed --stackup JLC04161H-7628 --svg out/case1_audit.svg --ibom out/case1_ibom.html` | 「以官方同款 Type-C 555 呼吸灯板为例，一条命令自动完成 7628 叠层阻抗反演、SA 布局压缩 71.6% 线长、Steiner 45° 布线 18/18 布通、铺铜和丝印，最终 10 门禁 0 Error + 官方 `easyeda-eprj3` DRC 100/100 满分，并直接产出离线交互式 iBOM。」 |
| **1:15 – 2:30**<br>案例 2 · 异常埋坑与修复对照 | 终端分别跑 `faulty_board` 与 `fixed_board` 的 `review`，浏览器放大展示编号红圈 `pcb_audit.svg` | `uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty`<br>`uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/fixed_board --out-dir out/case2_fixed` | 「重点看异常处理：我们在四层 MCU 板上故意埋了 5 个真实硬伤——24V ADC 分压 12V 烧 IO、4 颗扩展库电阻多花 ¥80 换料费、内层违规走线、晶振下误挖 L2 地、18/8mil 收费微孔和 8mil 细电源线。`review` 1 秒内全部抓出并标出编号红圈 SVG；修复版重跑后全绿通过、换料费归零。」 |
| **2:30 – 3:15**<br>案例 3 · 仿真 + PR Diff + 固件交接 | 终端运行 `spice` / `diff` / `handoff`，展示 `.cir` 网表、红绿铜皮 `case3_diff.svg` 和 C11 `board_pins.h` | `uv run python scripts/run_competition_cases.py` | 「改版和软硬协同也能自动化：从原理图两跳切片直出 ngspice `.cir` 仿真网表；Git PR 改版自动输出红绿铜皮 Diff 图，精准抓出 `C1` 从 100nF 改 1uF 和新增 `R3`；定版后一键生成 STM32 C11 `board_pins.h` 直接交给固件工程。」 |
| **3:15 – 3:55**<br>多模型 MCP 与复现收尾 | 展示 MCP 配置与 `evals/multi_model_bench.py` 实测结果 + `ACCEPTANCE.md` | `uv run python evals/multi_model_bench.py --mode deterministic-mcp` | 「全部 27 个工具通过标准 stdio MCP 暴露，同一组 3 项任务卡已支持多家主流模型厂商实测验证。仓库完全 MIT 开源，Clone 下来两条命令就能 100% 复现，欢迎在 GitHub 提 Issue/PR 试用反馈！」 |

---

## 二、社区内测与视频发布文案模板（OSHWHub 论坛 / B 站 / 抖音 / 参赛群）

**标题建议**：
- B 站 / 论坛：`【开源】给嘉立创 EDA 写了个零依赖离线 AI 工程引擎：一键布局布线 100 分 DRC + 红圈 DFM/BOM 省费 + 27 工具 MCP`
- 抖音短视频：`把 AI 画板子最容易踩的 5 个烧板坑，做成了 1 秒红圈体检 + 一键 100 分 DRC 开源工具！`

**正文简介（保留必填话题）**：
> `#嘉立创EDA AI生态热身赛`
>
> 开源了一个面向嘉立创 EDA 专业版（`.eprj3` / `.epro2`）的零外部依赖离线 CLI & 27 工具 MCP 引擎 **AgentEDA-Flow**（MIT 协议）：
> - 一键全自动布局布线（支持内置 45° Steiner A* 与无头 Freerouting 2.5.0）直出官方 DRC `100/100`
> - 6 套嘉立创真实叠层（7628/3313/1080 等）阻抗反演 + IPC-2152 电源压降审计
> - 10 门禁红圈 SVG 体检 + 立创基础库换料省 ¥20/种优化 + 离线 iBOM + 局部 SPICE `.cir` + 红绿铜皮 PR Diff + C11 `board_pins.h` 固件交接
>
> 仓库自带 3 套开源 `.eprj3` 工程样例，执行 `uv run python scripts/run_competition_cases.py` 2 秒即可全量复现！
> GitHub 开源地址：https://github.com/linxi27667/agent-eda-flow
> 欢迎各位硬件大佬拉取试跑自己的 `.eprj3` / `.epro2` 板子，有任何误报或新需求直接提 Issue！
