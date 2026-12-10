"""Full `v1.1.0` Agent-Native Full-Stack Hardware Engineering Suite.

Verifies the purified `v1.1.0` architecture:
  1. Complete removal of offline regex prompt parsing (`intent_compiler` / `eda_design_from_prompt`);
  2. Authentic EasyEDA `SYS_LIB` physical pinouts & LCSC standard parts catalog (`61+` parts, `24` blocks, `44` IC pinouts);
  3. Live EasyEDA Pro V4 batch SDK guardrails + `27.12MHz` crystal `Gm_crit` & internal-LDO `DVDD/VCAP` physics solver;
  4. Deterministic MCU Resource, Package-Pin & Datasheet PinMux/AF Validator (`G7_*`) + Vault BOM rules (`C71371`, `C99*`);
  5. End-to-end Agent hardware loop: 4-sheet `STM32H750VBT6` industrial PLC build -> PinMux fault detection ->
     surgical `patch_schematic_project` ECO self-healing (`0.0 mil` PCB drift) -> fast 4-layer `run_autonomous_layout`
     (corridor-windowed A* + 160-mil spatial-bucket fanout) -> `tapeout-signoff`, `sch-annotate`, and C11 firmware handoff.
"""

from __future__ import annotations

import importlib.util
import os
import time
from pathlib import Path

import pytest

