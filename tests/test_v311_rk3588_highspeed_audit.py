"""Regression tests for 8–12L High-Speed SoC PCB parsing & audit upgrades (distilled from RK3588 12L board).

Covers:
  1. EasyEDA Pro V4 Bottom-layer (`layerId == 2`) local Y-mirror + CCW rotation across 0/90/180/270 deg;
  2. EasyEDA Pro V4 footprint `CANVAS.originX / originY` offset subtraction;
  3. Rotated & rounded rectangle `['R', x, y, w, h, rot, r]` board outline decoding & R1 comparability;
  4. Copper `FILL` solid polygons, copper `ARC` track tessellation, and case-insensitive PCB net connectivity;
  5. 8/10/12-layer JLCPCB stackups, 85Ω PCIe / 80Ω LPDDR5 impedance targets, and SoC `audit_pcb_power_integrity`;
  6. `is_hv_net_name` boundary safety (`PCIE30_PORT1_REFCLKN_IN` != HV, `AC_N_IN` == HV);
  7. 6+ layer `P2_INNER_PLANE_SIGNAL` (signal inner layers vs solid GND planes) & JLCPCB 6+L via floor (`14/8 mil`);
  8. New Gate `P12_HS_AC_COUPLING_CAP` (symmetric pass, missing-leg error, mismatched-value error, 0402 cutout warn);
  9. Multi-layer `P9_MISSING_RETURN_VIA` and `physics_solver` excluding `X*` connectors from crystal checks.
"""

from __future__ import annotations

import json
import math

from agent_eda_flow.candidate_optimizer import describe_pcb_geometry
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
from agent_eda_flow.pcb_audit import audit_pcb_geometry, compute_unrouted_nets, is_hv_net_name
from agent_eda_flow.physics_solver import solve_schematic_physics
from agent_eda_flow.si_pi_engine import (
    JLCPCB_STACKUPS,
    audit_pcb_power_integrity,
    build_stackup_design_profile,
    classify_impedance_tiers,
)
from agent_eda_flow.signoff_engine import run_production_signoff


