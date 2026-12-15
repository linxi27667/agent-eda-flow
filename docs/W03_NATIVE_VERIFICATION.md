# W3 原生导出、参考面和放行复核

`client-verify --capture-batch` 在新目录复制工程，重建铺铜、保存、重新打开并采集两份原生 DRC、网表、截图和制造文件。`tapeout-signoff --native-batch` 重算文件摘要并核对同一版设计。默认 `PASS` 仅表示请求的检查通过。只有显式 `--release-check` 才会检查送交人工放行的条件。

## 重跑公开样板

在仓库根目录用 PowerShell 执行。运行中的嘉立创专业版客户端需要支持仓内官方无界面 CLI。使用新的临时目录，逐板执行。脚本不调用客户端自动布局、自动布线或工作区发布功能。

```powershell
uv sync --frozen --extra dev
$run = Join-Path $env:TEMP ("eda-coupons-" + [guid]::NewGuid().ToString("N"))
foreach ($layers in 6,4) {
    $dir = Join-Path $run "coupon-$layers"
    $batch = Join-Path $dir "native"
    uv run --no-sync python scripts/build_fab_coupon.py $dir --layers $layers
    if ($LASTEXITCODE) { throw "样板创建失败" }
    uv run --no-sync agent-eda client-verify --path "$dir/board" --revision A `
        --plane-plan "$dir/planes.json" --capture-batch $batch --json
    if ($LASTEXITCODE) { throw "检查本批 client.json 和保存重载结果" }
    $inputs = @("--path", "$batch/board", "--native-batch", "$batch/batch.json",
        "--revision", "A", "--plane-plan", "$dir/planes.json",
        "--gerber", "$batch/fab/Gerber.zip", "--bom", "$batch/fab/BOM.csv",
        "--cpl", "$batch/fab/CPL.csv", "--require-full-fab")
    uv run --no-sync agent-eda tapeout-signoff @inputs --report-md "$dir/checked.md" --compact
    if ($LASTEXITCODE) { throw "检查原生批次、工程和实铜" }
    uv run --no-sync python scripts/exercise_native_coupon.py $batch "$dir/experiments"
    if ($LASTEXITCODE) { throw "正反对照不符，检查 matrix.json" }
    uv run --no-sync agent-eda tapeout-signoff @inputs --release-check --report-md "$dir/review.md" --compact
    Write-Output "放行复核退出码 $LASTEXITCODE"
}
```

独立复核可在另一个装有 Gerbonara、PyMuPDF 和 Pillow 的环境运行 `python scripts/check_coupon_artwork.py $batch "$dir/independent"`。脚本从原生飞针测试文件定位 6 个焊盘，从钻孔文件扣除孔径，另行渲染光绘，在每毫米 32 像素的二值图上做连通抽查。仅适配上述两块样板。归档文件和图像留在外部目录。

MCP 工具 `eda_client_verify` 对应 `capture_batch / revision / plane_plan`。`eda_tapeout_signoff` 对应 `native_batch / revision / plane_plan / release_check` 及既有 `project_path / gerber_path / bom_path / cpl_path / report_md_out`，传保存后的 `native/board`。

## 证据怎么核对

- `native_batch.py` 先要求原生保存成功，再初始化原理图索引。客户端首次打开会回写文档索引及容器结束符，故以初始化完成后的文件作为读回基线。正式复核前后所有跟踪工程文件必须逐字节一致。原始输入目录另做前后摘要核对。当前支持一个工程目录、一个默认装配变体、可保存的铺铜区域、CSV 格式 BOM 和 CPL。
- `client.json` 保留原生原始结果及每个文件的基线摘要。`batch.json` 记录批次、起止时间、工程与网表身份、客户端版本、版次、平面计划和各交付文件的 SHA-256。校验时重新读取原生 DRC 与端点集合，核对实际送检的 ZIP、BOM、CPL，不能混用旧版、其他变体或其他批次。清单只能证明本地证据相符，无法抵御整套证据被伪造。独立保管原批次清单摘要。
- `plane_verification.py` 读取 `agent-eda-flow/planes/v1`。见生成的 `planes.json`。每个平面声明依据、层号、网络、至少两个镀孔锚点、允许开窗多边形与关键线段。所有坐标单位均为 mm，沿用制造顶视坐标。要求锚点实际接触同层同一铜岛，线段落在指定信号铜上。扣除许可开窗后再核对回流覆盖。开窗不能豁免铜岛分裂，不能把整条路径排除。未声明时记录 `not_declared`，不据板面积推断平面合格。
- `artwork.plane_verification` 返回各锚点铜岛、接触孔、信号过孔至同面回流孔距离、端点未命中的分量及 `signoff_engine` 对跨缝、伴随孔、过孔墙告警位置的实铜对照。锐角和沿边中点法线抽样的窄处仅供复核。抽样宽度并非全局最小线宽，超出 6000 顶点的单岛标出未采样。没有板厂工艺阈值时不据此拦截。
- `--release-check` 强制核对全套制造文件。缺项或缺独立审批时返回 `UNMEASURED / 2`。已确认错误优先返回 `FAIL / 1`。若组织采用独立审批，受控运行环境可提供已批准的 `AGENT_EDA_APPROVED_REVIEW_SHA256`。它必须与本次输入、版次、规则、依赖及结论的摘要匹配。项目文件、CLI 与 MCP 均不接受自报审批字段。不得从待审结果自动复制摘要作为批准。未建可信审批流程时始终保留未测。即使符合送审条件也没有下单权限。

## 2026 年 12 月 15 日实测边界

Windows，嘉立创专业版 4.1.128。两块均为独立临时工程，各 2 个电阻、1 个电容、3 个网络、6 个镀通孔。六层用于调试，四层为预先固定坐标和期望的留出样板，两者复用三器件原理图。均为客户端真实导出，未验证实物性能。

| 项目 | 四层 | 六层 |
|---|---|---|
| 层用途 | L2 地、L3 电源、L4 信号 | L2/L5 地、L3 电源线、L4 信号 |
| 原生 DRC | 原理图 0 错误、1 条 ATTRMATCHCODE 警告，PCB 0 违规 | 同左 |
| 原生导出与回读 | 2/2 处铺铜、6/6 引脚、3 个实铜分量 | 同左 |
| 指定信号的参考面 | 0.6858 mm 检查段，缺口 0 mm | 同左 |
| 严格复核与送审 | 检查通过，审批未测 | 同左 |

两个批次的正常、移开、补画对照均通过。每板另有走线铜桥、矩形铜桥、内层或底层断线、缺层、空层、参考面局部缺口、参考面分裂 7 个预期失败。每个实验单独生成 ZIP 和报告。变异包未继承原生 DRC 身份。两次独立栅格抽查各通过 9 项，Gerbonara 对头部结束后的 `G90` 发出语法警告，实测读取 6 孔。

已验证客户端 `;TYPE=PLATED` 和 `;Layer: PTH_Through[_Via]`，单有镀层声明不推断贯穿。支持本次原生区域的成对反向折返、单一外环和反向简单孔环。相交、歧义、任意自交修复及 [W2](W02_ARTWORK_LVS.md) 列出的其他未覆盖情形仍保留未测。大型工业板、非默认装配变体、盲埋孔和其他客户端版本须另验。
