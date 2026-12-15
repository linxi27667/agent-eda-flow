# W4 有指标的 SPICE 仿真与数值验收

`spice_gen.py` 保留网表切片、严格单位核对与元件对表职责，`spice_verify.py` 负责隔离批处理执行、防旧输出复用、机器可读数值解析、限值断言、负载对照与容差扫描。CLI `agent-eda spice` 与 MCP `eda_export_spice` 共用同一套实现，分开输出 `generation`、`execution`、`performance` 三态结论。

## 重跑本轮验证

在仓库根目录执行。无 `ngspice` 的机器可跑通离线输入、安全、解析和防复用单测；安装 `ngspice`（PATH、`AGENT_EDA_NGSPICE` 或本机便携目录 `%LOCALAPPDATA%\Programs\ngspice\bin\ngspice_con.exe`）后自动执行真机数值集成测试。

```powershell
$env:AGENT_EDA_OFFLINE = '1'
uv run --no-sync pytest tests/test_spice_contract.py tests/test_verdict_propagation.py -v
```

使用显式 `agent-eda-flow/spice-spec/v1` 规格文件验收 Case 3 并生成卡片：

```powershell
uv run --no-sync agent-eda spice --project examples/case3-industrial-io-spice-handoff/rev_a `
  --verify-spec ./spec.json --report-md out/w4/case3_rev_a.md --json
```

MCP 工具 `eda_export_spice` 支持对应参数：`verify_spec / f_start_hz / f_stop_hz / points_per_dec / load_ohm / load_pf / sweep_corners / ngspice_bin / report_md_out`。

## 三层独立判定与安全约束

| 层次 | 判定条件 | 失败或缺项处理 |
|---|---|---|
| `generation` (`SPICE_DECK`) | 目标网络存在、切片非空、激励到测点存在非地通路、无节点碰撞、二端器件物理单位与值合法、模型具来源与版本 | 错单位（如电容填 `100kΩ`）、空切片、断开激励、`.include`/`.lib` 注入直接 `FAIL / 1`，不覆盖已有 `.cir`，不插入 `R_DUMMY` |
| `execution` (`SPICE_EXECUTION`) | 在全新临时目录执行 `ngspice -b`，核对返回码、版本号与求解器收敛日志 | 缺程序或超时返回 `UNMEASURED / 2`；非零退出或收敛报错返回 `FAIL / 1` |
| `performance` (`SPICE_MEASUREMENTS` + 断言) | 核对本轮随机 `AEF_RUN_TOKEN` 与 `.dat` 文件时间戳，解析有限数值，按带 `limit_source` 的限值断言判定 | 仅生成网表或无规格断言时保持 `UNMEASURED`；复用旧输出报 `SPICE_STALE_OUTPUT` (`FAIL / 1`)；缺 `limit_source` 报 `UNMEASURED`；扫频未覆盖交点或越限报 `FAIL / 1` |

- 默认 AC 扫频为 `0.1 Hz ~ 100 kHz`（`dec 50`），按低频平台或通带峰值归一化，在交点两侧按对数频率线性插值求精确半功率 `-3.0103 dB` 频率；不外推扫频外数据。
- `component_table` 逐件列出原理图位号、SPICE 名称、原始值、解析值、连接网络与模型来源；`unmodeled_parts` 显式列出挂在切片上但未建电气模型的器件（如 MCU、连接器）。
- 容差分析默认走最坏情况角点扫描（`tolerances`，上限 64 角点）；随机蒙特卡洛抽样仅在显式声明 `distribution`（`uniform` / `gaussian`）和固定 `seed` 后执行，报告未收敛比例与全部超限样本，不挑最好曲线；空容差表或任意角点/样本为 `UNMEASURED` 时严禁判 `PASS`。
- 断言若只填 `target` 而未声明 `rel_tol` / `abs_tol` / `min` / `max`，强制返回 `UNMEASURED`（`NO_TOLERANCE_DECLARED_FOR_TARGET`）；规格内所有数值字段（`min`/`max`/`target`/`rel_tol`/`abs_tol`/`freq_hz`/`sweep`/`load`/`tolerances`/`monte_carlo`）强制校验为有限 JSON 数字，拒绝 `"NaN"`/`"inf"`/`bool`/负容差/倒挂上下限与无 `target` 的悬空容差（CLI 与 MCP 统一返回 `SPICE_INVALID_SPEC`，`FAIL / 1`，且不改写已有 `.cir`）；零幅值死信号（`vm=0`）保留真实 `0V / -300 dB` 测量并使断言明确 `FAIL`；批处理在工作目录内使用相对 `.cir`/`.dat` 文件名并过滤标题/参数换行，免疫 Windows 中文与含空格路径。

## 2026 年 12 月 15 日实测记录

Windows，便携验证版 `ngspice-45.2`（SourceForge SHA-1 `73acb67f41a24c9e22b1c7ec405268a0d0b1e29e`）。以下为理想无源模型软件回归，不替代元件温漂、运放非线性或实物板测。

| 验证项 | 实测结果 | 解析参考 / 判据 | 结论 |
|---|---|---|---|
| Case 3 Rev A (`C1=100nF`) | DC `2.181818 V` · `f_3db = 175.046 Hz`（相位 `-45.00°`） | `2.181818 V` / `175.070 Hz`（误差 `0.014% ≤ 1%`） | PASS |
| Case 3 Rev B (`C1=1uF`) | DC `2.181818 V` · `f_3db = 17.505 Hz`（相位 `-45.00°`） | `2.181818 V` / `17.507 Hz`（误差 `0.011% ≤ 1%`） | PASS |
| Rev A / Rev B 截止比 | `9.9997` | `[9.8, 10.2]` | PASS |
| 接 `10 kΩ` 负载对照 | DC `2.1818 -> 1.1429 V` (`-47.62%`) · `f_3db 175.05 -> 334.17 Hz` (`+90.90%`) | `1.1429 V` / `334.23 Hz`（误差 `< 0.02%`） | PASS |
| 音频 AC 耦合 + 低通滤波 | `f_hp = 1.590 Hz` · `f_lp = 15932.4 Hz` · `1kHz=-0.026 dB` · `100kHz 衰减 16.06 dB` | 20 Hz–20 kHz 音频带通包络 | PASS |
| 最坏情况 8 角点（R `±1%`、C `±10%`） | 收敛 `8/8`，DC `[2.1425, 2.2218] V`，`f_3db` `[157.56, 196.44] Hz` | 宽包络 `0` 超限通过；紧 `1%` 规格如实报 `8/8` 超限失败 | PASS |
| 固定种子高斯蒙特卡洛 (`seed=20261215`) | 收敛 `6/6`，DC `[2.1665, 2.1934] V`，`f_3db` `[174.87, 180.03] Hz` | 未声明分布时返回 `UNMEASURED` | PASS |
| 负例（错单位 / 删 R2 / 断激励 / 接错相邻网 / 旧输出复用） | 全部拦截返回 `FAIL / 1` | 不写脏 `.cir`，不误判通过 | PASS |

复杂有源运放/电源 IC 子电路模型将在取得可信原厂模型来源与分发许可后分批纳入受审模型表；当前仿真通过仍不授予制造或投板放行权限。