def _make_v4_doc_for_parser_geometry() -> list[RawDoc]:
    """Build synthetic EasyEDA Pro V4 RawDocs exercising CANVAS origin, Bottom-layer mirror, R-rot/radius, FILL & ARC."""
    # Asymmetric 2-pad footprint with non-zero CANVAS origin (-100, -50):
    # Pad 1 raw=( -110, -40 ) -> local=(-10, +10); Pad 2 raw=( -80, -60 ) -> local=(+20, -10)
    fp_doc = RawDoc(
        doc_type="FOOTPRINT",
        uuid="fp_asym",
        client="test",
        records={
            "META": (1, "META", {"title": "ASYM_FP"}),
            "CANVAS": (2, "CANVAS", {"originX": -100.0, "originY": -50.0}),
            "p1": (
                3,
                "PAD",
                {
                    "num": "1",
                    "layerId": 1,
                    "centerX": -110.0,
                    "centerY": -40.0,
                    "defaultPad": {"width": 12.0, "height": 12.0},
                },
            ),
            "p2": (
                4,
                "PAD",
                {
                    "num": "2",
                    "layerId": 1,
                    "centerX": -80.0,
                    "centerY": -60.0,
                    "defaultPad": {"width": 12.0, "height": 12.0},
                },
            ),
        },
    )
    # Board outline: rotated 180 deg around (2000, 1000), w=2000, h=1000, corner_radius=100 -> bbox [0..2000] x [1000..2000]
    pcb_doc = RawDoc(
        doc_type="PCB",
        uuid="pcb_geom",
        client="test",
        records={
            "META": (1, "META", {"title": "GeomTest"}),
            "L1": (2, "LAYER", {"layerId": 1, "layerName": "Top Layer", "use": True}),
            "L2": (3, "LAYER", {"layerId": 2, "layerName": "Bottom Layer", "use": True}),
            "LP1": (4, "LAYER_PHYS", {"thickness": 1.378, "material": "CU"}),
            '["LAYER_PHYS",1]': (5, "LAYER_PHYS", {"thickness": 1.378, "material": "CU"}),
            "OUT": (
                6,
                "POLY",
                {
                    "layerId": 11,
                    "polyType": "BOARD_OUTLINE",
                    "path": ["R", 2000.0, 1000.0, 2000.0, 1000.0, 180.0, 100.0],
                },
            ),
            # Top component at (500, 1500), angle=0 -> Pad 1 at (490, 1510), Pad 2 at (520, 1490)
            "c_top": (7, "COMPONENT", {"layerId": 1, "x": 500.0, "y": 1500.0, "angle": 0.0}),
            "a_top_d": (8, "ATTR", {"parentId": "c_top", "key": "Designator", "value": "U1"}),
            "a_top_f": (9, "ATTR", {"parentId": "c_top", "key": "Footprint", "value": "fp_asym"}),
            # Bottom component at (800, 1500), angle=180 -> local Y mirror (-10, -10) then rot 180 -> (+10, +10) -> (810, 1510)
            # Pad 2: local (+20, -10) -> Y-mirror (+20, +10) -> rot 180 (-20, -10) -> (780, 1490)
            "c_bot": (10, "COMPONENT", {"layerId": 2, "x": 800.0, "y": 1500.0, "angle": 180.0}),
            "a_bot_d": (11, "ATTR", {"parentId": "c_bot", "key": "Designator", "value": "U2"}),
            "a_bot_f": (12, "ATTR", {"parentId": "c_bot", "key": "Footprint", "value": "fp_asym"}),
            # Bottom component at (1100, 1500), angle=90 -> Pad 1 local (-10, +10) -> Y-mir (-10, -10) -> rot 90 (+10, -10) -> (1110, 1490)
            "c_bot90": (13, "COMPONENT", {"layerId": 2, "x": 1100.0, "y": 1500.0, "angle": 90.0}),
            "a_bot90_d": (14, "ATTR", {"parentId": "c_bot90", "key": "Designator", "value": "U3"}),
            "a_bot90_f": (15, "ATTR", {"parentId": "c_bot90", "key": "Footprint", "value": "fp_asym"}),
            # Pad nets: mixed case on NetA (`VCC_3V3_mipi0` vs `VCC_3V3_MIPI0` on FILL), ARC on NetB
            json.dumps(["PAD_NET", "c_top", "1", "p1"]): (16, "PAD_NET", {"padNet": "VCC_3V3_mipi0"}),
            json.dumps(["PAD_NET", "c_bot", "1", "p1"]): (17, "PAD_NET", {"padNet": "VCC_3V3_mipi0"}),
            json.dumps(["PAD_NET", "c_bot", "2", "p2"]): (18, "PAD_NET", {"padNet": "ARC_AUDIO_L"}),
            json.dumps(["PAD_NET", "c_bot90", "1", "p1"]): (19, "PAD_NET", {"padNet": "ARC_AUDIO_L"}),
            # Connect U1.1 (L1 490,1510) -> VIA (650,1510) via L1 FILL (uppercase net!) -> U2.1 (L2 810,1510) via L2 FILL
            "fl1": (
                20,
                "FILL",
                {
                    "layerId": 1,
                    "netName": "VCC_3V3_MIPI0",
                    "path": ["R", 470.0, 1530.0, 200.0, 40.0, 0.0, 0.0],
                },
            ),
            "v1": (21, "VIA", {"netName": "VCC_3V3_MIPI0", "centerX": 650.0, "centerY": 1510.0, "holeDiameter": 8.0, "viaDiameter": 14.0}),
            "fl2": (
                22,
                "FILL",
                {
                    "layerId": 2,
                    "netName": "VCC_3V3_MIPI0",
                    "path": ["R", 630.0, 1530.0, 200.0, 40.0, 0.0, 0.0],
                },
            ),
            # Connect U2.2 (L2 780,1490) -> U3.1 (L2 1110,1490) via LINE + copper ARC + LINE
            "ln1": (23, "LINE", {"layerId": 2, "netName": "ARC_AUDIO_L", "startX": 780.0, "startY": 1490.0, "endX": 900.0, "endY": 1490.0, "width": 8.0}),
            "arc1": (24, "ARC", {"layerId": 2, "netName": "ARC_AUDIO_L", "startX": 900.0, "startY": 1490.0, "endX": 1000.0, "endY": 1490.0, "angle": 90.0, "width": 8.0}),
            "ln2": (25, "LINE", {"layerId": 2, "netName": "ARC_AUDIO_L", "startX": 1000.0, "startY": 1490.0, "endX": 1110.0, "endY": 1490.0, "width": 8.0}),
        },
    )
    return [fp_doc, pcb_doc]


