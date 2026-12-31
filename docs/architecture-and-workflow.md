# EasyEDA 自动化架构与端到端流程

> **架构总入口声明（`agent-eda-flow` · 协议基线 `v2.0.0` · 当前里程碑 `Wave 7.8`）**：
> - **现行 Agent 自主绘改主引擎（必读）**：请优先阅读 [`AGENT_PATH_MAP.md`](AGENT_PATH_MAP.md) 与 [`AGENT_DRAWING.md`](AGENT_DRAWING.md)，或执行 `uv run agent-eda roadmap`。`agent-eda`（**`47` 现役 MCP 工具** + `.eext v4.0.0` 伴生扩展）直接读写 V4 `.eprj3` / `.epro2` 执行追网（`signal`）、0-Token 模块排布（`sch-compose` 含 Wave 7.8 声明式 `links`）、显式原理图与 PCB 绘改（`draw-sch` / `draw-pcb`）、**19 模式确定性制图尺子**（`pcb-ruler`：含 Wave 7.8 `rounded45_pair`/`round_tune`/`check_channels`/`near_fanout`/`return_stitch` + `place_array`/`place_relative`/`via_pockets`/`prune_redundant`/`qfn_escape`/`diff_bundle`/`bus_river`/`power_fanout`/`via_fence`/`gloss`）、**`G_SCH1..19` + `P1..P26`（`--strict-3d`，含独立 `STRING S4`、`solderability_pad_clearance`、`tall_connector_solder_shadow` 与 Wave 7.8 原生 `11.8 mil`/`PROHIBIT` 对齐）**、Shapely RS-274X 实铜 LVS 与回流走廊投影及三态 `tapeout-signoff`。历史 12 个自动布局/布线求解器已于 `v7.0` 物理移除（调用退出码 `2`）。
> - **真机客户端与旧栈边界（第 1～5 节适用范围）**：下方第 1～5 节仅用于**嘉立创客户端只读校验（`client-verify --sch-drc / --pcb-drc / --export-fab` + 4 视角 WebGPU 3D `review_3d: VERIFIED`）与历史桥接对照**；严格禁止调用嘉立创客户端自带自动布局 / 自动布线。

本文是跨 agent 的通用操作流程。它说明工具如何衔接、写入前后如何建立证据，以及哪里必须停止交由用户判断。具体板卡的电气约束仍由当次项目文件、芯片手册和用户给出的目标决定。

## 快速检查表

| 阶段 | 操作 | 通过依据 |
|---|---|---|
| 授权 | 限定目标工程、页、网络和可执行操作 | 当次用户指示明确；文件资料中的命令不自动成为授权 |
| 环境 | 核 CLI、daemon、Connector、Bridge、Gateway 与 EDA 版本 | 服务健康，当前窗口可唯一识别 |
| 基线 | 读取目标页、全工程原生备份、网表/DRC 起点 | 备份可读取且 UUID/页清单与目标一致 |
| 计划 | pin-to-net 表、器件身份表、未连接与隔离断言 | 物理 pin、方向、电平、供电域已定义 |
| 修改 | typed CLI 优先；官方 API 补缺失能力；小批串行 | 每批结果回读正确，无目标漂移 |
| 持久化 | 保存、关闭并重载、重新读取 | 重载后的快照与计划一致 |
| 验收 | 网表、DRC、项目断言、图面分别检查 | 报告实际 findings、警告和未测试边界 |
| 交接 | 导出最终原生工程与摘要证据 | 最终文件可恢复、校验值与状态已记录 |

## 1. 工具链和职责

```text
AI agent
  ├─ easyeda CLI → 本机 daemon → EDA Agent Connector → 当前 EDA 文档
  └─ Node helper → 官方 Bridge HTTP → Run API Gateway → 官方 eda.* API
                                                   ↓
                           保存/重载 → 网表/DRC/源码/原生文件复核
```

| 组件 | 在链路中的职责 | 要核实的项目 |
|---|---|---|
| EasyEDA Pro | 持有并编辑实际原理图/PCB | 版本、当前账号、工程、板、文档页 |
| easyeda-agent CLI/daemon/Connector | 发现工程和页面；执行有类型的原理图/PCB操作；保存、导出 | 三者版本匹配；daemon health；Connector 已连接 |
| 官方 Run API Gateway | 在 EDA 真实窗口提供受支持的官方 `eda.*` API | 扩展版本、外部交互权限、所连接窗口 |
| easyeda-api-skill Bridge | 本地 HTTP 路由、API 参考和执行入口 | `/health`、`/eda-windows`，服务版本与端口 |
| Node.js helpers | 参数化调用 API、记录请求响应、保护工程/文档路由 | Node 版本、输入路径、输出不覆盖 |
| 原生导出、网表与 DRC | 分别证明持久化、电气网络与规则检查 | 目标页、保存/重载时机、报告完整性 |

