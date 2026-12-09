# `sch-07` 双分支零电气篡改四色精讲版原理图与同源知识库规范（`agent-eda sch-annotate`）

本手册将生产投板原理图（`.eprj3` / `.epro2`）一键升维为**两份同源、零矛盾、工程师拿来即懂的工程教学资产**：
1. **独立克隆的四色精讲分支（`*_annotated`）**：在不改动任何元件、导线、引脚连接或既有 `#000000` 黑色虚线模块框（`electrical_changes == 0` 强断言）的前提下，利用嘉立创 EDA 左下角 `(0, 0)` 原点特性将图幅无损扩容至 `A2 / A1`，在上方与右侧开辟 **L 型讲义走廊**，自动排版零碰撞的四色等高精讲卡片；
2. **同源 Obsidian 硬件逐颗器件精讲文档（`--obsidian-dir`）**：100% 依据实测引脚网表（`pin -> net`）与反向物理求解真值（`Vout / V_sense / fc / CL_eff / Gm_crit`），输出「整板电源树与 `100nF` A/B 分流前置课 + 按页逐颗精讲 + 首板上电测试判据」。

---

## 一、零猜参数确定性命令

```bash
# 从生产工程克隆生成 A2/A1 四色教学标注版 + 配套编号 Markdown 硬件精讲章节
uv run agent-eda sch-annotate \
  --path <PROD_EPRJ3_OR_EPRO2> \
  --out-dir <WORK_DIR>/annotated_project \
  --obsidian-dir <WORK_DIR>/hardware_guide
```

---

## 二、八条核心防呆红线（已固化进 `sch_engine.py`）

1. **生产主分支物理隔离锁（`SECURITY LOCK`）**：严禁将教学卡片写进量产投板主分支！当 `--out-dir == --path` 时引擎直接抛 `ValueError` 熔断阻断。
2. **100% 以实测网表（`pin -> net`）与物理反算为唯一真值**：严禁凭印象瞎猜电路接法；所有卡片参数直接取自 `extract_enet_from_project` 与 `solve_schematic_physics`。
3. **落盘后电气零篡改强断言（`electrical_changes == 0`）**：写入前后对全工程 `(Designator, sorted(pin -> net))` 做集合恒等校验，任何 1 根引脚网络差异立即抛异常。
4. **左下 `(0, 0)` 原点无损扩 `A2 / A1` 画幅**：仅放大 `Sheet` 的 `Width / Height / Size / Page Size`，原电路区 `[0..orig_w, 0..orig_h]` 坐标纹丝不动；同步隐藏 `Drawed / Reviewed / Part Number` 杂散属性并重锁 `@Page No = "1".."N"`。
5. **四色实线教学卡（`SOLID`）区分内部黑色虚线模块框（`SHORT_DASH`）**：
   - `#003388` 深藏青：顶部走廊整页总览横幅；
   - `#0055AA` 宝石蓝：右侧走廊逐颗核心器件与引脚网表连接卡；
   - `#1B6E32` 森林绿：闭环物理验算（稳压分压/晶振 $g_{m,\text{crit}}$/滤波截止频率）专卡；
   - `#880044` 胭脂红：烧板/自激高频踩坑警示与首板限流上电示波器测量判据；
   - 全图与全章节**零装饰性 Emoji**，全部 `TEXT` 强制锁死 `align = "LEFT_TOP"`。
6. **中英数公式不截断换行与同行等高拉齐**：`wrap_line` 保护 `TPS54360`、`100kΩ±1%`、`27.12MHz` 等型号算式不被劈断且标点不落行首，`equalize_card_row` 自动拉齐同行多列卡片底边。
7. **`100nF` 电容 A/B 两类分流讲解**：
   - **B 类（常规芯片电源脚高频去耦 `100nF`）**：在首章讲透一次低 ESL 电荷水囊物理机制，各页横幅仅 1 行汇总位号，拒绝水字数；
   - **A 类（特殊拓扑功能 `100nF`）**：Buck `BOOT-SW` 自举电容、电荷泵飞跨电容、SAR ADC 采样门前电荷桶、RC 硬件复位延时消抖电容、`VMID` 接收偏置电容必须单独点名讲透物理机制与漏贴后果。
8. **写入前内存数学级零碰撞门禁（`verify_zero_card_collisions`）**：校验全部新卡片与原电路元件、黑虚线框、扩容后图纸四边及右下角新标题栏 `(exp_w - 730, 0, exp_w, 210)` 100% 零重叠后才落盘，并保持 100% 通过官方 `easyeda-eprj3 validate` Schema 校验。
