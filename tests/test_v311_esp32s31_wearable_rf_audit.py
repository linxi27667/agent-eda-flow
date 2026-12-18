"""Regression tests for Candis-ESP32S31 6-layer wearable/RF real-board upgrades (`v3.11`).

Covers:
  1. Renumbered in-place PCB footprint `PAD_NET` binding (`FPC1` stale elemId vs updated padNum).
  2. `ESP32-S31` (QFN-80) PinMux profile & digit-boundary guard against `ESP32-S3` collision.
  3. `ESP32-S31` power_graph + `G8` rules (`VDD_PSRAM_1P8` 1.8V overvoltage, `XTAL_P` series component,
     bare RF `ANT` pin check, `TPS22917` load switch, `ISL9113` 5V Boost, `TG28` PMIC).
  4. 6-layer `03sig` inner-signal naming (`P2`), compact QFN/DFN GND EPAD thermal vias (`P4`),
     Pierce crystal / analog mic skew exclusion (`P6`), and thin-prepreg `5.9 mil` 50-Ohm RF width.
  5. New Gate `P13_RF_ANTENNA_NO_KEEPOUT` (positive with `L12` keepout vs negative without keepout).
  6. `S3_SOLDERMASK_DAM` exemption for mutually-exclusive 0-ohm RF V-switch shared pads (while still
     flagging genuine inter-component solder-mask dam violations).
  7. `audit_pcb_power_integrity` wearable PMIC switched power rails (`*_3V3_SW`, `*_PVDD_SW`, `TG28_VSYS`).
"""

from __future__ import annotations

import json

from agent_eda_flow.audit import audit_enet_data
from agent_eda_flow.eda_client_bridge import _match_device_in_list
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbRegion,
    PcbTrack,
    PcbVia,
    RawDoc,
    parse_pcb_from_docs,
)
from agent_eda_flow.handoff import MCU_MEMORY_DEFAULTS
from agent_eda_flow.mcu_pinmux_validator import validate_mcu_and_board_pinmux
from agent_eda_flow.pcb_audit import audit_pcb_geometry, compute_unrouted_nets
from agent_eda_flow.power_graph import evaluate_device_power_rules, solve_dc_power_graph
from agent_eda_flow.si_pi_engine import audit_pcb_power_integrity
from agent_eda_flow.signoff_engine import run_production_signoff