from agent_eda_flow.audit import audit_enet_data
from agent_eda_flow.auto_layout import run_autonomous_layout
from agent_eda_flow.eda_client_bridge import lcsc_get_pins, lcsc_search_parts
from agent_eda_flow.eprj3_parser import (
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.handoff import write_handoff_files
from agent_eda_flow.live_sch_sdk import (
    build_black_dashed_bento_frames_payload,
    build_chunked_place_js,
    build_safe_text_update_js,
)
from agent_eda_flow.mcp_server import TOOLS, dispatch_tool
from agent_eda_flow.mcu_pinmux_validator import validate_mcu_and_board_pinmux
from agent_eda_flow.parts_catalog import (
    load_standard_parts,
    resolve_part_by_lcsc_or_id,
    search_standard_parts,
)
from agent_eda_flow.pcb_placer import run_pcb_place_file
from agent_eda_flow.physics_solver import solve_schematic_physics
from agent_eda_flow.sch_builder import build_schematic_from_spec, patch_schematic_project
from agent_eda_flow.sch_engine import annotate_schematic_project
from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file


def test_v110_offline_regex_purged_and_50_mcp_tools_exposed():
    assert importlib.util.find_spec("agent_eda_flow.intent_compiler") is None
    tool_names = {t["name"] for t in TOOLS}
    assert "eda_design_from_prompt" not in tool_names
    assert len(TOOLS) == 53
    for required in (
        "eda_get_roadmap",
        "eda_parts_search",
        "eda_lcsc_pins",
        "eda_sch_build",
        "eda_sch_patch",
        "eda_pinmux_check",
        "eda_client_verify",
        "eda_client_project",
        "eda_client_open",
        "eda_sch_audit",
        "eda_sch_panel",
        "eda_sch_annotate",
        "eda_mcp_install",
    ):
        assert required in tool_names


def test_v110_parts_catalog_and_verified_syslib_pinouts():
    cat = load_standard_parts()
    assert len(cat["parts"]) >= 60

    h750_part = resolve_part_by_lcsc_or_id("C404010")
    assert h750_part["mpn"] == "STM32H750VBT6"
    assert len(h750_part["deviceUuid"]) == 32

    qspi_part = resolve_part_by_lcsc_or_id("C179171")
    assert "W25Q64" in qspi_part["mpn"]

    basic_caps = search_standard_parts("18pF", category="capacitor", basic_only=True)
    assert any(p["lcsc"] == "C1647" for p in basic_caps)

    res_search = lcsc_search_parts("INA226", live=False)
    assert res_search["count"] >= 1
    assert any(p["lcsc"] == "C49851" for p in res_search["items"])

    # 1. STM32H750VBT6 (C404010): 100 real physical pins, Pin 70/71 = PA11/PA12, Pin 48/73 = VCAP
    h7_pins = lcsc_get_pins("C404010", live=False)
    assert h7_pins["ok"] is True
    assert h7_pins["pin_count"] == 100
    pmap_h7 = {str(p["num"]): p["name"] for p in h7_pins["pins"]}
    assert "PA11" in pmap_h7["70"]
    assert "PA12" in pmap_h7["71"]
    assert "VCAP" in pmap_h7["48"].upper()
    assert "VCAP" in pmap_h7["73"].upper()

    # 2. ESP32-S3-WROOM-1U-N8R8 (C2980300): Native USB IO19/IO20 sit on physical module Pins 13 & 14 (NOT 19/20!)
    s3_pins = lcsc_get_pins("C2980300", live=False)
    assert s3_pins["ok"] is True
    pmap_s3 = {str(p["num"]): p["name"] for p in s3_pins["pins"]}
    assert "IO19" in pmap_s3["13"]
    assert "IO20" in pmap_s3["14"]
    assert "IO11" in pmap_s3["19"]

    # 3. TYPE-C-31-M-12 (C165948): Shield pins 1..4 = EH, signals use alphanumeric A4B9/B4A9/A5/B5/A6/B6/A7/B7
    usbc_pins = lcsc_get_pins("C165948", live=False)
    assert usbc_pins["ok"] is True
    pmap_usbc = {str(p["num"]): p["name"] for p in usbc_pins["pins"]}
    for sh_pin in ("1", "2", "3", "4"):
        assert pmap_usbc[sh_pin] == "EH"
    for sig_pin in ("A1B12", "B1A12", "A4B9", "B4A9", "A5", "B5", "A6", "B6", "A7", "B7"):
        assert sig_pin in pmap_usbc


def test_v110_live_sch_sdk_and_27m12_crystal_dvdd_physics():
    # Live EasyEDA Pro V4 JS SDK helpers
    uuid32 = "3c2be3f161f74df5b4bf342e235ab354"
    chunks = build_chunked_place_js([(f"C{i}", uuid32, 100.0 + i * 50, -200.0, 0, True) for i in range(1, 10)])
    assert len(chunks) == 3  # 4 + 4 + 1

    with pytest.raises(ValueError, match="32-char SYS_LIB UUID"):
        build_chunked_place_js([("C1", "C14663", 100, -100, 0, True)])

    txt_js = build_safe_text_update_js("txt_01", "Note: Keep Hot Loop <= 150mil", 1560, 420)
    assert '"LEFT_TOP"' in txt_js and "ySign" in txt_js

    bento = build_black_dashed_bento_frames_payload(
        "doc_u1",
        [{"id": "F1", "title": "24V电源输入", "rect": {"minX": 102, "minY": -503, "maxX": 898, "maxY": -97}}],
    )
    assert bento["frames"][0]["color"] == "#000000"
    assert bento["frames"][0]["lineType"] == 1
    assert bento["frames"][0]["rect"]["minX"] == 100

    # 27.12MHz CL=20pF + 2x27pF Gm_crit startup overload + PN532_DVDD 10uF internal-LDO instability
    bad_nfc_enet = {
        "components": {
            "x1": {
                "props": {"Designator": "X1", "Value": "27.12MHz", "Manufacturer Part": "X32252712MSB4SI", "Supplier Part": "C70591"},
                "pinInfoMap": {
                    "1": {"name": "1", "net": "NFC_XIN"},
                    "2": {"name": "2", "net": "GND"},
                    "3": {"name": "3", "net": "NFC_XOUT"},
                    "4": {"name": "4", "net": "GND"},
                },
            },
            "c1": {
                "props": {"Designator": "C1", "Value": "27pF", "Supplier Part": "C1653"},
                "pinInfoMap": {"1": {"name": "1", "net": "NFC_XIN"}, "2": {"name": "2", "net": "GND"}},
            },
            "c2": {
                "props": {"Designator": "C2", "Value": "27pF", "Supplier Part": "C1653"},
                "pinInfoMap": {"1": {"name": "1", "net": "NFC_XOUT"}, "2": {"name": "2", "net": "GND"}},
            },
            "c3": {
                "props": {"Designator": "C3", "Value": "22uF", "Supplier Part": "C45783"},
                "pinInfoMap": {"1": {"name": "1", "net": "PN532_DVDD"}, "2": {"name": "2", "net": "GND"}},
            },
        }
    }
    phys_bad = solve_schematic_physics(bad_nfc_enet)
    cats_bad = {f["category"] for f in phys_bad["findings"]}
    assert "CRYSTAL_GM_STARTUP_OVERLOAD" in cats_bad
    assert "INTERNAL_LDO_CAP_OVERLOAD" in cats_bad

    # Fixed: CL=12pF (C113669) + 2x18pF (C1647) + 470nF on PN532_DVDD
    good_nfc_enet = {
        "components": {
            "x1": {
                "props": {"Designator": "X1", "Value": "27.12MHz", "Manufacturer Part": "X32252712MOB4SI", "Supplier Part": "C113669"},
                "pinInfoMap": {
                    "1": {"name": "1", "net": "NFC_XIN"},
                    "2": {"name": "2", "net": "GND"},
                    "3": {"name": "3", "net": "NFC_XOUT"},
                    "4": {"name": "4", "net": "GND"},
                },
            },
            "c1": {
                "props": {"Designator": "C1", "Value": "18pF", "Supplier Part": "C1647"},
                "pinInfoMap": {"1": {"name": "1", "net": "NFC_XIN"}, "2": {"name": "2", "net": "GND"}},
            },
            "c2": {
                "props": {"Designator": "C2", "Value": "18pF", "Supplier Part": "C1647"},
                "pinInfoMap": {"1": {"name": "1", "net": "NFC_XOUT"}, "2": {"name": "2", "net": "GND"}},
            },
            "c3": {
                "props": {"Designator": "C3", "Value": "470nF", "Supplier Part": "C14663"},
                "pinInfoMap": {"1": {"name": "1", "net": "PN532_DVDD"}, "2": {"name": "2", "net": "GND"}},
            },
        }
    }
    phys_good = solve_schematic_physics(good_nfc_enet)
    cats_good = {f["category"] for f in phys_good["findings"]}
    assert "CRYSTAL_GM_STARTUP_OVERLOAD" not in cats_good
    assert "INTERNAL_LDO_CAP_OVERLOAD" not in cats_good


def test_v110_mcu_pinmux_and_vault_bom_guardrails(tmp_path: Path):
    # 1. STM32F103CBT6 (no Ethernet MAC) + LAN8720A + nonexistent LQFP-48 pin PC5 + USB_DP on PC15
    enet_f103_eth = {
        "components": {
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "STM32F103CBT6", "Supplier Part": "C8734", "FootprintName": "LQFP-48"},
                "pinInfoMap": {
                    "1": {"name": "VBAT", "net": "VDD3V3"},
                    "4": {"name": "PC15-OSC32_OUT", "net": "USB_DP"},
                    "11": {"name": "PA1", "net": "MCU_ETH_REF_CLK"},
                    "55": {"name": "PC5", "net": "MCU_ETH_RXD1"},
                },
            },
            "u2": {
                "props": {"Designator": "U2", "Manufacturer Part": "LAN8720A-CP-TR", "Supplier Part": "C424093"},
                "pinInfoMap": {
                    "14": {"name": "REFCLKO", "net": "MCU_ETH_REF_CLK"},
                    "7": {"name": "RXD1", "net": "MCU_ETH_RXD1"},
                },
            },
        }
    }
    pm_f103 = validate_mcu_and_board_pinmux(enet_f103_eth)
    gates_f103 = {e["gate"] for e in pm_f103["errors"]}
    assert "G7_MCU_MISSING_PERIPHERAL" in gates_f103
    assert "G7_NONEXISTENT_PACKAGE_PIN" in gates_f103
    assert "G7_ILLEGAL_PINMUX_AF" in gates_f103
    af_err = next(e for e in pm_f103["errors"] if e["gate"] == "G7_ILLEGAL_PINMUX_AF")
    assert any("PA12" in c for c in (af_err.get("legal_candidates") or []))

    # 2. ESP32-S3-WROOM-1U-N8R8 Octal-PSRAM conflict on IO36
    enet_s3 = {
        "components": {
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "ESP32-S3-WROOM-1U-N8R8", "Supplier Part": "C2980300"},
                "pinInfoMap": {
                    "2": {"name": "3V3", "net": "VDD3V3"},
                    "30": {"name": "IO36", "net": "MCU_SPI_MOSI"},
                    "40": {"name": "GND", "net": "GND"},
                },
            }
        }
    }
    pm_s3 = validate_mcu_and_board_pinmux(enet_s3)
    assert any(e["gate"] == "G7_ILLEGAL_PINMUX_AF" and "PSRAM" in e["msg"] for e in pm_s3["errors"])

    # 3. STM32H750VBT6 VCAP shorted to VDD3V3 + two relays sharing one control net + C71371 wire plug + C99 private code
    enet_h7_faults = {
        "components": {
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "STM32H750VBT6", "Supplier Part": "C404010", "FootprintName": "LQFP-100"},
                "pinInfoMap": {
                    "6": {"name": "VDD", "net": "VDD3V3"},
                    "10": {"name": "VSS", "net": "GND"},
                    "48": {"name": "VCAP", "net": "VDD3V3"},
                    "73": {"name": "VCAP", "net": "NC"},
                    "86": {"name": "PD5", "net": "SHARED_RLY_EN"},
                },
            },
            "k1": {
                "props": {"Designator": "K1", "Manufacturer Part": "HF32FV-16", "Supplier Part": "C2900493"},
                "pinInfoMap": {"1": {"name": "1", "net": "VDD5V"}, "2": {"name": "2", "net": "SHARED_RLY_EN"}},
            },
            "k2": {
                "props": {"Designator": "K2", "Manufacturer Part": "HF32FV-16", "Supplier Part": "C2900493"},
                "pinInfoMap": {"1": {"name": "1", "net": "VDD5V"}, "2": {"name": "2", "net": "SHARED_RLY_EN"}},
            },
            "j1": {
                "props": {"Designator": "J1", "Manufacturer Part": "2EDGK-5.08-02P", "Supplier Part": "C71371"},
                "pinInfoMap": {"1": {"name": "1", "net": "VDD5V"}, "2": {"name": "2", "net": "GND"}},
            },
            "d1": {
                "props": {"Designator": "D1", "Manufacturer Part": "SS510C", "Supplier Part": "C9900018665"},
                "pinInfoMap": {"1": {"name": "1", "net": "GND"}, "2": {"name": "2", "net": "VDD5V"}},
            },
        }
    }
    aud = audit_enet_data(enet_h7_faults)
    err_gates = {e["gate"] for e in aud["errors"]}
    warn_gates = {w["gate"] for w in aud["warnings"]}
    assert "G7_VCAP_MISWIRED" in err_gates
    assert "G7_SHARED_CHANNEL_CONTROL_NET" in err_gates
    assert "G3_WIRE_PLUG_ON_PCB" in err_gates
    assert "G3_NONSTANDARD_LCSC_C99" in warn_gates

    # 4. sch_builder strictly refuses unknown multi-pin ICs lacking authentic datasheet pin_defs
    bad_spec = {
        "board_name": "FakePinGuard",
        "parts": [
            {
                "id": "U1",
                "mpn": "TOTALLY_UNKNOWN_FAKE_IC_999",
                "pins": {"1": "VDD3V3", "2": "GND", "3": "SIG_A"},
            }
        ],
    }
    with pytest.raises(ValueError, match="Refusing to invent sequential fake pins"):
        build_schematic_from_spec(bad_spec, tmp_path / "refuse_fake")


