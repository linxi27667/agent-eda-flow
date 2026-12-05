# Helper 脚本接口与限制

脚本位于 `automation/scripts/`。它们使用 Node 内置 API，不依赖 NPM 包；当前已归档的执行基线为 Node.js 25.2.1、Bridge 1.1.56、Run API Gateway 1.0.6、EasyEDA Pro 4.1.78。新版本是否兼容需要重新验证。

## `official-call.mjs`

调用方式：

```powershell
node automation/scripts/official-call.mjs `
  --project '<current-project-uuid>' `
  --doc '<current-document-uuid>' `
  --url 'http://127.0.0.1:49620' `
  --window '<current-official-window-id>' `
  --code automation/scripts/get-native-source.js `
  --out 'evidence/<new-run>/native-source'
```

必填参数：`--project`、`--doc`、`--code`、`--out`。可选：`--url`（默认本机 49620）、`--window`（Bridge 仅连一个窗口时可省略）、`--data`（UTF-8 JSON 数据文件）。`--out` 是不含扩展名的输出前缀。

调用前会检查 Bridge 类型及连接、目标窗口，并在 API 执行前后核对工程和文档 UUID。它写出 `<out>.request.json` 和 `<out>.response.json`，且拒绝覆盖已存在的文件。HTTP 执行体的业务结果必须 `return`；响应外层 `success=true` 才表示传输层成功，还要检查内部业务结果。

**限制：** 不自动切页、不保存工程、不创建事务或回滚、不解决并发写入。调用超时可能仍在编辑器内执行；先读取现场后决定是否重试。

## 只读脚本

| 文件 | 输入 | 输出/用途 |
|---|---|---|
| `get-native-source.js` | 无 | 返回当前页原生源码；作为当次分析基线，不是持久快照 |
| `read-connections.js` | 无 | 读取器件 pin 几何、导线/连接和标签；必须再用实际网表确认 |
| `read-attributes.js` | 无 | 读取原理图属性，用于比较显示属性和库身份 |
| `check-native-drc.js` | 无 | 调用原生 DRC 检查；查看完整报告 |
| `show-native-drc.js` | 无 | 显示原生 DRC UI；它不是额外的独立验证引擎 |

## 写入脚本

### `replace-official-safe.js`

通过 `--data <json>` 输入如下结构：

```json
{
  "rows": [
    {
      "ref": "R1",
      "lcsc": "<verified supplier part number>",
      "device": "<verified library device uuid>",
      "library": "<verified library uuid>"
    }
  ]
}
```

脚本按位号要求唯一旧件、核对目标库 ID 与供应商编号，创建候选后比较所有 pin 的 pin 号和位置；必要时尝试四种旋转。只有 pin geometry 匹配和属性回读成功后才删除旧件。匹配失败时移除候选并保留旧件。`force` 可用于要求重新绑定身份，但不能替代目标身份核查。

**不适用：** 多部件同位号器件、符号引脚变化、封装焊盘映射变化、网表行为变化，以及候选器件位置无法通过旋转与旧件匹配的情况。

### `standardize-metadata.js`

使用相同的 `rows` 身份字段。要求现有器件封装名已经是 `C0603`，保持符号和封装、更新标准库元数据，并前后比较 pin 坐标。它不能代替一般器件更换，也不负责判定元件值、容差、耐压或电路适用性。

### `apply-native-source.js`

输入 JSON 由 fresh source 与明确记录差异组成：

```json
{
  "sourceBefore": "<fresh source string>",
  "sourceAfter": "<planned source string>",
  "changes": [
    { "id": "<record id>", "before": "<record before>", "after": "<record after>" }
  ]
}
```

脚本只在源记录基线未漂移时更新目标页源码；它使用本次已观察到的记录约定，保守比较内容并可能拒绝属性顺序或规范化差异。不是通用 `.epru` 解析器，也没有跨页事务保证。调用前必须从公开 API fresh 读取源并离线检查差异，调用后还要保存、重载、重新读取和核网表。

## 证据和版本清单

`archive-manifest.json` 为脚本计算 SHA-256，便于发现文件是否与已归档版本不一致。修改脚本后同步更新输入/输出说明和 manifest。不要把带真实工程 UUID、目标网表或原生 source 的请求/响应文件提交到通用仓库。
