# 环境防掉线与嘉立创 EDA V4 批量 SDK 模板（含黑虚线防溢出框与标准四脚晶振）

> 返回总入口：[AgentEDA-Flow Skill 总纲](../SKILL.md) ｜ 上一篇：[sch-00 从零设计标准外围电路](sch-00-peripheral-design-and-schematic-sop.md) ｜ 下一篇：[sch-02 版式规范与零重叠几何](sch-02-bento-layout-style-and-zero-overlap.md)

本文档提供嘉立创 EDA 专业版（EasyEDA Pro V4）原理图自动化的底层连接保活、工作目录隔离、单页批量绘制、**标准 4 脚无源晶振绘制函数（`wire_4pin_crystal`）**以及**`#000000` 黑色虚线满铺大格零溢出分区框（`apply_black_dashed_bento_frames`）**完整代码模板。（纯离线 `.eprj3` 几何辅助函数已内置于 `src/agent_eda_flow/sch_kit.py`）。

---

## 一、双通道执行模式与浏览器保活预检

1. **模式 A（推荐 · 100% 离线 `.eprj3` 自主显式绘改）**：
   - 统一按 [自主绘改指南](../../../docs/AGENT_DRAWING.md) 使用 `python -m agent_eda_flow.cli draw-sch --design <design.json> --geometry` 实测脚尖，再经 `draw-sch --design <design.json> --out <NEW_DIR>` 显式生成独立 `.eprj3` 原理图副本并重开复核，零 WebSocket 超时（历史 `blocks export-eprj3` / `eprj3 build` 仅保留兼容）。
2. **模式 B（受授权旧版在线/桌面画布实时操控 `easyeda` 连接器）**：
   - 仅当用户明确授权操作实时在线画布时使用；嘉立创 EDA Web / 桌面版通过扩展连接器与本机后台 `easyeda daemon`（默认端口 `60832`，离线 `.eprj3` 流程无此端口依赖）维持长连接。当窗口最小化或切到后台标签页时，`easyeda health` 可能出现 `windows: []` 或导出图片超时。
   - **启动预检**：
     ```bash
     # 1. 在独立工作目录初始化任务（切勿在文档库/代码仓根目录直接跑缓存产物）
     uv run agent-eda init --board <board_slug>

     # 2. 启动或检查 easyeda 守护进程与当前挂载窗口
     easyeda daemon start
     easyeda health
     ```
   - **导出高清 PNG 前的前台渲染要求**：`sch list`、`sch drc`、`sch check`、`debug exec` 在标签页处于后台时均可正常读写；但 **`easyeda sch export-image` 依赖浏览器 `requestAnimationFrame` 与 Canvas 光栅化**，导出图片前务必先把目标页面打开并激活到前台可见状态（`visibilityState === "visible"`）。

---

## 二、执行环境四大硬红线

1. **工作目录隔离**：`easyeda` CLI 运行时会在当前工作目录生成 `.easyeda/artifacts/` 缓存快照。所有脚本与 CLI 命令必须在独立任务目录（`<WORK_DIR>/<YYYYMMDD-board>/`）下执行。
2. **全程绑定 `--window`（或 `--project`）与 `--doc`**：不要把 `windowId` 写死在脚本顶部（重连后 `windowId` 会变），统一在重试循环内动态刷新 `windowId` 并校验 `--doc <SHEET_UUID>`，杜绝改错图纸。
3. **单写者串行化（Single-Writer Serialization）**：同一个嘉立创工程窗口同一时刻只允许**一个进程/子智能体**执行写操作（放置、连线、删改、保存）。
4. **PowerShell 禁用 `$pid` 变量名**：`$PID` 是 PowerShell 只读内置进程号变量，在 PowerShell 脚本中一律改用 `$primId` 或统一使用 Python 脚本。

---

## 三、跨页连接符（`>>-` Off-Page-Connector）精确 SDK 配方

工程版式规范明确要求：**所有模块间与跨页信号引脚一律使用 `>>-` 形状的「跨页连接标识（Off-Page-Connector）」（输入 / 输出 / 双向），严禁使用五边形框 `NetPort`（`netports == 0`），严禁在导线上直接贴蓝色网络名（`named_wires == 0`）！**

### 1. 系统库固定 UUID

