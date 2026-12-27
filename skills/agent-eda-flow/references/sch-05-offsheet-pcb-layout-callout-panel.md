# 原理图右侧图框外虚线框 PCB 布局建议面板规范与代码模板

> 返回总入口：[AgentEDA-Flow Skill 总纲](../SKILL.md) ｜ 上一篇：[sch-04 LCSC 器件标准化](sch-04-lcsc-standardization-and-pin-verification.md) ｜ 下一篇：[sch-06 原理图与同步 13 大避坑实录](sch-06-easyeda-schematic-and-sync-pitfalls.md)
>
> **2026-12-27 自主画板边界**：右侧图框外面板仅学习其位置、红黑层次与位号绑定写法，**严禁把旧板（如四层 `JLC04161H-7628`）的叠层、层号或无关电路参数原样迁用到 2L/6L/12L 新板**；坐标 `x0 = sheet_w + 60` 须按当前图幅实测值计算（离线 `carbon-a4` `1170×825` 时为 `1230`，在线 `1655×1170` 时为 `1715`）。

在完成原理图绘制与器件标准化后，为了防止后续画 PCB（或交由其他工程师/AI Agent 布局布线）时遗漏热回路、阻抗控制、防雷挖空、TVS 穿焊盘顺序或散热焊盘电气属性，推荐标准做法：**保持原原理图 A4 / A3 图框尺寸不变，直接在每张原理图右手边的图框外空白画布区（`x > sheet_w`）绘制完整的「黑色虚线框 PCB 布局与走线建议面板」，并将关键红线用 `#D60000` 鲜红加粗文字标注！**

---

## 一、为什么放在「原理图右手边图框外（`x > sheet_w`）」？

1. **不占图框内空间、不改打印幅面**：原原理图仍维持标准 `A4 (1655 × 1170)` 或 `A3 (2338 × 1652)` 图框，导出打印 PDF 生产图纸时版面干净纯粹，无需把生产分支强行改成超大号图纸。
2. **零电气影响（`0 DRC`）**：面板仅由纯图形矩形（`sch_PrimitiveRectangle`）与纯文本（`sch_PrimitiveText`）构成，不含任何电气引脚或导线，对 `Update/Convert Schematic to PCB`、BOM 导出、网表及原生 `sch drc` **零干扰**。
3. **打开画布即见、位号级精准指导**：画四层板时在嘉立创 EDA 中双屏对照原理图，往右一滑就能看到精确到本页具体位号（如 `C121`、`D37`、`U2 Pin4`、`CN21`、`C40..C44`）的布局布线死律，彻底消灭“原理图设计与 PCB 落地脱节”。

---

## 二、几何坐标、线型与红黑双色视觉规范

| 规范项 | 强制标准参数 | 说明与避坑 |
| :--- | :--- | :--- |
| **水平起始坐标 `x0`** | **`sheet_w + 60`**<br>（离线 `carbon-a4` `1170×825` 取 **`1230`**；在线旧版 `1655×1170` 取 `1715`、`2338×1652` 取 `2400`） | 距离原原理图右侧外图框留出 `60` 单位清爽呼吸间距，严禁压到图框边线（强制校验 `x >= sheet_w + 35`），一律按实测 `sheet_w` 动态计算 |
| **顶部对齐坐标 `y_top`** | **`sheet_h`**<br>（离线 `carbon-a4` 取 **`825`**；在线旧版取 `1170` / `1652`） | 面板顶边与左侧原理图外图框顶边严格水平齐平，整体高度随当前 `sheet_h` 自适应，左右并排浑然一体 |
| **外框样式** | **`#000000` 黑色虚线框**<br>（`lineType = 1`, `lineWidth = 1.5`, `fillColor = "none"`） | 顶部放 1 个通栏总纲虚线框（宽 `1240` / `1280`），下方排 2 列同行等高模块虚线框（列宽 `610` / `630`，列间距 `20`，行间距 `15`） |
| **重点警示文字（`RED`）** | **`#D60000` 鲜红加粗**<br>（`fontSize = 9.8～10.2`, `bold = True`） | **凡涉及炸板、短路、EMC 必挂、阻抗失配、安规挖空的硬性指标，一律以 `• [重点·xxx]` 开头并用 `#D60000` 红色加粗醒目标出！** |
| **常规细则文字（`P`）** | **`#222222` 炭黑常规**<br>（`fontSize = 9.8～10.0`, `bold = False`） | 常规元件跟摆、走线顺路建议用炭黑正文，与红色重点形成强烈视觉反差（切忌全文涂红反而失去重点）；全程**零装饰 Emoji** |

