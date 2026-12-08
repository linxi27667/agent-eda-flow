# 大奖级演示视频分镜脚本与双视频发布矩阵（`v0.6.0`）

> 必填参赛话题：**`#嘉立创EDA AI生态热身赛`**（视频简介/话题栏与 GitHub README 均须完整保留）  
> 核心评审命中逻辑：官方按「**技术方案与功能实现 40% + 项目落地与生态复用 30% + 社区互动与传播 15% + 多模型生态适配 15%**」综合打分，且大众投票 + 专家评审都看重**前 15 秒一眼懂价值、真实可复现输出、异常硬伤纠偏、以及量产级工程壁垒**。

---

## 一、主视频分镜脚本（B 站 / 官网提交主链接 · 3 分 45 秒 · 冲大奖版）

| 时间段 | 镜头画面（高信息密度） | 实操命令 / 呈现素材 | 核心口播要点（人话、强对比、零废话） |
| :---: | :--- | :--- | :--- |
| **0:00 – 0:20**<br>黄金钩子（Hook） | **一上来先放结果冲击**：左右分屏——左图 `case4_before_4layer.svg` 红标报错（RF 残桩 / 3W 串扰 / 收费微孔 / 浮空铺铜 / 10 处丝印压盘），右图 `case4_after_4layer.svg` 全绿 `0E/0W`；叠加 `Case 1 DRC 100/100` 徽章 | 真实生成的 SVG 高清缩放动画（零虚构） | 「用 AI 画板子不难，难的是**不烧板、不交冤枉微孔费、不返工**。我做了一个零外部依赖、纯 Python 离线读写嘉立创 `.eprj3/.epro2` 的工具引擎 `AgentEDA-Flow`：`27` 条 CLI、`29` 个 MCP 工具，2 秒给四层板做完量产级物理签核，也能一键把电路板跑到官方 DRC 100 分。」 |
| **0:20 – 0:45**<br>架构与零门槛定位 | GitHub 主页 + `uv run agent-eda detect` 终端实时输出 + `pyproject.toml` `dependencies = []` 特写 | `uv run agent-eda detect` | 「不抢浏览器窗口、不依赖云端黑盒、零第三方 Python 包——直接解析嘉立创 V4 工程，内置官方 `easyeda-eprj3` 四门禁，并自动联动本地桌面 CLI、Freerouting 2.5 与 ngspice。」 |
| **0:45 – 1:30**<br>案例 1 · 自动成板闭环 | 终端执行 `auto-layout`（实录 2 秒跑完）→ 浏览器切开生成的 `case1_pcb_audit.svg` 与可点击高亮的离线 `case1_ibom.html` | `uv run agent-eda auto-layout --path examples/case1-555-typec-breath-led/board_eprj3 --out out/case1_routed --stackup JLC04161H-7628 --svg out/case1_audit.svg --ibom out/case1_ibom.html` | 「先看正常流：以官方同款 Type-C 555 呼吸灯板为例，一条命令完成 7628 叠层 50Ω 阻抗反演、引脚旋转 SA 布局（半周线长缩短 71.6%）、45° Steiner A* 18/18 布通与铺铜，最终 10 门禁 0 Error + **官方 DRC 100/100 满分**，同时直出零 CDN 交互式 iBOM。」 |
| **1:30 – 2:20**<br>案例 2 · 异常埋坑红圈纠偏 | 终端并排跑 `faulty_board` vs `fixed_board` → 浏览器放大 `case2_faulty/pcb_audit.svg` 编号红圈 + JSON 省费清单 | `uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty`<br>`uv run agent-eda review --path examples/case2-4layer-mcu-emc-audit/fixed_board --out-dir out/case2_fixed` | 「再看硬核排雷：四层 MCU 板上故意埋了 5 个新手最常踩的烧板/烧钱坑——24V 分压 12V 烧 ADC、4 颗扩展库电阻白花 ¥80 换料费、内层违规走线、晶振下误挖 L2 地层、8mil 过细电源主干。`review` 1 秒内全部红圈标出坐标与精确修复方案；修复版重跑全绿通过、换料费归零。」 |
| **2:20 – 3:05**<br>案例 4 · 四阶量产签核杀招（差异化拉爆！） | 展示 `signoff` 抓出 `before_signoff` 的 `9` 项四阶硬伤 → 一键 `ground-stitch` 注入 `19` 颗 `24.2/12.1 mil` 免费缝合/回流地孔 + `pcb-silk` 把 10 处压盘丝印清零 → 放大对比 `case4_before_4layer.svg` vs `case4_after_4layer.svg` L1～L4 四联图 | `uv run agent-eda signoff --path examples/case4-4layer-industrial-signoff/before_signoff --rf-width 13.5 --svg out/case4_before_4layer.svg`<br>`uv run agent-eda ground-stitch ... && uv run agent-eda pcb-silk ...` | 「真正拉开差距的是量产签核：`signoff` 会检查 50Ω 射频线 70mil 开路残桩、长距离 3W 平行串扰、收费微孔、绿油桥和 `0-via` 浮空铺铜；接着一条 `ground-stitch` 自动补齐 19 颗免费规格地孔与高速伴随回流孔，一条 `pcb-silk` 多环求解把压盘丝印从 10 归 0，二次复检 `0E/0W` 并输出四层逐层体检图。」 |
| **3:05 – 3:30**<br>案例 3 · 仿真/PR Diff/固件交接 + 多模型 MCP | 快切展示 `.cir` 局部 SPICE 网表、红绿铜皮 `case3_pr_diff.svg`、STM32 C11 `board_pins.h`，最后展示 29 工具 MCP + `evals/multi_model_bench.py` 同任务卡评测表 | `uv run python scripts/run_competition_cases.py`<br>`uv run python evals/multi_model_bench.py --mode deterministic-mcp` | 「打通从仿真到固件的最后一公里：两跳切片直出 SPICE `.cir`、Git PR 红绿铜皮 Diff、一键生成 `board_pins.h` 交给嵌入式同事；全部 29 个工具通过标准 MCP 接入 Claude / Gemini / GPT / DeepSeek / 通义千问等主流模型。」 |
| **3:30 – 3:45**<br>开源复现与 CTA 收尾 | 终端展示 `git clone` → `uv run python scripts/run_competition_cases.py` → `"all_cases_verified": true` + GitHub Actions 3/3 全绿徽章 | 字幕标出仓库地址与 `#嘉立创EDA AI生态热身赛` | 「项目 100% MIT 开源，自带 4 套可复现 `.eprj3` 工程，Clone 下来一条命令 2 秒验证全部结果。欢迎用你的板子来跑体检，在 GitHub 提 Issue 一起完善嘉立创 AI 硬件生态！」 |

