"""v3.2 Bare-Chip Schematic Engine, Rational BOM & Carbon Topology Regression Tests."""

from __future__ import annotations

from pathlib import Path

from agent_eda_flow import (
    audit,
    carbon_decomposer,
    carbon_topologies,
    parts_catalog,
    sch_builder,
    sch_topology_layout,
)


def _mk_comp(des: str, mpn: str, fp: str, pins: dict[str, tuple[str, str]], value: str = "") -> dict:
    return {
        "props": {
            "Designator": des,
            "Manufacturer Part": mpn,
            "FootprintName": fp,
            "Value": value or mpn,
            "Add into BOM": "yes",
        },
        "pinInfoMap": {pno: {"name": pname, "net": pnet} for pno, (pname, pnet) in pins.items()},
    }


def test_v320_uln2003_multi_relay_auto_coalesces_to_single_driver(tmp_path: Path) -> None:
    """2..7 ind.io.relay_220vac_uln2003 blocks on one sheet share ONE ULN2003 (zero duplicate 7-ch ICs)."""
    spec = {
        "name": "ULNCoalesceTest",
        "use_client_lib": False,
        "preset": "carbon-a3",
        "sheets": ["Relays"],
        "block_instances": [
            {
                "block_id": "ind.io.relay_220vac_uln2003",
                "instance": 1,
                "sheet": 1,
                "title": "Relay CH1",
                "port_bindings": {"MCU_RLY": "MCU_RELAY1_EN", "AC_NO_A": "RLY1_AC_A", "AC_NO_B": "RLY1_AC_B"},
            },
            {
                "block_id": "ind.io.relay_220vac_uln2003",
                "instance": 2,
                "sheet": 1,
                "title": "Relay CH2",
                "port_bindings": {"MCU_RLY": "MCU_RELAY2_EN", "AC_NO_A": "RLY2_AC_A", "AC_NO_B": "RLY2_AC_B"},
            },
            {
                "block_id": "ind.io.relay_220vac_uln2003",
                "instance": 3,
                "sheet": 1,
                "title": "Relay CH3",
                "port_bindings": {"MCU_RLY": "MCU_RELAY3_EN", "AC_NO_A": "RLY3_AC_A", "AC_NO_B": "RLY3_AC_B"},
            },
        ],
        "parts": [
            {
                "id": "CN9",
                "sheet": 1,
                "block": "Control Header",
                "mpn": "HDR-1x5",
                "lcsc": "C41376127",
                "value": "CTRL_HDR",
                "footprint": {"auto": "HDR5"},
                "pin_defs": {"1": "VCC5V", "2": "GND", "3": "RLY1", "4": "RLY2", "5": "RLY3"},
                "pins": {"1": "VCC5V", "2": "GND", "3": "MCU_RELAY1_EN", "4": "MCU_RELAY2_EN", "5": "MCU_RELAY3_EN"},
            },
        ],
    }
    res = sch_builder.build_schematic_from_spec(spec, tmp_path / "proj", use_client_lib=False)
    assert res["ok"] is True, res
    assert res["part_count"] == 8  # 1 shared ULN2003 + 3 RLY + 3 CN + 1 CN9 (NOT 3 ULN2003s!)
    _, norm_blocks, norm_parts = sch_builder._normalize_spec_to_flat_parts_and_blocks(spec)
    ulns = [p for p in norm_parts if "ULN2003" in str(p.get("mpn", "")).upper()]
    relays = [p for p in norm_parts if str(p.get("id", "")).startswith("RLY")]
    assert len(ulns) == 1, f"Expected 1 shared ULN2003 for 3 relays, got {len(ulns)}"
    assert len(relays) == 3
    assert any("ULN2003" in str(b.get("title", "")) for b in norm_blocks)
    # No G8 underutilized multi-channel warning
    pma_warns = [w.get("gate") for w in (res.get("netlist_and_pinmux_audit") or {}).get("warnings") or []]
    assert "G8_UNDERUTILIZED_MULTI_CHANNEL_IC" not in pma_warns


