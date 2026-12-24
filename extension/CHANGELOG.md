# Changelog

## 4.0.0 (2026-12-24)

- **Cursor 式右侧悬浮 AI 副驾重构**：精简原 7 页签大弹窗与 7 项菜单为 `440×720` 无遮罩悬浮侧栏（`AI 副驾` + `常用工具` 双视图 + 3 项极简顶栏菜单）。
- **直连 / 本机代理双通道 LLM 引擎**：新增 `sys_ClientUrl.request` 直连预设（DeepSeek / 通义 / GLM / Kimi / OpenRouter / 自定义）及本机 Studio `/api/plugin/llm_proxy` 免 CORS 转发。
- **13 项原生画布 Tool Calling 工具**：支持对话式模块化分区布局、去耦电容与晶振贴脚、45° 短线直连、QFP/BGA 自动扇出、嘉立创原生自动布线、实时 DRC/DFM 闭环与原子级一键撤回（`beginCommandGroup` + 本地回退栈）。
- **零 Key 快捷启动**：未配置 API Key 时，5 张中文意图卡直接调用本地原生引擎干活。
- **4 合 1 常用工具精简整合**：保留一键体检&修复（含雷达 SVG 与离线报告）、22 套叠层阻抗写规则（实时横截面）、工艺快捷助手与原理图 `board_pins.h` 导出。
