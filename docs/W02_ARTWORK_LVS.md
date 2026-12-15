# W2 从 Gerber 和钻孔重建实铜

> 本页记录 W2 的历史范围。客户端实际导出格式、成对切入轮廓、平面意图和批次复核见 [W3](W03_NATIVE_VERIFICATION.md)。

给 `tapeout-signoff` 传入磁盘制造包时，程序按光绘顺序重建各层铜岛，扣除孔和槽，再用已确认的镀通孔孔壁建立跨层连接。设计端点只参与比对。没有可用几何后端或遇到未覆盖的指令时返回 `UNMEASURED / 2`，存在已证实错误时 `FAIL / 1` 优先。

## 运行与定位

在仓库根目录运行回归。`dev` 包含几何后端。只使用外部制造包功能可选 `uv sync --extra geometry`。

```powershell
uv sync --frozen --extra dev
$env:AGENT_EDA_OFFLINE = '1'
uv run --no-sync pytest tests/test_artwork_lvs.py tests/test_w01_evidence.py tests/test_verdict_propagation.py -v
```

下例约定工程在 `board`，待查包在 `fab`，独立对照包在 `control`。缺少对照时省去 `--reference-gerber`。MCP 工具 `eda_tapeout_signoff` 对应参数为 `reference_gerber` 和 `report_md_out`。

```powershell
uv run --extra geometry agent-eda tapeout-signoff --path ./board `
  --gerber ./fab/Gerber.zip --bom ./fab/BOM.csv --cpl ./fab/CPL.csv `
  --require-full-fab --lvs-only --reference-gerber ./control/Gerber.zip `
  --report-md ./out/signoff.md
```

- 阅读 `signoff.md` 的范围、缺项、结论，再按层、原文件、行号、图元和引脚找回实物位置。文件内图元编号从 1 开始，`offset` 是解码文本的字符偏移。一个冲突可能有多处原因，首个标记是优先复查点。
- `signoff.md.json` 保留 `artwork.layers` 的几何摘要、分量号和面积，`drill_contacts` 的孔壁接触层、`terminals` 的端点对应分量、误差预算和豁免记录。可用 `input_hashes.finished_copper` 复核设计端网络变更前后铜岛是否不变。文件字节变化另外记录在 `fab` 和 `files`。
- 对有位置的冲突，`signoff.copper-001.svg` 等图显示实际铜、设计焊盘包络、孔、清除轮廓和检查点。两幅图共用同一裁剪框、顶视方向和比例。右图来自单独输入，可能也有缺陷，只供比较。未提供或无法重建时只画左图。供应商特有指令或整层缺失只能回到原文件核对。
- `--lvs-only` 不运行完整设计审查。未传外部包的设计估算与 `--self-test` 的内存变异沿用原路径。任何离线结果都保留 `eligible_for_release=false`，与原生 DRC、实板验证分别登记。

## 判定与覆盖

| 环节 | 已覆盖 | 未测或限制 |
|---|---|---|
| `gerber_ir.py` | 正片、公制与英制、绝对前导零省略、圆和矩形、长圆闪光、直线、常见多象限圆弧、简单闭合区域、深色与清除 | 光圈宏、块、步进重复、负片、图形变换、单象限弧和复杂切入轮廓。非闭合区域报错 |
| `drill_ir.py` | 明确单位及小数或格式的 Excellon、圆孔、简单 G85 槽。通孔声明可来自 FileFunction 或已知 PTH_Through / NPTH 命名 | 镀层或跨度不明、盲埋孔、复合槽、层序声明矛盾。非镀孔仅扣材 |
| `copper_geometry.py` | 纳米网格、同极性连续合批、按顺序清除与补画、各层铜岛和镀孔壁非零长度接触 | 仅支持已核对的层命名。大板分块未实现，限制为每层 5 万个对象、解析预算 40 万顶点、几何输入预算 160 万坐标，超限返回未测 |
| `artwork_lvs.py` | 闪光轮廓与焊盘包络裁剪，缺少闪光时按包络查找区域铜，允许一焊盘对应多个分量。分别报告短路、断路、偏移与无铜 | 焊盘包络为轴对齐矩形。任意角度、异形焊盘及复杂孔需独立验证。`SOLID` 仅核对声明层是否有路径及所需过孔是否共用铜岛，未证明整个参考地面完整 |

区域的简单闭合轮廓合并为并集，孔洞依照清除、光圈和钻孔语义处理。后画的深色对象可以恢复先前清除的铜。参考 [Ucamco Gerber 2026.05，第 92、96、98、173 页](https://www.ucamco.com/files/downloads/file_en/554/gerber-layer-format-specification-revision-2026-05_en.pdf)。

每层用 [STRtree](https://shapely.readthedocs.io/en/stable/strtree.html) 筛候选，再比较实际相交面积或边界长度。根据输入坐标量化、弧线弦高和布尔网格计算内外边界。名义图和边界图必须在铜岛、孔壁连通组、端点关系上达成一致。弦高从 250 nm 收紧至 25 nm 后仍不一致时返回 `FAB_GRID_UNRESOLVED`。相切风险另标 `zero_width_contact`。细节见 [Shapely 精度收缩说明](https://shapely.readthedocs.io/en/stable/reference/shapely.set_precision.html)。

单脚网无需跨接其他端点，但仍检查有铜和异网短接。DNP 或同名标签不改变连通图。仅 Python `verify_tapeout_package(..., bridge_rules=...)` 接受有来源的完整端点与网络集合豁免。以下是手写夹具的测试例子，不能用作实际板的默认规则。

```python
bridge_rules = ({"source": "manual review #17", "pins": ["J1.1", "J1.2", "J2.1", "J2.2"],
                 "nets": ["GND", "SIG"]},)
