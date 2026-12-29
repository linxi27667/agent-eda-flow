"""v6.1 Schematic Topology/Render Decoupling, Compact A4 + Chinese Sheets, Relayout Invariance & Dense Crop Tests.

Verifies:
  1. `CircuitTopology` vs `SchematicRenderLayout` complete decoupling:
     - Switching paper/preset (`carbon-a4` <-> `carbon-a3`) preserves 100% BOM and physical pin-net equivalence classes;
     - Re-paginating (merging & splitting sheets) preserves 100% BOM and physical pin-net equivalence classes;
     - Reordering local blocks (`local_block_order`) and rotating symbols (`symbol_rotations`) preserves 100% BOM
       and physical pin-net equivalence classes, with zero net-name sensitivity (auto-net renames stay invariant);
  2. Compact A4 (`1170x825`) priority with canonical Chinese sheet names and explicit `paper_escalation_reason`
     only when a sheet physically exceeds A4 (e.g., 100-pin multi-unit atomic STM32H750 MCU);
  3. Full electrical & visual zero-defect gates (`ERC 0/0`, `pinmux PASS`, `physics PASS`,
     `audit_schematic_canvas(strict_opc=True, strict_visual=True)` -> `passed=True`, `delivery_ready=True`,
     zero text/flag collisions, zero wire crossings, zero wire-through-symbol hits, zero box-border clips);
  4. Negative fault-injection verification: pin rewiring, missing/extra parts, BOM value/footprint/LCSC edits,
     and DNP toggles are caught deterministically by `verify_schematic_layout_invariance`;
  5. High-density region identification (`identify_schematic_dense_regions`) and zoomed crop export
     (`crop_schematic_dense_regions` / `render_schematic_dense_crops`) for both Pillow-present and
     Pillow-absent graceful degradation paths.
"""

from __future__ import annotations

import copy
import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow import sch_engine
from agent_eda_flow.eprj3_parser import load_project_docs
from agent_eda_flow.sch_builder import (
    CircuitTopology,
    SchematicRenderLayout,
    build_schematic_from_spec,
    extract_canonical_circuit_topology,
    relayout_schematic_spec,
    verify_schematic_layout_invariance,
)
from agent_eda_flow.sch_engine import (
    audit_schematic_canvas,
    crop_schematic_dense_regions,
    identify_schematic_dense_regions,
    parse_schematics_from_docs,
    render_schematic_dense_crops,
)


def _write_minimal_png(path: Path, width: int, height: int) -> None:
    """Create a valid minimal RGB PNG file with exact `(width, height)` in pure stdlib Python."""
    raw_row = b"\x00" + (b"\xff\xff\xff" * width)
    compressed = zlib.compress(raw_row * height, level=1)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png_bytes = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")
    path.write_bytes(png_bytes)


def _hdr_fp(name: str, npins: int, desig: str = "J") -> dict[str, Any]:
    return {
        "name": name,
        "designator": desig,
        "pads": [[i, i * 25.0, 0.0, 14.0, 20.0] for i in range(1, npins + 1)],
        "outline": [0, -30, (npins + 1) * 25.0, 30],
    }


