# AgentEDA-Flow AI 硬件副驾（EasyEDA Pro v4.0.0）

Author: **Jeason Liu** · GitHub: **@linxi27667**  
Repository: <https://github.com/linxi27667/agent-eda-flow> (MIT)

面向嘉立创 EDA 专业版的右侧悬浮 **Cursor 式 AI 硬件副驾**（`440×720` 无遮罩悬浮侧栏，不挡 PCB 画布）。

## 核心能力

1. **AI 副驾对话（默认主界面）**
   - **双通道连接**：
     - **直连模式（零安装）**：支持 DeepSeek / 通义千问 / 智谱 GLM / Kimi / OpenRouter / 自定义 OpenAI 兼容接口（需勾选扩展「允许外部交互」）。
     - **本机代理模式（免 CORS）**：一键经本机 AgentEDA Studio（`127.0.0.1` + `X-AEF-Token`）转发，通吃华龙、私有中转站与 Ollama。
   - **13 项原生画布工具**：读取板况、查器件/引脚/飞线、移动旋转器件、模块化分区布局、去耦电容与晶振贴脚、45° 倒角短线直连、QFP/BGA 免费孔自动扇出、嘉立创原生自动布线（实时布通率）、DRC/DFM 体检、一键修复、画布高亮定位、原理图防呆与 `board_pins.h` 导出。
   - **安全可撤回**：所有写操作打包进 `beginCommandGroup` / `commitCommandGroup` 并维护本地回退栈，随时点击「撤回上步」。
   - **零 Key 可用**：未配置模型前，5 个快捷意图卡可直接执行原生布局、扇出布线、查错修复与原理图扫描。

2. **常用一键工具（第 2 页）**
   - 一键体检 & 安全修板（健康雷达 + 收费微孔/丝印修复 + 离线 HTML 报告）
   - 22 套嘉立创真实叠层阻抗速算 & 一键写规则（实时横截面 SVG）
   - 工艺快捷助手（12/20mil 缝合地孔、晶振/电感 L1 禁铺区、排针语义标脚）
   - 原理图防呆 & 一键导出 `board_pins.h`