def test_v320_g8_hardware_rationality_gates_catch_and_pass() -> None:
    """All 6 G8 hardware engineering gates fire accurately on violations and stay silent on valid circuits."""
    # 1. Bad netlist triggering all 6 G8 gates
    bad_enet = {
        "U_DRV1": _mk_comp("U_DRV1", "ULN2003ADR", "SOP-16", {"1": ("1B", "CTRL1"), "16": ("1C", "COIL1"), "8": ("GND", "GND"), "9": ("COM", "VCC5V")}),
        "U_DRV2": _mk_comp("U_DRV2", "ULN2003ADR", "SOP-16", {"1": ("1B", "CTRL2"), "16": ("1C", "COIL2"), "8": ("GND", "GND"), "9": ("COM", "VCC5V")}),
        "U_P4": _mk_comp("U_P4", "ESP32-P4NRW32", "QFN-104", {"1": ("VDD_HP", "VDD3V3"), "2": ("GND", "GND")}),
        "U_C6": _mk_comp("U_C6", "ESP32-C6FH4", "QFN-32", {"1": ("LNA_IN", "NC"), "2": ("GND", "GND")}),
        "CN1": _mk_comp("CN1", "TYPE-C-31-M-12", "USB-C-SMD", {"A5": ("CC1", "CC_SHORT"), "B5": ("CC2", "CC_SHORT"), "A4": ("VBUS", "VBUS_5V"), "A1": ("GND", "GND")}),
        "LED1": _mk_comp("LED1", "WS2812B", "LED-SMD_5050", {"1": ("VDD", "VDD3V3"), "2": ("DOUT", "NC"), "3": ("VSS", "GND"), "4": ("DIN", "RGB_DIN")}),
        "U_CODEC": _mk_comp("U_CODEC", "ES8311", "QFN-20", {"1": ("OUTP", "AU_OUTP"), "2": ("GND", "GND")}),
        "C_AC": _mk_comp("C_AC", "1uF", "C0603", {"1": ("1", "AU_OUTP"), "2": ("2", "AMP_INP")}),
        "U_AMP": _mk_comp("U_AMP", "NS4150B", "MSOP-8", {"4": ("INP", "AMP_INP"), "6": ("VDD", "VBUS_5V"), "7": ("GND", "GND")}),
    }
    bad_res = audit.audit_enet_data({"components": bad_enet})
    err_gates = {e["gate"] for e in bad_res["errors"]}
    warn_gates = {w["gate"] for w in bad_res["warnings"]}
    assert "G8_CORE_RAIL_OVERVOLTAGE" in err_gates
    assert "G8_RF_ANTENNA_UNCONNECTED" in err_gates
    assert "G8_USBC_CC_ERROR" in err_gates
    assert "G8_UNDERUTILIZED_MULTI_CHANNEL_IC" in warn_gates
    assert "G8_WS2812_UNDERVOLTAGE" in warn_gates
    assert "G8_CLASS_D_AMP_NO_INPUT_RES" in warn_gates

    # 2. Good netlist passing all 6 G8 gates (testing BOTH C->R->INP and R->C->INN orders!)
    good_enet = {
        "U_DRV1": _mk_comp("U_DRV1", "ULN2003ADR", "SOP-16", {"1": ("1B", "CTRL1"), "2": ("2B", "CTRL2"), "8": ("GND", "GND"), "9": ("COM", "VCC5V")}),
        "U_P4": _mk_comp("U_P4", "ESP32-P4NRW32", "QFN-104", {"1": ("VDD_HP", "VDD_HP_1V2"), "2": ("GND", "GND")}),
        "U_C6": _mk_comp("U_C6", "ESP32-C6FH4", "QFN-32", {"1": ("LNA_IN", "C6_RF_ANT"), "2": ("GND", "GND")}),
        "CN1": _mk_comp("CN1", "TYPE-C-31-M-12", "USB-C-SMD", {"A5": ("CC1", "USB1_CC1"), "B5": ("CC2", "USB1_CC2"), "A4": ("VBUS", "VBUS_5V"), "A1": ("GND", "GND")}),
        "LED1": _mk_comp("LED1", "WS2812B", "LED-SMD_5050", {"1": ("VDD", "VBUS_5V"), "2": ("DOUT", "NC"), "3": ("VSS", "GND"), "4": ("DIN", "RGB_5V")}),
        "U_CODEC": _mk_comp("U_CODEC", "ES8311", "QFN-20", {"1": ("OUTP", "AU_OUTP"), "2": ("OUTN", "AU_OUTN"), "3": ("GND", "GND")}),
        # Order A: Codec -> C -> R -> INP
        "C_AC1": _mk_comp("C_AC1", "1uF", "C0603", {"1": ("1", "AU_OUTP"), "2": ("2", "AU_MID_P")}),
        "R_IN1": _mk_comp("R_IN1", "10k", "R0603", {"1": ("1", "AU_MID_P"), "2": ("2", "AMP_INP")}),
        # Order B: Codec -> R -> C -> INN
        "R_IN2": _mk_comp("R_IN2", "10k", "R0603", {"1": ("1", "AU_OUTN"), "2": ("2", "AU_MID_N")}),
        "C_AC2": _mk_comp("C_AC2", "1uF", "C0603", {"1": ("1", "AU_MID_N"), "2": ("2", "AMP_INN")}),
        "U_AMP": _mk_comp("U_AMP", "NS4150B", "MSOP-8", {"4": ("INP", "AMP_INP"), "3": ("INN", "AMP_INN"), "6": ("VDD", "VBUS_5V"), "7": ("GND", "GND")}),
    }
    good_res = audit.audit_enet_data({"components": good_enet})
    good_g8 = {x["gate"] for x in [*good_res["errors"], *good_res["warnings"]] if str(x.get("gate", "")).startswith("G8_")}
    assert good_g8 == set(), f"Unexpected G8 findings on valid board: {good_g8}"