def _build_compact_a4_chinese_spec() -> dict[str, Any]:
    """Build a realistic 3-sheet Chinese-named compact A4 schematic covering power, control/decoupling, ESD & headers."""
    return {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "V61_CompactA4_Invariance",
        "preset": "carbon-a4",
        "schematic_only": True,
        "prune_single_pin_nets": False,
        "sheets": [
            "01_电源入口与稳压",
            "02_核心控制与去耦",
            "03_ESD保护与调试接口",
        ],
        "block_instances": [
            {
                "block_id": "ind.power.24v_surge_entry",
                "sheet": 1,
                "title": "24V电源入口防护",
                "port_bindings": {
                    "RAW_24V_IN": "VIN_24V_IN",
                    "PROTECTED_24V": "VDD24V",
                    "EXT_24V_OUT": "VDD24V",
                    "GND": "GND",
                },
            },
            {
                "block_id": "ind.power.ldo_5v_3v3_1a_tlv1117lv",
                "sheet": 1,
                "title": "3.3V稳压电源",
                "port_bindings": {"VIN_5V": "VCC5V", "VOUT_3V3": "VDD3V3", "GND": "GND"},
            },
        ],
        "parts": [
            # Sheet 1 extra 5V feed source tie so VCC5V & VIN_24V_IN have multi-pin connectivity
            {
                "id": "J10",
                "sheet": 1,
                "block": "外部电源端子",
                "value": "PWR_HDR_3P",
                "mpn": "PZ254V-11-03P",
                "lcsc": "C492402",
                "footprint": _hdr_fp("HDR-3P", 3, "J"),
                "pin_defs": {"1": "VIN24", "2": "V5IN", "3": "GND"},
                "pins": {"1": "VIN_24V_IN", "2": "VCC5V", "3": "GND"},
            },
            {
                "id": "R20",
                "sheet": 1,
                "block": "24V供电检测分压",
                "value": "10k",
                "footprint": "0603",
                "pins": {"1": "VDD24V", "2": "PWR_SENSE_24V"},
            },
            {
                "id": "R21",
                "sheet": 1,
                "block": "24V供电检测分压",
                "value": "1k",
                "footprint": "0603",
                "pins": {"1": "PWR_SENSE_24V", "2": "GND"},
            },
            # Sheet 2: Multi-pin IC controller + crystal + 4-cap decoupling comb
            {
                "id": "U10",
                "sheet": 2,
                "block": "核心控制芯片",
                "value": "CTRL_MCU12",
                "mpn": "CTRL_MCU12",
                "lcsc": "C5100012",
                "footprint": _hdr_fp("QFN-12", 12, "U"),
                "pin_defs": {
                    "1": "VDD1",
                    "2": "VDD2",
                    "3": "GND",
                    "4": "XTAL_IN",
                    "5": "XTAL_OUT",
                    "6": "NRST",
                    "7": "SWDIO",
                    "8": "SWCLK",
                    "9": "USB_DP",
                    "10": "USB_DM",
                    "11": "ADC_24V",
                    "12": "UART_TX",
                },
                "pins": {
                    "1": "VDD3V3",
                    "2": "VDD3V3",
                    "3": "GND",
                    "4": "CLK_IN",
                    "5": "CLK_OUT",
                    "6": "SYS_NRST",
                    "7": "DBG_SWDIO",
                    "8": "DBG_SWCLK",
                    "9": "USB_DP",
                    "10": "USB_DM",
                    "11": "PWR_SENSE_24V",
                    "12": "DBG_UART_TX",
                },
            },
            {
                "id": "X10",
                "sheet": 2,
                "block": "8MHz系统晶振",
                "value": "8MHz",
                "mpn": "X32258MOB4SI",
                "lcsc": "C115962",
                "footprint": {
                    "name": "SMD-3225-4P",
                    "designator": "X",
                    "pads": [[1, -20, -15, 14, 14], [2, 20, -15, 14, 14], [3, 20, 15, 14, 14], [4, -20, 15, 14, 14]],
                    "outline": [-32, -25, 32, 25],
                },
                "pin_defs": {"1": "X1", "2": "GND", "3": "X2", "4": "GND"},
                "pins": {"1": "CLK_IN", "2": "GND", "3": "CLK_OUT", "4": "GND"},
            },
            {"id": "C20", "sheet": 2, "block": "8MHz系统晶振", "value": "18pF", "footprint": "0603", "pins": {"1": "CLK_IN", "2": "GND"}},
            {"id": "C21", "sheet": 2, "block": "8MHz系统晶振", "value": "18pF", "footprint": "0603", "pins": {"1": "CLK_OUT", "2": "GND"}},
            {"id": "R22", "sheet": 2, "block": "复位上拉滤波", "value": "10k", "footprint": "0603", "pins": {"1": "VDD3V3", "2": "SYS_NRST"}},
            {"id": "C22", "sheet": 2, "block": "复位上拉滤波", "value": "100nF", "footprint": "0603", "pins": {"1": "SYS_NRST", "2": "GND"}},
            {"id": "C23", "sheet": 2, "block": "核心电源退耦电容梳", "value": "100nF", "footprint": "0603", "pins": {"1": "VDD3V3", "2": "GND"}},
            {"id": "C24", "sheet": 2, "block": "核心电源退耦电容梳", "value": "100nF", "footprint": "0603", "pins": {"1": "VDD3V3", "2": "GND"}},
            {"id": "C25", "sheet": 2, "block": "核心电源退耦电容梳", "value": "1uF", "footprint": "0603", "pins": {"1": "VDD3V3", "2": "GND"}},
            {"id": "C26", "sheet": 2, "block": "核心电源退耦电容梳", "value": "10uF", "footprint": "0805", "pins": {"1": "VDD3V3", "2": "GND"}},
            # Sheet 3: USB ESD bridge + SWD debug testpoint header + DNP test resistor
            {
                "id": "D10",
                "sheet": 3,
                "block": "USB静电保护桥",
                "value": "USBLC6-2SC6",
                "mpn": "USBLC6-2SC6",
                "lcsc": "C7519",
                "footprint": _hdr_fp("SOT-23-6", 6, "D"),
                "pin_defs": {
                    "1": "IO1",
                    "2": "GND",
                    "3": "IO2",
                    "4": "IO2_B",
                    "5": "VBUS",
                    "6": "IO1_B",
                },
                "pins": {
                    "1": "USB_DP",
                    "2": "GND",
                    "3": "USB_DM",
                    "4": "USB_DM",
                    "5": "VCC5V",
                    "6": "USB_DP",
                },
            },
            {
                "id": "R23",
                "sheet": 3,
                "block": "USB串阻匹配",
                "value": "22R",
                "mpn": "0603WAF220JT5E",
                "lcsc": "C23345",
                "footprint": "0603",
                "pins": {"1": "USB_DP", "2": "USB_CONN_DP"},
            },
            {
                "id": "R24",
                "sheet": 3,
                "block": "USB串阻匹配",
                "value": "22R",
                "mpn": "0603WAF220JT5E",
                "lcsc": "C23345",
                "footprint": "0603",
                "pins": {"1": "USB_DM", "2": "USB_CONN_DM"},
            },
            {
                "id": "J11",
                "sheet": 3,
                "block": "USB外部接口座",
                "value": "USB_HDR_4P",
                "mpn": "USB_HDR_4P",
                "lcsc": "C5100004",
                "footprint": _hdr_fp("HDR-4P", 4, "J"),
                "pin_defs": {"1": "VBUS", "2": "DM", "3": "DP", "4": "GND"},
                "pins": {"1": "VCC5V", "2": "USB_CONN_DM", "3": "USB_CONN_DP", "4": "GND"},
            },
            {
                "id": "CN10",
                "sheet": 3,
                "block": "SWD调试排针",
                "value": "SWD_HDR_5P",
                "mpn": "SWD_HDR_5P",
                "lcsc": "C5100005",
                "footprint": _hdr_fp("HDR-5P", 5, "CN"),
                "pin_defs": {"1": "VCC", "2": "SWDIO", "3": "SWCLK", "4": "TXD", "5": "GND"},
                "pins": {"1": "VDD3V3", "2": "DBG_SWDIO", "3": "DBG_SWCLK", "4": "DBG_UART_TX", "5": "GND"},
            },
            {
                "id": "R25",
                "sheet": 3,
                "block": "调试预留电阻",
                "value": "10k",
                "footprint": "0603",
                "dnp": True,
                "pins": {"1": "DBG_UART_TX", "2": "VDD3V3"},
            },
        ],
    }