---

## 三、每类电路页右侧「完整布局建议」必写硬核要素清单

编写每页右侧布局建议时，**严禁写空泛套话，必须 100% 绑定本页真实位号（Designator）与具体数值（mm / mil / Ω）**：

1. **开关电源与 LDO 页（如 `TPS54360` + `ME6217/TLV1117` + `MIC29302`）**：
   - **[重点标红]** 板边入口功率单向直线流（`CN1 -> F1 -> 压敏 -> TVS(穿焊盘零分叉！) -> 防反二极管`）；
   - **[重点标红]** Buck 第一优先级最小高频斩波热回路（`1206` 高压输入瓷片紧贴 `VIN` 与续流肖特基阳极同面抱团 `<12mm`），`SW` 动点铜皮面积最小化且正下方顶层禁走敏感线，`FB` 从输出电容后端包地远端采样；
   - **[重点标红]** 散热焊盘生死区分（如 **`AMS1117 / TLV1117 SOT-223 Pin 4 大翼是 `VOUT` 绝不可打 `GND` 过孔`** vs **`MIC29302 TO-263-5 Pin 6 / Buck EP 是 `GND` 必打散热过孔阵列`**）；
   - **[重点标红]** 二氧化锰钽电容紧贴输出稳环路，且丝印醒目印 `+`（色带横杠为正极，防贴反起火）。
2. **MCU 主控、晶振、ADC 采样与 RS485/CAN 总线页**：
   - **[重点标红]** LQFP 四周 `N` 颗 `100nF` 一对一紧贴每个 `VDD` 引脚根部（先过电容再进脚，且两侧留 `25~30 mil` 打孔净空），`VCAP_1/2 (2.2uF)` 贴死原引脚（严禁左右互换），`VDDA` 磁珠模拟区净空；
   - **[重点标红]** 无源晶振（如 `X3 8MHz`）与 MCU 同面 `≤5～7mm`，`L1` 设 `no-pours`，**`L2_GND` 必须 100% 保持完整实心参考地（严禁挖穿！）**，外围打 `GND` 包地过孔守护环；
   - **[重点标红]** `RS485 / CAN` 从端子进板严格按 `端子 -> TVS(穿焊盘零残桩！) -> 退耦/终端匹配 -> 收发器` 一条龙排列，差分对控 **`100~120Ω` 差分阻抗**。
3. **光耦隔离输入与高边电磁阀/继电器输出页**：
   - **[重点标红]** 光耦一字排成表层分界墙（共地光耦下方 **`L2_GND` 严禁割槽**！仅在 `L1` 表层严格分开湿端 `24V` 与干端 `3.3V` 走线）；`1206` 限流电阻留 `≥2.5mm` 散热间距；
   - **[重点标红]** 高边 PMOS 电磁阀输出通道线宽 `≥1.0~1.5mm`，`100V` 续流肖特基与双向 TVS 紧贴输出端子就近泄放断电负反峰；继电器 `220VAC` 强电常开触点四周全四层铜皮挖空退避 `≥2.54~3.0mm` 并加铣 `1.2~1.6mm` `pcb slot` 防爬电物理隔离槽。