def test_v4_canvas_origin_bottom_mirror_rotated_outline_fill_arc_and_case_insensitive_nets() -> None:
    pcb = parse_pcb_from_docs(_make_v4_doc_for_parser_geometry())
    assert pcb is not None

    # 1. Rotated & rounded R board outline puts all components cleanly inside [0..2000] x [1000..2000]
    bx1, by1, bx2, by2 = pcb.board_bbox
    assert math.isclose(bx1, 0.0, abs_tol=0.1)
    assert math.isclose(bx2, 2000.0, abs_tol=0.1)
    assert math.isclose(by1, 1000.0, abs_tol=0.1)
    assert math.isclose(by2, 2000.0, abs_tol=0.1)
    assert pcb.board_outline_unsupported == ()
    dg = describe_pcb_geometry(pcb)
    assert dg["comparable"] is True
    assert dg["unsupported_items"] == []

    # 2. Footprint CANVAS origin (-100, -50) & Bottom-layer local Y-mirror + CCW rotation
    u1_p1 = next(p for p in pcb.components["U1"].pads if p.num == "1")
    assert math.isclose(u1_p1.x, 490.0, abs_tol=0.05) and math.isclose(u1_p1.y, 1510.0, abs_tol=0.05)

    u2_p1 = next(p for p in pcb.components["U2"].pads if p.num == "1")
    u2_p2 = next(p for p in pcb.components["U2"].pads if p.num == "2")
    assert math.isclose(u2_p1.x, 810.0, abs_tol=0.05) and math.isclose(u2_p1.y, 1510.0, abs_tol=0.05)
    assert math.isclose(u2_p2.x, 780.0, abs_tol=0.05) and math.isclose(u2_p2.y, 1490.0, abs_tol=0.05)

    u3_p1 = next(p for p in pcb.components["U3"].pads if p.num == "1")
    assert math.isclose(u3_p1.x, 1110.0, abs_tol=0.05) and math.isclose(u3_p1.y, 1490.0, abs_tol=0.05)

    # 3. FILL, ARC, LAYER_PHYS, and case-insensitive net connectivity
    assert len(pcb.fills) == 2
    assert 1 in pcb.layer_phys
    assert any("_arc" in t.track_id for t in pcb.tracks)
    unrouted = compute_unrouted_nets(pcb)
    assert unrouted["multi_pad_nets"] == 2
    assert unrouted["unrouted_net_count"] == 0, unrouted

    # Negative check: removing FILL breaks VCC_3V3_mipi0 connectivity (proves no fake green light)
    pcb.fills.clear()
    unrouted_broken = compute_unrouted_nets(pcb)
    assert unrouted_broken["unrouted_net_count"] == 1
    assert unrouted_broken["unrouted_nets"] == ["VCC_3V3_mipi0"]


def test_hv_net_name_excludes_pcie_refclkn_in_and_keeps_true_ac_mains() -> None:
    assert is_hv_net_name("PCIE30_PORT1_REFCLKN_IN") is False
    assert is_hv_net_name("HDMI_CLKN_IN") is False
    assert is_hv_net_name("AC_N_IN") is True
    assert is_hv_net_name("AC_L_IN") is True
    assert is_hv_net_name("N_IN") is True
    assert is_hv_net_name("220VAC_L") is True