def _assert_zero_defect_gates(build_res: dict[str, Any], project_dir: Path) -> dict[str, Any]:
    assert build_res["ok"] is True, build_res
    assert build_res["structural_ok"] is True, build_res
    assert build_res["electrical_ok"] is True, build_res
    assert build_res["pinmux_ok"] is True, build_res
    assert build_res["eprj3_validate_ok"] is True, build_res
    assert build_res["eprj3_erc_ok"] is True, build_res
    assert build_res["summary"]["erc_errors"] == 0, build_res["erc"]
    assert build_res["summary"]["erc_warnings"] == 0, build_res["erc"]
    assert build_res["netlist_and_pinmux_audit"]["passed"] is True, build_res["netlist_and_pinmux_audit"]
    assert build_res["physics_audit"]["passed"] is True, build_res["physics_audit"]

    aud = audit_schematic_canvas(project_dir, strict_opc=True, strict_visual=True, require_offsheet_panel=False)
    s = aud["summary"]
    assert aud["passed"] is True, aud["errors"]
    assert aud["delivery_ready"] is True, (aud["delivery_blockers"], aud["errors"])
    assert s["error_count"] == 0, aud["errors"]
    assert s["total_text_collisions"] == 0, aud["errors"]
    assert s["total_wire_text_hits"] == 0, aud["errors"]
    assert s["total_flag_collisions"] == 0, aud["errors"]
    assert s["wire_crossings_count"] == 0, aud["errors"]
    assert s["total_pin_zone_wire_crossings"] == 0, aud["errors"]
    assert s["total_wire_through_symbol_hits"] == 0, aud["errors"]
    assert s["total_box_border_clips"] == 0, aud["errors"]
    assert all(sh["netports"] == 0 for sh in aud["sheets"])
    return aud