def test_v110_agent_4sheet_openplc_h750_build_self_heal_autolayout_and_tapeout(tmp_path: Path):
    """Full Agent hardware loop: 4-sheet OpenPLC-H750 -> PinMux diagnosis -> zero-drift ECO patch -> 4-layer route & signoff."""
    plc_dir = tmp_path / "openplc_h750_board"

    # Sheet 1: 24V Surge + TPS54360 5V/3A Buck + 1A 3.3V LDO + INA226 24V High-Side Monitor
    # Sheet 2: STM32H750VBT6 + W25Q64 QSPI Core (initially inject illegal PinMux: FDCAN1_TX on Pin 25 PA3!)
    # Sheet 3: Isolated 5Mbps CAN-FD + Isolated RS-485
    # Sheet 4: Opto DI + 24V High-Side PMOS DO + 2x Independent 250VAC Relays
    openplc_spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "OpenPLC_H750_Industrial_V110",
        "board": {"width_mil": 4200, "height_mil": 3000, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": [
            "01_24V工业防浪涌电源树与INA226计量",
            "02_STM32H750主控与W25Q64_QSPI核心",
            "03_隔离CAN_FD与隔离RS485工业总线",
            "04_光耦DI_高边PMOS与双路继电器",
        ],
        "block_instances": [
            {"block_id": "ind.power.24v_surge_entry", "sheet": 1, "port_bindings": {"PROTECTED_24V": "VDD24V_RAW"}},
            {
                "block_id": "ind.analog.ina226_highside_power",
                "sheet": 1,
                "port_bindings": {
                    "BUS_24V_IN": "VDD24V_RAW",
                    "BUS_24V_LOAD": "VDD24V",
                    "I2C_SCL": "MCU_I2C1_SCL",
                    "I2C_SDA": "MCU_I2C1_SDA",
                    "PWR_ALERT": "MCU_PWR_ALERT",
                },
            },
            {"block_id": "ind.power.buck_24v_5v_tps54360", "sheet": 1, "port_bindings": {"VIN_24V": "VDD24V", "VOUT_5V": "VCC5V"}},
            {"block_id": "ind.power.ldo_5v_3v3_1a_tlv1117lv", "sheet": 1, "port_bindings": {"VIN_5V": "VCC5V", "VOUT_3V3": "VDD3V3"}},
            {
                "block_id": "mcu.stm32h750vbt6_core_qspi",
                "sheet": 2,
                "unused_ports_nc": True,
                "port_bindings": {
                    "FDCAN1_RX": "MCU_CAN1_RX",
                    "FDCAN1_TX": "NC",  # Deliberately unbind legal PD1 (Pin 82) and miswire FDCAN1_TX onto Pin 25 (PA3)!
                    "RS485_TX": "MCU_RS485_TX",
                    "RS485_RX": "MCU_RS485_RX",
                    "RS485_DE": "MCU_RS485_DE",
                    "I2C1_SCL": "MCU_I2C1_SCL",
                    "I2C1_SDA": "MCU_I2C1_SDA",
                },
                "pin_overrides": {
                    "STM32H750VBT6": {
                        "25": "MCU_CAN1_TX",  # Injected PinMux bug: PA3 is NOT a legal FDCAN1_TX pin!
                        "2": "MCU_PWR_ALERT",  # PE3 GPIO input
                        "3": "MCU_INPUT0",  # PE4 GPIO input
                        "4": "MCU_OUTPUT0",  # PE5 GPIO output
                        "86": "MCU_RELAY0_EN",  # PD5 GPIO output (Relay #0)
                        "87": "MCU_RELAY1_EN",  # PD6 GPIO output (Relay #1)
                    }
                },
            },
            {
                "block_id": "ind.bus.canfd_isolated_5mbps",
                "sheet": 3,
                "port_bindings": {"MCU_CAN_TX": "MCU_CAN1_TX", "MCU_CAN_RX": "MCU_CAN1_RX"},
            },
            {
                "block_id": "ind.bus.rs485_thvd1410",
                "sheet": 3,
                "port_bindings": {"MCU_TX": "MCU_RS485_TX", "MCU_RX": "MCU_RS485_RX", "MCU_DE": "MCU_RS485_DE"},
            },
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 0, "sheet": 4, "port_bindings": {"WET_24V": "VDD24V"}},
            {"block_id": "ind.io.do_24v_highside_pmos", "instance": 0, "sheet": 4},
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 0, "sheet": 4},
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 1, "sheet": 4},
        ],
    }

    # Step 1: Agent builds initial 4-sheet `.eprj3` -> canvas & physics pass, PinMux gate catches PA3 FDCAN1_TX error!
    initial_res = build_schematic_from_spec(openplc_spec, plc_dir)
    assert initial_res["sheet_count"] == 4
    assert initial_res["part_count"] >= 70
    assert initial_res["eprj3_validate_ok"] is True
    assert initial_res["canvas_audit"]["passed"] is True
    assert initial_res["physics_audit"]["passed"] is True
    assert initial_res["ok"] is False
    pm_errors = initial_res["netlist_and_pinmux_audit"]["errors"]
    assert any(
        e["gate"] == "G7_ILLEGAL_PINMUX_AF" and "MCU_CAN1_TX" in (e.get("detail") or e.get("msg") or "")
        for e in pm_errors
    )

    # Find the exact designator assigned to STM32H750VBT6
    enet_before = extract_enet_from_project(plc_dir)
    h7_des = next(
        comp["props"]["Designator"]
        for comp in enet_before["components"].values()
        if "STM32H750" in str(comp.get("props", {}).get("Manufacturer Part", ""))
    )

    # Step 2: Place components on PCB first, record coordinates, then run incremental ECO `patch_schematic_project`
    run_pcb_place_file(plc_dir, seed=42)
    pcb_before = parse_pcb_from_docs(load_project_docs(plc_dir))
    coords_before = {ref: (round(c.x, 2), round(c.y, 2)) for ref, c in pcb_before.components.items()}
    assert len(coords_before) == initial_res["part_count"]

    eco_md = tmp_path / "openplc_eco.md"
    healed_res = patch_schematic_project(
        plc_dir,
        {"rewire_pins": {h7_des: {"25": "NC", "82": "MCU_CAN1_TX"}}},  # Move FDCAN1_TX from PA3 (Pin 25) -> PD1 (Pin 82)
        eco_md_out=eco_md,
    )
    assert healed_res["ok"] is True, healed_res["netlist_and_pinmux_audit"]
    assert healed_res["netlist_and_pinmux_audit"]["errors"] == []
    assert healed_res["preserved_pcb_placements"] == initial_res["part_count"]
    assert eco_md.is_file()

    # Verify 0.0 mil PCB placement drift on every component across the schematic ECO!
    pcb_after = parse_pcb_from_docs(load_project_docs(plc_dir))
    coords_after = {ref: (round(c.x, 2), round(c.y, 2)) for ref, c in pcb_after.components.items()}
    assert coords_after == coords_before

    # Step 3: Run 4-layer autonomous layout + pre-route plane fanout + escape/PathFinder/7.5mil 100% zero-airwire routing!
    routed_dir = tmp_path / "openplc_h750_routed"
    t0 = time.monotonic()
    al_res = run_autonomous_layout(
        plc_dir,
        out_path=routed_dir,
        stackup_code="JLC04161H-7628",
        grid_mil=15.0,
        svg_out=tmp_path / "openplc_h750_4layer.svg",
        ibom_out=tmp_path / "openplc_h750_ibom.html",
    )
    elapsed_s = time.monotonic() - t0
    max_elapsed_s = 300.0 if os.environ.get("CI") else 180.0
    assert elapsed_s < max_elapsed_s, f"4-layer routing took too long ({elapsed_s:.2f}s > {max_elapsed_s:.0f}s)"
    assert al_res["routing"]["connections_total"] > 40
    assert al_res["routing"]["connections_routed"] == al_res["routing"]["connections_total"]
    assert al_res["routing"]["routing_completion_pct"] == 100.0
    assert al_res["routing"]["unrouted"] == []
    assert al_res["routing"]["post_route_fanout_and_pours"]["plane_pads_unconnected"] == 0
    assert (tmp_path / "openplc_h750_4layer.svg").is_file()
    assert (tmp_path / "openplc_h750_ibom.html").is_file()

    # Step 4: Always-on Internal S2.5 3D Copper LVS Tapeout Signoff (0 shorts, 0 opens!) + A2 annotation + C11 handoff
    ts_res = run_tapeout_signoff_file(routed_dir)
    assert ts_res["passed"] is True, ts_res["findings"]
    assert ts_res["verdict"] == "PASS"
    assert ts_res["summary"]["internal_pcb_lvs_verified"] is True
    assert ts_res["findings"] == []

    ann_res = annotate_schematic_project(
        routed_dir,
        tmp_path / "openplc_h750_annotated",
        obsidian_dir=tmp_path / "openplc_h750_obsidian",
    )
    assert ann_res["ok"] is True
    assert ann_res["electrical_changes"] == 0

    ho_res = write_handoff_files(extract_enet_from_project(routed_dir), tmp_path / "handoff", "openplc_h750")
    assert ho_res["mcu"] == "STM32H750VBT6"
    assert (tmp_path / "handoff" / "board_pins.h").is_file()

    # Also verify MCP dispatcher round-trip for `eda_pinmux_check`
    mcp_pm = dispatch_tool("eda_pinmux_check", {"project_path": str(routed_dir)})
    assert mcp_pm["passed"] is True
