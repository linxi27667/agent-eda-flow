"""v3.4 Clean-room tests for generalized DC power-path rules (A2), unified S1/write gates (A1),
sheet-frame vs SMD Width/Height disambiguation (A4), and 2D keepout obligation coverage +
user-region ownership (A7).
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from agent_eda_flow import mcu_pinmux_validator as pm
from agent_eda_flow import workflow_compiler as wf
from agent_eda_flow.eprj3_parser import PcbRegion, RawDoc, parse_container_text
from agent_eda_flow.pcb_placer import run_pcb_place_file
from agent_eda_flow.pcb_router import run_pcb_route_file
from agent_eda_flow.pcb_writer import PcbPatch, RegionSpec, apply_patch_to_container_text
from agent_eda_flow.power_graph import evaluate_device_power_rules, parse_resistance_ohms
from agent_eda_flow.quality_gate import audit_project_electrical_rules
from agent_eda_flow.sch_builder import build_schematic_from_spec
from agent_eda_flow.sch_engine import parse_schematics_from_docs


def _minimal_valid_p4_c6_circuit() -> tuple[dict[str, dict], dict[str, dict[str, str]]]:
    """Positive-control ESP32-P4 + ESP32-C6 minimal power/control topology that satisfies all rules."""
    parts = {
        "J1": {"id": "J1", "mpn": "TYPE-C-16P", "value": "TYPE-C-16P", "dnp": False},
        "U5": {"id": "U5", "mpn": "SY8089AAAC", "value": "SY8089AAAC", "dnp": False},
        "L1": {"id": "L1", "mpn": "SWPA4020S2R2NT", "value": "2.2uH", "dnp": False},
        "R4": {"id": "R4", "mpn": "0603WAF1003T5E", "value": "100kΩ", "dnp": False},
        "R5": {"id": "R5", "mpn": "0603WAF2202T5E", "value": "22kΩ", "dnp": False},
        "U6": {"id": "U6", "mpn": "TLV62569DBVR", "value": "TLV62569DBVR", "dnp": False},
        "L2": {"id": "L2", "mpn": "SWPA4020S1R0NT", "value": "1.0uH", "dnp": False},
        "R6": {"id": "R6", "mpn": "0603WAF1003T5E", "value": "100kΩ", "dnp": False},
        "R7": {"id": "R7", "mpn": "0603WAF1003T5E", "value": "100kΩ", "dnp": False},
        "U7": {"id": "U7", "mpn": "TLV74325PDBVR", "value": "TLV74325PDBVR", "dnp": False},
        "U1": {"id": "U1", "mpn": "ESP32-P4NRW32", "value": "ESP32-P4NRW32", "dnp": False},
        "U2": {"id": "U2", "mpn": "ESP32-C6FH4", "value": "ESP32-C6FH4", "dnp": False},
    }
    pins = {
        "J1": {"A4B9": "VBUS_5V", "A1B12": "GND"},
        "U5": {"1": "VBUS_5V", "2": "GND", "3": "SW_3V3", "4": "VBUS_5V", "5": "FB_3V3"},
        "L1": {"1": "SW_3V3", "2": "VDD_3V3"},
        "R4": {"1": "VDD_3V3", "2": "FB_3V3"},
        "R5": {"1": "FB_3V3", "2": "GND"},
        "U6": {"1": "EN_DCDC", "2": "GND", "3": "SW_HP", "4": "VDD_3V3", "5": "FB_HP"},
        "L2": {"1": "SW_HP", "2": "VDD_HP"},
        "R6": {"1": "VDD_HP", "2": "FB_HP"},
        "R7": {"1": "FB_HP", "2": "GND"},
        "U7": {"1": "VDD_3V3", "2": "GND", "3": "VDD_3V3", "4": "NC", "5": "VDD_2V5_MIPI"},
        "U1": {
            "9": "VDD_3V3",
            "21": "VDD_3V3",
            "26": "VDD_HP",
            "41": "VDD_2V5_MIPI",
            "42": "CSI_D0N",
            "43": "CSI_D0P",
            "49": "USB_DM",
            "50": "USB_DP",
            "54": "NC",
            "59": "VO2_PSRAM",
            "67": "VO2_PSRAM",
            "72": "VO2_PSRAM",
            "76": "VDD_HP",
            "78": "FB_HP",
            "79": "EN_DCDC",
            "91": "VDD_HP",
            "101": "VDD_3V3",
            "102": "VDD_3V3",
        },
        "U2": {"2": "VDD_3V3", "3": "VDD_3V3", "5": "VDD_3V3", "20": "VDD_3V3", "29": "VDD_3V3", "32": "VDD_3V3"},
    }
    return parts, pins


def _tree_sha256(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_v340_positive_minimal_p4_c6_system_has_zero_power_or_pinmux_errors() -> None:
    parts, pins = _minimal_valid_p4_c6_circuit()
    findings, rules_evaluated = evaluate_device_power_rules(parts, pins)
    assert rules_evaluated >= 4
    assert findings == []

    # Equivalent enet passes mcu_pinmux_validator with BOTH U1 (ESP32-P4) and U2 (ESP32-C6) verified
    enet = {
        "components": {
            ref: {
                "props": {
                    "Designator": ref,
                    "Manufacturer Part": part["mpn"],
                    "Value": part["value"],
                    "FootprintName": "QFN-104" if ref == "U1" else ("QFN-32" if ref == "U2" else "SOT-23-5"),
                },
                "pinInfoMap": {pno: {"name": pno, "net": net} for pno, net in pins[ref].items()},
            }
            for ref, part in parts.items()
        }
    }
    pm_res = pm.validate_mcu_and_board_pinmux(enet)
    assert pm_res["passed"] is True, pm_res["errors"]
    checked = {row["designator"]: row["family"] for row in pm_res["checked_mcus"]}
    assert checked == {"U1": "ESP32-P4", "U2": "ESP32-C6"}


def test_v340_psram_recommended_vs_abs_max_and_revision_pin54_rules() -> None:
    assert parse_resistance_ohms("0 ohm") == 0.0
    assert parse_resistance_ohms("44000") == 44000.0
    assert parse_resistance_ohms("4k7") == 4700.0

    # 1.96 V on VDD_PSRAM -> PSRAM_SUPPLY_RANGE (outside 1.65..1.95 V), NOT PSRAM_ABS_MAX (> 1.98 V)
    parts, pins = _minimal_valid_p4_c6_circuit()
    parts["R4"]["value"] = "45.33kΩ"
    parts["R4"]["mpn"] = "TEST_45K33"
    parts["R5"]["value"] = "20kΩ"
    parts["R5"]["mpn"] = "TEST_20K"
    pins["U1"]["59"] = "VDD_3V3"
    pins["U1"]["67"] = "VDD_3V3"
    findings, _ = evaluate_device_power_rules(parts, pins)
    codes_59 = {f["code"] for f in findings if f["ref"] == "U1.59"}
    assert "PSRAM_SUPPLY_RANGE" in codes_59
    assert "PSRAM_ABS_MAX" not in codes_59

    # 1.99 V on VDD_PSRAM -> PSRAM_ABS_MAX (> 1.98 V)
    parts2, pins2 = copy.deepcopy((parts, pins))
    parts2["R4"]["value"] = "46.33kΩ"
    findings2, _ = evaluate_device_power_rules(parts2, pins2)
    f59 = next(f for f in findings2 if f["ref"] == "U1.59")
    assert f59["code"] == "PSRAM_ABS_MAX"
    assert f59["evidence"]["nominal_v"] == pytest.approx(0.6 * (1 + 46.33 / 20.0), abs=0.001)
    assert f59["evidence"]["kind"] == "calculated"
    assert {"U5", "L1", "R4", "R5"} <= set(f59["evidence"]["contributors"])

    # ESP32-P4 silicon_rev v3.x requires Pin 54 connected (HP_PIN_MISSING when NC)
    parts3, pins3 = _minimal_valid_p4_c6_circuit()
    parts3["U1"]["silicon_rev"] = "v3.0"
    findings3, _ = evaluate_device_power_rules(parts3, pins3)
    assert any(f["code"] == "HP_PIN_MISSING" and f["ref"] == "U1.54" for f in findings3)
    pins3["U1"]["54"] = "VDD_HP"
    findings4, _ = evaluate_device_power_rules(parts3, pins3)
    assert not any(f["code"] == "HP_PIN_MISSING" for f in findings4)


def test_v340_uncovered_mcu_fails_instead_of_silent_empty_pass() -> None:
    enet = {
        "components": {
            "c1": {
                "props": {"Designator": "U1", "Manufacturer Part": "RP2040", "FootprintName": "QFN-56"},
                "pinInfoMap": {"1": {"name": "IOVDD", "net": "VDD3V3"}},
            }
        }
    }
    res = pm.validate_mcu_and_board_pinmux(enet)
    assert res["passed"] is False
    assert any(e.get("gate") == "G7_UNSUPPORTED_MCU_UNCOVERED" for e in res["errors"])


def test_v340_write_entries_refuse_and_preserve_files_on_electrical_failure(tmp_path: Path) -> None:
    """P0 electrical failure blocks workflow-check, pcb-place, and pcb-route BEFORE touching disk."""
    out_dir = tmp_path / "p4_bad_psram"
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "P4_BadPsram_Test",
        "board": {"width_mil": 2400, "height_mil": 1600, "layers": 4, "stackup": "JLC04161H-7628"},
        "parts": [
            {
                "id": "U5",
                "mpn": "SY8089AAAC",
                "value": "SY8089AAAC",
                "pins": {"1": "VBUS_5V", "2": "GND", "3": "SW_3V3", "4": "VBUS_5V", "5": "FB_3V3"},
            },
            {"id": "L1", "mpn": "SWPA4020S2R2NT", "value": "2.2uH", "pins": {"1": "SW_3V3", "2": "SAFE_1V8"}},
            {"id": "R4", "mpn": "0603WAF1003T5E", "value": "100kΩ", "pins": {"1": "SAFE_1V8", "2": "FB_3V3"}},
            {"id": "R5", "mpn": "0603WAF2202T5E", "value": "22kΩ", "pins": {"1": "FB_3V3", "2": "GND"}},
            {
                "id": "U1",
                "mpn": "ESP32-P4NRW32",
                "value": "ESP32-P4NRW32",
                "pins": {"9": "SAFE_1V8", "59": "SAFE_1V8", "67": "SAFE_1V8", "105": "GND"},
            },
        ],
    }
    build_schematic_from_spec(spec, out_dir, use_client_lib=False, auto_hydrate=False)
    eprj = next(out_dir.glob("*.eprj3"))

    elec = audit_project_electrical_rules(eprj)
    assert elec["ok"] is False
    assert {("U1.59", "PSRAM_ABS_MAX"), ("U1.67", "PSRAM_ABS_MAX")} <= {(f["ref"], f["code"]) for f in elec["findings"]}

    before_hashes = _tree_sha256(out_dir)

    wf_file = wf.evaluate_workflow_gates(eprj)
    wf_dir = wf.evaluate_workflow_gates(out_dir)
    for res in (wf_file, wf_dir):
        assert res["start_at_phase"] == 1
        assert 1 not in res["skip_phases"]
        assert res["design_quality"]["ok"] is False
        assert res["current_blocking_stage"].startswith("S1_")
        assert "pcb-route" not in res["recommended_next_command"]

    place_res = run_pcb_place_file(eprj, auto_plan=True, auto_resize_board=True)
    assert place_res["ok"] is False
    assert place_res["stage"] in {"design-quality", "electrical-rules"}

    route_res = run_pcb_route_file(eprj, engine="builtin")
    assert route_res["ok"] is False
    assert route_res["stage"] in {"design-quality", "electrical-rules"}

    assert _tree_sha256(out_dir) == before_hashes, "Rejected write entry must not mutate or create any file"


def test_v340_sch_engine_does_not_misclassify_smd_with_width_height_as_frame() -> None:
    """Components carrying Width/Height mechanical attributes (e.g. SMD fuse/mic) stay parts; Drawing-Symbol stays frame."""
    records = {
        "frame1": (1, "COMPONENT", {"x": 0.0, "y": 0.0, "rotation": 0.0, "attrs": {"DeviceName": "Drawing-Symbol_A3"}}),
        "a_fw": (2, "ATTR", {"parentId": "frame1", "key": "Width", "value": "1680"}),
        "a_fh": (3, "ATTR", {"parentId": "frame1", "key": "Height", "value": "1170"}),
        "comp_f1": (4, "COMPONENT", {"x": 200.0, "y": 200.0, "rotation": 0.0, "attrs": {}}),
        "a_f1d": (5, "ATTR", {"parentId": "comp_f1", "key": "Designator", "value": "F1"}),
        "a_f1v": (6, "ATTR", {"parentId": "comp_f1", "key": "Value", "value": "1812L075/13.2GR"}),
        "a_f1w": (7, "ATTR", {"parentId": "comp_f1", "key": "Width", "value": "4.5mm"}),
        "a_f1h": (8, "ATTR", {"parentId": "comp_f1", "key": "Height", "value": "3.2mm"}),
    }
    doc = RawDoc(doc_type="SCH_PAGE", uuid="sch_1", client="test", records=records)
    sheets = parse_schematics_from_docs([doc])
    assert len(sheets) == 1
    sh = sheets[0]
    assert sh.frame_comp_id == "frame1"
    assert sh.width == 1680.0 and sh.height == 1170.0
    assert [c.designator for c in sh.components if c.kind == "part"] == ["F1"]


def test_v340_keepout_2d_coverage_split_union_and_unlocked_user_region_preservation() -> None:
    """Split-union equivalent keepout passes; duplicate/shifted/wrong-layer/missing fail; user manual region survives."""
    exp = [
        RegionSpec(
            layer_id=2,
            polygon=[(100.0, 100.0), (300.0, 100.0), (300.0, 200.0), (100.0, 200.0)],
            prohibit_types=["COMPONENT", "TRACK", "COPPER", "PLANE"],
            name="XTAL_AN2867_L4_X1",
        )
    ]

    # Split into two adjacent non-overlapping halves covering 100% -> PASS (0 findings)
    split_actual = [
        PcbRegion("r1", 2, ["COMPONENT", "TRACK", "COPPER", "PLANE"], (100.0, 100.0, 200.0, 200.0), [], "SPLIT_L"),
        PcbRegion("r2", 2, ["COMPONENT", "TRACK", "COPPER", "PLANE"], (200.0, 100.0, 300.0, 200.0), [], "SPLIT_R"),
    ]
    assert wf._audit_keepout_region_coverage(split_actual, exp) == []

    # Duplicate -> REGION_DUPLICATE
    dup_actual = [
        PcbRegion("d1", 2, ["COMPONENT", "TRACK", "COPPER", "PLANE"], (100.0, 100.0, 300.0, 200.0), [], "XTAL_AN2867_L4_X1"),
        PcbRegion("d2", 2, ["COMPONENT", "TRACK", "COPPER", "PLANE"], (100.0, 100.0, 300.0, 200.0), [], "XTAL_AN2867_L4_X1"),
    ]
    assert any(f["code"] == "REGION_DUPLICATE" for f in wf._audit_keepout_region_coverage(dup_actual, exp))

    # Shifted -> REGION_SHIFTED
    shifted_actual = [
        PcbRegion("s1", 2, ["COMPONENT", "TRACK", "COPPER", "PLANE"], (600.0, 100.0, 800.0, 200.0), [], "XTAL_AN2867_L4_X1"),
    ]
    assert any(f["code"] == "REGION_SHIFTED" for f in wf._audit_keepout_region_coverage(shifted_actual, exp))

    # Wrong layer -> REGION_WRONG_LAYER
    wrong_layer_actual = [
        PcbRegion("w1", 1, ["COMPONENT", "TRACK", "COPPER", "PLANE"], (100.0, 100.0, 300.0, 200.0), [], "XTAL_AN2867_L4_X1"),
    ]
    assert any(f["code"] == "REGION_WRONG_LAYER" for f in wf._audit_keepout_region_coverage(wrong_layer_actual, exp))

    # Missing -> REGION_MISSING
    assert any(f["code"] == "REGION_MISSING" for f in wf._audit_keepout_region_coverage([], exp))

    # Unlocked user manual region survives clear_existing_regions=True
    def _row(kind: str, rid: str, body: dict) -> str:
        return json.dumps({"type": kind, "id": rid, "ticket": 1}) + "||" + json.dumps(body) + "|\n"

    text = _row("DOCHEAD", "", {"docType": "PCB", "uuid": "pcb_u"})
    text += _row("REGION", "r_auto", {"layerId": 1, "name": "XTAL_AN2867_L1_X1", "locked": False, "path": [], "prohibitType": ["COPPER"]})
    text += _row("REGION", "r_user_unlocked", {"layerId": 1, "name": "USER_ANTENNA_KEEP", "locked": False, "path": [], "prohibitType": ["TRACK"]})
    text += _row("REGION", "r_user_locked", {"layerId": 1, "name": "USER_MECH_KEEP", "locked": True, "path": [], "prohibitType": ["TRACK"]})
    patched = apply_patch_to_container_text(
        text,
        PcbPatch(clear_existing_regions=True, regions=[exp[0]]),
        target_pcb_uuid="pcb_u",
    )
    recs = parse_container_text(patched)[0].records
    names = sorted(body.get("name", "") for _, kind, body in recs.values() if kind == "REGION")
    assert names == ["USER_ANTENNA_KEEP", "USER_MECH_KEEP", "XTAL_AN2867_L4_X1"]
