"""Regression suite for STM32H743ZIT6 handoff/PinMux closure and full-stack 6-layer PCB signoff (`v3.9.1`).

Covers all pre-flight tool gaps surfaced during MixDeck-H7 preparation:
  1. `STM32H743ZIT6` (and STM32H7 density fallback) handoff metadata:
     - 2048 KB Flash, 1024 KB RAM + DS12110 SRAM partitions (`itcm/dtcm/axi_sram/sram1..4/backup_sram`);
     - 480 MHz SYSCLK, 240 MHz AHB, 120 MHz APB1/APB2/APB3/APB4 (never exceeding 120 MHz APB2 limit);
     - `PC2_C`/`PC3_C` pin-code parsing, 25 MHz HSE crystal detection on `OSC_IN/OSC_OUT`, `QUADSPI`/`SAI1`/`FMC`/`SDMMC1`
       peripheral extraction, 6-layer stackup recommendation, and reverse firmware contract drift detection;
  2. `STM32H743ZIT6` LQFP-144 PinMux & conflict self-heal:
     - Verified ST `STM32H743ZITx.xml` `VCAP` pins (`71`, `106` — NOT `70`/`105`);
     - `QUADSPI` + `SAI1` + `SDMMC1` + `FMC` SDRAM legal mapping passes cleanly;
     - Moving `QUADSPI_BK1_IO2` from `PF7` onto `PE2` (colliding with `SAI1_MCLK_A`) is deterministically caught across
       all 3 fault patterns (orphaned `SAI1_MCLK_A`, shorted Flash+Codec bus on `PE2`, and swapped `SAI1_MCLK_A -> PF7`)
       and recommends `PF7` as the free legal alternative;
  3. Independent 6-layer (`[1, 2, 15, 16, 17, 18]`) PCB verification:
     - `board_plan` (`JLC06161H-3313`) validation & `pcb_audit` (allows inner signal routing on `L3/16` & `L4/17` while
       protecting solid `L2_GND/15` and `L5_GND/18` reference planes);
     - 6-panel production signoff SVG rendering;
     - Full 6-layer `export_golden_fab_bundle` (`GTL/GBL/G1/G2/G3/G4` + `DRL` + `BOM` + `CPL`) -> `PASS`;
     - Deliberate fault injection: removing `G3` (`layer 17`) OR `G4` (`layer 18`) causes `tapeout-signoff` to `FAIL`
       with `FAB_MISSING_COPPER_LAYER` (and `ARTWORK_OPEN` when `G3` carries inner signal copper).
"""

from __future__ import annotations

import copy
import json
import zipfile
from pathlib import Path

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    PcbVia,
    active_copper_layers,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.handoff import generate_handoff_bundle, verify_firmware_pin_contract
from agent_eda_flow.mcu_pinmux_validator import validate_mcu_and_board_pinmux
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_writer import PcbPatch, PourSpec, TrackSpec, ViaSpec, write_pcb_patch
from agent_eda_flow.sch_builder import build_schematic_from_spec
from agent_eda_flow.signoff_engine import render_signoff_layers_svg, run_production_signoff
from agent_eda_flow.tapeout_signoff import (
    _classify_gerber_copper_layer,
    export_golden_fab_bundle,
    load_fab_package,
    run_tapeout_signoff_file,
    synthesize_golden_fab_package,
    verify_tapeout_package,
)