def test_v61_compact_a4_chinese_sheets_paper_switch_repaginate_reorder_rotate_invariance(tmp_path: Path) -> None:
    """Full end-to-end proof: A4<->A3, merge/split sheets, block reorder & symbol rotation keep 100% BOM + pin-net invariance."""
    base_spec = _build_compact_a4_chinese_spec()
    out_a4 = tmp_path / "01_compact_a4"
    res_a4 = build_schematic_from_spec(base_spec, out_a4, use_client_lib=False, auto_hydrate=False)
    _assert_zero_defect_gates(res_a4, out_a4)

    # Verify compact A4 priority & canonical Chinese sheet names
    sheets_a4 = parse_schematics_from_docs(load_project_docs(out_a4))
    assert len(sheets_a4) == 3
    assert [sh.title for sh in sheets_a4] == [
        "01_电源入口与稳压",
        "02_核心控制与去耦",
        "03_ESD保护与调试接口",
    ]
    assert all(sh.size_name == "A4" for sh in sheets_a4), [sh.size_name for sh in sheets_a4]
    assert res_a4["paper_escalation_reasons"] == {}

    # Spec vs built .eprj3 readback invariance must already be 100% identical
    topo_spec = extract_canonical_circuit_topology(base_spec)
    topo_a4 = extract_canonical_circuit_topology(out_a4)
    assert isinstance(topo_spec, CircuitTopology)
    assert isinstance(topo_a4, CircuitTopology)
    inv_spec_vs_a4 = verify_schematic_layout_invariance(base_spec, out_a4)
    assert inv_spec_vs_a4["passed"] is True, inv_spec_vs_a4
    assert inv_spec_vs_a4["bom_identical"] is True
    assert inv_spec_vs_a4["pin_net_identical"] is True
    assert inv_spec_vs_a4["assembly_variants_identical"] is True
    assert topo_spec.topology_hash == topo_a4.topology_hash
    assert "R25" in topo_a4.assembly_variants["default"]["dnp"]

    # (a) Switch paper frame: carbon-a4 -> carbon-a3 and back carbon-a3 -> carbon-a4
    out_a3 = tmp_path / "02_relayout_a3"
    rel_a3 = relayout_schematic_spec(
        base_spec,
        paper="carbon-a3",
        out_dir=out_a3,
        reference_project_dir=out_a4,
    )
    assert rel_a3["ok"] is True, rel_a3
    assert rel_a3["invariance"]["passed"] is True, rel_a3["invariance"]
    assert rel_a3["invariance"]["topology_hash_a"] == rel_a3["invariance"]["topology_hash_b"]
    _assert_zero_defect_gates(rel_a3["build_result"], out_a3)
    sheets_a3 = parse_schematics_from_docs(load_project_docs(out_a3))
    assert all(sh.size_name == "A3" for sh in sheets_a3), [sh.size_name for sh in sheets_a3]

    out_a4_back = tmp_path / "03_relayout_a4_back"
    rel_a4_back = relayout_schematic_spec(
        out_a3,
        paper="carbon-a4",
        out_dir=out_a4_back,
        reference_project_dir=out_a4,
    )
    assert rel_a4_back["ok"] is True, rel_a4_back
    assert rel_a4_back["invariance"]["passed"] is True, rel_a4_back["invariance"]
    sheets_a4_back = parse_schematics_from_docs(load_project_docs(out_a4_back))
    assert all(sh.size_name == "A4" for sh in sheets_a4_back)

    # (b) Re-paginate: merge sheets 2 & 3 onto one A3 sheet (3 sheets -> 2 sheets), AND split into 4 A4 sheets!
    out_merged = tmp_path / "04_repaginate_merged"
    rel_merged = relayout_schematic_spec(
        base_spec,
        paper="carbon-a3",
        sheet_plan={
            "merge_sheets": [[1], [2, 3]],
            "sheets": ["01_电源入口与稳压", "02_主控保护与接口合并页"],
        },
        out_dir=out_merged,
        reference_project_dir=out_a4,
    )
    assert rel_merged["ok"] is True, rel_merged
    assert rel_merged["invariance"]["passed"] is True, rel_merged["invariance"]
    _assert_zero_defect_gates(rel_merged["build_result"], out_merged)
    sheets_merged = parse_schematics_from_docs(load_project_docs(out_merged))
    assert len(sheets_merged) == 2
    assert [sh.title for sh in sheets_merged] == ["01_电源入口与稳压", "02_主控保护与接口合并页"]

    out_split = tmp_path / "05_repaginate_split"
    rel_split = relayout_schematic_spec(
        base_spec,
        paper="carbon-a4",
        sheet_plan=[
            {"title": "01_电源入口与分压", "blocks": ["24V电源入口防护", "外部电源端子", "24V供电检测分压"]},
            {"title": "02_稳压电源", "blocks": ["3.3V稳压电源"]},
            {"title": "03_核心控制与时钟", "blocks": ["核心控制芯片", "8MHz系统晶振", "复位上拉滤波", "核心电源退耦电容梳"]},
            {"title": "04_ESD与调试排针", "blocks": ["USB静电保护桥", "USB串阻匹配", "USB外部接口座", "SWD调试排针", "调试预留电阻"]},
        ],
        out_dir=out_split,
        reference_project_dir=out_a4,
    )
    assert rel_split["ok"] is True, rel_split
    assert rel_split["invariance"]["passed"] is True, rel_split["invariance"]
    _assert_zero_defect_gates(rel_split["build_result"], out_split)
    sheets_split = parse_schematics_from_docs(load_project_docs(out_split))
    assert len(sheets_split) == 4
    assert all(sh.size_name == "A4" for sh in sheets_split)

    # (c) Reorder local blocks + apply symbol rotations on passives -> zero electrical/BOM drift!
    out_reordered = tmp_path / "06_reorder_and_rotate"
    rel_reord = relayout_schematic_spec(
        base_spec,
        paper="carbon-a4",
        local_block_order={
            1: ["24V供电检测分压", "3.3V稳压电源", "外部电源端子", "24V电源入口防护"],
            2: ["核心电源退耦电容梳", "复位上拉滤波", "8MHz系统晶振", "核心控制芯片"],
            3: ["SWD调试排针", "调试预留电阻", "USB外部接口座", "USB串阻匹配", "USB静电保护桥"],
        },
        symbol_rotations={"R23": 180, "R24": 180},
        out_dir=out_reordered,
        reference_project_dir=out_a4,
    )
    assert rel_reord["ok"] is True, rel_reord
    assert rel_reord["invariance"]["passed"] is True, rel_reord["invariance"]
    _assert_zero_defect_gates(rel_reord["build_result"], out_reordered)
    render_layout = SchematicRenderLayout.from_spec(rel_reord["spec"])
    assert render_layout.symbol_rotations["R23"] == 180
    assert render_layout.symbol_rotations["R24"] == 180
    sheets_reord = parse_schematics_from_docs(load_project_docs(out_reordered))
    r23_comp = next(c for sh in sheets_reord for c in sh.components if c.designator == "R23")
    assert int(round(r23_comp.rotation)) % 360 == 180

    # Auto-net / net-rename invariance: renaming internal net names must NOT trigger a false-positive diff!
    renamed_spec = copy.deepcopy(base_spec)
    for pt in renamed_spec["parts"]:
        for pk, pv in list(pt["pins"].items()):
            if pv == "PWR_SENSE_24V":
                pt["pins"][pk] = "$1N777"
            elif pv == "USB_CONN_DP":
                pt["pins"][pk] = "AUTO_SIG_DP_RENAMED"
    inv_net_rename = verify_schematic_layout_invariance(base_spec, renamed_spec)
    assert inv_net_rename["passed"] is True, inv_net_rename
    assert inv_net_rename["pin_net_identical"] is True
    assert inv_net_rename["topology_hash_a"] == inv_net_rename["topology_hash_b"]


