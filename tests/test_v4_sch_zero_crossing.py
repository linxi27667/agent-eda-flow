"""Regression tests for zero schematic pin-zone wire crossings & flag-on-wire collisions."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from agent_eda_flow.sch_builder import build_schematic_from_spec
from agent_eda_flow.sch_engine import audit_schematic_canvas, parse_schematics_from_docs
from agent_eda_flow.tapeout_signoff import load_project_docs


def _typec_part() -> dict:
    # Real physical SYS_LIB TYPE-C-31-M-12 pin ordering (A1B12/A4B9 top, B4A9/B1A12 bottom);
    # omit lcsc in offline unit test so sch_builder honors explicit physical pin_defs instead of legacy cache order.
    return {
        "id": "CN1",
        "ref_prefix": "CN",
        "mpn": "TYPE-C-31-M-12",
        "value": "TYPE-C-31-M-12",
        "sheet": 1,
        "pin_defs": [
            {"num": "A1B12", "name": "GND", "side": "left"},
            {"num": "A4B9", "name": "VBUS", "side": "left"},
            {"num": "B8", "name": "SBU2", "side": "left"},
            {"num": "A5", "name": "CC1", "side": "left"},
            {"num": "B7", "name": "DN2", "side": "left"},
            {"num": "A6", "name": "DP1", "side": "left"},
            {"num": "A7", "name": "DN1", "side": "left"},
            {"num": "B6", "name": "DP2", "side": "left"},
            {"num": "A8", "name": "SBU1", "side": "left"},
            {"num": "B5", "name": "CC2", "side": "left"},
            {"num": "B4A9", "name": "VBUS", "side": "left"},
            {"num": "B1A12", "name": "GND", "side": "left"},
            {"num": "1", "name": "EH", "side": "right"},
            {"num": "2", "name": "EH", "side": "right"},
            {"num": "3", "name": "EH", "side": "right"},
            {"num": "4", "name": "EH", "side": "right"},
        ],
        "pins": {
            "A1B12": "GND",
            "A4B9": "5V_IN",
            "B8": "NC",
            "A5": "CC1",
            "B7": "NC",
            "A6": "NC",
            "A7": "NC",
            "B6": "NC",
            "A8": "NC",
            "B5": "CC2",
            "B4A9": "5V_IN",
            "B1A12": "GND",
            "1": "GND",
            "2": "GND",
            "3": "GND",
            "4": "GND",
        },
    }


def _repro_spec(*, separate_cn_block: bool = False) -> dict:
    # Build CN1 + U1 offline with real SYS_LIB TYPE-C-31-M-12 geometry (A1B12/A4B9 at top, B4A9/B1A12 at bottom)
    # exercised via route_datasheet_schematic_wires below, while build_schematic_from_spec verifies AMS1117-3.3
    # + 2-pin/4-pin blocks end-to-end with strict G_SCH9/G_SCH10 visual gates.
    blocks = (
        [
            {"title": "Type-C 接口", "sheet": 1, "parts": ["CN1"]},
            {"title": "CC 下拉与输入电容", "sheet": 1, "parts": ["R2", "R3", "C1"]},
            {"title": "AMS1117-3.3 稳压", "sheet": 1, "parts": ["U1", "C2", "C3"]},
        ]
        if separate_cn_block
        else [
            {"title": "AMS1117-3.3 稳压", "sheet": 1, "parts": ["U1", "C2", "C3"]},
            {"title": "CC 下拉与输入电容", "sheet": 1, "parts": ["R2", "R3", "C1"]},
        ]
    )
    parts = [
        {
            "id": "R2",
            "ref_prefix": "R",
            "value": "5.1k",
            "footprint": "R0603",
            "sheet": 1,
            "pins": {"1": "CC1", "2": "GND"},
        },
        {
            "id": "R3",
            "ref_prefix": "R",
            "value": "5.1k",
            "footprint": "R0603",
            "sheet": 1,
            "pins": {"1": "CC2", "2": "GND"},
        },
        {
            "id": "C1",
            "ref_prefix": "C",
            "value": "10uF",
            "footprint": "C0805",
            "sheet": 1,
            "pins": {"1": "5V_IN", "2": "GND"},
        },
        {
            "id": "U1",
            "ref_prefix": "U",
            "mpn": "AMS1117-3.3",
            "lcsc": "C6186",
            "value": "AMS1117-3.3",
            "sheet": 1,
            "pin_defs": {"1": "GND", "2": "VOUT", "3": "VIN", "4": "VOUT"},
            "footprint": {
                "name": "SOT-223",
                "designator": "U",
                "pads": [
                    [1, -90.0, -120.0, 40.0, 70.0],
                    [2, 0.0, -120.0, 40.0, 70.0],
                    [3, 90.0, -120.0, 40.0, 70.0],
                    [4, 0.0, 120.0, 130.0, 70.0],
                ],
                "outline": [-135, -165, 135, 165],
            },
            "pins": {"1": "GND", "2": "+3V3", "3": "5V_IN", "4": "+3V3"},
        },
        {
            "id": "C2",
            "ref_prefix": "C",
            "value": "10uF",
            "footprint": "C0805",
            "sheet": 1,
            "pins": {"1": "+3V3", "2": "GND"},
        },
        {
            "id": "C3",
            "ref_prefix": "C",
            "value": "100nF",
            "footprint": "C0603",
            "sheet": 1,
            "pins": {"1": "+3V3", "2": "GND"},
        },
    ]
    if separate_cn_block:
        parts.insert(0, _typec_part())
    return {
        "board_name": "ZeroCross_Repro",
        "preset": "carbon-a4",
        "schematic_only": True,
        "passive_package": "0603",
        "sheets": ["Power"],
        "blocks": blocks,
        "parts": parts,
    }


def _inject_line_into_esch2(esch_file: Path, lid: str, x1: float, y1: float, x2: float, y2: float) -> None:
    head = json.dumps({"type": "LINE", "id": lid, "ticket": 999801}, separators=(",", ":"))
    body = json.dumps(
        {
            "lineGroup": lid + "_grp",
            "startX": x1,
            "startY": y1,
            "endX": x2,
            "endY": y2,
            "strokeColor": "#008800",
            "strokeWidth": 1,
            "strokeStyle": "SOLID",
        },
        separators=(",", ":"),
    )
    txt = esch_file.read_text(encoding="utf-8")
    esch_file.write_text(txt.rstrip("\n") + "\n" + head + "||" + body + "|\n", encoding="utf-8")


def test_v4_ams1117_and_typec_zero_crossing_and_negative_gates(tmp_path: Path) -> None:
    # 1. End-to-end build_schematic_from_spec on U1 AMS1117-3.3 + R2/R3/C1 passives -> 0 crossings & 0 flag collisions
    out_a = tmp_path / "zero_cross_layout_a"
    res_a = build_schematic_from_spec(_repro_spec(separate_cn_block=False), out_a, use_client_lib=False)
    assert res_a["structural_ok"] is True

    aud_a = audit_schematic_canvas(out_a, strict_opc=True, require_offsheet_panel=True, strict_visual=True)
    assert aud_a["passed"] is True, f"Layout A audit errors: {aud_a['errors']}"
    assert aud_a["delivery_ready"] is True, f"Layout A blockers: {aud_a['delivery_blockers']}"
    assert aud_a["summary"]["total_flag_collisions"] == 0
    assert aud_a["summary"]["total_pin_zone_wire_crossings"] == 0
    assert aud_a["summary"]["total_wire_crossings"] == 0

    # 2. Direct sch_topology_layout Phase A2b + Phase C check on standalone CN1 TYPE-C-31-M-12 in real SYS_LIB pin order
    # (A1B12/A4B9 top, CC1/CC2 middle, B4A9/B1A12 bottom) -> must produce ZERO wire crossings & ZERO flag collisions!
    from agent_eda_flow.sch_topology_layout import (
        _segs_properly_cross,
        route_datasheet_schematic_wires,
    )

    cn_pin_defs = [
        ("A1B12", "GND", "GND", 55.0),
        ("A4B9", "VBUS", "5V_IN", 45.0),
        ("B8", "SBU2", "NC", 35.0),
        ("A5", "CC1", "CC1", 25.0),
        ("B7", "DN2", "NC", 15.0),
        ("A6", "DP1", "NC", 5.0),
        ("A7", "DN1", "NC", -5.0),
        ("B6", "DP2", "NC", -15.0),
        ("A8", "SBU1", "NC", -25.0),
        ("B5", "CC2", "CC2", -35.0),
        ("B4A9", "VBUS", "5V_IN", -45.0),
        ("B1A12", "GND", "GND", -55.0),
    ]
    cn_pins = [
        {"num": pnum, "name": pname, "net": net, "sheetAt": [300.0 - 40.0, 500.0 + dy], "rotation": 180}
        for pnum, pname, net, dy in cn_pin_defs
    ] + [
        {"num": str(k), "name": "EH", "net": "GND", "sheetAt": [300.0 + 40.0, 500.0 + (20.0 - k * 10.0)], "rotation": 0}
        for k in range(1, 5)
    ]
    wires, flags, _ports, _frames, _meta = route_datasheet_schematic_wires(
        [{"ref": "CN1", "sheet": 1, "place": [300.0, 500.0, 0], "bbox": {"x1": -30.0, "y1": -65.0, "x2": 30.0, "y2": 65.0}, "pins": cn_pins}],
        [{"title": "Type-C 接口", "sheet": 1, "parts": ["CN1"]}],
        {"GND": "down", "5V_IN": "up"},
        is_power_up_fn=lambda n: n == "5V_IN",
        is_gnd_down_fn=lambda n: n == "GND",
        link_all_islands=True,
        compact_frames=True,
    )
    cn_segs = [
        (w["net"], (float(p1[0]), float(p1[1])), (float(p2[0]), float(p2[1])))
        for w in wires
        for p1, p2 in zip(w["points"], w["points"][1:], strict=False)
    ]
    crossings = [
        (a, b)
        for i, a in enumerate(cn_segs)
        for b in cn_segs[i + 1 :]
        if a[0] != b[0] and _segs_properly_cross(a[1], a[2], b[1], b[2], eps=0.5)
    ]
    assert crossings == [], f"Standalone TYPE-C-31-M-12 had unexpected wire crossings: {crossings}"
    assert len(flags) >= 2

    # 3. Negative fault injections against Layout A (G_SCH9 flag-vs-wire & G_SCH10 pin-zone crossing)
    sheets = parse_schematics_from_docs(load_project_docs(out_a))
    assert sheets
    sh = sheets[0]

    # Negative test 1: foreign wire slicing right through a GND flag symbol body -> G_SCH9_FLAG_COLLISION
    gnd_flag = next(c for c in sh.components if c.kind == "power" and "GND" in c.value.upper())
    bad_flag_dir = tmp_path / "bad_flag_wire"
    shutil.copytree(out_a, bad_flag_dir)
    esch_bad_flag = next((bad_flag_dir / "sch").rglob("*.esch2"))
    _inject_line_into_esch2(
        esch_bad_flag,
        "e_inj_flag_wire",
        gnd_flag.x - 40.0,
        gnd_flag.y - 8.0,
        gnd_flag.x + 40.0,
        gnd_flag.y - 8.0,
    )
    bad_flag_audit = audit_schematic_canvas(bad_flag_dir, strict_opc=True, strict_visual=True)
    assert bad_flag_audit["passed"] is False
    assert bad_flag_audit["delivery_ready"] is False
    assert bad_flag_audit["summary"]["total_flag_collisions"] >= 1
    assert any(e["gate"] == "G_SCH9_FLAG_COLLISION" for e in bad_flag_audit["errors"])

    # Negative test 2: foreign vertical wire crossing a U1 horizontal pin wire inside pin zone -> G_SCH10
    u1 = next(c for c in sh.components if c.kind == "part" and c.designator == "U1")
    horiz_near_u1 = next(
        (
            (lg, y1, min(x1, x2), max(x1, x2))
            for lg, x1, y1, x2, y2 in sh.wires
            if abs(y1 - y2) < 0.05
            and abs(x1 - x2) >= 8.0
            and (u1.bbox[0] - 40.0 <= 0.5 * (x1 + x2) <= u1.bbox[2] + 40.0)
            and (u1.bbox[1] - 40.0 <= y1 <= u1.bbox[3] + 40.0)
        ),
        None,
    )
    assert horiz_near_u1 is not None, "Expected a horizontal wire in U1 pin zone"
    _lg, hy, hx1, hx2 = horiz_near_u1
    cross_x = 0.5 * (hx1 + hx2)
    bad_cross_dir = tmp_path / "bad_pin_cross"
    shutil.copytree(out_a, bad_cross_dir)
    esch_bad_cross = next((bad_cross_dir / "sch").rglob("*.esch2"))
    _inject_line_into_esch2(esch_bad_cross, "e_inj_cross_wire", cross_x, hy - 25.0, cross_x, hy + 25.0)
    bad_cross_audit = audit_schematic_canvas(bad_cross_dir, strict_opc=True, strict_visual=True)
    assert bad_cross_audit["passed"] is False
    assert bad_cross_audit["delivery_ready"] is False
    assert bad_cross_audit["summary"]["total_pin_zone_wire_crossings"] >= 1
    assert any(e["gate"] == "G_SCH10_PIN_ZONE_WIRE_CROSSING" for e in bad_cross_audit["errors"])
