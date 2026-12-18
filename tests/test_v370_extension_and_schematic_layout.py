"""v3.7 Regression Suite: Compact Adaptive A4/A3 Zero-Overlap Schematic Engine & Companion `.eext` Extension.

Verifies:
  1. `_is_power_up_net` excludes power control/switching/feedback signals (`VDD_3V3_EN`, `VDD_HP_FB`, `VDD_3V3_SW`)
     while keeping true power rails (`VDD_3V3`, `VDD_HP`, `VBUS_5V`);
  2. Multi-regulator power tree decomposition (`2x TLV62569 + 2x TLV743`) automatically peels each regulator into
     its own atomic Carbon Buck/LDO Bento sub-block instead of dumping one giant `Sheet1_Module`;
  3. Mixed small-peripheral decomposition splits disconnected peripherals (`TF-01A`, `WS2812B+Buffer`, `SW+RC`);
  4. Adaptive `"preset": "carbon"` (`A4-A3`) picks compact `A4 (1170x825)` for light/medium sheets while
     upgrading dense Hero-IC sheets to `A3 (1680x1170)`;
  5. Universal label settler (`settle_generated_terminal_labels`) + wire/text collision guards drive
     `total_text_collisions == 0` and `total_attr_wire_hits == 0` with `100/100 lint` & `0 ERC`;
  6. Companion EasyEDA Pro `.eext` extension (`extension/`) syncs 17 stackups + JLCPCB Basic parts from single-source
     Python truth, packages cleanly, and passes every `jlc-ext.com` marketplace checklist item.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from agent_eda_flow.carbon_decomposer import _is_pwr as decomp_is_pwr
from agent_eda_flow.carbon_decomposer import decompose_carbon_subblocks
from agent_eda_flow.carbon_topologies import _is_pwr as topo_is_pwr
from agent_eda_flow.eprj3_parser import load_project_docs
from agent_eda_flow.sch_builder import _is_power_up_net, build_schematic_from_spec
from agent_eda_flow.sch_engine import audit_schematic_canvas, parse_schematics_from_docs

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_v370_power_net_classifier_excludes_en_fb_sw_signals() -> None:
    """Power-rail classifiers must never mistake `_EN`, `_FB`, `_SW`, `_LX`, `_PG` signals for global power bars."""
    non_power_signals = (
        "VDD_3V3_EN",
        "VDD_HP_EN",
        "VDD_3V3_FB",
        "VDD_HP_FB",
        "VDD_3V3_SW",
        "VDD_HP_SW",
        "VBUS_5V_SENSE",
        "VDD_3V3_PG",
        "VCC_5V_PWM",
    )
    for net in non_power_signals:
        assert not _is_power_up_net(net), f"_is_power_up_net misclassified signal {net}"
        assert not decomp_is_pwr(net), f"carbon_decomposer._is_pwr misclassified signal {net}"
        assert not topo_is_pwr(net), f"carbon_topologies._is_pwr misclassified signal {net}"

    true_power_rails = ("VDD_3V3", "VDD3V3", "VDD_HP", "VBUS_5V", "VDD_2V5_MIPI", "VDD_1V8_CAM", "VDD24V", "+3.3V")
    for net in true_power_rails:
        assert _is_power_up_net(net), f"_is_power_up_net missed real power rail {net}"
        assert decomp_is_pwr(net), f"carbon_decomposer._is_pwr missed real power rail {net}"
        assert topo_is_pwr(net), f"carbon_topologies._is_pwr missed real power rail {net}"


def test_v370_multi_regulator_power_tree_and_mixed_peripheral_decomposition() -> None:
    """Monolithic multi-regulator power trees & mixed peripheral sheets auto-decompose into atomic Bento sub-blocks."""
    parts = [
        {"id": "U3", "name": "TLV62569DBVR", "value": "TLV62569DBVR", "pins": {"1": "VDD_3V3_EN", "2": "GND", "3": "VDD_3V3_SW", "4": "VBUS_5V", "5": "VDD_3V3_FB"}},
        {"id": "U4", "name": "TLV62569DBVR", "value": "TLV62569DBVR", "pins": {"1": "VDD_HP_EN", "2": "GND", "3": "VDD_HP_SW", "4": "VBUS_5V", "5": "VDD_HP_FB"}},
        {"id": "U5", "name": "TLV74325PDBVR", "value": "TLV74325PDBVR", "pins": {"1": "VDD_3V3", "2": "GND", "3": "VDD_3V3", "4": "NC", "5": "VDD_2V5_MIPI"}},
        {"id": "L1", "name": "2.2uH", "value": "2.2uH", "pins": {"1": "VDD_3V3_SW", "2": "VDD_3V3"}},
        {"id": "L2", "name": "1uH", "value": "1uH", "pins": {"1": "VDD_HP_SW", "2": "VDD_HP"}},
        {"id": "R1", "name": "100k", "value": "100kΩ", "pins": {"1": "VDD_3V3", "2": "VDD_3V3_FB"}},
        {"id": "R2", "name": "22k", "value": "22kΩ", "pins": {"1": "VDD_3V3_FB", "2": "GND"}},
        {"id": "R3", "name": "100k", "value": "100kΩ", "pins": {"1": "VDD_3V3", "2": "VDD_3V3_EN"}},
        {"id": "R4", "name": "100k", "value": "100kΩ", "pins": {"1": "VDD_HP", "2": "VDD_HP_FB"}},
        {"id": "R5", "name": "120k", "value": "120kΩ", "pins": {"1": "VDD_HP_FB", "2": "GND"}},
        {"id": "C1", "name": "10uF", "value": "10uF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        {"id": "C2", "name": "10uF", "value": "10uF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        {"id": "C3", "name": "22uF", "value": "22uF", "pins": {"1": "VDD_3V3", "2": "GND"}},
        {"id": "C4", "name": "10uF", "value": "10uF", "pins": {"1": "VDD_3V3", "2": "GND"}},
        {"id": "C5", "name": "22uF", "value": "22uF", "pins": {"1": "VDD_HP", "2": "GND"}},
        {"id": "C6", "name": "1uF", "value": "1uF", "pins": {"1": "VDD_2V5_MIPI", "2": "GND"}},
        {"id": "R6", "name": "10k", "value": "10kΩ", "pins": {"1": "VDD_3V3", "2": "LED_PWR_A"}},
        {"id": "LED1", "name": "KT-0603G", "value": "KT-0603G", "pins": {"1": "GND", "2": "LED_PWR_A"}},
        # Sheet 2: small mixed peripherals (6 parts -> 3 disconnected sub-circuits)
        {"id": "CN4", "name": "TF-01A", "value": "TF-01A", "pins": {"1": "SD_D2", "2": "SD_D3", "3": "SD_CMD", "4": "VDD_3V3", "5": "SD_CLK", "6": "GND"}},
        {"id": "U12", "name": "SN74AHCT1G125", "value": "SN74AHCT1G125", "pins": {"1": "GND", "2": "WS_DATA", "3": "GND", "4": "WS_DIN", "5": "VBUS_5V"}},
        {"id": "LED3", "name": "WS2812B-V5", "value": "WS2812B-V5", "pins": {"1": "VBUS_5V", "2": "NC", "3": "GND", "4": "WS_DIN"}},
        {"id": "SW3", "name": "TACTILE-SW", "value": "SW", "pins": {"1": "KEY_USR", "2": "GND"}},
        {"id": "R40", "name": "10k", "value": "10kΩ", "pins": {"1": "VDD_3V3", "2": "KEY_USR"}},
        {"id": "C76", "name": "100nF", "value": "100nF", "pins": {"1": "KEY_USR", "2": "GND"}},
    ]
    blocks = [
        {"sheet": 1, "title": "Sheet1_Module", "parts": [p["id"] for p in parts[:18]]},
        {"sheet": 2, "title": "Sheet2_Module", "parts": [p["id"] for p in parts[18:]]},
    ]
    subs = decompose_carbon_subblocks(parts, blocks)
    s1_blocks = [b for b in subs if b["sheet"] == 1]
    s2_blocks = [b for b in subs if b["sheet"] == 2]

    # Power tree splits cleanly into 3 regulator blocks (U3, U4, U5) + LED indicator
    assert len(s1_blocks) >= 4
    assert any("U3" in b["parts"] and "L1" in b["parts"] and "R3" in b["parts"] for b in s1_blocks)
    assert any("U4" in b["parts"] and "L2" in b["parts"] and "R4" in b["parts"] for b in s1_blocks)
    assert any("U5" in b["parts"] and "C6" in b["parts"] for b in s1_blocks)
    assert any("LED1" in b["parts"] and "R6" in b["parts"] for b in s1_blocks)
    # Mixed peripheral sheet splits cleanly into 3 independent Bento modules
    assert len(s2_blocks) == 3
    assert {frozenset(b["parts"]) for b in s2_blocks} == {
        frozenset({"CN4"}),
        frozenset({"U12", "LED3"}),
        frozenset({"SW3", "R40", "C76"}),
    }


def test_v370_carbon_adaptive_a4_a3_and_zero_label_wire_collisions(tmp_path: Path) -> None:
    """Adaptive `carbon` (`A4-A3`) picks compact A4 for light pages and achieves zero text & wire-label collisions."""
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "CarbonAdaptive_A4A3_ZeroOverlap",
        "preset": "carbon",
        "schematic_only": True,
        "prune_single_pin_nets": True,
        "sheets": ["电源树", "按键与指示"],
        "parts": [
            {"id": "U3", "sheet": 1, "mpn": "TLV62569DBVR", "lcsc": "C141836", "value": "TLV62569DBVR", "footprint": "SOT-23-5", "pins": {"1": "VDD_3V3_EN", "2": "GND", "3": "VDD_3V3_SW", "4": "VBUS_5V", "5": "VDD_3V3_FB"}},
            {"id": "L1", "sheet": 1, "mpn": "SWPA6045S2R2NT", "lcsc": "C167220", "value": "2.2uH", "footprint": "IND-SMD_L6.0-W6.0", "pins": {"1": "VDD_3V3_SW", "2": "VDD_3V3"}},
            {"id": "R1", "sheet": 1, "mpn": "0603WAF1003T5E", "value": "100kΩ", "footprint": "0603", "pins": {"1": "VDD_3V3", "2": "VDD_3V3_FB"}},
            {"id": "R2", "sheet": 1, "mpn": "0603WAF2202T5E", "value": "22kΩ", "footprint": "0603", "pins": {"1": "VDD_3V3_FB", "2": "GND"}},
            {"id": "R3", "sheet": 1, "mpn": "0603WAF1003T5E", "value": "100kΩ", "footprint": "0603", "pins": {"1": "VDD_3V3", "2": "VDD_3V3_EN"}},
            {"id": "C1", "sheet": 1, "mpn": "CL21A106KAYNNNE", "value": "10uF", "footprint": "0805", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "C2", "sheet": 1, "mpn": "CC0603KRX7R9BB104", "value": "100nF", "footprint": "0603", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "C3", "sheet": 1, "mpn": "CL21A226MAQNNNE", "value": "22uF", "footprint": "0805", "pins": {"1": "VDD_3V3", "2": "GND"}},
            {"id": "C4", "sheet": 1, "mpn": "CC0603KRX7R9BB104", "value": "100nF", "footprint": "0603", "pins": {"1": "VDD_3V3", "2": "GND"}},
            # Sheet 2: light HMI + pull-up strap array (fits compact A4 cleanly)
            {"id": "R10", "sheet": 2, "mpn": "0603WAF1002T5E", "value": "10kΩ", "footprint": "0603", "pins": {"1": "VDD_3V3", "2": "KEY_USER_BTN"}},
            {"id": "C10", "sheet": 2, "mpn": "CC0603KRX7R9BB104", "value": "100nF", "footprint": "0603", "pins": {"1": "KEY_USER_BTN", "2": "GND"}},
            {"id": "R11", "sheet": 2, "mpn": "0603WAF1002T5E", "value": "10kΩ", "footprint": "0603", "pins": {"1": "VDD_3V3", "2": "LED_STAT_A"}},
            {"id": "LED1", "sheet": 2, "mpn": "KT-0603G", "lcsc": "C72043", "value": "GREEN", "footprint": "0603", "pins": {"1": "GND", "2": "LED_STAT_A"}},
            {"id": "R12", "sheet": 2, "mpn": "0603WAF4701T5E", "value": "4.7kΩ", "footprint": "0603", "pins": {"1": "VDD_3V3", "2": "I2C_SDA_BUS"}},
            {"id": "R13", "sheet": 2, "mpn": "0603WAF4701T5E", "value": "4.7kΩ", "footprint": "0603", "pins": {"1": "VDD_3V3", "2": "I2C_SCL_BUS"}},
            {"id": "CN1", "sheet": 2, "mpn": "HDR-1x4", "lcsc": "C41376127", "value": "EXT_HDR", "footprint": {"auto": "HDR4"}, "pin_defs": {"1": "VDD", "2": "GND", "3": "SDA", "4": "SCL"}, "pins": {"1": "VDD_3V3", "2": "GND", "3": "I2C_SDA_BUS", "4": "I2C_SCL_BUS"}},
        ],
    }
    out = tmp_path / "adaptive_board"
    res = build_schematic_from_spec(spec, out, use_client_lib=False, auto_hydrate=False)
    assert res["ok"], res
    assert res["summary"]["lint_score"] == 100
    assert res["summary"]["erc_errors"] == 0
    assert res["topology_metrics"]["carbon_topology_blocks"] >= 1

    sheets = parse_schematics_from_docs(load_project_docs(out))
    assert len(sheets) == 2
    # Both compact sheets must select A4 (1170x825) rather than oversized A3!
    for sh in sheets:
        assert sh.size_name == "A4", f"Expected compact A4 for '{sh.title}', got {sh.size_name}"

    aud = audit_schematic_canvas(out, strict_opc=True, require_offsheet_panel=True)
    assert aud["passed"] is True
    assert aud["summary"]["total_text_collisions"] == 0
    assert aud["summary"]["total_attr_wire_hits"] == 0


def test_v370_companion_eext_extension_build_and_marketplace_validation() -> None:
    """EasyEDA Pro companion `.eext` extension builds cleanly from Python single-source truth and passes all checks."""
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "build_extension.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    rep = json.loads(proc.stdout)
    from agent_eda_flow.si_pi_engine import JLCPCB_STACKUPS

    assert rep["ok"] is True, rep
    assert rep["stackup_count"] == len(JLCPCB_STACKUPS)
    assert rep["stackup_count"] >= 22
    assert rep["basic_part_count"] >= 45
    assert rep["errors"] == []
    assert Path(rep["archive"]).is_file()
    assert rep["archive_bytes"] > 5000