---

## 二、60 秒爆款引流短视频脚本（抖音 / 小红书 / 参赛群传播 · 抢社区互动 15% 分）

- **0:00 – 0:08**：大字标题「**AI 画四层板最容易踩的 5 个烧板坑，我写了个 2 秒自动排雷的开源工具！**」配红圈报错图。
- **0:08 – 0:30**：快节奏 4 连击实录（每段 5 秒）：① 一键 555 呼吸灯板 DRC `100/100`；② 一秒抓出 12V 烧 ADC + 省 ¥80 换料费；③ 一键补齐 19 颗免费缝合地孔 + 压盘丝印清零；④ 一键出红绿 Diff + STM32 `board_pins.h`。
- **0:30 – 0:50**：展示「纯 Python 零依赖、29 个 MCP 工具，支持 Claude/DeepSeek/千问/Gemini 直接调用，4 套开源 `.eprj3` 一条命令全复现」。
- **0:50 – 1:00**：引导评论区/简介拿开源地址，带话题 **`#嘉立创EDA AI生态热身赛`**。

---

## 三、社区内测与视频发布文案模板（OSHWHub 论坛 / B 站 / 抖音 / 参赛群）

**标题建议**：
- B 站 / 论坛：`【开源】给嘉立创 EDA 写了个零依赖离线 AI 工程引擎：一键 DRC 100 分 + 四阶 RF/3W/缝合地孔量产签核 + 29 工具 MCP`
- 抖音 / 小红书：`别再盲目让 AI 画板子了！开源一个 2 秒红圈排雷 + 一键缝合地孔 + 100 分 DRC 的嘉立创 EDA 工具`

**正文简介（保留必填话题）**：
> `#嘉立创EDA AI生态热身赛`
>
> 开源了一个面向嘉立创 EDA 专业版（`.eprj3` / `.epro2`）的零外部依赖离线 CLI（27 命令）与 MCP Server（29 工具）引擎 **AgentEDA-Flow**（MIT 协议）：
> - 一键全自动布局布线（内置 45° Steiner A* + 无头 Freerouting 2.5.0）直出官方 DRC `100/100`
> - 6 套嘉立创真实叠层（7628/3313/1080 等）阻抗反演 + IPC-2152 电源压降审计
> - 10 门禁红圈 SVG 体检 + 立创基础库换料省 ¥20/种优化 + 离线交互式 iBOM
> - **v0.6.0 四阶量产物理签核**：50Ω RF 开路残桩、3W 平行串扰、免费过孔与 0.112mm 绿油桥、`0-via` 浮空铺铜检测 + 一键注入 24.2/12.1 mil 缝合地孔 + 多环零碰撞丝印求解 + L1～L4 四联逐层对比图
> - 局部 SPICE `.cir` 切片 + Git PR 红绿铜皮 Diff + C11 `board_pins.h` 固件交接
>
> 仓库自带 **4 套开源 `.eprj3` 工程样例**，执行 `uv run python scripts/run_competition_cases.py` 2 秒即可 100% 复现！
> GitHub 开源地址：https://github.com/linxi27667/agent-eda-flow
> 欢迎各位硬件工程师拿自己的 `.eprj3` / `.epro2` 板子试跑体检，有问题或想要的新门禁直接提 Issue！