def test_12_layer_stackups_pcie85_lpddr80_and_soc_pi_audit() -> None:
    for code, expected_layers in (
        ("JLC08161H-3313", 8),
        ("JLC10161H-3313", 10),
        ("JLC12161H-3313", 12),
        ("JLC12161H-1080", 12),
    ):
        assert code in JLCPCB_STACKUPS
        prof = build_stackup_design_profile(code)
        assert prof["layers"] == expected_layers
        assert abs(prof["pcie_85ohm_diff_6mil_space"]["computed_ohm"] - 85.0) <= 1.5
        assert abs(prof["lpddr_80ohm_diff_6mil_space"]["computed_ohm"] - 80.0) <= 1.5

    tiers = classify_impedance_tiers(
        [
            "PCIE30_PORT0_TX0P",
            "PCIE30_PORT0_TX0N",
            "DDR_CH0_CK_P",
            "DDR_CH0_CK_N",
            "HDMI0_TX0_D0P",
            "HDMI0_TX0_D0N",
            "USB2_HOST_DP",
            "USB2_HOST_DM",
            "VDD_CPU_BIG0_S0",
        ],
        stackup_code="JLC12161H-3313",
    )
    assert len(tiers["tier1_controlled"]["pcie_85ohm_pairs"]) == 1
    assert len(tiers["tier1_controlled"]["lpddr_80ohm_pairs"]) == 1
    assert len(tiers["tier1_controlled"]["usb_90ohm_pairs"]) == 1
    assert len(tiers["tier1_controlled"]["diff_100ohm_pairs"]) == 1

    pcb = ParsedPcb(
        title="SoCPI",
        uuid="u_pi",
        board_bbox=(0.0, 0.0, 2000.0, 1500.0),
        board_outline=[(0, 0), (2000, 0), (2000, 1500), (0, 1500)],
        cutouts=[],
        layers={1: {"layerName": "Top Layer"}, 2: {"layerName": "Bottom Layer"}},
        nets={"VDD_CPU_BIG0_S0", "VCC_3V3_S3", "VDD_CPU_BIG0_EN"},
        components={},
        tracks=[
            PcbTrack("t1", "VDD_CPU_BIG0_S0", 1, 100, 100, 500, 100, 8.0),
            PcbTrack("t2", "VCC_3V3_S3", 1, 100, 200, 500, 200, 20.0),
            PcbTrack("t3", "VDD_CPU_BIG0_EN", 1, 100, 300, 500, 300, 4.0),
        ],
        vias=[PcbVia("v1", "VDD_CPU_BIG0_S0", 100, 100, 8.0, 14.0)],
        regions=[],
        pours=[PcbPour("p1", "VCC_3V3_S3", 1, "P1", (0, 0, 2000, 1500))],
        poured_count=1,
        silk_texts=[],
    )
    pi = audit_pcb_power_integrity(pcb)
    rail_names = {r["rail"] for r in pi["rails"]}
    assert "VDD_CPU_BIG0_S0" in rail_names
    assert "VCC_3V3_S3" in rail_names
    assert "VDD_CPU_BIG0_EN" not in rail_names
    # Narrow 8 mil 4A CPU rail without copper plane triggers warning
    assert any(w["rail"] == "VDD_CPU_BIG0_S0" for w in pi["pi_warnings"])


