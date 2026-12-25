"""Comprehensive regression suite for `agent-eda-flow` v0.8.0 flagship engineering upgrades."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from agent_eda_flow.bom_optimizer import export_jlcpcb_cart_csv, optimize_bom_from_enet
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.diff_engine import diff_projects, render_eco_markdown
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    extract_enet_from_project,
)
from agent_eda_flow.handoff import verify_firmware_pin_contract
from agent_eda_flow.lens import render_contact_sheet_svg, run_lens_file
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.physics_solver import solve_schematic_physics
from agent_eda_flow.pin_swap import STM32_ADC_PINS, optimize_mcu_pin_swap, run_pin_swap_file
from agent_eda_flow.review_runner import run_one_shot_review
from agent_eda_flow.si_pi_engine import JLCPCB_STACKUPS, build_stackup_design_profile
from agent_eda_flow.signoff_engine import run_production_signoff
from agent_eda_flow.tapeout_signoff import (
    export_golden_fab_bundle,
    run_tapeout_mutation_benchmark,
    run_tapeout_signoff_file,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE1_BOARD = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
CASE2_FIXED = REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "fixed_board"
CASE3_REV_A = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_a"
CASE3_REV_B = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"


def test_16_jlcpcb_stackups_physical_coverage():
    assert len(JLCPCB_STACKUPS) >= 16
    for code in sorted(JLCPCB_STACKUPS):
        prof = build_stackup_design_profile(code)
        w50 = prof["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"]
        assert 3.0 <= w50 <= 90.0


def test_pinmux_safe_pin_swap_respects_adc_af_strapping_and_exti_mutex():
    # STM32 MCU with mixed pin domains:
    # - PA0 (ADC capable, Pin 1, West), PB0 (ADC capable, Pin 2, East) -> crossed ADC pair!
    # - PD2 (Digital GPIO only, Pin 3), PE2 (Digital GPIO only, Pin 4) -> note PD2 & PE2 share EXTI2!
    # - PD4 (Digital GPIO only, Pin 5)
    # - PA9 (USART1_TX dedicated single-pin AF here, Pin 6)
    # - PC13 (STM32 RTC restricted low-drive pin, Pin 7)
    mcu_pads = [
        PcbPad("1", "p1", "SENSOR_ADC0", 1, 900.0, 900.0, 20.0, 20.0),  # West, target is East
        PcbPad("2", "p2", "BAT_ADC1", 1, 1200.0, 900.0, 20.0, 20.0),  # East, target is West
        PcbPad("3", "p3", "ENC_IRQ_A", 1, 900.0, 820.0, 20.0, 20.0),
        PcbPad("4", "p4", "ENC_IRQ_B", 1, 900.0, 760.0, 20.0, 20.0),
        PcbPad("5", "p5", "RELAY_CTRL", 1, 1200.0, 760.0, 20.0, 20.0),
        PcbPad("6", "p6", "MCU_USART1_TX", 1, 900.0, 700.0, 20.0, 20.0),
        PcbPad("7", "p7", "TAMPER_STATUS", 1, 1200.0, 700.0, 20.0, 20.0),
    ]
    u1 = PcbComponent(
        comp_id="c_u1",
        designator="U1",
        layer_id=1,
        x=1050.0,
        y=800.0,
        angle=0.0,
        mpn="STM32F407VET6",
        pads=mcu_pads,
        bbox=(880.0, 680.0, 1220.0, 920.0),
    )
    comps: dict[str, PcbComponent] = {"U1": u1}
    targets = [
        ("J1", "SENSOR_ADC0", 1700.0, 900.0),
        ("J2", "BAT_ADC1", 300.0, 900.0),
        ("J3", "ENC_IRQ_A", 1700.0, 760.0),
        ("J4", "ENC_IRQ_B", 300.0, 820.0),
        ("J5", "RELAY_CTRL", 300.0, 760.0),
        ("J6", "MCU_USART1_TX", 1700.0, 700.0),
        ("J7", "TAMPER_STATUS", 300.0, 700.0),
    ]
    for des, net, tx, ty in targets:
        comps[des] = PcbComponent(
            comp_id=f"c_{des}",
            designator=des,
            layer_id=1,
            x=tx,
            y=ty,
            angle=0.0,
            pads=[PcbPad("1", f"p_{des}", net, 1, tx, ty, 30.0, 30.0)],
            bbox=(tx - 20.0, ty - 20.0, tx + 20.0, ty + 20.0),
        )
    pcb = ParsedPcb(
        title="PinMux_Safety_Test",
        uuid="pm01",
        board_bbox=(0.0, 0.0, 2000.0, 1400.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1400.0), (0.0, 1400.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 2: {"name": "Bottom"}},
        nets={p.net for c in comps.values() for p in c.pads},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    enet = {
        "components": {
            "c_u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "STM32F407VET6"},
                "pinInfoMap": {
                    "1": {"name": "PA0", "net": "SENSOR_ADC0"},
                    "2": {"name": "PB0", "net": "BAT_ADC1"},
                    "3": {"name": "PD2", "net": "ENC_IRQ_A"},
                    "4": {"name": "PE2", "net": "ENC_IRQ_B"},
                    "5": {"name": "PD4", "net": "RELAY_CTRL"},
                    "6": {"name": "PA9", "net": "MCU_USART1_TX"},
                    "7": {"name": "PC13", "net": "TAMPER_STATUS"},
                },
            }
        }
    }
    pin_num_to_code = {k: v["name"] for k, v in enet["components"]["c_u1"]["pinInfoMap"].items()}
    res = optimize_mcu_pin_swap(
        pcb,
        mcu_des="U1",
        allow_rotation_search=False,
        pin_names=pin_num_to_code,
        mcu_mpn="STM32F407VET6",
    )
    assert res["ok"] is True

    final_by_pin = {p.num: p.net for p in u1.pads}
    for sw in res["swap_table"]:
        final_by_pin[sw["pin"]] = sw["new_net"]

    # 1. Dedicated single-pin USART1_TX (PA9, pin 6) and restricted PC13 (pin 7) MUST stay locked!
    assert final_by_pin["6"] == "MCU_USART1_TX"
    assert final_by_pin["7"] == "TAMPER_STATUS"

    # 2. Both analog signals MUST stay strictly within STM32_ADC_PINS (PA0/PB0, never PD2/PE2/PD4) and untangle!
    for anet in ("SENSOR_ADC0", "BAT_ADC1"):
        apin = next(k for k, v in final_by_pin.items() if v == anet)
        assert pin_num_to_code[apin] in STM32_ADC_PINS
    assert final_by_pin["2"] == "SENSOR_ADC0" and final_by_pin["1"] == "BAT_ADC1"

    # 3. Two IRQ signals (ENC_IRQ_A, ENC_IRQ_B) MUST NOT both occupy EXTI2 (PD2=pin 3 and PE2=pin 4)!
    irq_pins = [pin_num_to_code[k] for k, v in final_by_pin.items() if v in {"ENC_IRQ_A", "ENC_IRQ_B"}]
    irq_exti_lines = [int(code[2:]) for code in irq_pins]
    assert len(set(irq_exti_lines)) == 2, f"EXTI line collision not resolved: {irq_pins}"

    # 4. Also test `--apply-copy` & `handoff_dir` sync on real `.eprj3`
    with tempfile.TemporaryDirectory() as tmp:
        copy_dir = Path(tmp) / "swapped_eprj3"
        ho_dir = Path(tmp) / "handoff_out"
        file_res = run_pin_swap_file(CASE3_REV_B, handoff_dir=ho_dir, apply_copy_dir=copy_dir)
        assert file_res["ok"] is True
        assert copy_dir.is_dir()
        assert file_res["applied_copy"]["netlist_conserved"] is True
        assert (ho_dir / "board_pins.h").is_file()


def test_gate_s6_detects_return_path_split_crossing_and_long_decap_loop():
    # Two separated L2_GND pours with a 120 mil split gap [840..960], crossed by an L1 ETH_CLK trace
    pcb = ParsedPcb(
        title="GateS6_SplitPlane",
        uuid="s6_01",
        board_bbox=(0.0, 0.0, 2000.0, 1200.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}, 2: {"name": "Bottom"}},
        nets={"GND", "VCC3V3", "MCU_ETH_CLK"},
        components={
            "U1": PcbComponent(
                comp_id="u1",
                designator="U1",
                layer_id=1,
                x=300.0,
                y=600.0,
                angle=0.0,
                pads=[
                    PcbPad("1", "p1", "VCC3V3", 1, 280.0, 600.0, 24.0, 24.0),
                    PcbPad("2", "p2", "GND", 1, 320.0, 600.0, 24.0, 24.0),
                    PcbPad("3", "p3", "MCU_ETH_CLK", 1, 360.0, 600.0, 24.0, 24.0),
                ],
                bbox=(250.0, 560.0, 380.0, 640.0),
            ),
            # Decoupling cap placed way too far away (x=1550 -> loop > 1200 mil > 650 mil threshold)
            "C1": PcbComponent(
                comp_id="c1",
                designator="C1",
                layer_id=1,
                x=1550.0,
                y=600.0,
                angle=0.0,
                value="100nF",
                pads=[
                    PcbPad("1", "cp1", "VCC3V3", 1, 1530.0, 600.0, 24.0, 24.0),
                    PcbPad("2", "cp2", "GND", 1, 1570.0, 600.0, 24.0, 24.0),
                ],
                bbox=(1510.0, 580.0, 1590.0, 620.0),
            ),
        },
        tracks=[
            PcbTrack("t_clk", "MCU_ETH_CLK", 1, 360.0, 600.0, 1400.0, 600.0, 8.0),
        ],
        vias=[],
        regions=[],
        pours=[
            PcbPour(
                pour_id="gnd_left",
                net="GND",
                layer_id=15,
                name="L2_GND_LEFT",
                bbox=(100.0, 100.0, 840.0, 1100.0),
                polygon=[(100.0, 100.0), (840.0, 100.0), (840.0, 1100.0), (100.0, 1100.0)],
            ),
            PcbPour(
                pour_id="gnd_right",
                net="GND",
                layer_id=15,
                name="L2_GND_RIGHT",
                bbox=(960.0, 100.0, 1800.0, 1100.0),
                polygon=[(960.0, 100.0), (1800.0, 100.0), (1800.0, 1100.0), (960.0, 1100.0)],
            ),
        ],
        poured_count=2,
        silk_texts=[],
    )
    rep = run_production_signoff(pcb)
    gates = {f["gate"] for f in rep["findings"]}
    assert "S6_RETURN_PATH_SPLIT_CROSSING" in gates
    assert "S6_DECOUPLING_LOOP_TOO_LONG" in gates
    assert rep["summary"]["return_path_split_crossings"] >= 1
    assert rep["summary"]["decoupling_loop_warnings"] >= 1


def test_four_source_tapeout_signoff_tri_state_and_24_mutant_benchmark():
    # 1. Partial input with `--require-full-fab` must return honest UNMEASURED (exit_code == 2)
    partial_rep = run_tapeout_signoff_file(CASE1_BOARD, require_full_fab=True)
    assert partial_rep["verdict"] == "UNMEASURED"
    assert partial_rep["exit_code"] == 2
    assert len(partial_rep["unmeasured_gates"]) >= 2

    # 2. Export real RS-274X Gerber ZIP + Excellon Drill + BOM CSV + UTF-16LE CPL on routed 4-layer board -> PASS (exit 0)
    with tempfile.TemporaryDirectory() as tmp:
        # Unrouted placement seed exported to Gerber MUST honestly fail with ARTWORK_OPEN
        unrouted_fab = export_golden_fab_bundle(CASE1_BOARD, Path(tmp) / "unrouted_fab")
        unrouted_rep = run_tapeout_signoff_file(
            CASE1_BOARD,
            gerber_path=Path(unrouted_fab["gerber_zip"]),
            bom_path=Path(unrouted_fab["bom_csv"]),
            cpl_path=Path(unrouted_fab["cpl_csv"]),
            require_full_fab=True,
        )
        assert unrouted_rep["verdict"] == "FAIL"
        assert any(f["code"] == "ARTWORK_OPEN" for f in unrouted_rep["findings"])

        # Routed 4-layer board exported to Gerber + Drill + BOM + UTF-16LE CPL MUST PASS cleanly!
        fab_dir = Path(tmp) / "fab_pkg"
        exported = export_golden_fab_bundle(CASE2_FIXED, fab_dir)
        full_rep = run_tapeout_signoff_file(
            CASE2_FIXED,
            gerber_path=Path(exported["gerber_zip"]),
            bom_path=Path(exported["bom_csv"]),
            cpl_path=Path(exported["cpl_csv"]),
            require_full_fab=True,
        )
        assert full_rep["verdict"] == "PASS", full_rep
        assert full_rep["exit_code"] == 0
        assert full_rep["completeness"] == "full"

    # 3. 24-mutant surgical fault-injection benchmark must achieve 100% recall and 0 clean false positives!
    bench = run_tapeout_mutation_benchmark(CASE2_FIXED)
    failed_mutants = [m for m in bench["mutants"] if not m["detected"]]
    assert bench["clean_false_positives"] == 0, bench
    assert bench["mutants_total"] >= 20
    assert bench["recall_pct"] == 100.0, f"Undetected mutants: {failed_mutants}"
    assert bench["ok"] is True


def test_visual_microscope_lens_bottom_mirror_and_zero_cdn_workbench():
    # Verify Bottom-side (`layer_id == 2`) component automatically gets horizontally mirrored with banner
    bot_pcb = ParsedPcb(
        title="BottomLensTest",
        uuid="ln01",
        board_bbox=(0.0, 0.0, 1000.0, 800.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 2: {"name": "Bottom"}},
        nets={"VCC3V3", "GND"},
        components={
            "U_BOT": PcbComponent(
                comp_id="ub1",
                designator="U_BOT",
                layer_id=2,
                x=500.0,
                y=400.0,
                angle=90.0,
                mpn="AMS1117-3.3",
                pads=[
                    PcbPad("1", "p1", "GND", 2, 460.0, 400.0, 28.0, 28.0),
                    PcbPad("2", "p2", "VCC3V3", 2, 540.0, 400.0, 28.0, 28.0),
                ],
                bbox=(430.0, 360.0, 570.0, 440.0),
            )
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    svg = render_contact_sheet_svg(bot_pcb, focus_group="all")
    assert "BOT (MIRRORED)" in svg
    assert "1.0 mm" in svg

    with tempfile.TemporaryDirectory() as tmp:
        lens_out = Path(tmp) / "case2_lens.svg"
        lres = run_lens_file(CASE2_FIXED, lens_out, focus_group="all")
        assert lres["ok"] is True and lens_out.is_file()

        wb_html = Path(tmp) / "workbench.html"
        rev = run_one_shot_review(
            CASE2_FIXED,
            out_dir=Path(tmp) / "rev_bundle",
            html_out=wb_html,
            compact=True,
        )
        assert not rev["passed"] and rev["verdict"] == "FAIL"
        assert rev["executive_summary"]["signoff_errors"] == 5
        assert rev["executive_summary"]["pcb_errors"] == 0
        assert [c["rule_id"] for c in rev["checks"] if c["verdict"] != "PASS"] == ["fourth_order_signoff"]
        assert "executive_summary" in rev
        html_txt = wb_html.read_text(encoding="utf-8")
        assert "<!DOCTYPE html>" in html_txt
        assert "https://cdn" not in html_txt.lower()
        assert "IC与极性显微接触表" in html_txt


def test_bidirectional_firmware_pin_contract_and_i2c_pullup_straps():
    enet = {
        "components": {
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "STM32F407VET6"},
                "pinInfoMap": {
                    "1": {"name": "PA9", "net": "MCU_UART1_TX"},
                    "2": {"name": "PB6", "net": "I2C1_SCL"},
                    "3": {"name": "PB7", "net": "I2C1_SDA"},
                    "4": {"name": "PA13", "net": "SWDIO"},
                    "5": {"name": "PD12", "net": "SHARED_BUS_LINE"},
                },
            },
            "u2": {
                "props": {"Designator": "U2", "Manufacturer Part": "ESP32-S3-WROOM-1"},
                "pinInfoMap": {
                    "1": {"name": "GPIO10", "net": "SHARED_BUS_LINE"},
                },
            },
            "u_eeprom": {
                "props": {"Designator": "U3", "Manufacturer Part": "AT24C02"},
                "pinInfoMap": {
                    "1": {"name": "A0", "net": "VCC3V3"},
                    "2": {"name": "A1", "net": "GND"},
                    "3": {"name": "A2", "net": "VCC3V3"},
                    "5": {"name": "SDA", "net": "I2C1_SDA"},
                    "6": {"name": "SCL", "net": "I2C1_SCL"},
                },
            },
            # Only I2C1_SCL has pull-up; I2C1_SDA intentionally missing pull-up!
            "r_scl": {
                "props": {"Designator": "R1", "Value": "4.7k"},
                "pinInfoMap": {
                    "1": {"name": "1", "net": "I2C1_SCL"},
                    "2": {"name": "2", "net": "VCC3V3"},
                },
            },
        }
    }
    with tempfile.TemporaryDirectory() as tmp:
        fw_header = Path(tmp) / "board_pins.h"
        fw_header.write_text(
            "\n".join(
                [
                    "#define BOARD_UART1_TX_PIN_CODE \"PA10\"  /* drifted from PA9! */",
                    "#define BOARD_STATUS_LED_PIN_CODE \"PA13\" /* illegal SWDIO reserved pin! */",
                    "#define BOARD_I2C1_SCL_PIN_CODE \"PB6\"",
                    "#define BOARD_EXTRA_DUP_PIN_CODE \"PB6\"   /* duplicate claim on PB6! */",
                ]
            ),
            encoding="utf-8",
        )
        rep = verify_firmware_pin_contract(enet, firmware_path=Path(tmp), mcu_des="U1")
        assert rep["passed"] is False
        codes = {f["code"] for f in rep["findings"]}
        assert "PIN_NUMBER_MISMATCH" in codes
        assert "FIRMWARE_PIN_ON_RESERVED" in codes
        assert "FIRMWARE_PIN_DUPLICATE" in codes
        assert "MULTI_CONTROLLER_CONTENTION" in codes
        assert "I2C_PULLUP_MISSING" in codes
        u3_straps = rep["i2c_address_straps"]["U3"]
        assert u3_straps["A0"].startswith("1") and u3_straps["A1"].startswith("0")


def test_eco_diff_triage_and_locked_anchor_drift_gate():
    with tempfile.TemporaryDirectory() as tmp:
        rev_old = Path(tmp) / "old"
        rev_new = Path(tmp) / "new"
        shutil.copytree(CASE3_REV_A, rev_old)
        shutil.copytree(CASE3_REV_B, rev_new)

        # Create a valid board_plan.json locking U1 at shifted coordinates to trigger LOCKED_ANCHOR_MOVED
        plan_json = Path(tmp) / "board_plan.json"
        plan_json.write_text(
            json.dumps(
                {
                    "schema": "agent-eda-flow/board-plan/v1",
                    "stackup": "JLC04161H-7628",
                    "fabrication": {
                        "min_track_mil": 8,
                        "copper_clearance_mil": 8,
                        "edge_clearance_mil": 12,
                        "min_drill_mil": 12,
                        "min_hole_gap_mil": 12,
                        "min_annular_ring_mil": 5,
                        "source": {
                            "url": "https://www.jlc.com/portal/vtechnology.html",
                            "section": "PCB fab floor",
                            "basis": "Test baseline",
                        },
                    },
                    "anchors": [
                        {"ref": "U1", "x": 50.0, "y": 50.0, "angle": 0.0},
                    ],
                }
            ),
            encoding="utf-8",
        )
        rep = diff_projects(rev_old, rev_new, board_plan_path=plan_json)
        alert_codes = {a["code"] for a in rep["risk_assessment"]["alerts"]}
        assert "LOCKED_ANCHOR_MOVED" in alert_codes

        eco_md = render_eco_markdown(rep)
        assert "ECO Report" in eco_md
        assert "LOCKED_ANCHOR_MOVED" in eco_md


def test_four_tier_voltage_propagation_usbc_cc_and_jlcpcb_cart_csv():
    enet = {
        "components": {
            "j_usb": {
                "props": {"Designator": "J1", "Manufacturer Part": "TYPE-C-16P"},
                "pinInfoMap": {
                    "1": {"name": "VBUS", "net": "VBUS_RAW"},
                    "2": {"name": "CC1", "net": "USB_CC1"},
                    "3": {"name": "CC2", "net": "USB_CC2"},
                    "4": {"name": "GND", "net": "GND"},
                },
            },
            "f1": {
                "props": {"Designator": "F1", "Value": "1.5A"},
                "pinInfoMap": {"1": {"net": "VBUS_RAW"}, "2": {"net": "VBUS_FUSED"}},
            },
            "fb1": {
                "props": {"Designator": "FB1", "Value": "600R@100MHz"},
                "pinInfoMap": {"1": {"net": "VBUS_FUSED"}, "2": {"net": "VIN_FILT"}},
            },
            "c_bad": {
                "props": {"Designator": "C1", "Value": "10uF 4V", "Supplier Part": "C19702"},
                "pinInfoMap": {"1": {"net": "VIN_FILT"}, "2": {"net": "GND"}},
            },
            "u_ldo": {
                "props": {"Designator": "U1", "Manufacturer Part": "AMS1117-3.3"},
                "pinInfoMap": {
                    "1": {"name": "GND", "net": "GND"},
                    "2": {"name": "VOUT", "net": "SYS_RAIL_A"},
                    "3": {"name": "VIN", "net": "VIN_FILT"},
                },
            },
        }
    }
    phys = solve_schematic_physics(enet)
    prop_v = phys["propagated_rail_voltages"]
    assert prop_v["VIN_FILT"] == 5.0
    assert prop_v["SYS_RAIL_A"] == 3.3
    phys_codes = {f["category"] for f in phys["findings"]}
    assert "CAP_VOLTAGE_UNDERRATED" in phys_codes
    assert "USBC_CC_PULLDOWN_MISSING" in phys_codes

    # JLCPCB shopping-cart CSV export + CLI/MCP round-trips
    with tempfile.TemporaryDirectory() as tmp:
        c2_enet = extract_enet_from_project(CASE2_FIXED)
        bom_res = optimize_bom_from_enet(c2_enet)
        cart_path = Path(tmp) / "jlcpcb_cart.csv"
        cart_meta = export_jlcpcb_cart_csv(bom_res, cart_path, board_sets=10)
        assert cart_path.is_file()
        assert cart_meta["unique_order_skus"] >= 3
        assert "LCSC Part Number,Quantity,Designators,Comment" in cart_path.read_text(encoding="utf-8-sig")

        assert cli_main(["tapeout-signoff", "--path", str(CASE2_FIXED), "--self-test"]) == 0
        lens_cli_svg = Path(tmp) / "cli_lens.svg"
        assert cli_main(["lens", "--path", str(CASE1_BOARD), "--out", str(lens_cli_svg)]) == 0
        assert lens_cli_svg.is_file()

        mcp_to = dispatch_tool("eda_tapeout_signoff", {"project_path": str(CASE2_FIXED), "self_test_golden": True})
        assert mcp_to["verdict"] == "PASS"
        mcp_ln = dispatch_tool("eda_render_lens", {"project_path": str(CASE1_BOARD), "svg_out": str(Path(tmp) / "mcp_lens.svg")})
        assert mcp_ln["ok"] is True
        mcp_fw = dispatch_tool("eda_verify_firmware_contract", {"project_path": str(CASE3_REV_B)})
        assert mcp_fw["verdict"] == "PASS"