def test_v320_parts_catalog_exact_lcsc_and_barechip_entries() -> None:
    """Exact LCSC lookup never confuses prefix codes (e.g. C2286 must NOT return C22864); bare-chip parts resolve."""
    hits_2286 = parts_catalog.search_standard_parts("C2286")
    assert all(r["lcsc"] == "C2286" for r in hits_2286), f"Prefix pollution for C2286: {hits_2286}"

    for lcsc, token in [
        ("C22387510", "ESP32-P4"),
        ("C6908287", "ESP32-C6"),
        ("C78988", "SY8089"),
        ("C236671", "ME6211"),
        ("C165948", "TYPE-C"),
        ("C2846043", "CH343P"),
        ("C962342", "ES8311"),
        ("C189961", "NS4150"),
        ("C2675829", "74AHCT1G125"),
    ]:
        rows = parts_catalog.search_standard_parts(lcsc)
        assert rows and rows[0]["lcsc"] == lcsc, f"Missing verified part {lcsc}"
        assert token.upper() in str(rows[0].get("mpn", "")).upper()

    # SMD package preference on standardize_part_spec
    pt, matched = parts_catalog.standardize_part_spec(
        {"id": "R1", "ref_prefix": "R", "value": "220R", "footprint": "R0603", "pins": {"1": "A", "2": "B"}}
    )
    assert matched is True
    assert pt["lcsc"] == "C22962"
    assert "0603" in str(pt.get("footprint", "")).upper()


