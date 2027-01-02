# Changelog

## 4.0.1 (2027-01-02)

- **修复 Issue #1（DRC 分组树误计 & Courtyard 外框误标为铜间距 ERROR）**：一键体检先校布尔门禁 `pcb_Drc.check(false, false, false)`，有违规时优先调用 `pcb_Drc.checkDetailed()` 并对 `check(false, false, true)` 分组树递归展平叶子节点，绝不把顶层分组数当错误总数；准确识别 `Device↔Device` 封装外框 / Courtyard 提示（归类 `WARN / 装配`、展示真实 `minDistance / clearance` 与坐标，不再误标为铜 `Clearance Error` 也不拉低投板就绪分）。
- **修复 Issue #1（基础库快照扩容 & 未知料号三态防误报）**：`build_extension.py` 合并 `standard_parts.json` 与 `jlcpcb_basic_parts.json`（补充 `C23212`、`C23179`、`C19666` 等高频基础库料号，离线快照扩至 140+ 条）；未收录于离线快照的阻容/二极管料号改标为 `INFO（未收录·待嘉立创下单页实时核验）`，**不扣健康分、不虚估换料费**，选中件透视卡与 HTML 报告同步标明快照条数与校验口径。

## 4.0.0 (2026-12-25)

- **重新定位为「零配置离线工具箱 + 隐形立创库反向 RPC 桥 + 引擎同步传送门」**：默认首页切换为「离线工具」，零 Python、零 API Key、零外网请求即可使用一键体检/画布标红/安全修复、22 套叠层阻抗写规则、缝合地孔/禁铺区/排针标脚与原理图 `board_pins.h` 导出。
- **引擎桥接页签收敛与诚实表述**：将「引擎桥接」设为第二页签，内置桥接状态卡片（配对状态与反向 RPC 加速计数），「导回模块巡游」改为默认关闭的可选项，明确禁用嘉立创原生自动布线与盲猜手绘；复杂多页大板引导在 Studio 大屏或 IDE MCP 完成并通过顶部「拉取工程」导回。
- **右侧停靠与窄屏适配**：`dist/index.js` 与 `src/index.ts` 统一 `410px` 默认右停靠尺寸、关闭面板时自动恢复宿主右侧属性栏，并增加 `<=390px` 窄屏顶栏防重叠适配。
- **SVG 蓝图标题裁剪与隐私门禁**：`renderLiveSchematicPreviewSvg` 增加 per-block `<clipPath>` 防止长模块标题溢出相邻框；`build_extension.py` 增加雇主域名/邮箱泄露检查门禁。
- **画布选中件实时透视、离线微速算器、一键环境配置与浏览器试玩**：新增顶部「画布选中件透视」（器件基础库标牌/引脚网络/走线载流/焊盘解读 + 一键高亮同网与跨探针）、Card 5「硬件实用速算器」（IPC-2152 载流、Buck 反馈/分压、LED E24 限流）、设置弹窗「自动扫描本机端口（18432–18438）」与 IDE MCP 配置复制向导、独立浏览器「试玩示例板」模式，以及跨平台一键引导脚本 `scripts/setup.ps1` / `scripts/setup.sh`。
