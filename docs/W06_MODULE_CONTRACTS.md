# W6 可复用电路模块契约、防静默出错与变更影响分析

`module_contracts.py` 为高频复用电路建立结构化机器契约（schema `agent-eda-flow/module-contract/v1`），在复用电路实例重编号、网名改名或跨板拼装后，仍按拓扑和参数规则独立核验，并在变更时输出受影响模块、失效证据和需复核的固件清单。

## 运行入口

CLI 与 MCP 共用 `verify_module_contracts`（不增加 MCP 工具数量，仍保持 53 个）：

```powershell
$env:AGENT_EDA_OFFLINE = '1'
uv run --no-sync pytest tests/test_module_contracts.py tests/test_w456_hardening.py -v
uv run --no-sync agent-eda audit --enet <board.enet> --module-contracts <contracts.json> `
  --firmware <board_pins.h> --verify-spice --json
uv run --no-sync agent-eda diff --old <rev_a> --new <rev_b> --module-contracts <contracts.json> --eco-md ECO.md --json
```

MCP `eda_audit_netlist` 支持 `allow_single_pin_nets / module_contracts / firmware_path / verify_spice`，`eda_diff_revisions` 支持 `module_contracts`（并同步写入 `ECO.md` 第四节），工具总数仍保持 53 个，且 CLI 与 MCP 顶层 `verdict / exit_code`（`PASS=0` / `FAIL=1` / `UNMEASURED=2`）完全一致。

## 四类模块契约与核心防错规则

| 契约类型 (`kind`) | 核验内容 | 典型防错码 |
| :--- | :--- | :--- |
| `power`（电源模块） | 多稳压器拓扑消歧评分（输出/反馈优先于输入轨，平局报 `MOD_PWR_AMBIGUOUS_REGULATOR`）、使能脚极性核查（高有效 `EN` 接 `GND` 报 `MOD_PWR_EN_TIED_TO_GND`）、仅经磁珠/0Ω 的后级输出去耦与反馈取样（屏蔽 `SW` 电感前电容误计）、反算 $V_{\text{out}}$ 误差与 DC 负载域绑定 | `MOD_PWR_FB_RATIO_MISMATCH`、`MOD_PWR_EN_TIED_TO_GND`、`MOD_PWR_WRONG_DOMAIN`、`MOD_PWR_DECOUPLING_MISSING` |
| `digital_interface`（数字接口） | MCU 型号与官方手册 PinMux 合法性（调用 `validate_mcu_and_board_pinmux`）、信号角色/引脚/GPIO/必配测试点绑定、以及固件头文件双向引脚漂移核查（调用 `verify_firmware_pin_contract`） | `MOD_DIG_PINMUX_CONFLICT`、`MOD_DIG_SIGNAL_MISMATCH`、`MOD_DIG_TESTPOINT_MISSING`、`MOD_DIG_FIRMWARE_DRIFT` |
| `analog_channel`（模拟通道） | 输入/输出端口连通（支持任意自定义双运放 `opamp_mpn`）、禁止串扰网隔离、双运放 A/B 子单元校验（非法单元名直接拦截）、可选输出负载阻抗 `load_check`、测试点检查，以及联动 W4 `ngspice`（`UNMEASURED` 严格向上传播，绝不静默 `PASS`） | `MOD_ANA_CHANNEL_SWAP`、`MOD_ANA_MULTIUNIT_MISMATCH`、`MOD_ANA_LOAD_MISSING`、`MOD_ANA_SPICE_FAIL`、`MOD_ANA_SPICE_UNMEASURED` |
| `repeated_channel`（多路重复通道） | 端点存在性与 `entry -> exit` 可达性校验、保留独立内部节点与非对称引脚方向的**精确二部图同构**（1-WL 细化 + 回溯双射，免疫位号重编与内部网改名，拦截拆网断路与内部节点电容互换）、通道零串扰隔离与共享驱动芯片容量上限（如 `ULN2003` 每颗最多 7 路） | `MOD_REP_ENDPOINT_MISSING`、`MOD_REP_CHANNEL_OPEN`、`MOD_REP_TOPOLOGY_ASYMMETRY`、`MOD_REP_CROSS_CHANNEL_SHORT`、`MOD_REP_CAPACITY_EXCEEDED` |

通用硬保护：

- **禁止静默放行无依据契约**：任意模块缺失 `datasheet_source` 时，裁决必须返回 `UNMEASURED`（退出码 `2`），绝不静默返回 `PASS`。
- **位号/网名碰撞防护**：检测到网名与板内元件位号重名（例如网名误写为 `R1`）时立即报 `MOD_CONTRACT_REF_AS_NET`。
- **变更影响分析**：`analyze_contract_change_impact(before_enet, after_enet, contract_spec)`（已接入 `agent-eda diff --module-contracts` 与 MCP `eda_diff_revisions`）同时追踪引脚改接、器件增删、值/料号变更及 `DNP` 切换，并将模块网络范围自动展开至内部非地节点（如音频滤波中间节点、电源反馈节点），直接输出 `affected_modules`、`invalidated_evidence`、`firmware_items_to_recheck` 与 `required_retests` 并写入 `ECO.md`。

## 实测正反对照与边界

`tests/test_module_contracts.py` 覆盖 4 组端到端正反用例：

1. **电源模块（`TPS54360` 24V→5V）**：整块位号 `+80` 重编且输入/输出网名改名后仍通过；反馈上下拉电阻互换（`53.6kΩ <-> 10.2kΩ`）、串联磁珠改 DNP 断路、负载误接 `VDD24V` 均拦截；缺 `datasheet_source` 返回 `UNMEASURED / 2`。
2. **数字接口（`STM32H743ZIT6` QSPI/SAI）**：正常绑定与 `board_pins.h` 通过；将 `QSPI_IO2` 挪到 `PE2` 同时触发 `MOD_DIG_SIGNAL_MISMATCH` 与 `MOD_DIG_FIRMWARE_DRIFT`，影响分析准确标出 `FIRMWARE_PIN_CONTRACT` 与 `QSPI_IO2`。
3. **模拟双运放立体声（`LM358` + W4 `ngspice`）**：正常左右声道 + RC 截止频率 `15.9 kHz` 实跑 `ngspice` 通过；互换运放 A/B 单元输出同时触发 `MOD_ANA_CHANNEL_SWAP` 与 `MOD_ANA_MULTIUNIT_MISMATCH`。
4. **重复通道（`EL357N` 24V DI 与 `ULN2003` 8 路容量）**：CH1 随机重编位号并改内部网名仍通过；缺 1 颗 `SMAJ33CA` 报拓扑不对称、通道出口短接报跨通道短路、网名与位号重名报碰撞、1 颗 `ULN2003` 驱动 8 路报超容（补第 2 颗通过）；CLI 与 MCP 对 `PASS=0 / FAIL=1 / UNMEASURED=2` 结果一致。

**验收边界**：模块契约只负责原理图/网表级拓扑、参数、固件引脚对齐与局部 SPICE 联动，不替代 PCB 布局布线、W2 实铜 LVS、W3 原生制造包复验或上电实测，也不构成投板放行授权。