def test_v61_a4_auto_escalation_reason_and_v54_carbon_atomic_single_sheet(tmp_path: Path) -> None:
    """100-pin atomic STM32H750 fits on 1 A3 sheet (fixing v5.4 regression) & records explicit escalation reason under carbon-a4."""
    spec_a3 = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "V61_STM32H750_Escalation",
        "preset": "carbon-a3",
        "schematic_only": True,
        "prune_single_pin_nets": True,
        "sheets": ["01_主控电路"],
        "block_instances": [
            {"block_id": "mcu.stm32h750vbt6_core_qspi", "sheet": 1, "title": "STM32H750主控"},
        ],
    }
    out_a3 = tmp_path / "stm32_a3"
    res_a3 = build_schematic_from_spec(spec_a3, out_a3, auto_hydrate=False)
    assert res_a3["sheet_count"] == 1
    assert res_a3["summary"]["lint_score"] == 100
    assert res_a3["summary"]["lint_errors"] == 0
    _assert_zero_defect_gates(res_a3, out_a3)

    # Under carbon-a4 (A4-A3 adaptive), 10 atomic MCU blocks exceed 1 A4 page -> escalate cleanly to 1 A3 page with reason!
    out_auto = tmp_path / "stm32_a4_auto"
    rel_auto = relayout_schematic_spec(
        spec_a3,
        paper="carbon-a4",
        out_dir=out_auto,
        reference_project_dir=out_a3,
    )
    assert rel_auto["ok"] is True, rel_auto
    assert rel_auto["invariance"]["passed"] is True, rel_auto["invariance"]
    br = rel_auto["build_result"]
    assert br["sheet_count"] == 1
    assert "01_主控电路" in br["paper_escalation_reasons"]
    assert "a4" in br["paper_escalation_reasons"]["01_主控电路"].lower()
    assert br["paper_decisions"]["01_主控电路"]["paper"] == "A3"
    assert br["paper_decisions"]["01_主控电路"]["escalated_from_a4"] is True
    _assert_zero_defect_gates(br, out_auto)