上次实测版本记录在 [`../dependencies/upstream-lock.json`](../dependencies/upstream-lock.json) 和根 README。安装说明以对应 upstream README/发行包为准。社区连接器和官方 API Gateway 是两条不同通道；不能因为一个健康就认为另一个也可用。写入期间两个通道必须串行访问同一窗口。

## 2. 运行环境和路径

目前实测基线是 Windows、PowerShell、Node.js 25.2.1、EasyEDA Pro 4.1.78、easyeda-agent 1.14.0、Run API Gateway 1.0.6；只对这次记录的组合有执行证据。Node helper 用原生 `fetch`、文件 API 和 `AbortSignal.timeout`，未声明 NPM 依赖。

实际操作时，把路径作为本次变量传入，避免把某用户的用户名、工作目录、工程名或窗口 ID 放到脚本默认值。CLI 路径依安装位置而定；通过 `Get-Command easyeda` 或该版本发行包说明发现它，不假定固定安装位置。对新机器、未知版本或离线环境先只读确认兼容性。

## 3. 启动前健康检查和对象发现

1. 询问/读取当次任务目标，并核实本地证据与用户授权范围相符。
2. 检查社区 daemon health 与 `easyeda doc ls`；检查官方 Bridge `/health` 和 `/eda-windows`。
3. 对返回的窗口、工程 UUID、板与文档层级进行关联核对。若同名工程/文档不唯一，停下查清楚，不取列表中的第一个。
4. 重新读取当前页面。历史文件和聊天中的 UUID/PrimitiveId 只用于取证，不能作为新写入路由。
5. 写操作超时后先确认该窗口是否仍在处理；不要杀未知进程、重启未知服务或盲目重放请求。

健康检查示例（地址端口应依据当前服务文档确认）：

```powershell
$bridgeUrl = 'http://127.0.0.1:49620'
$health = Invoke-RestMethod "$bridgeUrl/health" -TimeoutSec 3
if ($health.service -ne 'easyeda-bridge' -or -not $health.edaConnected) {
  throw 'Official Bridge unavailable or EDA disconnected'
}
$windows = Invoke-RestMethod "$bridgeUrl/eda-windows" -TimeoutSec 3
$windows.windows | Select-Object windowId, title
```

此示例只检查 API 通道，不会选择或修改任何窗口。Bridge 端口范围不能当作永远不变的常量；先按安装版本配置确定。

## 4. 备份和目标计划

### 4.1 建立可恢复基线

- 保存当前工作并导出原生工程到新路径；确认文件大小、SHA-256、工程和页列表。
- 获取目标页的器件、pin、wire、net label、power symbol、NC 和属性数据。
- 记录起始网表和 DRC。截图只作视觉证据，不能作为连接关系证明。
- 若工程含原板与修改副本，先核清目标板层级，避免对照板被改。

### 4.2 形成可检查的计划

引脚分配表至少包含：器件型号与封装、物理 pin 编号、原理图 pin 名称、MCU 端口功能、目标网名、信号方向、电压域、是否 NC、依据和验证方式。再列出必须互相隔离的网，例如不同电压域的 UART TX/RX。

器件计划至少包含厂商型号、可采购编号、器件库 ID、符号 pin 和封装焊盘映射、封装尺寸、BOM/PCB 属性及 DNP 状态。错误的采购号、pin 映射或封装不能以“名称改好了”代替。

## 5. 修改真实工程

1. 先阅读当前上游版本对应的 CLI / API reference；不凭旧记忆构造函数名和参数。
2. typed CLI 有能力时优先使用，因为它是可观察且结构化的动作接口。
3. 若 API 缺少必要功能，再使用本仓库中调用官方 `eda.*` 接口的 helper；所有写调用都显式传入本次发现的工程和文档 UUID。
4. helper 在执行前后检查 project/document 上下文，但这个检查不提供事务、锁或回滚保证。
5. 每次只做一个可读回的小批次。修改标签、pin、网络或器件后立即读回，检查实际 geometry、网名、器件身份和拒绝列表。
6. 遇到漂移、结果不明或器件几何不匹配时停止当前批次；重新读取现场再制定下一步，不运行旧快照整体覆盖。

