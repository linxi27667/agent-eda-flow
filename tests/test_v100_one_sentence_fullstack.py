"""End-to-end regression suite for `agent-eda-flow` v1.0.0 One-Sentence Full-Stack Hardware Compiler."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from agent_eda_flow.audit import audit_enet_data
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.intent_compiler import compile_hardware_from_prompt, parse_hardware_prompt
from agent_eda_flow.live_sch_sdk import (
    build_black_dashed_bento_frames_payload,
    build_chunked_place_js,
    build_safe_text_update_js,
)
from agent_eda_flow.mcp_server import TOOLS, dispatch_tool
from agent_eda_flow.parts_catalog import resolve_part_by_lcsc_or_id, search_standard_parts
from agent_eda_flow.physics_solver import solve_schematic_physics
from agent_eda_flow.sch_engine import (
    annotate_schematic_project,
    audit_schematic_canvas,
    synthesize_offsheet_layout_panels,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE3_REV_B = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"


def test_standard_parts_catalog_and_live_sch_sdk_guards():
    assert len(TOOLS) == 44
    basic_caps = search_standard_parts("18pF", category="capacitor", basic_only=True)
    assert any(p["lcsc"] == "C1647" for p in basic_caps)

    xtal_27m = resolve_part_by_lcsc_or_id("C113669")
    assert xtal_27m["clNominalPf"] == 12.0
    assert len(xtal_27m["deviceUuid"]) == 32

    # 32-char UUID enforcement & 4-part chunking
    js_chunks = build_chunked_place_js(
        [(f"C{i}", "4b2c165d9f594f57bf63c4985105d701", 100 + i * 20, 200, 0, True) for i in range(1, 7)]
    )
    assert len(js_chunks) == 2
    with pytest.raises(ValueError, match="32-char"):
        build_chunked_place_js([("C1", "C1647_NOT_32HEX", 100, 200, 0, True)])

    # Safe LEFT_TOP text update JS (prevents setState_Content CENTER alignment drift)
    txt_js = build_safe_text_update_js("e123", "Note line", 520.0, 940.0)
    assert 'setState_Align("LEFT_TOP")' in txt_js

    bento_payload = build_black_dashed_bento_frames_payload(
        "doc123", [{"id": "F1", "title": "NFC RF", "rect": {"minX": 52, "minY": 103, "maxX": 648, "maxY": 497}}]
    )
    assert bento_payload["frames"][0]["color"] == "#000000"
    assert bento_payload["frames"][0]["lineType"] == 1
    assert bento_payload["frames"][0]["rect"]["minX"] == 50


def test_high_freq_crystal_gm_overload_and_internal_ldo_cap_overload_physics():
    # Bad schematic: 27.12MHz C70591 (CL=20pF) paired with 33pF x 2 + PN532_DVDD->L6->PN532_TVDD loaded with 10uF+10uF = 20uF + Tantalum on TVDD + dirty DNP Value
    bad_enet = {
        "components": {
            "u1": {
                "props": {"Designator": "U23", "Value": "PN532", "Manufacturer Part": "PN5321A3HN/C106", "Supplier Part": "C39725097", "FootprintName": "QFN-40", "Add into BOM": "yes"},
                "pinInfoMap": {
                    "5": {"name": "TVDD", "net": "PN532_TVDD"},
                    "14": {"name": "OSC_IN", "net": "NFC_OSC_IN"},
                    "15": {"name": "OSC_OUT", "net": "NFC_OSC_OUT"},
                    "39": {"name": "DVDD", "net": "PN532_DVDD"},
                    "40": {"name": "VBAT", "net": "VDD3V3"},
                },
            },
            "l6": {
                "props": {"Designator": "L6", "Value": "120R@100M", "Manufacturer Part": "BLM18PG121SN1D", "Supplier Part": "C14709", "FootprintName": "L0603", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "PN532_DVDD"}, "2": {"name": "2", "net": "PN532_TVDD"}},
            },
            "c_dvdd": {
                "props": {"Designator": "C100", "Value": "10uF", "Manufacturer Part": "CL21A106KAYNNNE", "Supplier Part": "C15850", "FootprintName": "C0805", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "PN532_DVDD"}, "2": {"name": "2", "net": "GND"}},
            },
            "c_tvdd": {
                "props": {"Designator": "C102", "Value": "10uF", "Manufacturer Part": "TAJA106K016RNJ", "Supplier Part": "C7171", "FootprintName": "CASE-A", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "PN532_TVDD"}, "2": {"name": "2", "net": "GND"}},
            },
            "x5": {
                "props": {"Designator": "X5", "Value": "27.12MHz", "Manufacturer Part": "X32252712MSB4SI", "Supplier Part": "C70591", "FootprintName": "SMD3225-4P", "Add into BOM": "yes"},
                "pinInfoMap": {
                    "1": {"name": "1", "net": "NFC_OSC_IN"},
                    "2": {"name": "2", "net": "GND"},
                    "3": {"name": "3", "net": "NFC_OSC_OUT"},
                    "4": {"name": "4", "net": "GND"},
                },
            },
            "c97": {
                "props": {"Designator": "C97", "Value": "33pF", "Manufacturer Part": "0603CG330J500NT", "Supplier Part": "C1663", "FootprintName": "C0603", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "NFC_OSC_IN"}, "2": {"name": "2", "net": "GND"}},
            },
            "c98": {
                "props": {"Designator": "C98", "Value": "33pF", "Manufacturer Part": "0603CG330J500NT", "Supplier Part": "C1663", "FootprintName": "C0603", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "NFC_OSC_OUT"}, "2": {"name": "2", "net": "GND"}},
            },
            "x4_xo": {
                "props": {"Designator": "X4", "Value": "50MHz", "Manufacturer Part": "SG-8018CE 50.000000MHz", "Supplier Part": "C390511", "FootprintName": "OSC-SMD_4P", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "OE", "net": "VDD3V3"}, "2": {"name": "GND", "net": "GND"}, "3": {"name": "OUT", "net": "CLK_50M"}, "4": {"name": "VDD", "net": "VDD3V3"}},
            },
            "c_dnp": {
                "props": {"Designator": "C134", "Value": "DNP", "Manufacturer Part": "CL10C270JB8NNNC", "Supplier Part": "C1656", "FootprintName": "C0603", "Add into BOM": "no"},
                "pinInfoMap": {"1": {"name": "1", "net": "CLK_50M"}, "2": {"name": "2", "net": "GND"}},
            },
        }
    }

    phy_bad = solve_schematic_physics(bad_enet)
    cats_bad = {f["category"] for f in phy_bad["findings"]}
    assert "CRYSTAL_GM_STARTUP_OVERLOAD" in cats_bad
    assert "INTERNAL_LDO_CAP_OVERLOAD" in cats_bad
    xo_item = next(x for x in phy_bad["crystals"] if x["crystal"] == "X4")
    assert xo_item["kind"] == "active_cmos_xo"

    aud_bad = audit_enet_data(bad_enet)
    warn_gates = {w["gate"] for w in aud_bad["warnings"]}
    assert "G5_RF_TANTALUM_ESR" in warn_gates
    assert "G6_DNP_ATTRMATCH_RISK" in warn_gates

    # Fix to C113669 (CL=12pF) + 18pF x 2 (C1647) + 4.7uF MLCC (C1779) on TVDD + 4.7uF on DVDD
    bad_enet["components"]["x5"]["props"]["Manufacturer Part"] = "X32252712MOB4SI"
    bad_enet["components"]["x5"]["props"]["Supplier Part"] = "C113669"
    bad_enet["components"]["c97"]["props"]["Value"] = "18pF"
    bad_enet["components"]["c98"]["props"]["Value"] = "18pF"
    bad_enet["components"]["c_dvdd"]["props"]["Value"] = "4.7uF"
    bad_enet["components"]["c_tvdd"]["props"] = {
        "Designator": "C102",
        "Value": "4.7uF",
        "Manufacturer Part": "CL21A475KAQNNNE",
        "Supplier Part": "C1779",
        "FootprintName": "C0805",
        "Add into BOM": "yes",
    }
    phy_good = solve_schematic_physics(bad_enet)
    cats_good = {f["category"] for f in phy_good["findings"]}
    assert "CRYSTAL_GM_STARTUP_OVERLOAD" not in cats_good
    assert "INTERNAL_LDO_CAP_OVERLOAD" not in cats_good


def test_sch_panel_and_dual_branch_textbook_annotator_schema_valid():
    with tempfile.TemporaryDirectory() as tmp:
        tdir = Path(tmp)
        work_proj = tdir / "prod_proj"
        panel_res = synthesize_offsheet_layout_panels(CASE3_REV_B, out_path=work_proj)
        assert panel_res["ok"] and panel_res["sheets_updated"] == 1

        aud = audit_schematic_canvas(work_proj, require_offsheet_panel=True)
        assert aud["passed"] is True
        assert aud["sheets"][0]["offsheet_panels"] == 1
        assert aud["sheets"][0]["red_callouts"] >= 2

        val_panel = run_eprj3_script("validate", ["--dir", str(work_proj), "--json"])
        assert val_panel["ok"], f"Off-sheet panel broke eprj3 schema: {val_panel}"

        # Refuses in-place mutation of production project
        with pytest.raises(ValueError, match="SECURITY LOCK"):
            annotate_schematic_project(work_proj, work_proj)

        annot_dir = tdir / "annotated_proj"
        obs_dir = tdir / "obsidian_guide"
        ann_res = annotate_schematic_project(work_proj, annot_dir, obsidian_dir=obs_dir)
        assert ann_res["ok"] and ann_res["electrical_changes"] == 0
        assert len(ann_res["obsidian_markdown_files"]) >= 2
        assert all(Path(p).is_file() for p in ann_res["obsidian_markdown_files"])

        val_annot = run_eprj3_script("validate", ["--dir", str(annot_dir), "--json"])
        assert val_annot["ok"], f"Annotated A2 schematic broke eprj3 schema: {val_annot}"


def test_one_sentence_fullstack_hardware_compiler_stm32_and_esp32():
    prompt_stm32 = (
        "设计一块STM32工业控制板：24V防浪涌输入转5V和3.3V，带1路RS485、1路CAN、"
        "2路24V光耦隔离输入、1路24V高边PMOS电磁阀输出、1路220V继电器输出、24V母线ADC采样与SPI Flash"
    )
    parsed = parse_hardware_prompt(prompt_stm32, board_name="stm32_plc_v1")
    block_ids = {b["block_id"] for b in parsed["selected_blocks"]}
    assert "ind.power.24v_surge_entry" in block_ids
    assert "mcu.stm32_core_minsys" in block_ids
    assert "ind.io.di_24v_opto_el357n" in block_ids
    assert "ind.io.do_24v_highside_pmos" in block_ids
    assert "ind.io.relay_220vac_uln2003" in block_ids
    assert "ind.bus.rs485_thvd1410" in block_ids
    assert "ind.bus.can_sn65hvd230" in block_ids

    with tempfile.TemporaryDirectory() as tmp:
        out_stm32 = Path(tmp) / "stm32_fullstack"
        res = compile_hardware_from_prompt(prompt_stm32, out_stm32, board_name="stm32_plc_v1", annotate=True)
        assert res["ok"] is True, f"Full-stack STM32 compile failed: {json.dumps(res, ensure_ascii=False, indent=2)}"
        assert res["schematic_build"]["sheet_count"] == 4
        assert res["schematic_build"]["eprj3_validate_ok"] is True
        assert res["schematic_build"]["eprj3_erc_ok"] is True
        assert res["netlist_audit"]["error_count"] == 0
        assert res["tapeout_signoff"]["passed"] is True
        assert Path(res["tapeout_signoff"]["gerber_zip"]).is_file()
        assert Path(res["handoff"]["board_pins_h"]).is_file()
        assert Path(res["handoff"]["signoff_workbench_html"]).is_file()
        assert res["annotated_edition"]["electrical_changes"] == 0

        # Also test ESP32-S3 USB-C IoT prompt via MCP `eda_design_from_prompt` (`schematic_only=True` fast path)
        out_esp = Path(tmp) / "esp32_usbc_nfc"
        esp_res = dispatch_tool(
            "eda_design_from_prompt",
            {
                "prompt": "设计一块ESP32-S3 Type-C供电物联网终端：带I2C铁电FRAM存储与PN532 NFC读卡器",
                "out_dir": str(out_esp),
                "board_name": "esp32s3_nfc_node",
                "schematic_only": True,
            },
        )
        assert esp_res["ok"] is True
        assert esp_res["intent"]["mcu_family"] == "esp32s3"
        assert esp_res["intent"]["use_1a_3v3_ldo"] is True  # ESP32-S3 + PN532 > 260mA auto-upgrades to 1A TLV1117LV!

        # Verify CLI `parts` and `sch-audit` exit 0
        assert cli_main(["parts", "--resolve", "C113669", "--json"]) == 0
        assert cli_main(["sch-audit", "--path", str(out_stm32 / "board_project"), "--require-panel", "--json"]) == 0