嘉立创系统基础库 `SYS_LIB = "0819f05c4eef4c71ace90d822a990e87"` 中三个跨页连接符器件 UUID：

| 方向枚举 | 中文含义 | 系统库器件 UUID | 默认（`rot=0`）焊点位置 |
| :--- | :--- | :--- | :--- |
| `IN` | 输入（`>>-`） | `bed46b7cdddf4defa46951916dc9c79a` | 焊点在**右侧** `(x, y)`，文字在左侧，箭头向右指入焊点 |
| `OUT` | 输出（`->>`） | `22970181b9784aec90f48431d44fe574` | 焊点在**左侧** `(x, y)`，文字在右侧，箭头向右指出 |
| `BI` | 双向（`<->`） | `70a6d6e07799410ea05c3fa9610272d9` | 焊点在**左侧** `(x, y)`，文字在右侧，双向箭头 |

### 2. 左右放置侧别与旋转角真值表（已内置于 `agent_eda_flow.sch_kit.get_opc_spec`，禁止手猜角度！）

| 导线端点侧别 `side` | 信号方向 `dir` | 唯一正确 `rotation` | 物理效果核验 |
| :---: | :---: | :---: | :--- |
| `LEFT`（接导线左端） | `IN` | **`0`** | 焊点在 `(x, y)` 接右方导线，`NET >>-` 文字在左，箭头向右送入芯片 |
| `LEFT`（接导线左端） | `OUT` | **`180`** | 焊点在 `(x, y)` 接右方导线，`<<- NET` 文字在左，箭头向左送出芯片 |
| `LEFT`（接导线左端） | `BI` | **`180`** | 焊点在 `(x, y)` 接右方导线，`<>- NET` 文字在左 |
| `RIGHT`（接导线右端） | `IN` | **`180`** | 焊点在 `(x, y)` 接左方导线，`-<< NET` 文字在右，箭头向左送入芯片 |
| `RIGHT`（接导线右端） | `OUT` | **`0`** | 焊点在 `(x, y)` 接左方导线，`->> NET` 文字在右，箭头向右送出芯片 |
| `RIGHT`（接导线右端） | `BI` | **`0`** | 焊点在 `(x, y)` 接左方导线，`-<> NET` 文字在右 |

> **信号方向判定准则**：永远以**当前这颗芯片/当前这小块子电路**为视角！例如 `MCU_UART3_TX`：在主控页 `STM32` 引脚旁是 MCU 发出的信号，用 `OUT`；在 4G 电平转换子电路输入端，是从外部进来的信号，用 `IN`！开漏双向线（`SDA`、`MDIO`、`SWDIO`、`NRST`）统一用 `BI`。

---

## 四、V4 核心绘制模板：批量连线、标准四脚晶振与 `#000000` 黑虚线防溢出分区框

以下 Python 模板经过 450+ 器件多页大板量产验证，可直接在 `<WORK_DIR>/scripts/` 中调用：