def _mixdeck_clean_enet() -> dict:
    """Minimal ST-verified STM32H743ZIT6 + W25Q128JV + PCM3168A + 25MHz HSE netlist."""
    return {
        "components": {
            "u1": {
                "props": {
                    "Designator": "U1",
                    "Manufacturer Part": "STM32H743ZIT6",
                    "FootprintName": "LQFP-144",
                },
                "pinInfoMap": {
                    "1": {"name": "PE2", "net": "SAI1_MCLK_A"},
                    "2": {"name": "PE3", "net": "SAI1_SD_B"},
                    "3": {"name": "PE4", "net": "SAI1_FS_A"},
                    "4": {"name": "PE5", "net": "SAI1_SCK_A"},
                    "5": {"name": "PE6", "net": "SAI1_SD_A"},
                    "18": {"name": "PF6", "net": "QUADSPI_BK1_IO3"},
                    "19": {"name": "PF7", "net": "QUADSPI_BK1_IO2"},
                    "20": {"name": "PF8", "net": "QUADSPI_BK1_IO0"},
                    "21": {"name": "PF9", "net": "QUADSPI_BK1_IO1"},
                    "22": {"name": "PF10", "net": "QUADSPI_CLK"},
                    "23": {"name": "PH0", "net": "OSC_IN"},
                    "24": {"name": "PH1", "net": "OSC_OUT"},
                    "28": {"name": "PC2_C", "net": "FMC_SDNE0"},
                    "70": {"name": "PB11", "net": "NC"},
                    "71": {"name": "VCAP", "net": "VCAP1"},
                    "91": {"name": "PG6", "net": "QUADSPI_BK1_NCS"},
                    "93": {"name": "PG8", "net": "FMC_SDCLK"},
                    "98": {"name": "PC8", "net": "SDMMC1_D0"},
                    "105": {"name": "PA10", "net": "NC"},
                    "106": {"name": "VCAP", "net": "VCAP2"},
                    "113": {"name": "PC12", "net": "SDMMC1_CK"},
                    "116": {"name": "PD2", "net": "SDMMC1_CMD"},
                    "103": {"name": "PA11", "net": "USB_OTG_FS_DM"},
                    "104": {"name": "PA12", "net": "USB_OTG_FS_DP"},
                },
            },
            "u_flash": {
                "props": {"Designator": "U2", "Manufacturer Part": "W25Q128JVSIQ", "FootprintName": "SOIC-8"},
                "pinInfoMap": {
                    "1": {"name": "/CS", "net": "QUADSPI_BK1_NCS"},
                    "2": {"name": "DO(IO1)", "net": "QUADSPI_BK1_IO1"},
                    "3": {"name": "/WP(IO2)", "net": "QUADSPI_BK1_IO2"},
                    "5": {"name": "DI(IO0)", "net": "QUADSPI_BK1_IO0"},
                    "6": {"name": "CLK", "net": "QUADSPI_CLK"},
                    "7": {"name": "/HOLD(IO3)", "net": "QUADSPI_BK1_IO3"},
                },
            },
            "u_codec": {
                "props": {"Designator": "U3", "Manufacturer Part": "PCM3168APAPR", "FootprintName": "HTQFP-64"},
                "pinInfoMap": {
                    "1": {"name": "SCKI", "net": "SAI1_MCLK_A"},
                    "2": {"name": "LRCKAD", "net": "SAI1_FS_A"},
                    "3": {"name": "BCKAD", "net": "SAI1_SCK_A"},
                    "4": {"name": "DOUT1", "net": "SAI1_SD_B"},
                    "5": {"name": "DIN1", "net": "SAI1_SD_A"},
                },
            },
            "x1": {
                "props": {"Designator": "X1", "Value": "25MHz", "Manufacturer Part": "X322525MLB4SI"},
                "pinInfoMap": {
                    "1": {"name": "X1", "net": "OSC_IN"},
                    "3": {"name": "X2", "net": "OSC_OUT"},
                },
            },
        }
    }