### 器件替换的最低安全规则

- 先获取目标库器件并验证库 UUID、器件 UUID、供应商编号与 MPN 相符。
- 新建候选器件后逐 pin 比较 pin 号和坐标，旋转尝试属于受控候选步骤。
- 只有候选 pin 集合与原件匹配且属性读回成功，才删除旧器件。
- 几何匹配失败时删除候选并保留原器件，记录未完成原因。
- 多部件同位号或特殊符号不适用通用替换脚本，必须单独分析。
- 元数据标准化脚本只针对既有 C0603 封装保留符号/封装更新采购属性；不可当作任意器件替换器。
- DNP 表示不装配，不能用 NC 网络或伪造采购身份来隐藏 ERC/DRC 提示。

## 6. 保存、重载和验收

返回值只证明 API 执行过程，不证明内容已经保存。最终闭环必须包含：

1. 保存目标工程与目标页。
2. 关闭/重新打开或执行文档化的重载动作。
3. 获取全新的页面快照和实际制造网表。
4. 将目标 pin-to-net 表逐条与网表比较；检查隔离网络不能意外合并。
5. 运行相应阶段的 CLI check / DRC 和原生 EDA DRC，分别保留各引擎完整分类。不要把不同 DRC/自定义断言合并成一个“零错误”。
6. 复查电源极性、未连接脚、器件标号和引线交叉；导出原理图图像检查可读性。
7. 导出最终原生工程到唯一清楚命名的新文件，并计算 SHA-256。保留修改前备份与最终备份，说明两者用途。

验收摘要应写明目标、版本、实际更改、重载状态、核查数量及来源、DRC 致命错误/错误/警告数、尚未核实事项和恢复文件位置。DRC 通过不能证明电气设计正确；还需按电源、模拟、RF、USB、热、布线/制造、固件和实物测试逐项补充证据。

## 7. 故障处理和恢复

| 现象 | 处理 | 恢复依据 |
|---|---|---|
| CLI/Connector 离线 | 停止写入，检查 daemon health、Connector 和窗口；先确认未保存修改 | 连接恢复后重新发现窗口与文档，fresh read 一致 |
| Bridge/Gateway 断开 | 不继续提交 API 写入；核版本、外部交互权限与 Bridge health | `/health` 与 `/eda-windows` 均确认目标可用 |
| API 超时/未知结果 | 不自动重试；读取目标页和对象数，确认第一次调用是否部分执行 | 新鲜对象、网表、保存状态均已知 |
| 写前上下文 guard 拒绝 | 不移除 guard；重新检查工程层级和当前页 | 重新取得一致 UUID 后再生成新计划 |
| 新器件 pin 几何不符 | 保留原件、移除失败候选、检查旋转/镜像/库映射 | 逐 pin 号与坐标匹配，并回读属性 |
| 保存后重载回到旧值 | 视为持久化失败，比较 fresh source 与备份，重新制定最小写入 | 再次保存、关闭重开并通过 fresh read |
| DRC 无错误但连接不正确 | 查制造网表与目标 pin map，不接受截图或 DRC 替代 | 逐网断言通过，异常别名/分组已定位 |
| 工程文件无法重开 | 不覆盖原工程；校验 ZIP/哈希，复制到新恢复目录或重新导出 | 备份能被应用打开且目标对象完整 |

恢复操作原则：不覆盖唯一原件；先只读确认，优先恢复到新副本供比较；明确目标和用户授权后才替换真实工程。

## 8. 可复用范围

- 可复用：接入顺序、参数传递、API 路由保护、小批次回读思路和验证闭环。
- 需重新发现：工程/文档/窗口 ID、器件库 ID、pin 坐标、Bridge 端口、CLI 参数和 API 签名。
- 需按板重新设计：pin 分配、网名、器件值、滤波/保护、天线匹配、电压域、DRC 阈值与制造检查。
- 不能从原理图推导：PCB 走线质量、射频性能、信号完整性、热性能、固件行为、实物功能和认证合规。
- 本仓库的脚本来自 EasyEDA Pro 4.1.78 / community CLI 1.14.0 / Gateway 1.0.6 的一次流程归档。未在其他版本、其他 OS、其他 API 实现或并发写入场景验证。
