"""Build the 3 official competition open-source `.eprj3` benchmark projects under `examples/`.

Generates 100% open-source, clean-room, verifiable EasyEDA Pro V4 `.eprj3` projects:
  1. `examples/case1-555-typec-breath-led/board_eprj3`:
     Type-C 5V / Li-ion NE555 breathing LED board — demonstrates `auto-layout` 1-click
     stackup-aware SA placement, 45-deg Steiner routing, silkscreen alignment, and 100/100 official DRC.
  2. `examples/case2-4layer-mcu-emc-audit/{faulty_board,fixed_board}`:
     4-layer MCU communication controller (paired faulty vs fixed `.eprj3` projects) —
     demonstrates `review` catching ADC overvoltage, extended-library SMT feeder fees,
     L2_GND inner-plane routing & crystal shield cutout, paid microvias, SMD tombstoning,
     RF width mismatch & IPC-2152 power-rail neck bottlenecks, and verifying 0-error remediation.
  3. `examples/case3-industrial-io-spice-handoff/{rev_a,rev_b}`:
     Open-source STM32F407 industrial IO/ADC module (Rev A -> Rev B ECO) —
     demonstrates `spice --focus-net`, Git PR red/green `diff`, and `handoff` C11 `board_pins.h` export.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.pcb_writer import (
    PcbPatch,
    PlacementUpdate,
    PourSpec,
    RegionSpec,
    TrackSpec,
    ViaSpec,
    write_pcb_patch,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_ROOT = REPO_ROOT / "examples"


def _synthesize_clean_schematic(design: dict[str, Any]) -> dict[str, Any]:
    """Use official `build.js --geometry` to read exact pin `sheetAt` coords and emit 0-ERC stub wires + flags."""
    parts = design["parts"]
    powers = design.get("powers") or {}
    sch_place: dict[str, list[int]] = {}
    cols = 4
    for idx, p in enumerate(parts):
        col = idx % cols
        row = idx // cols
        sch_place[p["id"]] = [300 + col * 360, 1200 - row * 340, 0]

    probe = dict(design)
    probe["sch"] = {"place": sch_place, "wires": [], "flags": []}
    if "pcb" not in probe:
        pcb_place = {p["id"]: [200 + (i % 4) * 320, 220 + (i // 4) * 280, 0] for i, p in enumerate(parts)}
        probe["pcb"] = {"mode": "placed-only", "place": pcb_place}

    with tempfile.TemporaryDirectory() as tmp:
        tmp_json = Path(tmp) / "probe.json"
        tmp_dir = Path(tmp) / "probe_proj"
        tmp_json.write_text(json.dumps(probe, indent=2), encoding="utf-8")
        geo = run_eprj3_script("build", ["--design", str(tmp_json), "--dir", str(tmp_dir), "--geometry"])
        if not geo["ok"] or not isinstance(geo["data"], dict):
            raise RuntimeError(f"--geometry failed: {geo['stdout']} {geo['stderr']}")
        gdata = geo["data"]

    wires: list[dict[str, Any]] = []
    flags: list[dict[str, Any]] = []
    ports: list[dict[str, Any]] = []
    part_entries = gdata.get("parts") or []
    for p_entry in part_entries:
        pid = p_entry.get("ref") or p_entry.get("id")
        cx, cy = sch_place[pid][0], sch_place[pid][1]
        for pin_idx, pin in enumerate(p_entry.get("pins") or []):
            net = str(pin.get("net") or "").strip()
            if not net or net.upper() in {"NC", "DNC"}:
                continue
            sat = pin.get("sheetAt")
            if not sat or len(sat) < 2:
                continue
            px, py = float(sat[0]), float(sat[1])
            dx = px - cx
            dy = py - cy
            # Extend stub cleanly outward with staggered horizontal offset so flags/ports never collide
            if abs(dx) >= abs(dy):
                step_x = 30.0 + (pin_idx % 4) * 30.0 if net in powers else 35.0
                sx = px + (step_x if dx >= 0 else -step_x)
                sy = py
            else:
                sx = px
                sy = py + (35.0 if dy >= 0 else -35.0)

            if net in powers:
                kind = powers[net]
                fx = sx
                fy = sy + (15.0 if kind == "up" else -15.0)
                wires.append({"net": net, "points": [[px, py], [sx, sy], [fx, fy]], "label": False})
                flags.append({"net": net, "at": [fx, fy], "kind": kind})
            else:
                wires.append({"net": net, "points": [[px, py], [sx, sy]], "label": False})
                ports.append({"net": net, "at": [sx, sy], "kind": "BI"})

    out = dict(design)
    out["sch"] = {"place": sch_place, "wires": wires, "flags": flags, "ports": ports}
    if "pcb" not in out:
        out["pcb"] = {
            "mode": "placed-only",
            "place": {p["id"]: [220 + (i % 4) * 320, 240 + (i // 4) * 280, 0] for i, p in enumerate(parts)},
        }
    return out


def _patch_eprj3_component_attrs(
    eprj3_dir: Path,
    attr_overrides: dict[str, dict[str, str]],
) -> None:
    """Append V4 ATTR records (Supplier Part / Manufacturer Part / Value) to `.epcb2` and `.esch2`."""
    for ext in ("*.epcb2", "*.esch2"):
        for doc_file in eprj3_dir.rglob(ext):
            lines = doc_file.read_text(encoding="utf-8").splitlines()
            des_to_cid: dict[str, str] = {}
            existing_attr_ids: dict[tuple[str, str], str] = {}
            max_ticket = 100
            for ln in lines:
                if "||" not in ln:
                    continue
                head_s, rest = ln.split("||", 1)
                body_s = rest[:-1] if rest.endswith("|") else rest
                try:
                    head = json.loads(head_s)
                    body = json.loads(body_s) if body_s.strip() else {}
                except json.JSONDecodeError:
                    continue
                t = int(head.get("ticket") or 0)
                if t > max_ticket:
                    max_ticket = t
                if head.get("type") == "ATTR":
                    pid = str(body.get("parentId") or "")
                    k = str(body.get("key") or "")
                    v = str(body.get("value") or "")
                    if pid and k:
                        existing_attr_ids[(pid, k)] = str(head.get("id") or "")
                        if k == "Designator" and v:
                            des_to_cid[v] = pid

            appended: list[str] = []
            seq = 1
            for des, kv in attr_overrides.items():
                cid = des_to_cid.get(des)
                if not cid:
                    continue
                for k, v in kv.items():
                    max_ticket += 1
                    aid = existing_attr_ids.get((cid, k)) or f"e_comp_attr_{des}_{seq}"
                    seq += 1
                    head_obj = {"type": "ATTR", "id": aid, "ticket": max_ticket}
                    body_obj = {
                        "parentId": cid,
                        "key": k,
                        "value": v,
                        "showKey": False,
                        "showValue": False,
                    }
                    appended.append(f"{json.dumps(head_obj, separators=(',', ':'))}||{json.dumps(body_obj, separators=(',', ':'))}|")

            if appended:
                doc_file.write_text("\n".join(lines + appended) + "\n", encoding="utf-8")


def _enable_4layer_stackup(eprj3_dir: Path) -> None:
    """Ensure inner layers 15 (Inner1_GND) and 16 (Inner2_PWR) are enabled as SIGNAL layers."""
    for pcb_file in eprj3_dir.rglob("*.epcb2"):
        lines = pcb_file.read_text(encoding="utf-8").splitlines()
        out_lines: list[str] = []
        has_l15 = False
        has_l16 = False
        max_ticket = 100
        for ln in lines:
            if "||" not in ln:
                out_lines.append(ln)
                continue
            head_s, rest = ln.split("||", 1)
            body_s = rest[:-1] if rest.endswith("|") else rest
            try:
                head = json.loads(head_s)
                body = json.loads(body_s) if body_s.strip() else {}
            except json.JSONDecodeError:
                out_lines.append(ln)
                continue
            max_ticket = max(max_ticket, int(head.get("ticket") or 0))
            if head.get("type") == "LAYER":
                lid = body.get("layerId")
                if lid in {15, 16}:
                    if lid == 15:
                        has_l15 = True
                    if lid == 16:
                        has_l16 = True
                    body["use"] = True
                    body["layerType"] = "SIGNAL"
                    out_lines.append(f"{json.dumps(head, separators=(',', ':'))}||{json.dumps(body, separators=(',', ':'))}|")
                    continue
            out_lines.append(ln)

        if not has_l15:
            max_ticket += 1
            h15 = {"type": "LAYER", "id": "layer_15", "ticket": max_ticket}
            b15 = {"layerId": 15, "name": "Inner1", "layerType": "SIGNAL", "use": True, "color": "#008000"}
            out_lines.append(f"{json.dumps(h15, separators=(',', ':'))}||{json.dumps(b15, separators=(',', ':'))}|")
        if not has_l16:
            max_ticket += 1
            h16 = {"type": "LAYER", "id": "layer_16", "ticket": max_ticket}
            b16 = {"layerId": 16, "name": "Inner2", "layerType": "SIGNAL", "use": True, "color": "#CC8800"}
            out_lines.append(f"{json.dumps(h16, separators=(',', ':'))}||{json.dumps(b16, separators=(',', ':'))}|")

        pcb_file.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _build_eprj3_from_design(design: dict[str, Any], design_json_path: Path, out_dir: Path) -> None:
    full_design = _synthesize_clean_schematic(design)
    design_json_path.parent.mkdir(parents=True, exist_ok=True)
    design_json_path.write_text(json.dumps(full_design, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    res = run_eprj3_script("build", ["--design", str(design_json_path), "--dir", str(out_dir)])
    if not res["ok"]:
        raise RuntimeError(f"easyeda-eprj3 build failed for {out_dir}:\n{res['stdout']}\n{res['stderr']}")


def build_case1_555_breath_led() -> None:
    """Case 1: Type-C 5V / Li-ion NE555 Breathing LED Board (Official CLI Warmup Closed Loop)."""
    case_dir = EXAMPLES_ROOT / "case1-555-typec-breath-led"
    board_dir = case_dir / "board_eprj3"

    design: dict[str, Any] = {
        "name": "typec_555_breath_led",
        "notes": [
            "Competition Case 1: Type-C 5V / Li-ion NE555 breathing LED board",
            "Designed for 1-click `agent-eda auto-layout` -> 100/100 official eprj3 DRC + iBOM",
        ],
        "board": {"width": 1600, "height": 1000, "layers": 2},
        "powers": {"VBUS5V": "up", "GND": "down"},
        "blocks": [
            {"title": "TYPE-C 5V INPUT", "parts": ["J1", "R1", "D1"]},
            {"title": "NE555 BREATHING OSCILLATOR", "parts": ["U1", "R2", "R3", "C1", "C2"]},
            {"title": "LED OUTPUT STAGE", "parts": ["R4", "D2"]},
        ],
        "parts": [
            {
                "id": "J1",
                "symbol": {"name": "USBC_PWR_2P", "designator": "J", "pitch": 30, "pins": ["1:VBUS5V", "2:GND"]},
                "footprint": {
                    "name": "HDR_2P",
                    "designator": "J",
                    "pads": [[1, -50, 0, 60, 60], [2, 50, 0, 60, 60]],
                    "outline": [-90, -50, 90, 50],
                },
                "name": "USB_5V_IN",
                "value": "Type-C 5V",
                "pins": {"1": "VBUS5V", "2": "GND"},
            },
            {
                "id": "R1",
                "symbol": "RES",
                "footprint": "R0603",
                "value": "5.1k",
                "pins": {"1": "VBUS5V", "2": "PWR_LED_A"},
            },
            {
                "id": "D1",
                "symbol": "LED",
                "footprint": "LED0603",
                "value": "GREEN",
                "polarity": {"1": "+", "2": "-"},
                "pins": {"1": "PWR_LED_A", "2": "GND"},
            },
            {
                "id": "U1",
                "symbol": {
                    "name": "NE555_SOIC8",
                    "designator": "U",
                    "pitch": 30,
                    "pins": [
                        "1:GND",
                        "2:TRIG",
                        "3:OUT",
                        "4:RESET",
                        "5:CTRL",
                        "6:THRES",
                        "7:DISCH",
                        "8:VCC",
                    ],
                },
                "footprint": {
                    "name": "SOIC-8",
                    "designator": "U",
                    "pads": [
                        [1, -105, 75, 55, 24],
                        [2, -105, 25, 55, 24],
                        [3, -105, -25, 55, 24],
                        [4, -105, -75, 55, 24],
                        [5, 105, -75, 55, 24],
                        [6, 105, -25, 55, 24],
                        [7, 105, 25, 55, 24],
                        [8, 105, 75, 55, 24],
                    ],
                    "outline": [-140, -110, 140, 110],
                },
                "name": "NE555DR",
                "value": "NE555DR",
                "pinoutSource": "TI NE555 Datasheet SLFS022I (SOIC-8 1:GND..8:VCC)",
                "pins": {
                    "1": "GND",
                    "2": "TIM_RC",
                    "3": "PWM_OUT",
                    "4": "VBUS5V",
                    "5": "CTRL_CAP",
                    "6": "TIM_RC",
                    "7": "DISCH_N",
                    "8": "VBUS5V",
                },
            },
            {
                "id": "R2",
                "symbol": "RES",
                "footprint": "R0603",
                "value": "10k",
                "pins": {"1": "VBUS5V", "2": "DISCH_N"},
            },
            {
                "id": "R3",
                "symbol": "RES",
                "footprint": "R0603",
                "value": "47k",
                "pins": {"1": "DISCH_N", "2": "TIM_RC"},
            },
            {
                "id": "C1",
                "symbol": "CAP",
                "footprint": "C0603",
                "value": "10uF",
                "pins": {"1": "TIM_RC", "2": "GND"},
            },
            {
                "id": "C2",
                "symbol": "CAP",
                "footprint": "C0603",
                "value": "100nF",
                "pins": {"1": "CTRL_CAP", "2": "GND"},
            },
            {
                "id": "R4",
                "symbol": "RES",
                "footprint": "R0603",
                "value": "330R",
                "pins": {"1": "PWM_OUT", "2": "BREATH_LED_A"},
            },
            {
                "id": "D2",
                "symbol": "LED",
                "footprint": "LED0603",
                "value": "BLUE",
                "polarity": {"1": "+", "2": "-"},
                "pins": {"1": "BREATH_LED_A", "2": "GND"},
            },
        ],
    }

    _build_eprj3_from_design(design, case_dir / "design.json", board_dir)
    _patch_eprj3_component_attrs(
        board_dir,
        {
            "R1": {"Supplier Part": "C23189", "Manufacturer Part": "0603WAF5101T5E", "Value": "5.1kΩ"},
            "R2": {"Supplier Part": "C25804", "Manufacturer Part": "0603WAF1002T5E", "Value": "10kΩ"},
            "R3": {"Supplier Part": "C25819", "Manufacturer Part": "0603WAF4702T5E", "Value": "47kΩ"},
            "R4": {"Supplier Part": "C23138", "Manufacturer Part": "0603WAF3300T5E", "Value": "330Ω"},
            "C1": {"Supplier Part": "C19702", "Manufacturer Part": "CL10A106KP8NNNC", "Value": "10uF"},
            "C2": {"Supplier Part": "C14663", "Manufacturer Part": "CC0603KRX7R9BB104", "Value": "100nF"},
            "D1": {"Supplier Part": "C72043", "Manufacturer Part": "KT-0603G", "Value": "GREEN"},
            "D2": {"Supplier Part": "C72041", "Manufacturer Part": "KT-0603B", "Value": "BLUE"},
            "U1": {"Supplier Part": "C46749", "Manufacturer Part": "NE555DR", "Value": "NE555DR"},
            "J1": {"Supplier Part": "C165948", "Manufacturer Part": "TYPE-C-PWR", "Value": "Type-C 5V"},
        },
    )


def _make_case2_design(is_fixed: bool) -> dict[str, Any]:
    r_top_val = "100k" if is_fixed else "10k"
    parts: list[dict[str, Any]] = [
        {
            "id": "CN1",
            "symbol": {"name": "PWR_24V_IN", "designator": "CN", "pitch": 30, "pins": ["1:VDD24V", "2:GND"]},
            "footprint": {
                "name": "HDR_2P",
                "designator": "CN",
                "pads": [[1, -50, 0, 60, 60], [2, 50, 0, 60, 60]],
                "outline": [-90, -50, 90, 50],
            },
            "name": "PWR_24V",
            "value": "24V_IN",
            "pins": {"1": "VDD24V", "2": "GND"},
        },
        {
            "id": "D1",
            "symbol": "DIODE",
            "footprint": "SMA",
            "value": "SMBJ33CA",
            "pins": {"1": "VDD24V", "2": "GND"},
        },
        {
            "id": "R1",
            "symbol": "RES",
            "footprint": "R0603",
            "value": r_top_val,
            "pins": {"1": "VDD24V", "2": "MCU_ADC0"},
        },
        {
            "id": "R2",
            "symbol": "RES",
            "footprint": "R0603",
            "value": "10k",
            "pins": {"1": "MCU_ADC0", "2": "GND"},
        },
        {
            "id": "C1",
            "symbol": "CAP",
            "footprint": "C0603",
            "value": "100nF",
            "pins": {"1": "MCU_ADC0", "2": "GND"},
        },
        {
            "id": "C4",
            "symbol": "CAP",
            "footprint": "C0603",
            "value": "100nF",
            "pins": {"1": "VCC3V3", "2": "GND"},
        },
        {
            "id": "U1",
            "symbol": {
                "name": "STM32_CORE_6P",
                "designator": "U",
                "pitch": 30,
                "pins": [
                    "1:VDD3V3",
                    "2:GND",
                    "3:PA0_ADC0",
                    "4:HSE_IN",
                    "5:HSE_OUT",
                    "6:RF_TX",
                ],
            },
            "footprint": {
                "name": "SOIC-6",
                "designator": "U",
                "pads": [
                    [1, -105, 50, 55, 24],
                    [2, -105, 0, 55, 24],
                    [3, -105, -50, 55, 24],
                    [4, 105, -50, 55, 24],
                    [5, 105, 0, 55, 24],
                    [6, 105, 50, 55, 24],
                ],
                "outline": [-140, -90, 140, 90],
            },
            "name": "STM32F103C8T6",
            "value": "STM32F103C8T6",
            "pinoutSource": "通用示例符号（非特定型号，4层EMC审计基准子集）",
            "pins": {
                "1": "VCC3V3",
                "2": "GND",
                "3": "MCU_ADC0",
                "4": "MCU_HSE_IN",
                "5": "MCU_HSE_OUT",
                "6": "ANT_MAIN",
            },
        },
        {
            "id": "X1",
            "symbol": {"name": "XTAL_2P", "designator": "X", "pitch": 30, "pins": ["1:HSE_IN", "2:HSE_OUT"]},
            "footprint": {
                "name": "SMD3225",
                "designator": "X",
                "pads": [[1, -55, 0, 45, 55], [2, 55, 0, 45, 55]],
                "outline": [-90, -60, 90, 60],
            },
            "name": "8MHz",
            "value": "8MHz",
            "pins": {"1": "MCU_HSE_IN", "2": "MCU_HSE_OUT"},
        },
        {
            "id": "C2",
            "symbol": "CAP",
            "footprint": "C0603",
            "value": "22pF",
            "pins": {"1": "MCU_HSE_IN", "2": "GND"},
        },
        {
            "id": "C3",
            "symbol": "CAP",
            "footprint": "C0603",
            "value": "22pF",
            "pins": {"1": "MCU_HSE_OUT", "2": "GND"},
        },
        {
            "id": "R3",
            "symbol": "RES",
            "footprint": "R0603",
            "value": "0R",
            "pins": {"1": "ANT_MAIN", "2": "ANT_FEED"},
        },
        {
            "id": "CN2",
            "symbol": {"name": "RF_SMA_2P", "designator": "CN", "pitch": 30, "pins": ["1:RF", "2:GND"]},
            "footprint": {
                "name": "HDR_2P",
                "designator": "CN",
                "pads": [[1, -50, 0, 60, 60], [2, 50, 0, 60, 60]],
                "outline": [-90, -50, 90, 50],
            },
            "name": "SMA_ANT",
            "value": "SMA-50R",
            "pins": {"1": "ANT_FEED", "2": "GND"},
        },
    ]
    pcb_place: dict[str, list[int]] = {
        "CN1": [220, 1100, 180 if is_fixed else 0],
        "D1": [460, 960 if is_fixed else 1100, 0],
        "R1": [700, 1100, 0],
        "R2": [920, 1100, 0],
        "C1": [1120, 1100, 0],
        "C4": [860, 775, 0],
        "U1": [1100, 700, 0],
        "X1": [1500, 675, 90] if is_fixed else [1550, 700, 0],
        "C2": [1345, 605, 270] if is_fixed else [1460, 520, 0],
        "C3": [1345, 745, 90] if is_fixed else [1640, 520, 0],
        "R3": [1550, 960, 0],
        "CN2": [1950, 960, 0],
    }
    rf_block = ["R3", "CN2"]
    if is_fixed:
        parts.append(
            {
                "id": "D2",
                "symbol": "DIODE",
                "footprint": "SMA",
                "value": "PESD5V0U1BL",
                "pins": {"1": "ANT_FEED", "2": "GND"},
            }
        )
        pcb_place["D2"] = [1720, 1160, 0]
        rf_block.append("D2")

    return {
        "name": "mcu_4layer_emc_fixed" if is_fixed else "mcu_4layer_emc_faulty",
        "notes": [
            "Competition Case 2: 4-layer MCU communication controller EMC & DFM benchmark",
            "FIXED reference board (0 Error / Basic LCSC / solid L2_GND / 24-12mil vias)"
            if is_fixed
            else "FAULTY benchmark board (planted ADC overvoltage, extended LCSC fees, L2_GND cutout, microvias, RF width mismatch)",
        ],
        "board": {"width": 2200, "height": 1400, "layers": 4},
        "powers": {"VDD24V": "up", "VCC3V3": "up", "GND": "down"},
        "blocks": [
            {"title": "24V ADC DIVIDER", "parts": ["CN1", "D1", "R1", "R2", "C1"]},
            {"title": "MCU CORE & XTAL", "parts": ["C4", "U1", "X1", "C2", "C3"]},
            {"title": "RF FRONTEND", "parts": rf_block},
        ],
        "parts": parts,
        "pcb": {
            "mode": "placed-only",
            "place": pcb_place,
        },
    }


def build_case2_4layer_mcu_emc_audit() -> None:
    """Case 2: Paired Faulty vs Fixed 4-layer MCU board demonstrating 10-gate audit + physics + BOM savings."""
    case_dir = EXAMPLES_ROOT / "case2-4layer-mcu-emc-audit"
    faulty_dir = case_dir / "faulty_board"
    fixed_dir = case_dir / "fixed_board"

    # --- 1) Faulty Board (5 classic engineering & JLCPCB SMT defects) ---
    _build_eprj3_from_design(_make_case2_design(is_fixed=False), case_dir / "design_faulty.json", faulty_dir)
    _enable_4layer_stackup(faulty_dir)
    _patch_eprj3_component_attrs(
        faulty_dir,
        {
            # Extended-library codes (not in JLCPCB Basic) -> triggers ¥80 potential SMT feeder savings!
            "R1": {"Supplier Part": "C999001", "Manufacturer Part": "EXT-10K-0603", "Value": "10kΩ"},
            "R2": {"Supplier Part": "C999002", "Manufacturer Part": "EXT-10K-B-0603", "Value": "10kΩ"},
            "R3": {"Supplier Part": "C999003", "Manufacturer Part": "EXT-0R-0603", "Value": "0Ω"},
            "C1": {"Supplier Part": "C999004", "Manufacturer Part": "EXT-100NF-0603", "Value": "100nF"},
            "C4": {"Supplier Part": "C14663", "Manufacturer Part": "CC0603KRX7R9BB104", "Value": "100nF"},
            "C2": {"Supplier Part": "C1653", "Manufacturer Part": "CL10C220JB8NNNC", "Value": "22pF"},
            "C3": {"Supplier Part": "C1653", "Manufacturer Part": "CL10C220JB8NNNC", "Value": "22pF"},
            "D1": {"Supplier Part": "C113946", "Manufacturer Part": "SMBJ33CA", "Value": "SMBJ33CA"},
            "U1": {"Supplier Part": "C8734", "Manufacturer Part": "STM32F103C8T6", "Value": "STM32F103C8T6"},
            "X1": {"Supplier Part": "C115962", "Manufacturer Part": "X32258MSB4SI", "Value": "8MHz"},
            "CN1": {"Supplier Part": "C8465", "Manufacturer Part": "KF301-2P", "Value": "24V_IN"},
            "CN2": {"Supplier Part": "C496550", "Manufacturer Part": "SMA-KWE", "Value": "SMA-50R"},
        },
    )
    write_pcb_patch(
        faulty_dir,
        PcbPatch(
            tracks=[
                # Defect A: Thin 8 mil VDD24V power rail -> IPC-2152 power-integrity warning
                TrackSpec(net="VDD24V", layer_id=1, x1=170, y1=1100, x2=670, y2=1100, width=8.0),
                # Defect B: Inner-plane L2 (layer 15) illegal signal routing -> P2_INNER_PLANE_SIGNAL
                TrackSpec(net="MCU_ADC0", layer_id=15, x1=730, y1=1100, x2=995, y2=675, width=8.0),
                # Defect C: Wrong 50-Ohm RF feedline width (22 mil instead of 13.5 mil on 7628) -> P6_RF_IMPEDANCE_WIDTH
                TrackSpec(net="ANT_MAIN", layer_id=1, x1=1205, y1=675, x2=1520, y2=960, width=22.0),
                TrackSpec(net="ANT_FEED", layer_id=1, x1=1580, y1=960, x2=1900, y2=960, width=22.0),
            ],
            vias=[
                # Defect D: Paid microvia (18/8 mil < 24/12 mil free floor) + encroaching R2 SMD pad (< 5.5 mil dam)!
                ViaSpec(net="GND", x=952.0, y=1100.0, via_d=18.0, hole_d=8.0),
                ViaSpec(net="GND", x=1150.0, y=1100.0, via_d=18.0, hole_d=8.0),
            ],
            regions=[
                # Defect E: L2_GND keepout directly under crystal X1 (1550, 700) -> P2_L2_GND_SHIELD_CUT
                RegionSpec(
                    layer_id=15,
                    prohibit_types=["COPPER", "POUR"],
                    polygon=[(1430, 610), (1670, 610), (1670, 790), (1430, 790)],
                    name="BAD_L2_XTAL_CUTOUT",
                )
            ],
            pours=[
                PourSpec(net="GND", layer_id=15, name="L2_GND", polygon=[(40, 40), (2160, 40), (2160, 1360), (40, 1360)], order=0),
                PourSpec(net="VCC3V3", layer_id=16, name="L3_PWR", polygon=[(40, 40), (2160, 40), (2160, 1360), (40, 1360)], order=0),
            ],
        ),
    )

    # --- 2) Fixed Board (All 5 defects cleanly remediated -> 0 Error / Basic LCSC / Solid L2_GND) ---
    _build_eprj3_from_design(_make_case2_design(is_fixed=True), case_dir / "design_fixed.json", fixed_dir)
    _enable_4layer_stackup(fixed_dir)
    _patch_eprj3_component_attrs(
        fixed_dir,
        {
            # 100% JLCPCB Basic passives (¥0 passive extended feeder fee) + safe 100k/10k divider (2.182V)
            "R1": {"Supplier Part": "C25803", "Manufacturer Part": "0603WAF1003T5E", "Value": "100kΩ"},
            "R2": {"Supplier Part": "C25804", "Manufacturer Part": "0603WAF1002T5E", "Value": "10kΩ"},
            "R3": {"Supplier Part": "C21190", "Manufacturer Part": "0603WAF0000T5E", "Value": "0Ω"},
            "C1": {"Supplier Part": "C14663", "Manufacturer Part": "CC0603KRX7R9BB104", "Value": "100nF"},
            "C4": {"Supplier Part": "C14663", "Manufacturer Part": "CC0603KRX7R9BB104", "Value": "100nF"},
            "C2": {"Supplier Part": "C1653", "Manufacturer Part": "CL10C220JB8NNNC", "Value": "22pF"},
            "C3": {"Supplier Part": "C1653", "Manufacturer Part": "CL10C220JB8NNNC", "Value": "22pF"},
            "D1": {"Supplier Part": "C113946", "Manufacturer Part": "SMBJ33CA", "Value": "SMBJ33CA"},
            "D2": {"Supplier Part": "C15879", "Manufacturer Part": "PESD5V0U1BL", "Value": "PESD5V0U1BL"},
            "U1": {"Supplier Part": "C8734", "Manufacturer Part": "STM32F103C8T6", "Value": "STM32F103C8T6"},
            "X1": {"Supplier Part": "C115962", "Manufacturer Part": "X32258MSB4SI", "Value": "8MHz"},
            "CN1": {"Supplier Part": "C8465", "Manufacturer Part": "KF301-2P", "Value": "24V_IN"},
            "CN2": {"Supplier Part": "C496550", "Manufacturer Part": "SMA-KWE", "Value": "SMA-50R"},
        },
    )
    copper_file = case_dir / "fixed_copper.json"
    copper_data = json.loads(copper_file.read_text(encoding="utf-8"))
    fixed_tracks = [
        TrackSpec(
            net=str(t["net"]),
            layer_id=int(t["layer_id"]),
            x1=float(t["x1"]),
            y1=float(t["y1"]),
            x2=float(t["x2"]),
            y2=float(t["y2"]),
            width=float(t["width"]),
        )
        for t in copper_data["tracks"]
    ]
    fixed_vias = [
        ViaSpec(
            net=str(v["net"]),
            x=float(v["x"]),
            y=float(v["y"]),
            via_d=float(v["via_d"]),
            hole_d=float(v["hole_d"]),
        )
        for v in copper_data["vias"]
    ]
    write_pcb_patch(
        fixed_dir,
        PcbPatch(
            clear_existing_tracks=True,
            clear_existing_vias=True,
            tracks=fixed_tracks,
            vias=fixed_vias,
            regions=[
                # Fixed E: L1-only AN2867 keepout covering full {C2, C3, X1} cluster; L2_GND stays 100% solid Faraday shield!
                RegionSpec(
                    layer_id=1,
                    prohibit_types=["POUR"],
                    polygon=[(1295, 540), (1580, 540), (1580, 810), (1295, 810)],
                    name="AN2867_L1_XTAL_NOPOUR",
                )
            ],
            pours=[
                PourSpec(net="GND", layer_id=15, name="L2_GND", polygon=[(40, 40), (2160, 40), (2160, 1360), (40, 1360)], order=0),
                PourSpec(net="VCC3V3", layer_id=16, name="L3_PWR", polygon=[(40, 40), (2160, 40), (2160, 1360), (40, 1360)], order=0),
            ],
        ),
    )


def _make_case3_design(rev: str) -> dict[str, Any]:
    is_b = rev == "rev_b"
    parts: list[dict[str, Any]] = [
        {
            "id": "J1",
            "symbol": {"name": "IO_24V_2P", "designator": "J", "pitch": 30, "pins": ["1:VDD24V", "2:GND"]},
            "footprint": {
                "name": "HDR_2P",
                "designator": "J",
                "pads": [[1, -50, 0, 60, 60], [2, 50, 0, 60, 60]],
                "outline": [-90, -50, 90, 50],
            },
            "name": "IO_IN",
            "value": "24V_IN",
            "pins": {"1": "VDD24V", "2": "GND"},
        },
        {
            "id": "R1",
            "symbol": "RES",
            "footprint": "R0603",
            "value": "100k",
            "pins": {"1": "VDD24V", "2": "MCU_ADC0"},
        },
        {
            "id": "R2",
            "symbol": "RES",
            "footprint": "R0603",
            "value": "10k",
            "pins": {"1": "MCU_ADC0", "2": "GND"},
        },
        {
            "id": "C1",
            "symbol": "CAP",
            "footprint": "C0603",
            "value": "1uF" if is_b else "100nF",
            "pins": {"1": "MCU_ADC0", "2": "GND"},
        },
        {
            "id": "J2",
            "symbol": {"name": "UART_HDR_2P", "designator": "J", "pitch": 30, "pins": ["1:TX", "2:RX"]},
            "footprint": {
                "name": "HDR_2P",
                "designator": "J",
                "pads": [[1, -50, 0, 60, 60], [2, 50, 0, 60, 60]],
                "outline": [-90, -50, 90, 50],
            },
            "name": "UART1_HDR",
            "value": "UART1",
            "pins": {"1": "MCU_UART1_TX", "2": "MCU_UART1_RX"},
        },
        {
            "id": "U1",
            "symbol": {
                "name": "STM32F407_IO_8P",
                "designator": "U",
                "pitch": 30,
                "pins": [
                    "1:PA0",
                    "2:PA9",
                    "3:PA10",
                    "4:PB8",
                    "5:PB9",
                    "6:PC6",
                    "7:VDD",
                    "8:VSS",
                ],
            },
            "footprint": {
                "name": "SOIC-8",
                "designator": "U",
                "pads": [
                    [1, -105, 75, 55, 24],
                    [2, -105, 25, 55, 24],
                    [3, -105, -25, 55, 24],
                    [4, -105, -75, 55, 24],
                    [5, 105, -75, 55, 24],
                    [6, 105, -25, 55, 24],
                    [7, 105, 25, 55, 24],
                    [8, 105, 75, 55, 24],
                ],
                "outline": [-140, -110, 140, 110],
            },
            "name": "STM32F407ZET6",
            "value": "STM32F407ZET6",
            "pinoutSource": "通用示例符号（非特定型号，工业IO仿真与交接基准子集）",
            "pins": {
                "1": "MCU_ADC0",
                "2": "MCU_UART1_TX",
                "3": "MCU_UART1_RX",
                "4": "MCU_CAN1_RX" if is_b else "NC",
                "5": "MCU_CAN1_TX" if is_b else "NC",
                "6": "NC",
                "7": "VCC3V3",
                "8": "GND",
            },
        },
    ]
    place: dict[str, list[int]] = {
        "J1": [200, 500, 0],
        "R1": [480, 500, 0],
        "R2": [700, 500, 0],
        "C1": [900, 500, 0],
        "J2": [900, 740, 0],
        "U1": [1250, 500, 0],
    }
    if is_b:
        parts.append(
            {
                "id": "R3",
                "symbol": "RES",
                "footprint": "R0603",
                "value": "120R",
                "pins": {"1": "MCU_CAN1_TX", "2": "MCU_CAN1_RX"},
            }
        )
        place["R3"] = [1250, 260, 0]

    return {
        "name": f"open_io_module_{rev}",
        "notes": [
            f"Competition Case 3 ({rev}): Open-source STM32F407 industrial IO/ADC module",
            "Demonstrates SPICE .cir slicing, Git PR red/green copper diff, and C11 board_pins.h handoff",
        ],
        "board": {"width": 1600, "height": 900, "layers": 2},
        "powers": {"VDD24V": "up", "VCC3V3": "up", "GND": "down"},
        "blocks": [{"title": "OPEN IO NODE", "parts": [p["id"] for p in parts]}],
        "parts": parts,
        "pcb": {"mode": "placed-only", "place": place},
    }


def build_case3_industrial_io_spice_handoff() -> None:
    """Case 3: Rev A vs Rev B STM32F407 Industrial IO Module (SPICE + PR Diff + C11 Handoff)."""
    case_dir = EXAMPLES_ROOT / "case3-industrial-io-spice-handoff"
    rev_a_dir = case_dir / "rev_a"
    rev_b_dir = case_dir / "rev_b"

    _build_eprj3_from_design(_make_case3_design("rev_a"), case_dir / "design_rev_a.json", rev_a_dir)
    _patch_eprj3_component_attrs(
        rev_a_dir,
        {
            "R1": {"Supplier Part": "C25803", "Manufacturer Part": "0603WAF1003T5E", "Value": "100kΩ"},
            "R2": {"Supplier Part": "C25804", "Manufacturer Part": "0603WAF1002T5E", "Value": "10kΩ"},
            "C1": {"Supplier Part": "C14663", "Manufacturer Part": "CC0603KRX7R9BB104", "Value": "100nF"},
            "U1": {"Supplier Part": "C36869", "Manufacturer Part": "STM32F407ZET6", "Value": "STM32F407ZET6"},
            "J1": {"Supplier Part": "C8465", "Manufacturer Part": "KF301-2P", "Value": "24V_IN"},
            "J2": {"Supplier Part": "C8465", "Manufacturer Part": "PH2.0-2P", "Value": "UART1"},
        },
    )
    write_pcb_patch(
        rev_a_dir,
        PcbPatch(
            tracks=[
                TrackSpec(net="VDD24V", layer_id=1, x1=150, y1=500, x2=450, y2=500, width=24.0),
                TrackSpec(net="MCU_ADC0", layer_id=1, x1=510, y1=500, x2=1145, y2=575, width=8.0),
            ]
        ),
    )

    _build_eprj3_from_design(_make_case3_design("rev_b"), case_dir / "design_rev_b.json", rev_b_dir)
    _patch_eprj3_component_attrs(
        rev_b_dir,
        {
            "R1": {"Supplier Part": "C25803", "Manufacturer Part": "0603WAF1003T5E", "Value": "100kΩ"},
            "R2": {"Supplier Part": "C25804", "Manufacturer Part": "0603WAF1002T5E", "Value": "10kΩ"},
            "C1": {"Supplier Part": "C15849", "Manufacturer Part": "CL10A105KA8NNNC", "Value": "1uF"},
            "R3": {"Supplier Part": "C22787", "Manufacturer Part": "0603WAF1200T5E", "Value": "120Ω"},
            "U1": {"Supplier Part": "C36869", "Manufacturer Part": "STM32F407ZET6", "Value": "STM32F407ZET6"},
            "J1": {"Supplier Part": "C8465", "Manufacturer Part": "KF301-2P", "Value": "24V_IN"},
            "J2": {"Supplier Part": "C8465", "Manufacturer Part": "PH2.0-2P", "Value": "UART1"},
        },
    )
    write_pcb_patch(
        rev_b_dir,
        PcbPatch(
            tracks=[
                TrackSpec(net="VDD24V", layer_id=1, x1=150, y1=500, x2=450, y2=500, width=30.0),
                TrackSpec(net="MCU_ADC0", layer_id=1, x1=510, y1=500, x2=900, y2=500, width=8.0),
                TrackSpec(net="MCU_ADC0", layer_id=1, x1=900, y1=500, x2=1145, y2=575, width=8.0),
                TrackSpec(net="MCU_CAN1_TX", layer_id=1, x1=1355, y1=425, x2=1280, y2=260, width=10.0),
                TrackSpec(net="MCU_CAN1_RX", layer_id=1, x1=1145, y1=425, x2=1220, y2=260, width=10.0),
            ]
        ),
    )


def _make_case4_design(variant: str) -> dict[str, Any]:
    return {
        "name": f"open_4layer_iot_signoff_{variant}",
        "notes": [
            f"Competition Case 4 ({variant}): Open-source 4-layer Industrial IoT RF/EMC Sign-Off Board",
            "Demonstrates fourth-order RF stub, 3W crosstalk, JLCPCB free-via, ground-stitch & multi-ring silkscreen solver",
        ],
        "board": {"width": 2400, "height": 1500, "layers": 4},
        "powers": {"VCC5V": "up", "VCC3V3": "up", "GND": "down"},
        "blocks": [
            {"title": "MCU & CLOCK", "parts": ["U1", "C1", "R1", "R2"]},
            {"title": "RF 50-OHM FRONT-END", "parts": ["J1", "C2"]},
            {"title": "IO INTERFACE & HV RELAY", "parts": ["J2", "RLY1", "J3"]},
        ],
        "parts": [
            {
                "id": "U1",
                "symbol": {
                    "name": "OPEN_IOT_MCU_8P",
                    "designator": "U",
                    "pitch": 30,
                    "pinoutSource": "open-source generic 4-layer IoT reference controller pinout",
                    "pins": [
                        "1:VCC3V3",
                        "2:GND",
                        "3:ANT_MAIN",
                        "4:MCU_ETH_CLK",
                        "5:MCU_UART_TX",
                        "6:MCU_4G_PWRKEY",
                        "7:RLY_DRV",
                        "8:VCC5V",
                    ],
                },
                "footprint": {
                    "name": "SOIC-8",
                    "designator": "U",
                    "pads": [
                        [1, -105, 75, 55, 24],
                        [2, -105, 25, 55, 24],
                        [3, -105, -25, 55, 24],
                        [4, -105, -75, 55, 24],
                        [5, 105, -75, 55, 24],
                        [6, 105, -25, 55, 24],
                        [7, 105, 25, 55, 24],
                        [8, 105, 75, 55, 24],
                    ],
                    "outline": [-140, -110, 140, 110],
                },
                "value": "OPEN_MCU_IOT",
                "pins": {
                    "1": "VCC3V3",
                    "2": "GND",
                    "3": "ANT_MAIN",
                    "4": "MCU_ETH_CLK",
                    "5": "MCU_UART_TX",
                    "6": "MCU_4G_PWRKEY",
                    "7": "RLY_DRV",
                    "8": "VCC5V",
                },
            },
            {
                "id": "J1",
                "symbol": {"name": "RF_SMA_2P", "designator": "J", "pitch": 30, "pins": ["1:ANT_MAIN", "2:GND"]},
                "footprint": {
                    "name": "HDR_2P",
                    "designator": "J",
                    "pads": [[1, -50, 0, 60, 60], [2, 50, 0, 60, 60]],
                    "outline": [-90, -50, 90, 50],
                },
                "value": "RF_ANT_50R",
                "pins": {"1": "ANT_MAIN", "2": "GND"},
            },
            {
                "id": "J2",
                "symbol": {
                    "name": "IO_BUS_4P",
                    "designator": "J",
                    "pitch": 30,
                    "pins": ["1:MCU_ETH_CLK", "2:MCU_UART_TX", "3:MCU_4G_PWRKEY", "4:GND"],
                },
                "footprint": {
                    "name": "HDR_4P",
                    "designator": "J",
                    "pads": [[1, -150, 0, 60, 60], [2, -50, 0, 60, 60], [3, 50, 0, 60, 60], [4, 150, 0, 60, 60]],
                    "outline": [-190, -50, 190, 50],
                },
                "value": "COMM_HDR",
                "pins": {"1": "MCU_ETH_CLK", "2": "MCU_UART_TX", "3": "MCU_4G_PWRKEY", "4": "GND"},
            },
            {
                "id": "C1",
                "symbol": "CAP",
                "footprint": "C0603",
                "value": "100nF",
                "pins": {"1": "VCC3V3", "2": "GND"},
            },
            {
                "id": "C2",
                "symbol": "CAP",
                "footprint": "C0603",
                "value": "10pF",
                "pins": {"1": "ANT_MAIN", "2": "GND"},
            },
            {
                "id": "R1",
                "symbol": "RES",
                "footprint": "R0603",
                "value": "10k",
                "pins": {"1": "MCU_UART_TX", "2": "VCC3V3"},
            },
            {
                "id": "R2",
                "symbol": "RES",
                "footprint": "R0603",
                "value": "10k",
                "pins": {"1": "MCU_4G_PWRKEY", "2": "GND"},
            },
            {
                "id": "RLY1",
                "symbol": {
                    "name": "RELAY_AC_4P",
                    "designator": "RLY",
                    "pitch": 30,
                    "pins": ["1:VCC5V", "2:RLY_DRV", "3:AC_L_IN", "4:AC_LOAD_OUT"],
                },
                "footprint": {
                    "name": "RELAY_4P",
                    "designator": "RLY",
                    "pads": [[1, -120, -60, 60, 60], [2, -120, 60, 60, 60], [3, 120, 60, 60, 60], [4, 120, -60, 60, 60]],
                    "outline": [-160, -100, 160, 100],
                },
                "value": "RELAY_250VAC",
                "pins": {"1": "VCC5V", "2": "RLY_DRV", "3": "AC_L_IN", "4": "AC_LOAD_OUT"},
            },
            {
                "id": "J3",
                "symbol": {"name": "MAINS_2P", "designator": "J", "pitch": 30, "pins": ["1:AC_L_IN", "2:AC_LOAD_OUT"]},
                "footprint": {
                    "name": "MAINS_2P",
                    "designator": "J",
                    "pads": [[1, 0, 60, 70, 70], [2, 0, -60, 70, 70]],
                    "outline": [-60, -110, 60, 110],
                },
                "value": "AC_220V_OUT",
                "pins": {"1": "AC_L_IN", "2": "AC_LOAD_OUT"},
            },
        ],
        "pcb": {
            "mode": "placed-only",
            "place": {
                "U1": [900, 780, 0],
                "C1": [680, 920, 0],
                "C2": [460, 1080, 0],
                "J1": [260, 1180, 0],
                "R1": [1160, 1040, 0],
                "R2": [1160, 880, 0],
                "J2": [1460, 420, 0],
                "RLY1": [1940, 1060, 0],
                "J3": [2160, 1060, 0],
            },
        },
    }


def build_case4_4layer_industrial_signoff() -> None:
    """Case 4: Open-source 4-layer IoT Sign-Off Benchmark (Before vs After 4th-Order Remediation)."""
    case_dir = EXAMPLES_ROOT / "case4-4layer-industrial-signoff"
    before_dir = case_dir / "before_signoff"
    after_dir = case_dir / "after_signoff"

    # 1. BEFORE_SIGNOFF: intentional RF open stub, 3W crosstalk, paid microvia, 0-via floating GND pour, messy silkscreen
    _build_eprj3_from_design(_make_case4_design("before"), case_dir / "design_before.json", before_dir)
    _enable_4layer_stackup(before_dir)
    docs_b = load_project_docs(before_dir)
    pcb_b = parse_pcb_from_docs(docs_b)
    u1_b = pcb_b.components["U1"]
    r1_b = pcb_b.components["R1"]
    c1_b = pcb_b.components["C1"]
    write_pcb_patch(
        before_dir,
        PcbPatch(
            placements={
                # Deliberately collide silkscreen onto SMD pads & off board edge
                "U1": PlacementUpdate(x=u1_b.x, y=u1_b.y, angle=u1_b.angle, layer_id=1, silk_x=u1_b.pads[0].x, silk_y=u1_b.pads[0].y, silk_angle=180.0),
                "R1": PlacementUpdate(x=r1_b.x, y=r1_b.y, angle=r1_b.angle, layer_id=1, silk_x=r1_b.pads[0].x, silk_y=r1_b.pads[0].y, silk_angle=0.0),
                "C1": PlacementUpdate(x=c1_b.x, y=c1_b.y, angle=c1_b.angle, layer_id=1, silk_x=15.0, silk_y=1495.0, silk_angle=0.0),
            },
            tracks=[
                # RF 50-ohm path anchored on J1.1 -> C2.1 -> U1.3 + 70 mil unanchored open-circuit T-stub (Gate S1 error)
                TrackSpec(net="ANT_MAIN", layer_id=1, x1=210.0, y1=1180.0, x2=432.44, y2=1080.0, width=13.5),
                TrackSpec(net="ANT_MAIN", layer_id=1, x1=432.44, y1=1080.0, x2=795.0, y2=755.0, width=13.5),
                TrackSpec(net="ANT_MAIN", layer_id=1, x1=432.44, y1=1080.0, x2=432.44, y2=1150.0, width=13.5),
                # 3W parallel crosstalk violation: 420 mil parallel run at 10 mil edge gap (< 3 * 8 = 24 mil)
                TrackSpec(net="MCU_UART_TX", layer_id=1, x1=960, y1=560, x2=1420, y2=560, width=8.0),
                TrackSpec(net="MCU_4G_PWRKEY", layer_id=1, x1=960, y1=578, x2=1420, y2=578, width=8.0),
                # High-speed clock routed to L4 via a paid microvia
                TrackSpec(net="MCU_ETH_CLK", layer_id=1, x1=950, y1=720, x2=1260, y2=720, width=8.0),
                TrackSpec(net="MCU_ETH_CLK", layer_id=2, x1=1260, y1=720, x2=1460, y2=460, width=8.0),
                # 220VAC mains loop on isolated east island
                TrackSpec(net="AC_L_IN", layer_id=1, x1=1940, y1=1110, x2=2160, y2=1110, width=30.0),
                TrackSpec(net="AC_LOAD_OUT", layer_id=1, x1=1940, y1=1010, x2=2160, y2=1010, width=30.0),
            ],
            vias=[
                # Sub-24/12 mil paid microvia + missing GND companion return via
                ViaSpec(net="MCU_ETH_CLK", x=1260, y=720, via_d=16.0, hole_d=8.0),
            ],
            pours=[
                # Floating L2 GND pour with 0 interlayer vias (Gate S5 error)
                PourSpec(net="GND", layer_id=15, polygon=[(80, 80), (1760, 80), (1760, 1420), (80, 1420)], name="L2_GND_MAIN", order=1),
            ],
            regions=[
                RegionSpec(layer_id=15, polygon=[(1820, 860), (2340, 860), (2340, 1340), (1820, 1340)], prohibit_types=["POUR", "TRACK"], name="HV_ISOLATION_L2"),
            ],
        ),
    )

    # 2. AFTER_SIGNOFF: zero RF stub, 6W crosstalk separation, 24.2/12.1 free via, ready for live `ground-stitch` + `pcb-silk`
    _build_eprj3_from_design(_make_case4_design("after"), case_dir / "design_after.json", after_dir)
    _enable_4layer_stackup(after_dir)
    write_pcb_patch(
        after_dir,
        PcbPatch(
            tracks=[
                # Coaxial 13.5 mil 50-ohm RF path anchored cleanly J1.1 -> C2.1 -> U1.3 with 0.0 mil stub
                TrackSpec(net="ANT_MAIN", layer_id=1, x1=210.0, y1=1180.0, x2=432.44, y2=1080.0, width=13.5),
                TrackSpec(net="ANT_MAIN", layer_id=1, x1=432.44, y1=1080.0, x2=795.0, y2=755.0, width=13.5),
                # Separated >= 6W (56 mil edge gap) signal traces
                TrackSpec(net="MCU_UART_TX", layer_id=1, x1=960, y1=520, x2=1420, y2=520, width=8.0),
                TrackSpec(net="MCU_4G_PWRKEY", layer_id=1, x1=960, y1=584, x2=1420, y2=584, width=8.0),
                # High-speed clock on free 24.2/12.1 mil via
                TrackSpec(net="MCU_ETH_CLK", layer_id=1, x1=950, y1=720, x2=1260, y2=720, width=8.0),
                TrackSpec(net="MCU_ETH_CLK", layer_id=2, x1=1260, y1=720, x2=1460, y2=460, width=8.0),
                # 220VAC mains loop with >= 140 mil HV clearance across all layers
                TrackSpec(net="AC_L_IN", layer_id=1, x1=1940, y1=1110, x2=2160, y2=1110, width=30.0),
                TrackSpec(net="AC_LOAD_OUT", layer_id=1, x1=1940, y1=1010, x2=2160, y2=1010, width=30.0),
            ],
            vias=[
                ViaSpec(net="MCU_ETH_CLK", x=1260, y=720, via_d=24.2, hole_d=12.1),
                ViaSpec(net="VCC3V3", x=760, y=920, via_d=24.2, hole_d=12.1),
            ],
            pours=[
                PourSpec(net="GND", layer_id=15, polygon=[(80, 80), (1760, 80), (1760, 1420), (80, 1420)], name="L2_GND_MAIN", order=1),
                PourSpec(net="VCC3V3", layer_id=16, polygon=[(360, 360), (1560, 360), (1560, 1240), (360, 1240)], name="L3_PWR_3V3", order=2),
            ],
            regions=[
                RegionSpec(layer_id=15, polygon=[(1820, 860), (2340, 860), (2340, 1340), (1820, 1340)], prohibit_types=["POUR", "TRACK", "VIA"], name="HV_ISOLATION_L2"),
                RegionSpec(layer_id=16, polygon=[(1820, 860), (2340, 860), (2340, 1340), (1820, 1340)], prohibit_types=["POUR", "TRACK", "VIA"], name="HV_ISOLATION_L3"),
            ],
        ),
    )


def main() -> None:
    build_case1_555_breath_led()
    print("[OK] Built Case 1: examples/case1-555-typec-breath-led/board_eprj3")
    build_case2_4layer_mcu_emc_audit()
    print("[OK] Built Case 2: examples/case2-4layer-mcu-emc-audit/{faulty_board,fixed_board}")
    build_case3_industrial_io_spice_handoff()
    print("[OK] Built Case 3: examples/case3-industrial-io-spice-handoff/{rev_a,rev_b}")
    build_case4_4layer_industrial_signoff()
    print("[OK] Built Case 4: examples/case4-4layer-industrial-signoff/{before_signoff,after_signoff}")


if __name__ == "__main__":
    main()
