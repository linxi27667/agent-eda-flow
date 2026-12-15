# W0、W1 离线验收

> 下表保留 W1 的历史结果。当前文件级测试已经采用 [W2 实铜检查](W02_ARTWORK_LVS.md) 的断言，重跑前安装 `dev` 依赖。

当前版本只对请求范围给出结论。空的必测集合、未执行或不支持的检查返回 `UNMEASURED / 2`。必测项存在已证实的错误时返回 `FAIL / 1`，同时保留缺项。所有必测项都通过才是 `PASS / 0`。本阶段 `eligible_for_release` 始终为 `false`。

## 重跑本轮回归

在已有开发依赖的仓库副本中用 PowerShell 运行。临时板和变异包由 pytest 创建，不需要嘉立创客户端和在线模型。

```powershell
$env:AGENT_EDA_OFFLINE = '1'
uv run --no-sync pytest tests/test_w01_evidence.py tests/test_verdict_propagation.py -v
uv run --no-sync pytest tests/test_v080_flagship_upgrades.py -k four_source
uv run --no-sync agent-eda tapeout-signoff --path examples/case2-4layer-mcu-emc-audit/fixed_board --require-full-fab --report-md out/w01/missing.md --compact
$LASTEXITCODE  # 2
uv run --no-sync agent-eda spice --project examples/case3-industrial-io-spice-handoff/rev_a --focus-net NONEXISTENT_NET --json
$LASTEXITCODE  # 1
```

`--report-md out/w01/missing.md` 同步保存完整 `missing.md.json`。CLI 可加 `--compact`，MCP 指定 `report_md_out` 后默认摘要，传 `compact=false` 取全部。先看 `scope`、`source_kind`、`verdict`、`missing` 和 `checks`。只在产生完整文件后裁剪，摘要不参与判定。报告留在工程外的本地工作目录。

| 反例 | c4c4320 原表现 | W1 回归断言 | 后续验收 |
|---|---|---|---|
| G01 / G02 | 好包通过，D01 跨 R1 失败 | 两个内层补画接地路径后通过。跨 R1 报 `ARTWORK_SHORT`，核对 R1.1、R1.2、VDD3V3、SIG_L4_BUS、顶层和采样焊盘位置 | 铜桥轮廓与精确接触位置留 W2 |
| G03 / G04 | 同位置矩形桥与移开对照都通过 | 两者均 `FAB_UNSUPPORTED_REGION`，未测 | 前者明确短接，后者通过 |
| G05 / G06 | 未用原版计分 | 先清除唯一通路、再补回均为 `FAB_UNSUPPORTED_CLEAR` | 依次断路、通过 |
| G07 / G08 / G09 | 删 G4 失败，空 G4 通过 | 缺层 `FAB_MISSING_COPPER_LAYER`。明确要求的 L5 只留文件头或孤立孔盘均报 `FAB_REQUIRED_PLANE_EMPTY` | 仍需证明铜区实际覆盖与连接 |
| G10～G12 | 独立样板 | 手写反焊盘未测，允许空层时有镀层通、无镀层断，恢复后通 | 精确验证反焊盘与孔跨层 |
| G13～G15 | 新对照 | 重复层失败，未支持宏未测，未闭合轮廓失败 | 可支持的宏再逐项恢复 |
| G16～G18 | 新对照 | 两岛不由外框合并，改源外框不改光绘摘要，移动等数量走线令几何摘要失效 | 进一步对照真实铺铜 |
| G19～G21 | 新对照 | 等价英制与公制线一致，圆弧与同轴线端 0.010 mm 缝隙未测 | 曲线逼近误差和任意方向细缝留 W2 |
| G22～G24 | 新对照 | ZIP 重排只变原包摘要，镜像孔去重且真重复报错，DNP 混包失败 | 出厂批次与原始文件绑定留 W3 |
| E01～E04 | 子项 PASS 覆盖总判 FAIL | 总判失败不会被覆盖。空报告、旧报告、仅自测均无制造通过标记 | 引入原生证据后再讨论放行 |
| S01～S04 | 不存在的网络生成空电路且返回成功 | 错误网络或空切片失败且不覆盖旧文件。要求运行但缺工具或退出 0 无测量均未测 | W4 定义指标、容差和真实运行 |

## 对照样板和证据

- `tests/conftest.py` 复用原六层构造器，保留旧导出包，单独生成通路对照。坐标取自临时板焊盘和过孔，额外光圈按当前文件分配。每次变异从同一输入开始，对比逐文件 SHA-256。`tests/fixtures/w01/` 的手写四层样板与 `expected.json` 独立于导出器，几何位置用 mm。改变期望网表必须改变比对结果。
- 外部光绘只使用解析出的铜。W1 将铺铜名中以 `_` 分隔的 `SOLID` 视为明确的平面声明。该检查只识别空图或仅孔盘。存在走线不能证明整面连续，内部近似检查和合成自测仍使用源图外框。区域、清除、未知图元、特殊钻孔等按文件记录覆盖缺口。栅格不能替代精确几何。
- `input_hashes` 分开记录源文件集合、解析几何、网表、DNP、规则、依赖、制造包、装配输入。ZIP 原字节与按名称和内容排序的成员摘要分开保留。未支持指令仍由原文件摘要约束，不依赖几何摘要复用通过结果。
- 展示页只接受同名 JSON、相同 Markdown、匹配的工程和实现、完整外部文件 `Gerber.zip / BOM.csv / CPL.csv`、默认变体且可核对的严格全项结果。无法重建的板级规则、显式变体或旧卡片按历史记录展示。客户端 DRC 仍未测。`ok` 仅表示页面生成成功。哈希用于识别证据变化，无法认证文件来源。
- `review` 纳入四阶签核。Case 2 `fixed_board` 的 PCB 十项检查通过，四阶检查仍报 2 个时钟信号过孔和 5 处丝印压焊盘，综合判定为失败。原工业板旧合成包缺实体平面，单独验证其失败和内部自测通过。24 个既有变异的正常对照必须明确通过。
- 外部模型评测保留 `tool_passed`，独立重读任务约定的最终文件给出 `engineering`。答案关键词齐全也不能覆盖故障板。离线可在隔离仓运行 `uv run python evals/multi_model_bench.py --mode deterministic-mcp`，该命令会重建部分 `out/eval_*` 目录。历史模型结果未重评分。

## 回退

W0 的样板与测试可独立留作复现。若撤回 W1，先保留当前用户的其他差异，仅反向应用本轮实现及对应验收改动。撤回后旧实现会重现错误放行，相关报告全部失效，不可据此投板。