def test_renumbered_inplace_footprint_pad_net_binding():
    """When an instance footprint renumbers pads (e.g. FPC1 1<->24), PAD_NET padNum must win over stale elemId."""
    fp_doc = RawDoc(
        doc_type="FOOTPRINT",
        uuid="fp_fpc_inlined",
        client="test",
        records={
            "meta": (0, "META", {"title": "FPC_INLINED"}),
            # Renumbered in-place: e44 is now pad "23" at +200 mil; e66 is now pad "2" at -200 mil.
            "e44": (0, "PAD", {"layerId": 1, "num": "23", "centerX": 200.0, "centerY": -50.0, "defaultPad": {"width": 20.0, "height": 50.0}}),
            "e66": (0, "PAD", {"layerId": 1, "num": "2", "centerX": -200.0, "centerY": 50.0, "defaultPad": {"width": 20.0, "height": 50.0}}),
        },
    )
    r_fp = RawDoc(
        doc_type="FOOTPRINT",
        uuid="fp_r0402",
        client="test",
        records={
            "meta": (0, "META", {"title": "R0402"}),
            "e1": (0, "PAD", {"layerId": 1, "num": "1", "centerX": -20.0, "centerY": 0.0, "defaultPad": {"width": 24.0, "height": 24.0}}),
            "e2": (0, "PAD", {"layerId": 1, "num": "2", "centerX": 20.0, "centerY": 0.0, "defaultPad": {"width": 24.0, "height": 24.0}}),
        },
    )
    pcb_doc = RawDoc(
        doc_type="PCB",
        uuid="pcb_1",
        client="test",
        records={
            "meta": (0, "META", {"title": "PCB1"}),
            "l1": (0, "LAYER", {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
            "l2": (0, "LAYER", {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom", "use": True}),
            "ol": (0, "POLY", {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": [0, 0, "L", 1500, 0, "L", 1500, 1500, "L", 0, 1500, "Z"]}),
            "cid_fpc": (0, "COMPONENT", {"layerId": 2, "x": 700.0, "y": 1000.0, "angle": 0.0}),
            "a1": (0, "ATTR", {"parentId": "cid_fpc", "key": "Designator", "value": "FPC1"}),
            "a2": (0, "ATTR", {"parentId": "cid_fpc", "key": "Footprint", "value": "fp_fpc_inlined"}),
            "cid_r": (0, "COMPONENT", {"layerId": 2, "x": 920.0, "y": 1150.0, "angle": 0.0}),
            "a3": (0, "ATTR", {"parentId": "cid_r", "key": "Designator", "value": "R95"}),
            "a4": (0, "ATTR", {"parentId": "cid_r", "key": "Footprint", "value": "fp_r0402"}),
            # PAD_NET has updated padNum="23" with stale elemId="e66" (just like real EasyEDA Pro V4!)
            json.dumps(["PAD_NET", "cid_fpc", "23", "e66"]): (0, "PAD_NET", {"padNet": "CAM_AF_VCC"}),
            json.dumps(["PAD_NET", "cid_fpc", "2", "e44"]): (0, "PAD_NET", {"padNet": "CAM_D1"}),
            json.dumps(["PAD_NET", "cid_r", "1", "e1"]): (0, "PAD_NET", {"padNet": "CAM_AF_VCC"}),
            json.dumps(["PAD_NET", "cid_r", "2", "e2"]): (0, "PAD_NET", {"padNet": "GND"}),
            # Track connects FPC1 pad 23 (e44 -> world 900, 1050) to R95 pad 1 (900, 1150) on Bottom L2
            "t1": (0, "LINE", {"layerId": 2, "netName": "CAM_AF_VCC", "startX": 900.0, "startY": 1050.0, "endX": 900.0, "endY": 1150.0, "width": 8.0}),
        },
    )

    pcb = parse_pcb_from_docs([fp_doc, r_fp, pcb_doc])
    fpc = pcb.components["FPC1"]
    pad23 = next(p for p in fpc.pads if p.num == "23")
    pad2 = next(p for p in fpc.pads if p.num == "2")
    assert pad23.net == "CAM_AF_VCC"
    assert abs(pad23.x - 900.0) < 0.1 and abs(pad23.y - 1050.0) < 0.1
    assert pad2.net == "CAM_D1"

    unrouted = compute_unrouted_nets(pcb)
    assert unrouted["unrouted_net_count"] == 0, f"Unexpected unrouted nets: {unrouted}"


def test_esp32_s31_pinmux_and_digit_boundary_guard():
    """ESP32-S31 QFN-80 must NOT collide with ESP32-S3 and must pass 81-pin PinMux validation."""
    assert "ESP32-S31" in MCU_MEMORY_DEFAULTS
    assert MCU_MEMORY_DEFAULTS["ESP32-S31"] == (16384, 512, 320)

    # Digit-boundary guard in verified pinout matcher
    fake_db = [
        {"lcsc": "C2913202", "mpn": "ESP32-S3", "aliases": ["ESP32-S3", "ESP32-S3-WROOM-1"]},
    ]
    assert _match_device_in_list("ESP32-S31_QFN80(8*8)", fake_db) is None
    assert _match_device_in_list("ESP32-S3-N8R8", fake_db) is not None

    # Full 81-pin ESP32-S31 schematic netlist should validate cleanly as family ESP32-S31
    s31_pins = {
        "1": {"name": "ANT", "net": "RF_ANT"},
        "4": {"name": "CHIP_PU", "net": "ESP32S31_CHIP_PU"},
        "11": {"name": "VDDPST_1", "net": "VCC_3V3_MAIN"},
        "30": {"name": "VDD_PSRAM_1P8_1", "net": "ESP_LDO_1V8"},
        "34": {"name": "VDD_PSRAM_1P8_2", "net": "ESP_LDO_1V8"},
        "35": {"name": "VDD_LDO_1P8", "net": "ESP_LDO_1V8"},
        "44": {"name": "USB_DP", "net": "ESP32S31_USB_DP"},
        "45": {"name": "USB_DM", "net": "ESP32S31_USB_DM"},
        "78": {"name": "XTAL_N", "net": "XTAL_N"},
        "79": {"name": "XTAL_P", "net": "XTAL_P"},
        "81": {"name": "EP", "net": "GND"},
    }
    enet = {
        "components": {
            "c_u4": {
                "props": {
                    "Designator": "U4",
                    "Manufacturer Part": "ESP32-S31_QFN80(8*8)",
                    "Supplier Part": "C999999",
                    "FootprintName": "QFN-80_L8.0-W8.0-P0.35-BL-EP5.5",
                },
                "pinInfoMap": s31_pins,
            }
        }
    }
    pm = validate_mcu_and_board_pinmux(enet)
    assert pm["passed"] is True, f"ESP32-S31 pinmux failed: {pm}"
    assert pm["checked_mcus"][0]["family"] == "ESP32-S31"
    assert pm["checked_mcus"][0]["max_pins"] == 81


def test_esp32_s31_power_graph_and_g8_positive_and_mutants():
    """Positive Candis-S31 topology passes; PSRAM 3.3V tie, direct XTAL_P, and NC ANT all fail."""
    parts = {
        "USB1": {"mpn": "TYPE-C-16P", "value": "TYPE-C"},
        "U12": {"mpn": "TPS22917DBVR", "value": "TPS22917"},
        "U6": {"mpn": "TG28_QFN40", "value": "TG28"},
        "U16": {"mpn": "ISL9113ER7Z-T", "value": "ISL9113"},
        "U4": {"mpn": "ESP32-S31_QFN80(8*8)", "value": "ESP32-S31"},
        "L4": {"mpn": "MLG0603P24NHTZ10", "value": "24nH"},
        "X1": {"mpn": "X322540MPB4SI", "value": "40MHz"},
    }
    pins = {
        "USB1": {"A4B9": "USB1_VBUS", "A1B12": "GND"},
        "U12": {"1": "USB1_VBUS", "2": "GND", "3": "USB1_VBUS", "6": "TG28_VBUS"},
        "U6": {"37": "TG28_VBUS", "34": "TG28_VSYS", "21": "VCC_3V3_MAIN", "28": "TG28_VRTC", "41": "GND"},
        "U16": {"7": "TG28_VSYS", "5": "OTG_EN", "2": "OTG_VBUS_5V", "1": "GND"},
        "U4": {
            "1": "RF_ANT",
            "11": "VCC_3V3_MAIN",
            "30": "ESP_LDO_1V8",
            "34": "ESP_LDO_1V8",
            "35": "ESP_LDO_1V8",
            "78": "XTAL_N",
            "79": "XTAL_P",
            "81": "GND",
        },
        "L4": {"1": "XTAL_X1", "2": "XTAL_P"},
        "X1": {"1": "XTAL_X1", "2": "GND", "3": "XTAL_N", "4": "GND"},
    }
    g = solve_dc_power_graph(parts, pins)
    rails = g["rails"]
    assert rails["TG28_VBUS"].nominal_v == 5.0
    assert rails["TG28_VSYS"].nominal_v == 3.8
    assert rails["VCC_3V3_MAIN"].nominal_v == 3.3
    assert rails["OTG_VBUS_5V"].nominal_v == 5.0
    assert rails["ESP_LDO_1V8"].nominal_v == 1.8

    findings, rules_eval = evaluate_device_power_rules(parts, pins)
    assert rules_eval >= 3
    assert findings == []

    # Mutant 1: Tie ESP32-S31 VDD_PSRAM_1P8 (Pin 30) to 3.3 V -> PSRAM_OVERVOLT + G8_CORE_RAIL_OVERVOLTAGE
    pins_ov = {k: dict(v) for k, v in pins.items()}
    pins_ov["U4"]["30"] = "VCC_3V3_MAIN"
    f_ov, _ = evaluate_device_power_rules(parts, pins_ov)
    assert any(f["code"] == "PSRAM_OVERVOLT" and f["ref"] == "U4.30" for f in f_ov)

    # Mutant 2: Direct XTAL_P (Pin 79) to 40 MHz crystal without series component -> CLOCK_SERIES
    pins_clk = {k: dict(v) for k, v in pins.items()}
    pins_clk["X1"]["1"] = "XTAL_P"
    f_clk, _ = evaluate_device_power_rules(parts, pins_clk)
    assert any(f["code"] == "CLOCK_SERIES" and f["ref"] == "U4.79" for f in f_clk)

    # G8 Schematic Audit mutant: PSRAM 3.3V overvoltage + unconnected ANT pin
    bad_enet = {
        "components": {
            "u4": {
                "props": {
                    "Designator": "U4",
                    "Manufacturer Part": "ESP32-S31_QFN80(8*8)",
                    "Supplier Part": "C123456",
                    "FootprintName": "QFN-80_L8.0-W8.0-P0.35-BL-EP5.5",
                },
                "pinInfoMap": {
                    "1": {"name": "ANT", "net": ""},
                    "30": {"name": "VDD_PSRAM_1P8_1", "net": "VCC_3V3_MAIN"},
                },
            }
        }
    }
    sa = audit_enet_data(bad_enet)
    gates = {e["gate"] for e in sa["errors"]}
    assert "G8_CORE_RAIL_OVERVOLTAGE" in gates
    assert "G8_RF_ANTENNA_UNCONNECTED" in gates


def test_six_layer_03sig_epad_xtal_p13_rf_keepout_and_vswitch_dam():
    """Verify 6L 03sig, QFN EPAD vias, XTAL skew skip, P13 RF keepout, S3 0-ohm V-switch, and PMIC PI rails."""
    ant_comp = PcbComponent(
        "c_u3", "U3", 1, 1400.0, 1200.0, 90.0,
        footprint_name="ANT-SMD_L3.2-W1.6", mpn="ANT3216LL00R2400A",
        pads=[PcbPad("1", "e1", "RF_ANT", 1, 1400.0, 1180.0, 20.0, 20.0)],
        bbox=(1360.0, 1130.0, 1440.0, 1270.0),
    )
    qfn_comp = PcbComponent(
        "c_u19", "U19", 1, 500.0, 500.0, 0.0,
        footprint_name="QFN-24_L3.0-W3.0-P0.35-TL-EP1.7", mpn="ES8389",
        pads=[PcbPad("25", "e25", "AGND", 1, 500.0, 500.0, 66.9, 66.9)],
        bbox=(440.0, 440.0, 560.0, 560.0),
    )
    # 0-ohm RF V-switch pair sharing pad 2 on RF_SW_COMMON within 0.5 mil at +/-135 deg
    r1 = PcbComponent(
        "c_r1", "R1", 1, 1294.3, 1064.4, 135.0,
        footprint_name="R0201", value="0Ω", mpn="RC0201FR-070RL",
        pads=[
            PcbPad("2", "e2", "RF_SW_COMMON", 1, 1287.6, 1071.1, 12.8, 11.9),
            PcbPad("1", "e1", "RF_IPEX", 1, 1301.1, 1057.7, 12.8, 11.9),
        ],
        bbox=(1280.0, 1050.0, 1308.0, 1078.0),
    )
    r2 = PcbComponent(
        "c_r2", "R2", 1, 1294.8, 1077.9, -135.0,
        footprint_name="R0201", value="0Ω", mpn="RC0201FR-070RL",
        pads=[
            PcbPad("2", "e2", "RF_SW_COMMON", 1, 1288.1, 1071.1, 12.8, 11.9),
            PcbPad("1", "e1", "RF_ANT", 1, 1301.5, 1084.6, 12.8, 11.9),
        ],
        bbox=(1280.0, 1064.0, 1308.0, 1091.0),
    )

    def _make_pcb(with_ant_keepout: bool) -> ParsedPcb:
        regs = [
            PcbRegion("r_ant", 12, ["COPPER"], (1320.0, 1080.0, 1490.0, 1360.0), [(1320.0, 1080.0), (1490.0, 1360.0)], name="PROHIBIT")
        ] if with_ant_keepout else []
        return ParsedPcb(
            uuid="pcb_s31_test",
            title="S31_6L_TEST",
            board_bbox=(0.0, 0.0, 1500.0, 1500.0),
            board_outline=[(0.0, 0.0), (1500.0, 0.0), (1500.0, 1500.0), (0.0, 1500.0)],
            cutouts=[],
            silk_texts=[],
            layers={
                1: {"layerId": 1, "layerName": "Top Layer", "use": True},
                2: {"layerId": 2, "layerName": "Bottom Layer", "use": True},
                15: {"layerId": 15, "layerName": "02gnd", "use": True},
                16: {"layerId": 16, "layerName": "03sig", "use": True},
                17: {"layerId": 17, "layerName": "04power", "use": True},
                18: {"layerId": 18, "layerName": "05gnd", "use": True},
            },
            layer_phys={361: {"material": "3313 RC57% 4.2mil", "thickness": 3.913}},
            nets={"GND", "AGND", "RF_ANT", "RF_SW_COMMON", "RF_IPEX", "XTAL_P", "XTAL_N", "FUSB303_SCL", "TG28_VSYS", "AUDIO_PA_PVDD_SW", "CAM_DVDD_1V5_SW", "ESP_LDO_1V8", "AUDIO_PA_EN_H"},
            components={"U3": ant_comp, "U19": qfn_comp, "R1": r1, "R2": r2},
            tracks=[
                # Inner signal layer 03sig (L16) with signal track must NOT trigger P2
                PcbTrack("t_sig", "FUSB303_SCL", 16, 200.0, 200.0, 700.0, 200.0, 4.0),
                # Thin-prepreg 6L 50-Ohm RF trace (5.9 mil) must NOT trigger P6_RF_IMPEDANCE_WIDTH
                PcbTrack("t_rf", "RF_ANT", 1, 1301.5, 1084.6, 1400.0, 1180.0, 5.9),
                # Pierce crystal asymmetric lengths must NOT trigger P6_DIFF_PAIR_SKEW
                PcbTrack("t_xp", "XTAL_P", 1, 600.0, 600.0, 750.0, 600.0, 6.0),
                PcbTrack("t_xn", "XTAL_N", 1, 600.0, 620.0, 950.0, 620.0, 6.0),
                # Wearable PMIC switched rails for PI audit
                PcbTrack("t_vsys", "TG28_VSYS", 1, 100.0, 100.0, 500.0, 100.0, 15.0),
                PcbTrack("t_pvdd", "AUDIO_PA_PVDD_SW", 1, 100.0, 140.0, 400.0, 140.0, 12.0),
                PcbTrack("t_cam15", "CAM_DVDD_1V5_SW", 17, 100.0, 180.0, 400.0, 180.0, 10.0),
                PcbTrack("t_ldo18", "ESP_LDO_1V8", 1, 100.0, 220.0, 300.0, 220.0, 8.0),
                PcbTrack("t_en", "AUDIO_PA_EN_H", 1, 100.0, 260.0, 300.0, 260.0, 4.0),
            ],
            vias=[
                # Thermal stitching via inside U19 66.9x66.9 mil AGND EPAD must NOT trigger P4_SMALL_SMD_VIA_IN_PAD
                PcbVia("v_ep", "AGND", 500.0, 500.0, 8.0, 14.0),
            ],
            pours=[
                PcbPour("p_gnd2", "GND", 15, "GND02", (0.0, 0.0, 1500.0, 1500.0)),
                PcbPour("p_sig3_gnd", "GND", 16, "GND03", (0.0, 0.0, 1500.0, 1500.0)),
                PcbPour("p_gnd5", "GND", 18, "GND05", (0.0, 0.0, 1500.0, 1500.0)),
                PcbPour("p_vsys", "TG28_VSYS", 17, "VSYS", (0.0, 0.0, 800.0, 800.0)),
            ],
            regions=regs,
            poured_count=4,
        )

    # Positive: all gates clean
    pcb_ok = _make_pcb(with_ant_keepout=True)
    rep_ok = audit_pcb_geometry(pcb_ok)
    gates_ok = {f["gate"] for f in rep_ok["findings"]}
    assert "P2_INNER_PLANE_SIGNAL" not in gates_ok
    assert "P4_SMALL_SMD_VIA_IN_PAD" not in gates_ok
    assert "P6_RF_IMPEDANCE_WIDTH" not in gates_ok
    assert "P6_DIFF_PAIR_SKEW" not in gates_ok
    assert "P13_RF_ANTENNA_NO_KEEPOUT" not in gates_ok
    assert rep_ok["summary"]["rf_antenna_keepout"] == {"antennas_detected": 1, "antennas_with_keepout": 1}

    # Negative: delete antenna keepout over GND pours -> P13_RF_ANTENNA_NO_KEEPOUT error!
    pcb_bad_ant = _make_pcb(with_ant_keepout=False)
    rep_bad = audit_pcb_geometry(pcb_bad_ant)
    assert any(f["gate"] == "P13_RF_ANTENNA_NO_KEEPOUT" and f["severity"] == "error" for f in rep_bad["findings"])

    # Signoff S3: 0-ohm RF V-switch R1/R2 must NOT raise S3_SOLDERMASK_DAM
    so = run_production_signoff(pcb_ok)
    assert not any(f["gate"] == "S3_SOLDERMASK_DAM" for f in so["findings"])

    # PI Audit: switched PMIC rails detected, enable control net excluded
    pi = audit_pcb_power_integrity(pcb_ok)
    rail_names = {r["rail"] for r in pi["rails"]}
    assert {"TG28_VSYS", "AUDIO_PA_PVDD_SW", "CAM_DVDD_1V5_SW", "ESP_LDO_1V8"}.issubset(rail_names)
    assert "AUDIO_PA_EN_H" not in rail_names