def test_v320_carbon_topologies_sync_buck_usbc_rf_pi_and_shared_relay() -> None:
    """New v3.2 Carbon datasheet topologies detect cleanly with textbook orientations."""
    # 1. Synchronous Buck (SY8089AAAC SOT-23-5 -> rotated 180 so IN faces LEFT, LX->L->VOUT flows RIGHT)
    buck_parts = {
        "U1": {"ref_prefix": "U", "mpn": "SY8089AAAC", "value": "SY8089AAAC", "pins": {"1": "VBUS_5V", "2": "GND", "3": "SW_3V3", "4": "VBUS_5V", "5": "FB_3V3"}},
        "L1": {"ref_prefix": "L", "mpn": "2.2uH", "value": "2.2uH", "pins": {"1": "SW_3V3", "2": "VDD3V3"}},
        "C1": {"ref_prefix": "C", "mpn": "10uF", "value": "10uF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        "C2": {"ref_prefix": "C", "mpn": "22uF", "value": "22uF", "pins": {"1": "VDD3V3", "2": "GND"}},
        "R1": {"ref_prefix": "R", "mpn": "45.3k", "value": "45.3k", "pins": {"1": "VDD3V3", "2": "FB_3V3"}},
        "R2": {"ref_prefix": "R", "mpn": "10k", "value": "10k", "pins": {"1": "FB_3V3", "2": "GND"}},
    }
    b_res = carbon_topologies._detect_sync_buck(buck_parts)
    assert b_res is not None
    b_placed, b_topo = b_res
    assert b_topo["kind"] == "sync_buck"
    assert b_placed["U1"][2] == 180
    assert b_placed["L1"][0] > b_placed["U1"][0]
    assert b_placed["C2"][0] > b_placed["L1"][0]

    # 2. USB Type-C Entry (TYPE-C-31-M-12 rotated 180 + dual independent 5.1k CC + F/D/ESD)
    usbc_parts = {
        "CN1": {
            "ref_prefix": "CN",
            "mpn": "TYPE-C-31-M-12",
            "value": "TYPE-C-31-M-12",
            "pins": {
                "A1B12": "GND", "B1A12": "GND", "A4B9": "VBUS_RAW", "B4A9": "VBUS_RAW",
                "A5": "USB1_CC1", "B5": "USB1_CC2", "A6": "USB1_DP", "B6": "USB1_DP",
                "A7": "USB1_DM", "B7": "USB1_DM", "A8": "NC", "B8": "NC", "EH1": "GND", "EH2": "GND",
            },
        },
        "R1": {"ref_prefix": "R", "mpn": "5.1k", "value": "5.1k", "pins": {"1": "USB1_CC1", "2": "GND"}},
        "R2": {"ref_prefix": "R", "mpn": "5.1k", "value": "5.1k", "pins": {"1": "USB1_CC2", "2": "GND"}},
        "F1": {"ref_prefix": "F", "mpn": "SMD0805P110TF", "value": "1.1A", "pins": {"1": "VBUS_RAW", "2": "VBUS_F1"}},
        "D1": {"ref_prefix": "D", "mpn": "SS34", "value": "SS34", "pins": {"1": "VBUS_F1", "2": "VBUS_5V"}},
        "U5": {"ref_prefix": "U", "mpn": "USBLC6-2SC6", "value": "USBLC6-2SC6", "pins": {"1": "USB1_DP", "2": "GND", "3": "USB1_DM", "4": "P4_USB_DM", "5": "VBUS_5V", "6": "P4_USB_DP"}},
    }
    u_res = carbon_topologies._detect_usbc_entry(usbc_parts)
    assert u_res is not None
    u_placed, u_topo = u_res
    assert u_topo["kind"] == "usbc_entry"
    assert u_placed["CN1"][2] == 180
    assert u_placed["R1"][0] != u_placed["R2"][0]

    # 3. 2.4GHz RF CLC Pi-Match + U.FL
    rf_parts = {
        "J1": {"ref_prefix": "J", "mpn": "U.FL-R-SMT-1", "value": "U.FL", "pins": {"1": "RF_ANT_OUT", "2": "GND", "3": "GND"}},
        "L2": {"ref_prefix": "L", "mpn": "2.2nH", "value": "2.2nH", "pins": {"1": "C6_RF_ANT", "2": "RF_ANT_OUT"}},
        "C10": {"ref_prefix": "C", "mpn": "1pF", "value": "1pF", "pins": {"1": "C6_RF_ANT", "2": "GND"}},
        "C11": {"ref_prefix": "C", "mpn": "1pF", "value": "1pF", "pins": {"1": "RF_ANT_OUT", "2": "GND"}},
    }
    rf_res = carbon_topologies._detect_rf_pi_match(rf_parts)
    assert rf_res is not None
    rf_placed, rf_topo = rf_res
    assert rf_topo["kind"] == "rf_pi_match"
    assert rf_placed["C10"][0] < rf_placed["L2"][0] < rf_placed["C11"][0] < rf_placed["J1"][0]

    # 4. 2-part Relay + CN (when ULN2003 is shared in its own driver block)
    rly2 = {
        "RLY1": {"ref_prefix": "RLY", "mpn": "HF32F", "pins": {"1": "VCC5V", "2": "COIL1_N", "3": "AC1_A", "4": "AC1_B"}},
        "CN2": {"ref_prefix": "CN", "mpn": "WJ2EDG", "pins": {"1": "AC1_A", "2": "AC1_B"}},
    }
    rly_res = carbon_topologies._detect_relay_out(rly2)
    assert rly_res is not None
    assert rly_res[1]["drv"] is None

    # 5. ME6211 LDO matches LDO_MPN_RE
    assert carbon_topologies.LDO_MPN_RE.search("ME6211C18M5G-N") is not None


def test_v320_decomposer_splits_mixed_crystal_and_reset_and_live_is_two_pin() -> None:
    """Standalone mixed Crystal + Reset block splits cleanly; live SYS_LIB 2-pin passives set is_two_pin=True."""
    design_parts = [
        {"id": "Y1", "ic": "40MHz", "lcsc": "C47089401", "pins": {"1": "XTAL_P", "2": "GND", "3": "XTAL_N", "4": "GND"}},
        {"id": "C1", "value": "12pF", "lcsc": "C1547", "pins": {"1": "XTAL_P", "2": "GND"}},
        {"id": "C2", "value": "12pF", "lcsc": "C1547", "pins": {"1": "XTAL_N", "2": "GND"}},
        {"id": "SW1", "ic": "TACT", "lcsc": "C49234124", "pins": {"1": "CHIP_PU", "2": "GND"}},
        {"id": "R1", "value": "10k", "lcsc": "C25804", "pins": {"1": "VDD3V3", "2": "CHIP_PU"}},
        {"id": "C3", "value": "1uF", "lcsc": "C15849", "pins": {"1": "CHIP_PU", "2": "GND"}},
    ]
    blocks = [{"title": "40MHz晶振与复位", "desc": "", "sheet": 1, "parts": ["Y1", "C1", "C2", "SW1", "R1", "C3"]}]
    out_blocks = carbon_decomposer.decompose_carbon_subblocks(design_parts, blocks)
    assert len(out_blocks) == 2
    part_sets = [set(b["parts"]) for b in out_blocks]
    assert {"Y1", "C1", "C2"} in part_sets
    assert {"SW1", "R1", "C3"} in part_sets

    # Live SYS_LIB 2-pin passives (no 'symbol' key, only 'lcsc' + 2 pins) MUST get is_two_pin=True!
    flat = sch_topology_layout._expand_flat_parts(design_parts)
    for ref in ("C1", "C2", "R1", "C3"):
        assert flat[ref]["is_two_pin"] is True, f"Live 2-pin passive {ref} must set is_two_pin=True"
    assert flat["Y1"]["is_two_pin"] is False


def test_v320_power_rail_parity_and_bilingual_catalog_search() -> None:
    """Short voltage rails (3V3/5V/1V8/1V2/+3V3) match across sch_builder and carbon_topologies without false positives."""
    for rail in ("3V3", "5V", "1V8", "1V2", "+3V3", "+5V", "3.3V", "1.8V", "VDD3V3", "VBUS_5V", "VDD_HP", "3V3_RF"):
        assert sch_builder._is_power_up_net(rail) is True, f"sch_builder missed power rail {rail}"
        assert carbon_topologies._is_pwr(rail) is True, f"carbon_topologies missed power rail {rail}"
    for sig in ("SW_3V3", "FB_3V3", "USB1_DP", "VBUS_C1", "VBUS_F1", "P4_GPIO8", "GND"):
        assert sch_builder._is_power_up_net(sig) is False, f"sch_builder false-positive on {sig}"

    # Bilingual Chinese/English catalog search hits verified bare-chip parts offline in <1ms
    for q, expected_lcsc in [
        ("WS2812B", "C2846045"),
        ("FPC 15P 0.5mm", "C262349"),
        ("双排针 2x10", "C41376127"),
        ("PH2.0 2P 喇叭座", "C2842697"),
        ("模拟麦克风 咪头", "C481302"),
        ("轻触开关 3x4", "C49234124"),
    ]:
        hits = parts_catalog.search_standard_parts(q)
        assert any(h["lcsc"] == expected_lcsc for h in hits), f"Query {q!r} missed {expected_lcsc}: {hits}"