def test_v61_invariance_verifier_catches_injected_pin_rewire_missing_part_and_bom_mutation(tmp_path: Path) -> None:
    """Negative fault-injection tests proving `verify_schematic_layout_invariance` catches every electrical/BOM drift."""
    base_spec = _build_compact_a4_chinese_spec()
    out_base = tmp_path / "base_proj"
    res_base = build_schematic_from_spec(base_spec, out_base, use_client_lib=False, auto_hydrate=False)
    assert res_base["ok"] is True

    # 1. Fault injection: rewire 1 physical pin (R23.2 from USB_CONN_DP -> USB_CONN_DM) in real built .eprj3!
    rewired_spec = copy.deepcopy(base_spec)
    for pt in rewired_spec["parts"]:
        if pt["id"] == "R23":
            pt["pins"]["2"] = "USB_CONN_DM"
    out_rewired = tmp_path / "fault_rewired"
    build_schematic_from_spec(rewired_spec, out_rewired, use_client_lib=False, auto_hydrate=False)
    inv_rewire = verify_schematic_layout_invariance(out_base, out_rewired)
    assert inv_rewire["passed"] is False
    assert inv_rewire["bom_identical"] is True
    assert inv_rewire["pin_net_identical"] is False
    changed_pins = {row["pin"] for row in inv_rewire["pin_net_diffs"]["changed_pins"]}
    assert "R23.2" in changed_pins
    assert inv_rewire["errors"]

    # 2. Fault injection: drop 1 part (remove C23 decoupling cap from frozen canonical spec)
    frozen_spec = relayout_schematic_spec(base_spec)["spec"]
    missing_part_spec = copy.deepcopy(frozen_spec)
    missing_part_spec["parts"] = [p for p in missing_part_spec["parts"] if p["id"] != "C23"]
    for blk in missing_part_spec.get("blocks") or []:
        blk["parts"] = [pid for pid in blk.get("parts") or [] if pid != "C23"]
    inv_missing = verify_schematic_layout_invariance(out_base, missing_part_spec)
    assert inv_missing["passed"] is False
    assert inv_missing["bom_identical"] is False
    assert inv_missing["bom_diffs"]["missing_parts"] == ["C23"]
    assert inv_missing["pin_net_identical"] is False
    assert inv_missing["assembly_variants_identical"] is False

    # 3. Fault injection: add an extra part (C99) to frozen canonical spec
    extra_part_spec = copy.deepcopy(frozen_spec)
    extra_part_spec["parts"].append(
        {"id": "C99", "sheet": 2, "block": "核心电源退耦电容梳", "value": "100nF", "footprint": "0603", "pins": {"1": "VDD3V3", "2": "GND"}}
    )
    inv_extra = verify_schematic_layout_invariance(out_base, extra_part_spec)
    assert inv_extra["passed"] is False
    assert inv_extra["bom_identical"] is False
    assert inv_extra["bom_diffs"]["extra_parts"] == ["C99"]

    # 4. Fault injection: mutate BOM fields (footprint 0603 -> 0402 on R20, and flip DNP on R25)
    mutated_bom_spec = copy.deepcopy(frozen_spec)
    for pt in mutated_bom_spec["parts"]:
        if pt["id"] == "R20":
            pt["footprint"] = "0402"
        elif pt["id"] == "R25":
            pt["dnp"] = False
    inv_bom = verify_schematic_layout_invariance(out_base, mutated_bom_spec)
    assert inv_bom["passed"] is False
    assert inv_bom["bom_identical"] is False
    assert inv_bom["assembly_variants_identical"] is False
    mod_by_des = {row["designator"]: row["diffs"] for row in inv_bom["bom_diffs"]["modified_parts"]}
    assert "R20" in mod_by_des and "footprint" in mod_by_des["R20"]
    assert "R25" in mod_by_des and "dnp" in mod_by_des["R25"]