```python
import json
import os
import shutil
import subprocess
from pathlib import Path

WORK_DIR = Path(os.environ.get("EDA_WORK_DIR", "./work/board_task")).resolve()
CLI = os.environ.get("EASYEDA_CLI") or shutil.which("easyeda") or "easyeda"
PROJ = os.environ.get("EASYEDA_PROJECT_UUID", "<PROJECT_UUID>")
SYS_LIB = "0819f05c4eef4c71ace90d822a990e87"
_CACHED_WIN_ID = None


def snap5(v: float) -> int:
    return int(round(float(v) / 5.0) * 5)


def get_best_window_id(force_refresh=False):
    global _CACHED_WIN_ID
    if _CACHED_WIN_ID and not force_refresh:
        return _CACHED_WIN_ID
    p = subprocess.run([CLI, "health"], cwd=str(WORK_DIR), capture_output=True, text=True, encoding="utf-8")
    idx = (p.stdout or "").find("{")
    if idx >= 0:
        obj, _ = json.JSONDecoder().raw_decode(p.stdout[idx:])
        wins = [
            w for w in (obj.get("found", {}).get("raw", {}).get("windows") or [])
            if (w.get("context") or {}).get("projectUuid") == PROJ
        ]
        wh = obj.get("found", {}).get("raw", {}).get("writeHealth") or {}
        if wins:
            wins.sort(key=lambda w: (
                0 if (w.get("context") or {}).get("pageVisibility") == "visible" else 1,
                (wh.get(w.get("windowId")) or {}).get("failures", 0),
            ))
            _CACHED_WIN_ID = wins[0]["windowId"]
            return _CACHED_WIN_ID
    return None


def run_cli(args, doc=None, retries=3, check=True):
    for attempt in range(retries + 1):
        cmd = [CLI] + list(args)
        win_id = get_best_window_id(force_refresh=(attempt > 0))
        if "--project" not in cmd and "--window" not in cmd:
            cmd += (["--window", win_id] if win_id else ["--project", PROJ])
        if doc and "--doc" not in cmd:
            cmd += ["--doc", doc]
        p = subprocess.run(cmd, cwd=str(WORK_DIR), capture_output=True, text=True, encoding="utf-8")
        combined = (p.stdout or "") + "\n" + (p.stderr or "")
        if p.returncode == 0 and '"ok": false' not in (p.stdout or "").lower():
            return json.loads(p.stdout) if (p.stdout or "").strip().startswith("{") else p.stdout
        if attempt < retries and any(
            k in combined.lower()
            for k in (
                "timed out", "deadline exceeded", "dispatch_failed", "did not respond",
                "no_connector", "no connected window", "not connected", "disconnected", "degraded", "--doc guard",
            )
        ):
            new_win = get_best_window_id(force_refresh=True)
            if doc:
                open_cmd = [CLI, "call", "schematic.page.open", "--payload", json.dumps({"schematicPageUuid": doc})]
                open_cmd += (["--window", new_win] if new_win else ["--project", PROJ])
                subprocess.run(open_cmd, cwd=str(WORK_DIR), capture_output=True, text=True, encoding="utf-8")
            continue
        if not check:
            return p.stdout
        raise RuntimeError(f"CLI failed: {args}\n{p.stdout[:600]}\n{p.stderr[:400]}")


def batch_netflags(doc, flags):
    """
    flags 支持 4 元组 (kind, net, x, y) 或 5 元组 (kind, net, x, y, rotation)：
    - 常规 PWR / GND 默认 rotation = 0（PWR 朝上、GND 朝下）；
    - 4 脚贴片晶振上排外壳接地脚专用朝上倒置 GND 传 rotation = 180！
    """
    dedup, seen = [], set()
    for item in flags:
        kind, net, x, y = item[:4]
        rot = int(item[4]) if len(item) >= 5 else 0
        norm_kind = "ground" if kind.upper() in ("GND", "GROUND") else "power"
        key = (norm_kind, net, snap5(x), snap5(y), rot)
        if key not in seen:
            seen.add(key)
            dedup.append(key)
    for norm_kind, net, x, y, rot in dedup:
        payload = json.dumps({"kind": norm_kind, "net": net, "x": x, "y": y, "rotation": rot})
        run_cli(["call", "schematic.netflag.create", "--payload", payload], doc=doc)


def wire_4pin_crystal(
    doc,
    xtal_info: dict,
    cap_left_info: dict,
    cap_right_info: dict,
    left_sig: tuple,
    right_sig: tuple,
    xtal_pin_nums: tuple = ("3", "1"),
    gnd_pin_nums: tuple = ("2", "4"),
    wires: list = None,
    opcs: list = None,
    flags: list = None,
    nudge_list: list = None,
):
    """
    4 脚贴片无源晶振标准画法（兼容 8MHz [3/1谐振, 2/4地] 与 27.12MHz [1/3谐振, 4/2地]）：
    1. 晶振本体 rot=0 居中 (cx, cy)，两颗负载电容竖直 rot=270 置于左右两侧 (cx - 60, y_xtal_l - 35) 与 (cx + 60, y_xtal_r - 35)；
    2. 两个谐振脚直接水平向左/右平拉至 (cx ± 95) 挂 >>- 跨页连接符，左右负载电容上脚垂直 T 接谐振线（打红点），下脚各自垂直向下接独立 GND(rot=0)；
    3. 两个外壳地脚对角反对称就近独立接地：
       - 位于下排的外壳地脚向外平拉 15u（严格处于负载电容内侧 cx ± 45，绝不交叉！）后垂直向下 15u 接朝下 GND(rot=0)；
       - 位于上排的外壳地脚向外平拉 15u 后垂直向上 20u 接倒置朝上 GND(rot=180，GND 文字位于三横线正上方)！
    left_sig:  ("IN"|"OUT"|"BI", "MCU_HSE_OUT")
    right_sig: ("IN"|"OUT"|"BI", "MCU_HSE_IN")
    """
    cx, cy = snap5(xtal_info["x"]), snap5(xtal_info["y"])
    pins = xtal_info["pins"]
    p_xl = pins[str(xtal_pin_nums[0])] if pins[str(xtal_pin_nums[0])]["x"] < cx else pins[str(xtal_pin_nums[1])]
    p_xr = pins[str(xtal_pin_nums[1])] if pins[str(xtal_pin_nums[0])]["x"] < cx else pins[str(xtal_pin_nums[0])]

    cap_lx, cap_rx = cx - 60, cx + 60
    cap_ly, cap_ry = snap5(p_xl["y"] - 35), snap5(p_xr["y"] - 35)

    # 先把左右两颗负载电容精准移到对称标准位 (rot=270) 并重测引脚
    js_mv = f"""
    for (const [pid, x, y, rot] of {json.dumps([
        (cap_left_info["id"], cap_lx, cap_ly, 270),
        (cap_right_info["id"], cap_rx, cap_ry, 270),
    ])}) {{
      const c = await eda.sch_PrimitiveComponent.get(pid);
      c.setState_X(x); c.setState_Y(y); c.setState_Rotation(rot);
      await c.done();
    }}
    return true;
    """
    run_cli(["debug", "exec", "--code", js_mv], doc=doc)

    lst = run_cli(["sch", "list", "--include-pins"], doc=doc)["result"]["components"]
    by_des = {c.get("designator"): c for c in lst if c.get("componentType") == "part"}
    cl_pins = sorted(by_des[cap_left_info["des"]]["pins"], key=lambda p: -p["y"])
    cr_pins = sorted(by_des[cap_right_info["des"]]["pins"], key=lambda p: -p["y"])
    cl_top, cl_bot = cl_pins[0], cl_pins[-1]
    cr_top, cr_bot = cr_pins[0], cr_pins[-1]

    # 1. 左谐振脚 + 左负载电容 + 独立朝下 GND
    opc_lx = cx - 95
    wires.append([opc_lx, round(p_xl["y"]), round(cl_top["x"]), round(p_xl["y"]), round(p_xl["x"]), round(p_xl["y"])])
    wires.append([round(cl_top["x"]), round(cl_top["y"]), round(cl_top["x"]), round(p_xl["y"])])
    wires.append([round(cl_bot["x"]), round(cl_bot["y"]), round(cl_bot["x"]), snap5(cl_bot["y"] - 20)])
    flags.append(("GND", "GND", round(cl_bot["x"]), snap5(cl_bot["y"] - 20), 0))
    opcs.append(("LEFT", left_sig[0], left_sig[1], opc_lx, round(p_xl["y"])))

    # 2. 右谐振脚 + 右负载电容 + 独立朝下 GND
    opc_rx = cx + 95
    wires.append([round(p_xr["x"]), round(p_xr["y"]), round(cr_top["x"]), round(p_xr["y"]), opc_rx, round(p_xr["y"])])
    wires.append([round(cr_top["x"]), round(cr_top["y"]), round(cr_top["x"]), round(p_xr["y"])])
    wires.append([round(cr_bot["x"]), round(cr_bot["y"]), round(cr_bot["x"]), snap5(cr_bot["y"] - 20)])
    flags.append(("GND", "GND", round(cr_bot["x"]), snap5(cr_bot["y"] - 20), 0))
    opcs.append(("RIGHT", right_sig[0], right_sig[1], opc_rx, round(p_xr["y"])))

    # 3. 两个外壳地脚：上排向外 15u 后向上接倒置 GND(rot=180)，下排向外 15u（在电容内侧！）后向下接正向 GND(rot=0)
    for gnum in gnd_pin_nums:
        gp = pins[str(gnum)]
        gx, gy = round(gp["x"]), round(gp["y"])
        step_x = gx - 15 if gx < cx else gx + 15
        if gy >= cy:
            gnd_y = snap5(gy + 20)
            wires.append([gx, gy, step_x, gy, step_x, gnd_y])
            flags.append(("GND", "GND", step_x, gnd_y, 180))
        else:
            gnd_y = snap5(gy - 15)
            wires.append([gx, gy, step_x, gy, step_x, gnd_y])
            flags.append(("GND", "GND", step_x, gnd_y, 0))

    # 4. 丝印属性摆位：左电容文字居左，右电容文字居右，晶振位号左上、频率左下
    if nudge_list is not None:
        nudge_list.extend([
            {"des": xtal_info["des"],      "key": "Designator", "x": cx - 22,     "y": cy + 28,     "rot": 0},
            {"des": xtal_info["des"],      "key": "Name",       "x": cx - 22,     "y": cy - 30,     "rot": 0},
            {"des": cap_left_info["des"],  "key": "Designator", "x": cap_lx - 32, "y": cap_ly + 6,  "rot": 0},
            {"des": cap_left_info["des"],  "key": "Name",       "x": cap_lx - 32, "y": cap_ly - 10, "rot": 0},
            {"des": cap_right_info["des"], "key": "Designator", "x": cap_rx + 14, "y": cap_ry + 6,  "rot": 0},
            {"des": cap_right_info["des"], "key": "Name",       "x": cap_rx + 14, "y": cap_ry - 10, "rot": 0},
        ])


def apply_black_dashed_bento_frames(doc, frames, color="#000000", font_size=15):
    """
    标准模块分区框（黑色虚线棋盘大格）：
    - 默认样式锁死为 #000000 黑色虚线框（lineType = 1, color = "#000000"），棋盘大格满铺对齐；
    - 内置零溢出硬门禁校验（assert_zero_frame_overflow）：写入后当场抓取全画布器件 bbox、导线顶点、
      可见位号/型号字符串、>>- 跨页符全长文字、VCC/GND 文字包围盒，凡有任何一个元素刺穿所属框线或落在框外立即抛错！
    frames: [(frame_id, title, min_x, min_y, max_x, max_y), ...]
    """
    norm_frames = []
    for item in frames:
        fid, title, min_x, min_y, max_x, max_y = item[:6]
        fsz = item[6] if len(item) > 6 else font_size
        col = item[7] if len(item) > 7 else color
        norm_frames.append({
            "id": fid,
            "title": title,
            "rect": {"minX": snap5(min_x), "minY": snap5(min_y), "maxX": snap5(max_x), "maxY": snap5(max_y)},
            "titleX": snap5(min_x + 20),
            "titleY": snap5(max_y - 14),
            "fontSize": fsz,
            "color": col,
            "lineType": 1,  # 1 = 虚线（Dashed），配合 #000000 即黑色虚线框
        })
    payload = {"schemaVersion": 1, "documentId": doc, "frames": norm_frames}
    fpath = WORK_DIR / "scripts" / f"_frames_{doc}.json"
    fpath.parent.mkdir(parents=True, exist_ok=True)
    fpath.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        res = run_cli(["sch", "frame", "apply", "--from", str(fpath)], doc=doc)
    finally:
        fpath.unlink(missing_ok=True)
    assert_zero_frame_overflow(doc, norm_frames)
    return res


def assert_zero_frame_overflow(doc, norm_frames, pad_inner=4.0):
    """
    防溢出硬门禁：检查所有真实器件 bbox、导线折线段、OPC 文字、NetFlag 文字、可见丝印标签是否 100% 落在某个黑色虚线框内部，
    且绝不横穿任何一条黑色虚线框边线！
    """
    js_dump = """
    const comps = await eda.sch_PrimitiveComponent.getAll();
    const wires = await eda.sch_PrimitiveWire.getAll();
    const items = [];
    for (const c of (comps || [])) {
      const ct = c.getState_ComponentType ? c.getState_ComponentType() : "";
      if (ct === "sheet") continue;
      const pid = c.getState_PrimitiveId();
      const des = String((c.getState_Designator && c.getState_Designator()) || "");
      const mpn = String((c.getState_ManufacturerId && c.getState_ManufacturerId()) || "");
      const cx = Number(c.getState_X ? c.getState_X() : 0);
      const cy = Number(c.getState_Y ? c.getState_Y() : 0);
      const rot = Number(c.getState_Rotation ? c.getState_Rotation() : 0);
      if (ct === "netflag") {
        const isUp = (Math.abs(rot % 360) === 180) || !(c.getState_Net && c.getState_Net() === "GND");
        items.push({ kind: "netflag:" + des, box: isUp ? [cx - 24, cy, cx + 24, cy + 38] : [cx - 24, cy - 38, cx + 24, cy] });
      }
      const aIds = await eda.sch_PrimitiveAttribute.getAllPrimitiveId(pid);
      const attrs = await eda.sch_PrimitiveAttribute.get(aIds);
      const arr = Array.isArray(attrs) ? attrs : [attrs];
      const amap = {};
      for (const a of arr) if (a && a.getState_Key) amap[a.getState_Key()] = String(a.getState_Value() || "");
      for (const a of arr) {
        if (!a) continue;
        const k = a.getState_Key();
        const vis = (ct === "offPageConnector" && k === "Name") ? true : (a.getState_ValueVisible ? a.getState_ValueVisible() : false);
        if (!vis) continue;
        let val = String(a.getState_Value() || "");
        if (val === "={Manufacturer Part}") val = mpn || amap["Manufacturer Part"] || "";
        else if (val === "={Value}") val = amap["Value"] || mpn || "";
        if (!val) continue;
        const ax = Number(a.getState_X()), ay = Number(a.getState_Y()), sz = Number(a.getState_FontSize() || 9);
        const align = Number(a.getState_AlignMode ? a.getState_AlignMode() : 1);
        const w = Array.from(val).reduce((s, ch) => s + sz * (ch.charCodeAt(0) > 127 ? 0.95 : 0.56), 0);
        const h = Math.max(sz * 1.05, 8);
        let x0 = ax, x1 = ax + w;
        if ([4,5,6].includes(align)) { x0 = ax - w/2; x1 = ax + w/2; }
        else if ([7,8,9].includes(align)) { x0 = ax - w; x1 = ax; }
        items.push({ kind: `lbl:${des || ct}.${k}('${val}')`, box: [x0, ay - h, x1, ay + 2] });
      }
    }
    const wsegs = [];
    for (const w of (wires || [])) {
      const line = w.getState_Line ? w.getState_Line() : [];
      const pts = Array.isArray(line[0]) ? line.flat() : line;
      for (let i = 0; i + 3 < pts.length; i += 2) {
        wsegs.push([Math.min(pts[i], pts[i+2]), Math.min(pts[i+1], pts[i+3]), Math.max(pts[i], pts[i+2]), Math.max(pts[i+1], pts[i+3])]);
      }
    }
    return { items, wsegs };
    """
    data = run_cli(["debug", "exec", "--code", js_dump], doc=doc)["result"]["value"]
    comps = run_cli(["sch", "list", "--include-bbox"], doc=doc)["result"]["components"]
    for c in comps:
        if c.get("componentType") == "part" and c.get("bbox"):
            bb = c["bbox"]
            data["items"].append({"kind": f"part:{c.get('designator')}", "box": [bb["minX"], bb["minY"], bb["maxX"], bb["maxY"]]})

    fboxes = [(f["id"], f["title"], f["rect"]["minX"], f["rect"]["minY"], f["rect"]["maxX"], f["rect"]["maxY"]) for f in norm_frames]
    overflows = []

    def inside_any_frame(bx0, by0, bx1, by1):
        for _, _, fx0, fy0, fx1, fy1 in fboxes:
            if bx0 >= fx0 + pad_inner and by0 >= fy0 + pad_inner and bx1 <= fx1 - pad_inner and by1 <= fy1 - pad_inner:
                return True
        return False

    for it in data["items"]:
        bx0, by0, bx1, by1 = it["box"]
        if not inside_any_frame(bx0, by0, bx1, by1):
            overflows.append(f"{it['kind']} bbox=({bx0:.0f},{by0:.0f},{bx1:.0f},{by1:.0f}) 溢出或压在黑色虚线框上！")
    for wx0, wy0, wx1, wy1 in data["wsegs"]:
        if not inside_any_frame(wx0, wy0, wx1, wy1):
            overflows.append(f"wire ({wx0:.0f},{wy0:.0f})->({wx1:.0f},{wy1:.0f}) 溢出或穿过黑色虚线框！")

    if overflows:
        raise AssertionError(f"FRAME OVERFLOW DETECTED ({len(overflows)} hits):\n  " + "\n  ".join(overflows[:20]))
```