def test_stm32h743zit6_handoff_spec_clocks_partitions_and_firmware_drift(tmp_path: Path):
    enet = _mixdeck_clean_enet()
    bundle = generate_handoff_bundle(enet, project_name="mixdeck_h7", mcu_des="U1")
    hw = bundle["hardware_spec"]
    pcb_c = bundle["pcb_constraints"]

    assert hw["mcu"] == "STM32H743ZIT6"
    assert hw["memory_budget"]["flash_kb"] == 2048
    assert hw["memory_budget"]["ram_kb"] == 1024
    assert hw["memory_budget"]["sram_partitions_kb"]["axi_sram"] == 512
    assert hw["memory_budget"]["sram_partitions_kb"]["dtcm"] == 128
    assert hw["memory_budget"]["sram_partitions_kb"]["itcm"] == 64

    assert hw["clock"]["hse_mhz"] == 25
    assert hw["clock"]["target_sysclk_mhz"] == 480
    assert hw["clock"]["ahb_mhz"] == 240
    assert hw["clock"]["apb1_mhz"] == 120
    assert hw["clock"]["apb2_mhz"] == 120

    periph_ips = {p["ip"] for p in hw["peripherals"]}
    assert {"QUADSPI", "SAI1", "FMC", "SDMMC1"}.issubset(periph_ips)
    pin_codes = {p["pin"] for p in hw["pins"]}
    assert "PC2" in pin_codes  # PC2_C analog-switch pin must parse cleanly
    assert "JLC06161H-3313" in pcb_c["recommended_stackup"]
    assert any(dp["pos"] == "USB_OTG_FS_DP" and dp["neg"] == "USB_OTG_FS_DM" for dp in pcb_c["diff_pairs"])

    # Density fallback check: STM32H743ZGT6 = 1024 KB Flash, STM32H750VBT6 = 128 KB Flash
    for mpn, exp_flash, exp_ram, exp_clk in (
        ("STM32H743ZGT6", 1024, 1024, 480),
        ("STM32H750VBT6", 128, 1024, 480),
        ("STM32H723ZGT6", 1024, 564, 550),
    ):
        probe_enet = {
            "components": {
                "mcu": {
                    "props": {"Designator": "U1", "Manufacturer Part": mpn},
                    "pinInfoMap": {"1": {"name": "PB0", "net": "LED_OUT"}},
                }
            }
        }
        sp = generate_handoff_bundle(probe_enet, mcu_des="U1")["hardware_spec"]
        assert sp["memory_budget"]["flash_kb"] == exp_flash
        assert sp["memory_budget"]["ram_kb"] == exp_ram
        assert sp["clock"]["target_sysclk_mhz"] == exp_clk
        assert sp["clock"]["apb2_mhz"] <= 137

    # Reverse firmware pin contract: stale header referencing PE2 for QUADSPI_BK1_IO2 MUST fail!
    stale_h = tmp_path / "old_board_pins.h"
    stale_h.write_text(
        '#define BOARD_QUADSPI_BK1_IO2_PORT_NAME "GPIOE"\n'
        "#define BOARD_QUADSPI_BK1_IO2_PIN_NUM   (2U)\n"
        '#define BOARD_SAI1_MCLK_A_PORT_NAME     "GPIOE"\n'
        "#define BOARD_SAI1_MCLK_A_PIN_NUM       (2U)\n",
        encoding="utf-8",
    )
    drift_rep = verify_firmware_pin_contract(enet, stale_h, mcu_des="U1")
    assert drift_rep["passed"] is False
    drift_codes = {f["code"] for f in drift_rep["findings"]}
    assert "PIN_NUMBER_MISMATCH" in drift_codes
    assert "FIRMWARE_PIN_DUPLICATE" in drift_codes

    # Restored header emitted by generate_handoff_bundle MUST pass cleanly
    clean_h = tmp_path / "board_pins.h"
    clean_h.write_text(bundle["board_pins_h"], encoding="utf-8")
    ok_rep = verify_firmware_pin_contract(enet, clean_h, mcu_des="U1")
    assert ok_rep["passed"] is True, ok_rep