def _build_12l_highspeed_pcb() -> ParsedPcb:
    layers = {
        1: {"layerName": "Top Layer"},
        15: {"layerName": "GND02"},
        16: {"layerName": "S03"},
        17: {"layerName": "S04"},
        18: {"layerName": "POWER05"},
        19: {"layerName": "POWER06"},
        20: {"layerName": "GND07"},
        21: {"layerName": "S08"},
        22: {"layerName": "GND09"},
        23: {"layerName": "S10"},
        24: {"layerName": "GND11"},
        2: {"layerName": "Bottom Layer"},
    }
    pours = [
        PcbPour("pg15", "GND", 15, "GND02", (0, 0, 3000, 2000)),
        PcbPour("pg20", "GND", 20, "GND07", (0, 0, 3000, 2000)),
        PcbPour("pg22", "GND", 22, "GND09", (0, 0, 3000, 2000)),
        PcbPour("pg24", "GND", 24, "GND11", (0, 0, 3000, 2000)),
        # Inner signal layer S10 has a small local GND shield pour (must NOT make S10 a forbidden plane!)
        PcbPour("ps23_gnd", "GND", 23, "S10_SHIELD", (100, 100, 400, 400)),
    ]
    c1 = PcbComponent(
        "c1", "C610", 1, 500.0, 500.0, 0.0, footprint_name="C0201", value="220nF",
        pads=[
            PcbPad("1", "e1", "PCIE30_PORT0_TX0P", 1, 490.0, 500.0, 10.0, 10.0),
            PcbPad("2", "e2", "PCIE30_PORT0_TX0P_C", 1, 510.0, 500.0, 10.0, 10.0),
        ],
    )
    c2 = PcbComponent(
        "c2", "C611", 1, 500.0, 530.0, 0.0, footprint_name="C0201", value="220nF",
        pads=[
            PcbPad("1", "e3", "PCIE30_PORT0_TX0N", 1, 490.0, 530.0, 10.0, 10.0),
            PcbPad("2", "e4", "PCIE30_PORT0_TX0N_C", 1, 510.0, 530.0, 10.0, 10.0),
        ],
    )
    regions = [
        PcbRegion("r1", 15, ["COPPER"], (480.0, 485.0, 520.0, 545.0), [(480, 485), (520, 485), (520, 545), (480, 545)], "AC_CUTOUT"),
    ]
    tracks = [
        # Signal routing on S10 (L23) + Top (L1) with companion GND via within 30 mil
        PcbTrack("t_txp_1", "PCIE30_PORT0_TX0P", 1, 300.0, 500.0, 490.0, 500.0, 4.5),
        PcbTrack("t_txp_2", "PCIE30_PORT0_TX0P", 23, 150.0, 500.0, 300.0, 500.0, 4.5),
        PcbTrack("t_txn_1", "PCIE30_PORT0_TX0N", 1, 300.0, 530.0, 490.0, 530.0, 4.5),
        PcbTrack("t_txn_2", "PCIE30_PORT0_TX0N", 23, 150.0, 530.0, 300.0, 530.0, 4.5),
        # Same-net GND tie track on GND07 (allowed on 6+L GND plane)
        PcbTrack("t_gnd_tie", "GND", 20, 100.0, 100.0, 140.0, 100.0, 20.0),
    ]
    vias = [
        PcbVia("v_txp", "PCIE30_PORT0_TX0P", 300.0, 500.0, 8.0, 14.0),
        PcbVia("v_txn", "PCIE30_PORT0_TX0N", 300.0, 530.0, 8.0, 14.0),
        PcbVia("v_gnd", "GND", 300.0, 470.0, 8.0, 14.0),
    ]
    return ParsedPcb(
        title="RK3588_12L_Test",
        uuid="u_12l",
        board_bbox=(0.0, 0.0, 3000.0, 2000.0),
        board_outline=[(0, 0), (3000, 0), (3000, 2000), (0, 2000)],
        cutouts=[],
        layers=layers,
        nets={"GND", "PCIE30_PORT0_TX0P", "PCIE30_PORT0_TX0N", "PCIE30_PORT0_TX0P_C", "PCIE30_PORT0_TX0N_C"},
        components={"C610": c1, "C611": c2},
        tracks=tracks,
        vias=vias,
        regions=regions,
        pours=pours,
        poured_count=len(pours),
        silk_texts=[],
    )