---

## 五、V4 SDK 九大实战避坑死律

1. **自动重连自愈后必须在重试循环内刷新 `windowId`**：重连网页后会分配新 `windowId`，`run_cli` 必须在循环内调用 `get_best_window_id(force_refresh=True)` 重新绑定窗口并 `schematic.page.open` 目标页。
2. **`SYS_LIB` 32 位 UUID 强校验与 4 件分块创建**：系统库 `SYS_LIB` 的器件 `uuid` 恒为 **32 位十六进制字符串**（严禁把画布实例的 16 位工程本地 UUID 传给 `create()`）；批量新建器件按 **`4` 个一批分块调用**防超时。
3. **多单元芯片（Multi-Unit IC）创建与跨子部件 `noConnected`**：双运放等分立子单元器件（如 `LM358ADRG`，`C19723730`）必须从同一 32 位 `SYS_LIB` UUID 分别传 `subPartName = "LM358ADRG.1"` / `".2"` 并赋同一位号 `"U7"`；对 `U3.0/U3.1/U3.2` 等多子块主控设 `noConnected` 时必须使用 `eda.sch_PrimitivePin.modify(pinPrimitiveId, { noConnected })` 而非仅匹配第一子块的 `sch no-connect`。
4. **严禁导线穿过打了 `noConnected=true` 的引脚**：折线段若擦过 `noConnected=true` 引脚焊点，`sch_PrimitiveWire.create` 必抛 `"create failed!"`，汇流母线须移开未接引脚列 `≥ 15` 单位。
5. **跨页连接符就位后再画水平短线（防漏绑网络名）**：若先在空白坐标 `(ox, py)` 画导线，再把 `offPageConnector` 移到 `(ox, py)`，嘉立创内核可能不触发导线网络名重算导致 `pin/net mismatch`；必须**先放置或移好全部 `offPageConnector`，最后再统一绘制连接引脚与 `(ox, py)` 的水平短线**。
6. **模块分区框一律用 `#000000` 黑色虚线框 + `assert_zero_frame_overflow` 门禁**：调 `apply_black_dashed_bento_frames`（`color="#000000"`, `lineType=1`），消除 `missing-partition` 的同时强制检验全部元件、导线、跨页符字符串与丝印 `0` 溢出。
7. **`set_no_connect` 与 `nudge_attributes` 必须在 `sch resolve-lcsc --apply` 之后执行**：防止 `resolve-lcsc --apply` 重置新建器件的 `noConnected` 状态与微调过的属性坐标；遍历 `Designator` 时必须写 `String((c.getState_Designator && c.getState_Designator()) || "")`。
8. **射频预留不贴件（DNP）免 `ATTRMATCHCODE` 配方**：对已绑立创 `C` 编号的预留调谐件（如 `C40..C44`），不要把 `Value` 或 `Name` 改成 `"NC"`（否则触发 `ATTRMATCHCODE` 警告），直接保留原 `Value="10pF"`、`Name="={Value}"`，仅设 `addIntoBom=false, addIntoPcb=true`，即可原生实现灰色不贴片且 `DRC = 0`。
9. **改过画幅或克隆图纸后强制核写 `@Page No`**：修改 `sheet` 属性或克隆页面后，检查并强制将每页 `sheet` 的 `@Page No` 属性写为 `"1".."N"` 连续页码。

---

## 六、电源符号（`VCC` / `GND`）方向铁律

1. **正电源符号（`VDD24V`、`VCC5V`、`VCC3V8`、`VDD3V3` 等）**：一律**朝上（`rotation = 0`）**，严禁横躺或倒置。
2. **地符号（`GND`）**：
   - 常规电路一律**朝下（`rotation = 0`）**；
   - **唯一标准例外**：4 脚贴片无源晶振处于**上排**的那个金属外壳接地脚（如 `X3 Pin 4` 或 `X5 Pin 4`），按标准晶振画法向外平拉 `15` 单位后垂直向上接**倒置朝上的 `GND`（`rotation = 180`）**，使上下排两个外壳地脚呈紧凑对角对称且不横穿谐振信号线。
3. **禁止零长导线与坐标重叠**：所有 `NetFlag` 焊点必须通过长度 `≥ 10～20` 网格单位的真实导线连接到器件引脚或母线。