4. **4G/GNSS 射频、SIM 卡与 USB-C 页**：
   - **[重点标红]** 模组靠安静板边使天线脚朝外，射频线控 **`50Ω` 共面波导微带阻抗**（如嘉立创 `JLC04161H-7628` 叠层锁定 **`13.5 mil`** 线宽、全程 `L1` 零过孔、`L2` 完整地、两侧双排包地过孔、$\pi$ 型匹配并联 `DNP` 焊盘切向骑线零残桩摆放，主天线与卫星座间距 `≥15mm`）；
   - **[重点标红]** `VBAT` 大宽铜（`≥2.5mm`）按 `TVS -> 100uF大储能 -> 100nF -> 33pF -> 10pF -> VBAT脚` 由远及近贴脚并打多颗并联电源孔；`SIM` 座远离天线 `≥20mm` 且先穿 ESD 阵列焊盘；`USB` 控 **`90Ω` 差分阻抗** 直穿 `USBLC6-2SC6`。
5. **以太网 PHY（`LAN8720A`）与 NFC 读卡器（`PN532`）页**：
   - **[重点标红]** 带网变 RJ45（`HR911105A`）次级高压侧及铁壳区域 **四层板 `L1～L4` 所有 `GND/PWR` 铜皮 100% 挖空退避 `≥2.0mm`**，仅靠 `1MΩ // 1nF(2kV)` 跨沟单点接回板地；MDI 控 `100Ω` 差分，`4×49.9Ω` 紧贴 PHY，`50MHz` 晶振出口 `<3mm` 处分叉两颗 `33Ω` 源端匹配；
   - **[重点标红]** `PN532` `TX1/TX2` 双路 `560nH + C0G` 匹配网同在 `L1` `0` 过孔沿中轴线 **1:1 几何镜像对称**，两颗绕线电感间距 `≥4mm` 或正交防互感，底部 `EP` 焊盘打散热地过孔。

---

## 四、幂等安全写入模板（`write_offsheet_layout_guide`）

向现有原理图右侧追加或更新布局建议面板时，**必须先记录图框内原有 `rects / texts` 白名单，且清理旧面板时叠加 `x >= sheet_w + 20` 坐标双重门禁**，确保图框内电路与分区框 100% 零触碰：

```python
import json


def write_offsheet_layout_guide(run_cli, doc: str, sheet_w: int, sheet_h: int, keep_rids: list, keep_tids: list, rects: list, texts: list):
    # 1. 仅清理图框右侧外部 (x >= sheet_w + 20) 且不在白名单中的旧布局建议框与文字
    js_clean = f"""
    const keepR = new Set({json.dumps(keep_rids)});
    const keepT = new Set({json.dumps(keep_tids)});
    const minOffX = {sheet_w + 20};
    for (const r of (await eda.sch_PrimitiveRectangle.getAll()) || []) {{
      const id = r.getState_PrimitiveId();
      if (!keepR.has(id) && Number(r.getState_TopLeftX() || 0) >= minOffX) await eda.sch_PrimitiveRectangle.delete(id);
    }}
    for (const t of (await eda.sch_PrimitiveText.getAll()) || []) {{
      const id = t.getState_PrimitiveId();
      if (!keepT.has(id) && Number(t.getState_X() || 0) >= minOffX) await eda.sch_PrimitiveText.delete(id);
    }}
    return true;
    """
    run_cli(["debug", "exec", "--code", js_clean], doc=doc)

    # 2. 创建 #000000 黑色虚线框 (lineType = 1)
    js_rects = f"""
    for (const r of {json.dumps(rects, ensure_ascii=False)}) {{
      await eda.sch_PrimitiveRectangle.create(r.topLeftX, r.topLeftY, r.w, r.h, 0, 0, "#000000", "none", 1.5, 1);
    }}
    return {len(rects)};
    """
    run_cli(["debug", "exec", "--code", js_rects], doc=doc)

    # 3. 分块写入文字（重点条目 color="#D60000", bold=true；常规条目 color="#222222", bold=false）
    for i in range(0, len(texts), 30):
        chunk = texts[i:i + 30]
        js_txts = f"""
        for (const t of {json.dumps(chunk, ensure_ascii=False)}) {{
          await eda.sch_PrimitiveText.create(Number(t.x), Number(t.y), String(t.text), 0, String(t.color), undefined, Number(t.sz), Boolean(t.bold), false, false, 1);
        }}
        return {len(chunk)};
        """
        run_cli(["debug", "exec", "--code", js_txts], doc=doc)
```