def test_v61_identify_and_crop_schematic_dense_regions_degraded_and_pillow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify dense region detection (all 5 categories) and both Pillow-absent degradation & Pillow-present crop export."""
    base_spec = _build_compact_a4_chinese_spec()
    proj_dir = tmp_path / "dense_proj"
    res = build_schematic_from_spec(base_spec, proj_dir, use_client_lib=False, auto_hydrate=False)
    assert res["ok"] is True

    # 1. Identify dense regions purely from parsed `.eprj3` schematic documents
    identified = identify_schematic_dense_regions(proj_dir)
    assert identified["ok"] is True
    assert identified["sheet_count"] == 3
    assert identified["total_regions"] >= 5

    all_cats = {reg["category"] for sh in identified["sheets"] for reg in sh["regions"]}
    assert "multi_pin_ic" in all_cats
    assert "power_or_usb_entry" in all_cats
    assert "esd_bridge" in all_cats
    assert "decoupling_comb" in all_cats
    assert "testpoint_header" in all_cats

    for sh in identified["sheets"]:
        assert sh["region_count"] >= 1
        for reg in sh["regions"]:
            nx1, ny1, nx2, ny2 = reg["normalized_bbox"]
            assert 0.0 <= nx1 < nx2 <= 1.0
            assert 0.0 <= ny1 < ny2 <= 1.0
            px1, py1, px2, py2 = reg["pixel_bbox"]
            assert 0 <= px1 < px2 and 0 <= py1 < py2

    # Write synthetic valid PNG screenshots matching the 3 Chinese sheet titles
    ss_dir = tmp_path / "screenshots"
    ss_dir.mkdir(parents=True, exist_ok=True)
    for title in ("01_电源入口与稳压", "02_核心控制与去耦", "03_ESD保护与调试接口"):
        _write_minimal_png(ss_dir / f"{title}.png", 2340, 1650)

    # 2. Test graceful degradation when Pillow is NOT available
    monkeypatch.setattr(sch_engine, "_import_pillow_image", lambda: None)
    out_degraded = tmp_path / "crops_no_pillow"
    deg = crop_schematic_dense_regions(ss_dir, proj_dir, out_degraded)
    assert deg["pillow_available"] is False
    assert deg["status"] == "degraded_missing_pillow"
    assert deg["missing_dependency"] == "Pillow"
    assert deg["crops_rendered"] == 0
    assert deg["matched_screenshots"] == 3
    assert deg["total_regions"] >= 5
    manifest_deg = Path(deg["manifest_path"])
    assert manifest_deg.is_file()
    loaded_deg = json.loads(manifest_deg.read_text(encoding="utf-8"))
    assert loaded_deg["missing_dependency"] == "Pillow"
    assert all(sh["image_size"] == [2340, 1650] for sh in loaded_deg["sheets"])

    # 3. Test Pillow-enabled zoomed crop rendering path (`render_schematic_dense_crops`)
    class _FakeCroppedImg:
        def __init__(self, w: int, h: int) -> None:
            self.width = w
            self.height = h
            self.size = (w, h)

        def resize(self, sz: tuple[int, int], resample: Any = None) -> _FakeCroppedImg:
            return _FakeCroppedImg(int(sz[0]), int(sz[1]))

        def save(self, dst: Path) -> None:
            _write_minimal_png(Path(dst), self.width, self.height)

    class _FakeOpenImg:
        def __init__(self, w: int, h: int) -> None:
            self.width = w
            self.height = h

        def load(self) -> None:
            pass

        def crop(self, box: tuple[int, int, int, int]) -> _FakeCroppedImg:
            x1, y1, x2, y2 = box
            return _FakeCroppedImg(max(1, x2 - x1), max(1, y2 - y1))

        def close(self) -> None:
            pass

    class _FakePilImageModule:
        LANCZOS = 1

        @staticmethod
        def open(p: Path) -> _FakeOpenImg:
            dims = sch_engine._read_image_dimensions(Path(p))
            assert dims is not None
            return _FakeOpenImg(*dims)

    monkeypatch.setattr(sch_engine, "_import_pillow_image", lambda: _FakePilImageModule)
    out_rendered = tmp_path / "crops_with_pillow"
    rendered = render_schematic_dense_crops(ss_dir, proj_dir, out_rendered, scale=2.0)
    assert rendered["ok"] is True
    assert rendered["status"] == "ok"
    assert rendered["pillow_available"] is True
    assert rendered["missing_dependency"] is None
    assert rendered["crops_rendered"] == rendered["total_regions"]
    assert rendered["crops_rendered"] >= 5

    manifest_ok = Path(rendered["manifest_path"])
    assert manifest_ok.is_file()
    for sh in rendered["sheets"]:
        for reg in sh["regions"]:
            cf = Path(reg["crop_file"])
            assert cf.is_file()
            dims_out = sch_engine._read_image_dimensions(cf)
            assert dims_out is not None
            assert list(dims_out) == reg["crop_size_px"]
            assert max(dims_out) >= 480