def test_stm32h743zit6_pinmux_vcap_and_qspi_sai1_conflict_self_heal():
    clean = _mixdeck_clean_enet()
    res_ok = validate_mcu_and_board_pinmux(clean)
    assert res_ok["passed"] is True, res_ok["errors"]
    assert res_ok["checked_mcus"][0]["family"] == "STM32H743"
    assert res_ok["checked_mcus"][0]["max_pins"] == 144

    # VCAP pin verification on LQFP-144: Pin 71 shorted to VDD3V3 MUST fail; Pin 70/105 (PB11/PA10) as NC already passed above!
    bad_vcap = copy.deepcopy(clean)
    bad_vcap["components"]["u1"]["pinInfoMap"]["71"]["net"] = "VDD3V3"
    res_vcap = validate_mcu_and_board_pinmux(bad_vcap)
    assert res_vcap["passed"] is False
    assert any(e["gate"] == "G7_VCAP_MISWIRED" and "Pin71" in e["item"] for e in res_vcap["errors"])

    # Conflict Demo A: QSPI IO2 moved from PF7 onto PE2, displacing SAI1_MCLK_A off MCU while PCM3168A still needs it
    displaced = copy.deepcopy(clean)
    displaced["components"]["u1"]["pinInfoMap"]["1"]["net"] = "QUADSPI_BK1_IO2"
    displaced["components"]["u1"]["pinInfoMap"]["19"]["net"] = "NC"
    res_disp = validate_mcu_and_board_pinmux(displaced)
    assert res_disp["passed"] is False
    disp_errs = [e for e in res_disp["errors"] if e["gate"] == "G7_PINMUX_SIGNAL_CONFLICT"]
    assert len(disp_errs) == 1
    assert "PE2" in disp_errs[0]["occupied_pins"]
    assert "PF7" in disp_errs[0]["relocate_occupying_candidates"]
    assert "PG7" in disp_errs[0]["legal_candidates"]

    # Conflict Demo B: Both W25Q128JV IO2 and PCM3168A SCKI physically shorted onto PE2
    shorted = copy.deepcopy(clean)
    shorted["components"]["u1"]["pinInfoMap"]["1"]["net"] = "QUADSPI_BK1_IO2"
    shorted["components"]["u1"]["pinInfoMap"]["19"]["net"] = "NC"
    shorted["components"]["u_codec"]["pinInfoMap"]["1"]["net"] = "QUADSPI_BK1_IO2"
    res_short = validate_mcu_and_board_pinmux(shorted)
    assert res_short["passed"] is False
    bus_errs = [e for e in res_short["errors"] if e["gate"] == "G7_PINMUX_BUS_CONFLICT"]
    assert len(bus_errs) == 1
    assert "PF7" in bus_errs[0]["qspi_candidates"]

    # Conflict Demo C: QSPI IO2 occupies PE2 and SAI1_MCLK_A is swapped onto illegal pin PF7
    swapped = copy.deepcopy(clean)
    swapped["components"]["u1"]["pinInfoMap"]["1"]["net"] = "QUADSPI_BK1_IO2"
    swapped["components"]["u1"]["pinInfoMap"]["19"]["net"] = "SAI1_MCLK_A"
    res_swap = validate_mcu_and_board_pinmux(swapped)
    assert res_swap["passed"] is False
    af_errs = [e for e in res_swap["errors"] if e["gate"] == "G7_ILLEGAL_PINMUX_AF"]
    assert len(af_errs) == 1
    assert "PG7" in af_errs[0]["legal_candidates"]
    assert any("PF7" in h for h in af_errs[0].get("relocate_hints", []))