def test_12l_plane_via_floor_ac_coupling_and_return_via_gates() -> None:
    pcb = _build_12l_highspeed_pcb()

    # Positive baseline: 14/8 mil vias on 12L pass, S10 signal allowed, symmetric AC caps pass, return via within 60 mil
    aud = audit_pcb_geometry(pcb)
    gates = {f["gate"] for f in aud["findings"]}
    assert "P2_INNER_PLANE_SIGNAL" not in gates
    assert "P3_JLCPCB_PAID_MICROVIA" not in gates
    assert "P12_HS_AC_COUPLING_ASYMMETRIC" not in gates
    assert "P12_HS_AC_COUPLING_MISMATCH" not in gates
    assert "P9_MISSING_RETURN_VIA" not in gates
    assert aud["summary"]["hs_ac_coupling"] == {"series_caps_detected": 2, "caps_with_reference_cutout": 2}

    so = run_production_signoff(pcb)
    assert not any(f["gate"] == "S3_PAID_MICROVIA" for f in so["findings"])

    # Negative 1: Signal track routed on solid GND09 (L22) -> P2_INNER_PLANE_SIGNAL error
    pcb_bad_plane = _build_12l_highspeed_pcb()
    pcb_bad_plane.tracks.append(PcbTrack("t_bad", "PCIE30_PORT0_TX0P", 22, 600.0, 600.0, 900.0, 600.0, 4.5))
    assert any(f["gate"] == "P2_INNER_PLANE_SIGNAL" for f in audit_pcb_geometry(pcb_bad_plane)["findings"])

    # Negative 2: Laser microvia (10/5 mil < 13.5/7.8 mil) still caught on 12L
    pcb_bad_via = _build_12l_highspeed_pcb()
    pcb_bad_via.vias.append(PcbVia("v_tiny", "GND", 1000.0, 1000.0, 5.0, 10.0))
    assert any(f["gate"] == "P3_JLCPCB_PAID_MICROVIA" for f in audit_pcb_geometry(pcb_bad_via)["findings"])
    assert any(f["gate"] == "S3_PAID_MICROVIA" for f in run_production_signoff(pcb_bad_via)["findings"])

    # Negative 3: Missing AC coupling cap on _N leg -> P12_HS_AC_COUPLING_ASYMMETRIC error
    pcb_asym = _build_12l_highspeed_pcb()
    del pcb_asym.components["C611"]
    assert any(f["gate"] == "P12_HS_AC_COUPLING_ASYMMETRIC" for f in audit_pcb_geometry(pcb_asym)["findings"])

    # Negative 4: Mismatched AC coupling capacitance (100nF vs 220nF) -> P12_HS_AC_COUPLING_MISMATCH error
    pcb_mism = _build_12l_highspeed_pcb()
    pcb_mism.components["C611"].value = "100nF"
    assert any(f["gate"] == "P12_HS_AC_COUPLING_MISMATCH" for f in audit_pcb_geometry(pcb_mism)["findings"])

    # Negative 5: High-speed via with no GND return via within 160 mil -> P9_MISSING_RETURN_VIA warning
    pcb_noret = _build_12l_highspeed_pcb()
    pcb_noret.vias = [v for v in pcb_noret.vias if v.net != "GND"] + [PcbVia("v_far", "GND", 2000.0, 1800.0, 8.0, 14.0)]
    assert any(f["gate"] == "P9_MISSING_RETURN_VIA" for f in audit_pcb_geometry(pcb_noret)["findings"])


def test_physics_solver_excludes_x_connectors_from_crystal_checks() -> None:
    enet = {
        "components": {
            "x9": {
                "props": {
                    "Designator": "X9",
                    "Value": "",
                    "Manufacturer Part": "GH125-S03DCA-00",
                    "FootprintName": "CONN-SMD_3P-P1.25_JUSHUO",
                    "Add into BOM": "yes",
                },
                "pinInfoMap": {
                    "1": {"name": "1", "net": "VCC_ADC_1V8"},
                    "2": {"name": "2", "net": "SARADC_VIN5"},
                    "3": {"name": "3", "net": "GND"},
                },
            },
            "c1": {
                "props": {"Designator": "C1", "Value": "1uF", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "VCC_ADC_1V8"}, "2": {"name": "2", "net": "GND"}},
            },
            "c2": {
                "props": {"Designator": "C2", "Value": "1nF", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "SARADC_VIN5"}, "2": {"name": "2", "net": "GND"}},
            },
        }
    }
    res = solve_schematic_physics(enet)
    assert res["summary"]["crystals_verified"] == 0
    assert not any(f["category"] == "CRYSTAL_LOAD_CAP" for f in res["findings"])