```

## 对照与测量

[W0、W1 记录](W01_VERIFICATION.md)保留变更前的判定。最新预期见 `tests/test_w01_evidence.py`、`tests/test_artwork_lvs.py` 与 `tests/fixtures/w01/expected.json`。这里的 G 编号指制造文件对照，与内存 24 项变异基准分开。

| 文件样例 | W2 预期 |
|---|---|
| G01～G04 | 正常包通过。D01 和 G36/G37 铜桥均报顶层 R1.1 / R1.2 短接，移开铜桥后通过 |
| G05、G06 | G3 清除使 SIG_L4_BUS 断开，补画后通过 |
| G07～G09、G16 | 缺层、要求平面为空或只有闪光、假地路径均失败 |
| G10～G12 | 手写四层板两个独立分量。通孔换非镀孔后两网断开，恢复后通过 |
| G13～G15 | 重复铜层失败，宏未测，区域不闭合失败 |
| G17～G19 | 修改设计铺铜边界不改实铜摘要，几何漂移可检测，等价公英制线一致 |
| G20～G24 | 圆弧及 0.010 mm 间隙通过。重排、钻孔镜像去重保留结论，额外重复孔及 DNP 混入 CPL 失败 |

Windows、Python 3.12.15、Shapely 2.2.0 / GEOS 3.14.1。两个样板分进程，预先解析文件，预热一次后测 7 次 `verify_tapeout_package` 中位耗时，峰值为进程工作集，包含解释器和依赖。

| 夹具 | 图元 / 孔 / 分量 | 中位时间 | 工作集峰值 |
|---|---|---|---|
| 手写四层 | 17 / 2 / 2 | 36.24 ms | 53.25 MiB |
| 六层 G01 | 52 / 6 / 3 | 143.12 ms | 54.45 MiB |

在四层板外增加一对直径 0.6 mm 的圆形闪光，坐标步长 100 nm。相切、100 和 200 nm 缝隙返回未测，300、500、1000、10000 nm 可分辨。300 nm 只代表这组离散样例中的最小通过值，不代表生产工艺能力。尚未验证 Linux 性能和原生制造包。原生四层和六层盲测属于 W3。