def test_independent_six_layer_pcb_fab_signoff_and_missing_g3_g4_failure(tmp_path: Path):
    # 1. Verify Gerber extension classification for 6-layer files including native InnerLayer3/4 names
    sample_names = [
        "Gerber_TopLayer.GTL",
        "Gerber_BottomLayer.GBL",
        "Gerber_InnerLayer1.G1",
        "Gerber_InnerLayer2.G2",
        "Gerber_InnerLayer3.G3",
        "Gerber_InnerLayer4.G4",
    ]
    assert [_classify_gerber_copper_layer(n) for n in sample_names] == [1, 2, 15, 16, 17, 18]

    # 2. Build a real 6-layer .eprj3 project via sch_builder (board.layers = 6, stackup = JLC06161H-3313)
    proj_dir = tmp_path / "six_layer_demo"
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "SixLayer_Audio_Probe",
        "board": {"width_mil": 1800, "height_mil": 1200, "layers": 6, "stackup": "JLC06161H-3313"},
        "sheets": ["01_SixLayer_Core"],
        "blocks": [{"id": "blk_core", "title": "6L Core", "sheet": 1}],
        "parts": [
            {
                "id": "R1",
                "lcsc": "C17414",
                "value": "10k",
                "footprint": "R0603",
                "sheet": 1,
                "block": "blk_core",
                "pins": {"1": "VDD3V3", "2": "SIG_L4_BUS"},
            },
            {
                "id": "R2",
                "lcsc": "C17414",
                "value": "10k",
                "footprint": "R0603",
                "sheet": 1,
                "block": "blk_core",
                "pins": {"1": "SIG_L4_BUS", "2": "GND"},
            },
            {
                "id": "C1",
                "lcsc": "C14663",
                "value": "100nF",
                "footprint": "C0603",
                "sheet": 1,
                "block": "blk_core",
                "pins": {"1": "VDD3V3", "2": "GND"},
            },
        ],
    }
    sb = build_schematic_from_spec(spec, proj_dir, use_client_lib=False)
    assert sb["ok"] is True, sb

    pcb_seed = parse_pcb_from_docs(load_project_docs(proj_dir))
    assert active_copper_layers(pcb_seed) == [1, 2, 15, 16, 17, 18]

    # 3. Validate 6-layer BoardPlan (`JLC06161H-3313`) against the clean 6-layer seed
    plan_file = tmp_path / "six_layer_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "fabrication": {
                    "min_track_mil": 6.0,
                    "copper_clearance_mil": 6.0,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 12.0,
                    "min_hole_gap_mil": 12.0,
                    "min_annular_ring_mil": 5.0,
                    "source": {
                        "url": "https://jlcpcb.com/capabilities/pcb-capabilities",
                        "section": "6-Layer 1oz",
                        "basis": "Standard 6-layer rules",
                    },
                },
                "nets": [
                    {
                        "name": "SIG_L4_BUS",
                        "min_width_mil": 6.0,
                        "priority": True,
                        "layers": [1, 16, 17, 2],
                        "source": {
                            "url": "https://jlcpcb.com/capabilities/pcb-capabilities",
                            "section": "Inner signal",
                            "basis": "Route on inner L3/L4",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    bp.validate_board(pcb_seed)

    # 4. Route SIG_L4_BUS explicitly through plated through-vias onto inner layer 17 (G3),
    #    route VDD3V3 on inner layer 16 (G2), and pour solid GND planes on L2 (15) & L5 (18)!
    p_r1_1 = next(p for p in pcb_seed.components["R1"].pads if p.net == "VDD3V3")
    p_r1_2 = next(p for p in pcb_seed.components["R1"].pads if p.net == "SIG_L4_BUS")
    p_r2_1 = next(p for p in pcb_seed.components["R2"].pads if p.net == "SIG_L4_BUS")
    p_r2_2 = next(p for p in pcb_seed.components["R2"].pads if p.net == "GND")
    p_c1_1 = next(p for p in pcb_seed.components["C1"].pads if p.net == "VDD3V3")
    p_c1_2 = next(p for p in pcb_seed.components["C1"].pads if p.net == "GND")

    bx1, by1, bx2, by2 = pcb_seed.board_bbox
    pour_poly = [(bx1 + 30.0, by1 + 30.0), (bx2 - 30.0, by1 + 30.0), (bx2 - 30.0, by2 - 30.0), (bx1 + 30.0, by2 - 30.0)]

    v_sig_a = (p_r1_2.x, p_r1_2.y - 80.0)
    v_sig_b = (p_r2_1.x, p_r2_1.y - 80.0)
    v_vdd_a = (p_r1_1.x, p_r1_1.y + 160.0)
    v_vdd_b = (p_c1_1.x, p_c1_1.y + 160.0)
    v_gnd_a = (p_r2_2.x, p_r2_2.y + 80.0)
    v_gnd_b = (p_c1_2.x, p_c1_2.y - 80.0)

    patch = PcbPatch(
        tracks=[
            # SIG_L4_BUS: L1 stub -> via -> L4(17, G3) inner trace -> via -> L1 stub
            TrackSpec("SIG_L4_BUS", 1, p_r1_2.x, p_r1_2.y, v_sig_a[0], v_sig_a[1], 8.0),
            TrackSpec("SIG_L4_BUS", 17, v_sig_a[0], v_sig_a[1], v_sig_b[0], v_sig_b[1], 8.0),
            TrackSpec("SIG_L4_BUS", 1, v_sig_b[0], v_sig_b[1], p_r2_1.x, p_r2_1.y, 8.0),
            # VDD3V3: L1 stub -> via -> L3(16, G2) inner trace -> via -> L1 stub
            TrackSpec("VDD3V3", 1, p_r1_1.x, p_r1_1.y, v_vdd_a[0], v_vdd_a[1], 12.0),
            TrackSpec("VDD3V3", 16, v_vdd_a[0], v_vdd_a[1], v_vdd_b[0], v_vdd_b[1], 12.0),
            TrackSpec("VDD3V3", 1, v_vdd_b[0], v_vdd_b[1], p_c1_1.x, p_c1_1.y, 12.0),
            # GND: L1 stubs into through-vias anchored to solid L2(15) & L5(18) planes
            TrackSpec("GND", 1, p_r2_2.x, p_r2_2.y, v_gnd_a[0], v_gnd_a[1], 12.0),
            TrackSpec("GND", 1, p_c1_2.x, p_c1_2.y, v_gnd_b[0], v_gnd_b[1], 12.0),
        ],
        vias=[
            ViaSpec("SIG_L4_BUS", v_sig_a[0], v_sig_a[1], 24.2, 12.1),
            ViaSpec("SIG_L4_BUS", v_sig_b[0], v_sig_b[1], 24.2, 12.1),
            ViaSpec("VDD3V3", v_vdd_a[0], v_vdd_a[1], 24.2, 12.1),
            ViaSpec("VDD3V3", v_vdd_b[0], v_vdd_b[1], 24.2, 12.1),
            ViaSpec("GND", v_gnd_a[0], v_gnd_a[1], 24.2, 12.1),
            ViaSpec("GND", v_gnd_b[0], v_gnd_b[1], 24.2, 12.1),
        ],
        pours=[
            PourSpec("GND", 15, pour_poly, "POUR_L2_SOLID_GND", order=0),
            PourSpec("GND", 18, pour_poly, "POUR_L5_SOLID_GND", order=0),
        ],
    )
    write_pcb_patch(proj_dir, patch)

    pcb_6l = parse_pcb_from_docs(load_project_docs(proj_dir))
    assert active_copper_layers(pcb_6l) == [1, 2, 15, 16, 17, 18]

    # 5. pcb_audit must ALLOW L3(16)/L4(17) inner signal traces on 6L, while blocking signal tracks on solid L2(15)/L5(18)
    aud_clean = audit_pcb_geometry(pcb_6l)
    assert not any(f["gate"] == "P2_INNER_PLANE_SIGNAL" for f in aud_clean["findings"]), aud_clean["findings"]

    pcb_bad_l5 = copy.deepcopy(pcb_6l)
    pcb_bad_l5.tracks.append(PcbTrack("t_bad", "SIG_L4_BUS", 18, 200.0, 200.0, 500.0, 200.0, 8.0))
    aud_bad = audit_pcb_geometry(pcb_bad_l5)
    assert any(f["gate"] == "P2_INNER_PLANE_SIGNAL" for f in aud_bad["findings"])

    # 6. Production signoff SVG must render all 6 panels for 6-layer boards
    so_6l = run_production_signoff(pcb_6l)
    svg_6l = render_signoff_layers_svg(pcb_6l, so_6l)
    assert "6-Layer Production Sign-Off Sheet" in svg_6l
    assert "L4 — Inner3" in svg_6l
    assert "L5 — Inner4" in svg_6l
    assert "L6 — Bottom" in svg_6l

    # 7. Export golden 6-layer RS-274X Gerber ZIP + DRL + BOM + CPL -> full 4-source signoff MUST PASS!
    fab_dir = tmp_path / "fab_6l"
    exported = export_golden_fab_bundle(proj_dir, fab_dir)
    with zipfile.ZipFile(exported["gerber_zip"], "r") as zf:
        names = set(zf.namelist())
    assert set(sample_names).issubset(names), names

    rep_pass = run_tapeout_signoff_file(
        proj_dir,
        gerber_path=Path(exported["gerber_zip"]),
        bom_path=Path(exported["bom_csv"]),
        cpl_path=Path(exported["cpl_csv"]),
        require_full_fab=True,
        lvs_only=True,
    )
    assert rep_pass["verdict"] == "PASS", rep_pass
    assert rep_pass["exit_code"] == 0
    assert rep_pass["summary"]["copper_layers_verified"] == [1, 2, 15, 16, 17, 18]

    # 8. Negative Proof A: deliberately delete G3 (layer 17) -> MUST FAIL with FAB_MISSING_COPPER_LAYER & ARTWORK_OPEN!
    no_g3_dir = tmp_path / "fab_no_g3"
    no_g3_dir.mkdir()
    with zipfile.ZipFile(exported["gerber_zip"], "r") as zf:
        for nm in zf.namelist():
            if nm != "Gerber_InnerLayer3.G3":
                (no_g3_dir / nm).write_bytes(zf.read(nm))
    rep_no_g3 = run_tapeout_signoff_file(
        proj_dir,
        gerber_path=no_g3_dir,
        bom_path=Path(exported["bom_csv"]),
        cpl_path=Path(exported["cpl_csv"]),
        require_full_fab=True,
        lvs_only=True,
    )
    assert rep_no_g3["verdict"] == "FAIL", rep_no_g3
    assert rep_no_g3["exit_code"] == 1
    codes_no_g3 = {f["code"] for f in rep_no_g3["findings"]}
    assert "FAB_MISSING_COPPER_LAYER" in codes_no_g3
    assert "ARTWORK_OPEN" in codes_no_g3

    # 9. Negative Proof B: deliberately delete G4 (layer 18 solid GND plane) -> MUST FAIL with FAB_MISSING_COPPER_LAYER!
    no_g4_dir = tmp_path / "fab_no_g4"
    no_g4_dir.mkdir()
    with zipfile.ZipFile(exported["gerber_zip"], "r") as zf:
        for nm in zf.namelist():
            if nm != "Gerber_InnerLayer4.G4":
                (no_g4_dir / nm).write_bytes(zf.read(nm))
    rep_no_g4 = run_tapeout_signoff_file(
        proj_dir,
        gerber_path=no_g4_dir,
        bom_path=Path(exported["bom_csv"]),
        cpl_path=Path(exported["cpl_csv"]),
        require_full_fab=True,
        lvs_only=True,
    )
    assert rep_no_g4["verdict"] == "FAIL", rep_no_g4
    assert rep_no_g4["exit_code"] == 1
    assert any(
        f["code"] == "FAB_MISSING_COPPER_LAYER" and "Gerber_InnerLayer4.G4" in f["item"]
        for f in rep_no_g4["findings"]
    )
    assert rep_no_g4["summary"]["copper_layers_verified"] == [1, 2, 15, 16, 17]

    # 10. Direct in-memory golden synthesis sanity check matching MixDeck-H7 preflight probe
    tiny_6l = ParsedPcb(
        title="Tiny6L",
        uuid="t6",
        board_bbox=(0.0, 0.0, 100.0, 100.0),
        board_outline=[(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)],
        cutouts=[],
        layers={i: {} for i in (1, 2, 15, 16, 17, 18)},
        nets={"GND"},
        components={
            "R1": PcbComponent(
                comp_id="c1",
                designator="R1",
                layer_id=1,
                x=50.0,
                y=50.0,
                angle=0.0,
                mpn="R0603",
                pads=[PcbPad("1", "e1", "GND", 1, 50.0, 50.0, 20.0, 20.0)],
                bbox=(30.0, 30.0, 70.0, 70.0),
            )
        },
        tracks=[],
        vias=[PcbVia("v1", "GND", 50.0, 50.0, 12.1, 24.2)],
        regions=[],
        pours=[PcbPour("p1", "GND", 18, "POUR_L5_GND", (10.0, 10.0, 90.0, 90.0))],
        poured_count=1,
        silk_texts=[],
    )
    fab_syn = synthesize_golden_fab_package(tiny_6l)
    assert sorted(fab_syn.copper_layers) == [1, 2, 15, 16, 17, 18]
    fab_loaded = load_fab_package(gerber_path=no_g4_dir)
    rep_direct = verify_tapeout_package(tiny_6l, s1_enet=None, fab=fab_loaded, require_full_fab=False)
    assert rep_direct["verdict"] == "FAIL"
    assert any(f["code"] == "FAB_MISSING_COPPER_LAYER" for f in rep_direct["findings"])
