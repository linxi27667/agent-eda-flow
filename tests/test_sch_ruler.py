"""Unit and end-to-end tests for the 0-Token deterministic schematic layout ruler (`sch_ruler.py`)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agent_eda_flow import cli, mcp_server
from agent_eda_flow.eprj3_parser import load_project_docs
from agent_eda_flow.sch_engine import audit_schematic_canvas, parse_schematics_from_docs
from agent_eda_flow.sch_ruler import (
    SCHEMA,
    PartGeom,
    PinGeom,
    compose_schematic,
    compose_schematic_design,
    orient_2pin,
)

NODE = pytest.mark.skipif(not shutil.which("node"), reason="Node required for V4 writer")


def _r_part(ref: str, value: str, n1: str, n2: str, *, sym: str = "RES", fp: str = "R0603") -> dict:
    return {
        "id": ref,
        "symbol": sym,
        "footprint": fp,
        "mpn": f"MPN_{ref}",
        "lcsc": "C25804",
        "value": value,
        "displayValue": False,
        "pins": {"1": n1, "2": n2},
    }


def _c_part(ref: str, value: str, n1: str, n2: str) -> dict:
    return _r_part(ref, value, n1, n2, sym="CAP", fp="C0603")


def _d_part(ref: str, value: str, n1: str, n2: str) -> dict:
    return _r_part(ref, value, n1, n2, sym="DIODE", fp="SMA")


def _l_part(ref: str, value: str, n1: str, n2: str) -> dict:
    return _r_part(ref, value, n1, n2, sym="IND", fp="L0603")


def _ic_part(ref: str, name: str, pins_def: list[dict], pin_nets: dict[str, str]) -> dict:
    pads = [[p["num"], i * 20, 0, 12, 16] for i, p in enumerate(pins_def)]
    return {
        "id": ref,
        "symbol": {
            "name": name,
            "designator": "U",
            "pitch": 20 if len(pins_def) <= 4 else 100,
            "halfW": 130,
            "pins": pins_def,
        },
        "footprint": {
            "name": f"FP_{ref}",
            "designator": "U",
            "pads": pads,
            "outline": [-30, -30, max(30, len(pins_def) * 20), 30],
        },
        "mpn": name,
        "lcsc": "C44377",
        "value": name,
        "pins": pin_nets,
    }


def _assert_all_grid10(design: dict) -> None:
    sch = design["sch"]
    for w in sch["wires"]:
        pts = w["points"]
        for x, y in pts:
            assert x % 10 == 0 and y % 10 == 0, f"Off grid-10 wire vertex: {w}"
        seg_len = abs(pts[1][0] - pts[0][0]) + abs(pts[1][1] - pts[0][1])
        assert seg_len >= 10, f"Micro-stub wire detected (<10 units): {w}"
    for fl in sch["flags"]:
        x, y = fl["at"]
        assert x % 10 == 0 and y % 10 == 0, f"Off grid-10 flag: {fl}"
    for po in sch["ports"]:
        x, y = po["at"]
        assert x % 10 == 0 and y % 10 == 0, f"Off grid-10 port: {po}"
    for k, rect in sch["frames"].items():
        for v in rect:
            assert v % 10 == 0, f"Off grid-10 frame {k}: {rect}"


def test_orient_2pin_all_four_rotations_and_fail_fast() -> None:
    pg_h = PartGeom(
        ref="D1",
        part={"id": "D1"},
        bbox=(-10.0, -5.0, 10.0, 5.0),
        pins={
            "1": PinGeom("1", "A", "VIN", -20.0, 0.0, 0.0, 10.0, -1, 0),
            "2": PinGeom("2", "K", "VOUT", 20.0, 0.0, 180.0, 10.0, 1, 0),
        },
        pin_order=["1", "2"],
    )
    assert orient_2pin(pg_h, "H", "VIN", "VOUT") == (0, "1", "2")
    assert orient_2pin(pg_h, "H", "VOUT", "VIN") == (180, "2", "1")
    assert orient_2pin(pg_h, "V", "VOUT", "VIN") == (90, "2", "1")
    assert orient_2pin(pg_h, "V", "VIN", "VOUT") == (270, "1", "2")

    with pytest.raises(ValueError, match="Cannot orient 2-pin part D1"):
        orient_2pin(pg_h, "H", "VIN", "WRONG_NET")


@NODE
def test_series_chain_shunts_cap_comb_divider_grid10_and_strict_audit(tmp_path: Path) -> None:
    spec = {
        "schema": SCHEMA,
        "name": "RulerPassivesDemo",
        "sheets": 1,
        "sheetNames": ["01_电源入口与分压退耦"],
        "power_rails": ["24V_IN", "24V_PROT", "3V3_SYS"],
        "gnd_rails": ["GND"],
        "parts": [
            _r_part("F1", "3A", "24V_IN", "24V_FUSED", sym="FUSE"),
            _d_part("D1", "SMBJ33CA", "24V_FUSED", "GND"),
            _d_part("D2", "SS510", "24V_FUSED", "24V_PROT"),
            _c_part("C1", "10uF/50V", "24V_PROT", "GND"),
            _c_part("C2", "100nF", "24V_PROT", "GND"),
            _c_part("C10", "100nF", "3V3_SYS", "GND"),
            _c_part("C11", "10uF", "3V3_SYS", "GND"),
            _c_part("C12", "1uF", "3V3_SYS", "GND"),
            _r_part("R1", "10k", "3V3_SYS", "RESET_N"),
            _r_part("R2", "10k", "RESET_N", "GND"),
            _c_part("C9", "100nF", "RESET_N", "GND"),
        ],
        "blocks": [
            {
                "sheet": 1,
                "title": "01_24V输入防反与浪涌保护",
                "row": 0,
                "col": 0,
                "items": [
                    {
                        "type": "series_chain",
                        "refs": ["F1", "D2"],
                        "shunts": [
                            {"net": "24V_FUSED", "ref": "D1", "to": "GND", "dir": "down"},
                            {"net": "24V_PROT", "refs": ["C1", "C2"], "to": "GND", "dir": "down"},
                        ],
                    }
                ],
            },
            {
                "sheet": 1,
                "title": "02_3V3退耦电容梳",
                "row": 1,
                "col": 0,
                "items": [
                    {
                        "type": "cap_comb",
                        "refs": ["C10", "C11", "C12"],
                        "rail": "3V3_SYS",
                        "gnd": "GND",
                    }
                ],
            },
            {
                "sheet": 1,
                "title": "03_复位分压滤波",
                "row": 1,
                "col": 1,
                "items": [
                    {
                        "type": "divider",
                        "top_ref": "R1",
                        "bot_ref": "R2",
                        "shunt_cap": "C9",
                        "tap_side": "right",
                        "tap_terminal": "none",
                    }
                ],
            },
        ],
    }

    emit_path = tmp_path / "demo_design.json"
    out_dir = tmp_path / "demo_proj"
    res = compose_schematic(spec, emit_design=emit_path, out=out_dir)

    assert res["ok"] is True
    assert res["erc"] == {"errors": 0, "warnings": 0}
    assert res["canvas"]["passed"] is True
    assert res["canvas"]["delivery_ready"] is True
    assert res["canvas"]["errors"] == []

    design = json.loads(emit_path.read_text(encoding="utf-8"))
    _assert_all_grid10(design)
    # Every passive auto-enabled displayValue=True
    assert all(p["displayValue"] is True for p in design["parts"])
    # All power/GND rails use native flags, zero OPCs on single-sheet power/GND
    assert design["sch"]["ports"] == []
    assert any(fl["net"] == "GND" and fl["kind"] == "down" for fl in design["sch"]["flags"])
    assert any(fl["net"] == "3V3_SYS" and fl["kind"] == "up" for fl in design["sch"]["flags"])
    # Explicit T-junction splitting on cap_comb 3V3_SYS rail (2 horizontal segments + 3 vertical drops + 1 flag stub)
    v33_wires = [w for w in design["sch"]["wires"] if w["net"] == "3V3_SYS"]
    assert len(v33_wires) >= 5

    # Full strict canvas audit G_SCH1..16 == 0
    aud = audit_schematic_canvas(out_dir, strict_opc=True, strict_visual=True)
    assert aud["passed"] is True
    assert aud["delivery_ready"] is True
    s = aud["summary"]
    for key in (
        "total_text_collisions",
        "total_wire_text_hits",
        "total_flag_collisions",
        "total_pin_zone_wire_crossings",
        "total_wire_through_symbol_hits",
        "total_box_border_clips",
        "total_title_block_overlaps",
        "total_intra_sheet_opc_soup_hits",
        "total_power_rail_opc_abuse_hits",
        "total_generic_placeholder_values",
        "total_blank_or_unstandardized_symbols",
    ):
        assert s[key] == 0, f"{key} != 0: {aud['errors']}"


@NODE
def test_ic_fanout_bridge_series_shunt_cross_sheet_opc_and_cell_row(tmp_path: Path) -> None:
    u1_pins = [
        {"num": "1", "name": "BOOT", "side": "L"},
        {"num": "2", "name": "VIN", "side": "L"},
        {"num": "3", "name": "EN", "side": "L"},
        {"num": "4", "name": "RT", "side": "L"},
        {"num": "5", "name": "GND", "side": "L"},
        {"num": "6", "name": "SW", "side": "R"},
        {"num": "7", "name": "PG", "side": "R"},
    ]
    u2_pins = [
        {"num": "1", "name": "VDD", "side": "L"},
        {"num": "2", "name": "PG_IN", "side": "L"},
        {"num": "3", "name": "GND", "side": "L"},
        {"num": "4", "name": "LED_DRV", "side": "R"},
    ]
    spec = {
        "schema": SCHEMA,
        "name": "TwoSheetIcFanout",
        "sheets": 2,
        "sheetNames": ["01_同步降压", "02_主控与状态灯"],
        "power_rails": ["24V_PROT", "5V0_SYS"],
        "gnd_rails": ["GND"],
        "parts": [
            _ic_part(
                "U1",
                "BUCK_IC",
                u1_pins,
                {
                    "1": "BOOT_N",
                    "2": "24V_PROT",
                    "3": "24V_PROT",
                    "4": "RT_SET",
                    "5": "GND",
                    "6": "SW_5V",
                    "7": "PWR_GOOD",
                },
            ),
            _c_part("C3", "100nF", "BOOT_N", "SW_5V"),
            _r_part("R3", "10k", "RT_SET", "GND"),
            _l_part("L1", "10uH", "SW_5V", "5V0_SYS"),
            _c_part("C5", "22uF", "5V0_SYS", "GND"),
            _c_part("C6", "100nF", "5V0_SYS", "GND"),
            _ic_part(
                "U2",
                "MCU_MINI",
                u2_pins,
                {"1": "5V0_SYS", "2": "PWR_GOOD", "3": "GND", "4": "LED_CTL"},
            ),
            _r_part("R10", "330R", "LED_CTL", "LED_A"),
            _r_part("LED1", "RUN", "LED_A", "GND", sym="LED", fp="LED0603"),
            _r_part("R11", "1k", "5V0_SYS", "LED_P"),
            _r_part("LED2", "PWR", "LED_P", "GND", sym="LED", fp="LED0603"),
        ],
        "blocks": [
            {
                "sheet": 1,
                "title": "01_5V降压转换器",
                "items": [
                    {
                        "type": "ic_fanout",
                        "ref": "U1",
                        "pin_port_kinds": {"PWR_GOOD": "OUT"},
                        "attachments": [
                            {"kind": "bridge", "ref": "C3", "pin_a": "1", "pin_b": "6", "route": "below"},
                            {"kind": "shunt", "pin": "4", "ref": "R3", "to": "GND", "dir": "down"},
                            {
                                "kind": "series",
                                "pin": "6",
                                "ref": "L1",
                                "dx": 50,
                                "shunts": [
                                    {"ref": "C5", "to": "GND", "dir": "down"},
                                    {"ref": "C6", "to": "GND", "dir": "down"},
                                ],
                            },
                        ],
                    }
                ],
            },
            {
                "sheet": 2,
                "title": "02_控制核心",
                "row": 0,
                "col": 0,
                "items": [
                    {
                        "type": "ic_fanout",
                        "ref": "U2",
                        "pin_port_kinds": {"PWR_GOOD": "IN", "LED_CTL": "OUT"},
                    }
                ],
            },
            {
                "sheet": 2,
                "title": "03_双路状态灯",
                "row": 0,
                "col": 1,
                "items": [
                    {
                        "type": "cell_row",
                        "cells": [
                            {
                                "type": "series_chain",
                                "refs": ["R10", "LED1"],
                                "nets": ["LED_CTL", "LED_A", "GND"],
                                "start_port_kind": "IN",
                            },
                            {
                                "type": "divider",
                                "top_ref": "R11",
                                "bot_ref": "LED2",
                                "tap_side": "none",
                            },
                        ],
                    }
                ],
            },
        ],
    }

    emit_path = tmp_path / "ic_design.json"
    out_dir = tmp_path / "ic_proj"
    res = compose_schematic(spec, emit_design=emit_path, out=out_dir)

    assert res["ok"] is True
    assert res["erc"] == {"errors": 0, "warnings": 0}
    assert res["canvas"]["delivery_ready"] is True
    assert res["canvas"]["errors"] == []

    design = json.loads(emit_path.read_text(encoding="utf-8"))
    _assert_all_grid10(design)
    # Only cross-sheet/cross-block signal nets (PWR_GOOD, LED_CTL) get OPCs; zero rails on OPC!
    port_nets = {p["net"] for p in design["sch"]["ports"]}
    assert port_nets == {"PWR_GOOD", "LED_CTL"}
    # Sheet 1 PWR_GOOD port points right [1,0]; Sheet 2 PWR_GOOD port points left [-1,0]
    pg_p1 = [p for p in design["sch"]["ports"] if p["net"] == "PWR_GOOD" and p["sheet"] == 1][0]
    pg_p2 = [p for p in design["sch"]["ports"] if p["net"] == "PWR_GOOD" and p["sheet"] == 2][0]
    assert pg_p1["direction"] == [1, 0]
    assert pg_p2["direction"] == [-1, 0]

    sheets = parse_schematics_from_docs(load_project_docs(out_dir))
    assert len(sheets) == 2
    assert sheets[0].title_block_bbox == (460.0, 0.0, 1170.0, 193.0)


@NODE
def test_a4_title_block_avoidance_and_l_shaped_packing(tmp_path: Path) -> None:
    """Four blocks auto-packed on A4 must strictly clear the [460, 0, 1170, 193] Title Block."""
    parts = []
    blocks = []
    for i in range(1, 5):
        r_ref, c_ref = f"R{i}", f"C{i}"
        parts.extend([_r_part(r_ref, "10k", "3V3_SYS", f"SIG_{i}"), _c_part(c_ref, "100nF", f"SIG_{i}", "GND")])
        blocks.append(
            {
                "sheet": 1,
                "title": f"0{i}_通道{i}",
                "min_size": [340, 260],
                "items": [{"type": "divider", "top_ref": r_ref, "bot_ref": c_ref, "tap_terminal": "none"}],
            }
        )
    spec = {
        "schema": SCHEMA,
        "name": "TitleBlockPackTest",
        "sheets": 1,
        "power_rails": ["3V3_SYS"],
        "gnd_rails": ["GND"],
        "parts": parts,
        "blocks": blocks,
    }
    design, _stats = compose_schematic_design(spec)
    frames = design["sch"]["frames"]
    assert len(frames) == 4
    # Verify NO block overlaps A4 Title Block [460, 0, 1170, 193]
    for k, (x1, y1, x2, y2) in frames.items():
        overlaps_tb = (x2 > 455) and (y1 < 198)
        assert not overlaps_tb, f"Block {k} ({x1},{y1},{x2},{y2}) intrudes into A4 Title Block!"

    res = compose_schematic(spec, out=tmp_path / "tb_proj")
    assert res["ok"] is True
    assert res["canvas"]["summary"]["total_title_block_overlaps"] == 0


@NODE
def test_fail_fast_guards() -> None:
    # 1. Bare placeholder RES value rejected in strict mode
    bad_val_spec = {
        "schema": SCHEMA,
        "name": "BadVal",
        "parts": [_r_part("R1", "RES", "3V3_SYS", "GND")],
        "blocks": [{"sheet": 1, "title": "B1", "items": [{"type": "cap_comb", "refs": ["R1"], "rail": "3V3_SYS", "gnd": "GND"}]}],
    }
    with pytest.raises(ValueError, match="G_SCH16.*R1='RES'"):
        compose_schematic_design(bad_val_spec)

    # 2. Unknown ref in block item rejected
    bad_ref_spec = {
        "schema": SCHEMA,
        "name": "BadRef",
        "parts": [_r_part("R1", "10k", "3V3_SYS", "GND")],
        "blocks": [{"sheet": 1, "title": "B1", "items": [{"type": "cap_comb", "refs": ["R99"], "rail": "3V3_SYS", "gnd": "GND"}]}],
    }
    with pytest.raises(ValueError, match="unknown part 'R99'"):
        compose_schematic_design(bad_ref_spec)

    # 3. Pin-net mismatch in connect rejected
    bad_net_spec = {
        "schema": SCHEMA,
        "name": "BadNet",
        "parts": [
            _r_part("R1", "10k", "3V3_SYS", "NET_A"),
            _r_part("R2", "10k", "NET_B", "GND"),
        ],
        "blocks": [
            {
                "sheet": 1,
                "title": "B1",
                "items": [
                    {"type": "place", "ref": "R1", "at": [0, 0], "auto_rails": True},
                    {"type": "place", "ref": "R2", "at": [100, 0], "auto_rails": True},
                ],
                "connect": [["R1.2", "R2.1"]],
            }
        ],
    }
    with pytest.raises(ValueError, match="net mismatch"):
        compose_schematic_design(bad_net_spec)

    # 4. Single-sheet A4 overflow rejected (never silently compressed)
    overflow_parts = [_r_part(f"R{i}", "10k", "3V3_SYS", "GND") for i in range(1, 7)]
    overflow_blocks = [
        {
            "sheet": 1,
            "title": f"Huge_{i}",
            "min_size": [550, 350],
            "items": [{"type": "cap_comb", "refs": [f"R{i}"], "rail": "3V3_SYS", "gnd": "GND"}],
        }
        for i in range(1, 7)
    ]
    with pytest.raises(ValueError, match="overflows A4|exceeds available safe width"):
        compose_schematic_design(
            {
                "schema": SCHEMA,
                "name": "Overflow",
                "parts": overflow_parts,
                "blocks": overflow_blocks,
            }
        )

    # 5. Explicit rect overlapping A4 Title Block rejected
    tb_bad_spec = {
        "schema": SCHEMA,
        "name": "BadTB",
        "parts": [_r_part("R1", "10k", "3V3_SYS", "GND")],
        "blocks": [
            {
                "sheet": 1,
                "title": "OverTB",
                "rect": [400, 50, 700, 300],
                "items": [{"type": "cap_comb", "refs": ["R1"], "rail": "3V3_SYS", "gnd": "GND"}],
            }
        ],
    }
    with pytest.raises(ValueError, match="G_SCH13"):
        compose_schematic_design(tb_bad_spec)

    # 6. 2-pin discrete part faked with custom inline blank box rejected Fail-Fast (G_SCH17)
    blank_fuse_spec = {
        "schema": SCHEMA,
        "name": "BlankFuseFailFast",
        "parts": [
            {
                "id": "F1",
                "symbol": {"name": "PPTC", "designator": "F", "pins": ["1:1", "2:2"]},
                "footprint": "R0603",
                "value": "3A",
                "pins": {"1": "24V_IN", "2": "24V_PROT"},
            }
        ],
        "blocks": [
            {
                "sheet": 1,
                "title": "Entry",
                "items": [{"type": "series_chain", "refs": ["F1"]}],
            }
        ],
    }
    with pytest.raises(ValueError, match=r"G_SCH17.*F1"):
        compose_schematic_design(blank_fuse_spec)


@NODE
def test_inline_small_ic_labels_visible_fuse_switch_presets_and_offgrid_escape(tmp_path: Path) -> None:
    """Wave 6: <=4-pin inline IC shows visible pin names/numbers; FUSE/SWITCH pass G_SCH17; off-grid escape is grid-10."""
    from agent_eda_flow.sch_ruler import _escape_to_grid, align_origin_for_pins

    # 1. Off-grid mixed-parity SYS_LIB pin helper unit checks (e.g. TPS54360DDAR y=15/5/-5/-15 vs -20..20)
    esc = _escape_to_grid((350, 215), (-1, 0), grid=10)
    assert esc[-1][0] % 10 == 0 and esc[-1][1] % 10 == 0
    for a, b in zip(esc, esc[1:], strict=False):
        assert abs(a[0] - b[0]) + abs(a[1] - b[1]) >= 4.5

    pg_mixed = PartGeom(
        ref="U1",
        part={"id": "U1", "ic": "TPS54360DDAR"},
        bbox=(-30.0, -30.0, 30.0, 30.0),
        pins={
            "1": PinGeom("1", "BOOT", "BOOT", -50, 15, 0, 20, -1, 0),
            "2": PinGeom("2", "VIN", "VIN", -50, 5, 0, 20, -1, 0),
            "5": PinGeom("5", "FB", "FB", 50, -20, 180, 20, 1, 0),
            "6": PinGeom("6", "COMP", "COMP", 50, -10, 180, 20, 1, 0),
            "7": PinGeom("7", "GND", "GND", 50, 0, 180, 20, 1, 0),
        },
        pin_order=["1", "2", "5", "6", "7"],
    )
    assert align_origin_for_pins(pg_mixed, 200, 200, 0, grid=10) == (200, 200)

    # 2. Full compose with 4-pin inline LDO + FUSE + SWITCH presets -> 0 G_SCH17 errors and visible pin labels!
    spec = {
        "schema": SCHEMA,
        "name": "Wave6SmallIcAndPresets",
        "sheets": 1,
        "sheetNames": ["01_小脚IC与标准分立预设"],
        "power_rails": ["24V_IN", "24V_FUSED", "3V3_SYS"],
        "gnd_rails": ["GND"],
        "parts": [
            _r_part("F1", "3A", "24V_IN", "24V_FUSED", sym="FUSE"),
            _ic_part(
                "U2",
                "TLV1117LV33",
                [
                    {"num": "1", "name": "GND", "side": "L"},
                    {"num": "3", "name": "IN", "side": "L"},
                    {"num": "2", "name": "OUT", "side": "R"},
                    {"num": "4", "name": "TAB", "side": "R"},
                ],
                {"1": "GND", "3": "24V_FUSED", "2": "3V3_SYS", "4": "3V3_SYS"},
            ),
            _r_part("R1", "10k", "3V3_SYS", "RESET_N"),
            _r_part("SW1", "RESET", "RESET_N", "GND", sym="SWITCH"),
        ],
        "blocks": [
            {
                "sheet": 1,
                "title": "01_保险丝与LDO与复位键",
                "layout": "horizontal",
                "items": [
                    {"type": "series_chain", "refs": ["F1"]},
                    {"type": "ic_fanout", "ref": "U2"},
                    {"type": "divider", "top_ref": "R1", "bot_ref": "SW1", "tap_side": "none"},
                ],
            }
        ],
    }
    out_dir = tmp_path / "wave6_small_ic"
    res = compose_schematic(spec, out=out_dir)
    assert res["ok"] is True
    assert res["canvas"]["delivery_ready"] is True
    assert res["canvas"]["summary"]["total_blank_or_unstandardized_symbols"] == 0

    # Verify U2 (4-pin inline symbol) has ALL 4 Pin Name + 4 Pin Number ATTRs visible!
    docs = load_project_docs(out_dir)
    u2_sym = next(
        d for d in docs
        if d.doc_type == "SYMBOL" and d.records.get("META", (0, "", {}))[2].get("title") == "TLV1117LV33"
    )
    vis_names = [
        b for _rid, (_t, rt, b) in u2_sym.records.items()
        if rt == "ATTR" and b.get("key") == "Pin Name" and b.get("valueVisible") is True
    ]
    vis_nums = [
        b for _rid, (_t, rt, b) in u2_sym.records.items()
        if rt == "ATTR" and b.get("key") == "Pin Number" and b.get("valueVisible") is True
    ]
    assert len(vis_names) == 4 and len(vis_nums) == 4


@NODE
def test_cli_sch_compose_and_mcp_eda_sch_compose_e2e(tmp_path: Path, capsys) -> None:
    spec = {
        "schema": SCHEMA,
        "name": "CliMcpDemo",
        "sheets": 1,
        "sheetNames": ["01_LED指示"],
        "power_rails": ["3V3_SYS"],
        "gnd_rails": ["GND"],
        "parts": [
            _r_part("R1", "330R", "3V3_SYS", "LED_A"),
            _r_part("LED1", "PWR", "LED_A", "GND", sym="LED", fp="LED0603"),
        ],
        "blocks": [
            {
                "sheet": 1,
                "title": "01_电源指示灯",
                "items": [{"type": "divider", "top_ref": "R1", "bot_ref": "LED1", "tap_side": "none"}],
            }
        ],
    }
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")

    # 1. CLI sch-compose --emit-design + --out -> exit 0
    cli_design = tmp_path / "cli_design.json"
    cli_out = tmp_path / "cli_proj"
    rc = cli.main(
        [
            "sch-compose",
            "--spec",
            str(spec_file),
            "--emit-design",
            str(cli_design),
            "--out",
            str(cli_out),
            "--json",
        ]
    )
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["ok"] is True
    assert cli_payload["canvas"]["delivery_ready"] is True
    assert cli_design.is_file()

    # 2. CLI sch-compose invalid input -> exit 2
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps({"parts": []}), encoding="utf-8")
    rc_bad = cli.main(["sch-compose", "--spec", str(bad_file)])
    assert rc_bad == 2
    assert "error" in json.loads(capsys.readouterr().err)

    # 3. MCP eda_sch_compose with inline spec + --base invariance against cli_out
    mcp_design = tmp_path / "mcp_design.json"
    mcp_out = tmp_path / "mcp_proj"
    mcp_res = mcp_server.dispatch_tool(
        "eda_sch_compose",
        {
            "spec": spec,
            "emit_design_path": str(mcp_design),
            "out_dir": str(mcp_out),
            "base_path": str(cli_out),
        },
    )
    assert mcp_res["ok"] is True
    assert mcp_res["base_compared"] is True
    assert mcp_res["canvas"]["delivery_ready"] is True
    assert mcp_design.is_file()


def test_two_pin_header_not_vertical_and_bottom_pin_ic_labels_above() -> None:
    """2-pin horizontally-exiting headers place labels above/below (not over pin wires),
    and bottom-pin ICs (like TLV1117 / ESP32-S3) lift Designator+Name above the body."""
    from agent_eda_flow.sch_ruler import PartGeom, PinGeom

    # 2-pin header (pins stacked vertically at y=+5/-5, both pointing RIGHT -> horizontal exit)
    hdr = PartGeom(
        ref="CN1",
        part={"id": "CN1", "ic": "WJ2EDGVC-5.08-02P-14-00A", "value": "24V_IN"},
        bbox=(-10.0, -10.0, 10.0, 10.0),
        pins={
            "1": PinGeom("1", "1", "PWR24", 20.0, 5.0, 180.0, 10.0, 1, 0),
            "2": PinGeom("2", "2", "GND", 20.0, -5.0, 180.0, 10.0, 1, 0),
        },
        pin_order=["1", "2"],
    )
    assert hdr.two_pin_vertical(0) is False
    hdr_bbs = hdr.label_bboxes(100, 100, 0)
    # Designator above y=110, Name below y=90 (never beside x>110 over the pin wires)
    assert hdr_bbs[0][1] > 110.0
    assert hdr_bbs[1][3] < 95.0

    # Vertical 2-pin resistor (pins exiting UP and DOWN -> true vertical passive)
    res = PartGeom(
        ref="R1",
        part={"id": "R1", "ic": "0603WAF1002T5E", "value": "10k"},
        bbox=(-5.0, -10.0, 5.0, 10.0),
        pins={
            "1": PinGeom("1", "1", "A", 0.0, 20.0, 270.0, 10.0, 0, 1),
            "2": PinGeom("2", "2", "B", 0.0, -20.0, 90.0, 10.0, 0, -1),
        },
        pin_order=["1", "2"],
    )
    assert res.two_pin_vertical(0) is True
    res_bbs = res.label_bboxes(100, 100, 0)
    assert res_bbs[0][0] > 105.0

    # Bottom-pin IC (like TLV1117): both Designator and Name lift cleanly ABOVE body
    ldo = PartGeom(
        ref="U2",
        part={"id": "U2", "ic": "TLV1117LV33DCYR", "value": "TLV1117LV33DCYR"},
        bbox=(-30.0, -30.0, 30.0, 20.0),
        pins={
            "1": PinGeom("1", "GND", "GND", 0.0, -30.0, 90.0, 10.0, 0, -1),
            "2": PinGeom("2", "OUT", "3V3", 50.0, 10.0, 180.0, 10.0, 1, 0),
            "3": PinGeom("3", "IN", "5V", -50.0, 10.0, 0.0, 10.0, -1, 0),
        },
        pin_order=["1", "2", "3"],
    )
    ldo_bbs = ldo.label_bboxes(200, 200, 0)
    assert ldo_bbs[0][1] > 220.0
    assert ldo_bbs[1][1] > 220.0

    # Non-R/C/L SYS_LIB LED predicts full MPN label width (prevents Bento border clipping)
    led = PartGeom(
        ref="LED3",
        part={"id": "LED3", "ic": "19-217/GHC-YR1S2/3T", "value": "NET"},
        bbox=(-5.0, -10.0, 5.0, 10.0),
        pins={
            "2": PinGeom("2", "A", "A", 0.0, 20.0, 270.0, 10.0, 0, 1),
            "1": PinGeom("1", "K", "K", 0.0, -20.0, 90.0, 10.0, 0, -1),
        },
        pin_order=["2", "1"],
    )
    led_bbs = led.label_bboxes(100, 100, 0)
    assert (led_bbs[1][2] - led_bbs[1][0]) > 45.0
