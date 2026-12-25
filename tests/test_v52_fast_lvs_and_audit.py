"""v5.2 Track D regression tests: fast multi-layer Gerber LVS, multi-domain isolation/pour audit,
SI/PI micro-amp & low-current rail accuracy, dynamic 8L-12L inspector power layers,
custom polygon/cutout showcase SVG rendering, and unshackled `AGENTS.md` invariants.

All fixtures are 100% synthetic and self-contained.
"""

from __future__ import annotations

import re
from pathlib import Path
from xml.etree import ElementTree

from agent_eda_flow.artwork_lvs import inspect as lvs_inspect
from agent_eda_flow.board_plan import BoardPlan, Fabrication, Source
from agent_eda_flow.drill_ir import parse_excellon_drill
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    PcbVia,
    PouredIsland,
)
from agent_eda_flow.gerber_ir import parse_rs274x_gerber
from agent_eda_flow.pcb_audit import audit_pcb_geometry, classify_isolated_domain
from agent_eda_flow.pcb_inspector import inspect_pcb_spatial, plan_split_power_planes
from agent_eda_flow.showcase import _render_interactive_pcb_svg
from agent_eda_flow.si_pi_engine import _infer_rail_peak_current_a, audit_pcb_power_integrity
from agent_eda_flow.tapeout_signoff import FabPackage

REPO_ROOT = Path(__file__).resolve().parent.parent
MM_TO_MIL = 1.0 / 0.0254


def _gcoord(mm: float) -> int:
    return int(round(mm * 10000))


def _rect_g36(x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float) -> str:
    pts = [(x1_mm, y1_mm), (x2_mm, y1_mm), (x2_mm, y2_mm), (x1_mm, y2_mm), (x1_mm, y1_mm)]
    cmds = [f"X{_gcoord(x)}Y{_gcoord(y)}D0{1 if idx else 2}*" for idx, (x, y) in enumerate(pts)]
    return "G36*\n" + "\n".join(cmds) + "\nG37*"


def _make_gerber(body_lines: list[str]) -> str:
    header = [
        "%MOMM*%",
        "%FSLAX44Y44*%",
        "%ADD10C,0.4000*%",
        "%ADD11C,0.6000*%",
        "%ADD12C,0.1200*%",
        "%ADD13R,0.6000X0.6000*%",
        "%LPD*%",
    ]
    return "\n".join([*header, *body_lines, "M02*"])


def _make_drl(hits_mm: list[tuple[float, float]], span: tuple[int, int]) -> str:
    lines = [
        "M48",
        f"; #@! TF.FileFunction,Plated,{span[0]},{span[1]},PTH",
        "METRIC,TZ",
        "T01C0.200",
        "%",
        "T01",
    ]
    for x, y in hits_mm:
        lines.append(f"X{x:.3f}Y{y:.3f}")
    lines.append("M30")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 1. Fast multi-layer Gerber LVS & copper_geometry accuracy + thread safety
# ---------------------------------------------------------------------------


def test_fast_multilayer_lvs_matches_exact_topology_and_catches_short_open() -> None:
    # 8-layer board with 3 solid/split planes + stroked perimeter segments + 48 antipad flashes
    # exercises Minkowski stroke merging, STRtree clustering, shared walls, ring-indexed contacts,
    # and multi-layer ThreadPoolExecutor without losing LVS precision.
    gnd_vias_mm = [(3.0 + i * 2.0, 3.0) for i in range(6)]
    sig_vias_mm = [(3.0 + i * 1.5, 10.0) for i in range(16)]
    all_drills = [*gnd_vias_mm, *sig_vias_mm]

    pads_r1 = [
        PcbPad("1", "r1_1", "GND", 1, gnd_vias_mm[0][0] * MM_TO_MIL, gnd_vias_mm[0][1] * MM_TO_MIL, 0.6 * MM_TO_MIL, 0.6 * MM_TO_MIL),
        PcbPad("2", "r1_2", "SIG_A", 1, sig_vias_mm[0][0] * MM_TO_MIL, sig_vias_mm[0][1] * MM_TO_MIL, 0.6 * MM_TO_MIL, 0.6 * MM_TO_MIL),
    ]
    pads_r2 = [
        PcbPad("1", "r2_1", "GND", 1, gnd_vias_mm[-1][0] * MM_TO_MIL, gnd_vias_mm[-1][1] * MM_TO_MIL, 0.6 * MM_TO_MIL, 0.6 * MM_TO_MIL),
        PcbPad("2", "r2_2", "SIG_A", 1, sig_vias_mm[1][0] * MM_TO_MIL, sig_vias_mm[1][1] * MM_TO_MIL, 0.6 * MM_TO_MIL, 0.6 * MM_TO_MIL),
    ]
    layers_meta = {
        1: {"layerName": "TopLayer"},
        15: {"layerName": "Inner1_GND"},
        16: {"layerName": "Inner2_S1"},
        17: {"layerName": "Inner3_S2"},
        18: {"layerName": "Inner4_PWR"},
        19: {"layerName": "Inner5_S3"},
        20: {"layerName": "Inner6_GND"},
        2: {"layerName": "BottomLayer"},
    }
    pcb = ParsedPcb(
        title="Fast8LLvs",
        uuid="fast8l",
        board_bbox=(0.0, 0.0, 30.0 * MM_TO_MIL, 16.0 * MM_TO_MIL),
        board_outline=[],
        cutouts=[],
        layers=layers_meta,
        nets={"GND", "SIG_A"},
        components={
            "R1": PcbComponent("r1", "R1", 1, 3.0 * MM_TO_MIL, 6.0 * MM_TO_MIL, 0.0, pads=pads_r1),
            "R2": PcbComponent("r2", "R2", 1, 13.0 * MM_TO_MIL, 6.0 * MM_TO_MIL, 0.0, pads=pads_r2),
        },
        tracks=[],
        vias=[PcbVia(f"vg{i}", "GND", x * MM_TO_MIL, y * MM_TO_MIL, 8.0, 14.0) for i, (x, y) in enumerate(gnd_vias_mm)],
        regions=[],
        pours=[
            PcbPour("p15", "GND", 15, "POUR_L2_SOLID_GND", (0.0, 0.0, 30.0 * MM_TO_MIL, 16.0 * MM_TO_MIL)),
            PcbPour("p20", "GND", 20, "POUR_L7_SOLID_GND", (0.0, 0.0, 30.0 * MM_TO_MIL, 16.0 * MM_TO_MIL)),
        ],
        poured_count=2,
        silk_texts=[],
    )

    # Top/Bottom flashes + 12-segment perimeter strokes on planes to trigger Minkowski line_merge
    top_flashes = [
        "D13*",
        *[f"X{_gcoord(x)}Y{_gcoord(y)}D03*" for x, y in (gnd_vias_mm[0], gnd_vias_mm[-1], sig_vias_mm[0], sig_vias_mm[1])],
        "D10*",
        *[f"X{_gcoord(x)}Y{_gcoord(y)}D03*" for x, y in all_drills],
    ]
    perimeter_strokes = [
        "D12*",
        *[
            f"X{_gcoord(1.0 + k * 2.0)}Y{_gcoord(1.0)}D02*\nX{_gcoord(3.0 + k * 2.0)}Y{_gcoord(1.0)}D01*"
            for k in range(12)
        ],
        *[
            f"X{_gcoord(1.0 + k * 2.0)}Y{_gcoord(6.0)}D02*\nX{_gcoord(3.0 + k * 2.0)}Y{_gcoord(6.0)}D01*"
            for k in range(12)
        ],
    ]
    # GND plane covers y=[1..6], leaving y=10 signal vias cleanly disjoint outside the plane
    gnd_plane_lines = [
        _rect_g36(1.0, 1.0, 27.0, 6.0),
        *perimeter_strokes,
        "D10*",
        *[f"X{_gcoord(x)}Y{_gcoord(y)}D03*" for x, y in all_drills],
    ]
    # Inner signal layer L16 connects sig_vias_mm[0] -> sig_vias_mm[1]
    sig_layer_lines = [
        "D10*",
        *[f"X{_gcoord(x)}Y{_gcoord(y)}D03*" for x, y in all_drills],
        "D12*",
        f"X{_gcoord(sig_vias_mm[0][0])}Y{_gcoord(sig_vias_mm[0][1])}D02*",
        f"X{_gcoord(sig_vias_mm[1][0])}Y{_gcoord(sig_vias_mm[1][1])}D01*",
    ]
    empty_via_layer = [
        "D10*",
        *[f"X{_gcoord(x)}Y{_gcoord(y)}D03*" for x, y in all_drills],
    ]

    def _build_fab(extra_l16: list[str] | None = None, break_sig: bool = False) -> FabPackage:
        l16_body = empty_via_layer if break_sig else [*sig_layer_lines, *(extra_l16 or [])]
        cu_layers = {
            1: parse_rs274x_gerber(_make_gerber(top_flashes), 1, "Top.GTL"),
            15: parse_rs274x_gerber(_make_gerber(gnd_plane_lines), 15, "Inner1.G1"),
            16: parse_rs274x_gerber(_make_gerber(l16_body), 16, "Inner2.G2"),
            17: parse_rs274x_gerber(_make_gerber(empty_via_layer), 17, "Inner3.G3"),
            18: parse_rs274x_gerber(_make_gerber(empty_via_layer), 18, "Inner4.G4"),
            19: parse_rs274x_gerber(_make_gerber(empty_via_layer), 19, "Inner5.G5"),
            20: parse_rs274x_gerber(_make_gerber(gnd_plane_lines), 20, "Inner6.G6"),
            2: parse_rs274x_gerber(_make_gerber(empty_via_layer), 2, "Bot.GBL"),
        }
        drills = parse_excellon_drill(_make_drl(all_drills, (1, 8)), "PTH.DRL")
        return FabPackage(copper_layers=cu_layers, drills=drills, source_kind="external_unbound")

    fab_ok = _build_fab()
    res1, findings1, cu1 = lvs_inspect(pcb, fab_ok)
    assert cu1 is not None and findings1 == [], (res1, findings1)

    # Determinism across repeated runs
    res2, findings2, cu2 = lvs_inspect(pcb, fab_ok)
    assert cu2 is not None and findings2 == []
    assert res1["geometry_sha256"] == res2["geometry_sha256"]
    assert cu1.component_count == cu2.component_count

    # Direct Image.compose(direction) backwards-compatibility check
    cu_direct, walls_direct = cu1.images[15].compose(0)
    assert cu_direct.is_valid and len(walls_direct) == len(all_drills)

    # Negative 1: Real short between SIG_A and GND on L16 -> MUST detect ARTWORK_SHORT!
    short_bridge = [
        "D12*",
        f"X{_gcoord(gnd_vias_mm[0][0])}Y{_gcoord(gnd_vias_mm[0][1])}D02*",
        f"X{_gcoord(sig_vias_mm[0][0])}Y{_gcoord(sig_vias_mm[0][1])}D01*",
    ]
    _rs, f_short, cu_s = lvs_inspect(pcb, _build_fab(extra_l16=short_bridge))
    assert cu_s is not None
    assert any(f["code"] == "ARTWORK_SHORT" for f in f_short), f_short

    # Negative 2: Real open on SIG_A -> MUST detect ARTWORK_OPEN!
    _ro, f_open, cu_o = lvs_inspect(pcb, _build_fab(break_sig=True))
    assert cu_o is not None
    assert any(f["code"] == "ARTWORK_OPEN" and f["ref"] == "SIG_A" for f in f_open), f_open


# ---------------------------------------------------------------------------
# 2. pcb_audit.py: galvanic isolation, domain via leak, footprint via OD,
#    split-pour boundary pinch, and pruned outer GND pour support
# ---------------------------------------------------------------------------


def test_p1_galvanic_isolation_fieldbus_and_domain_via_leak() -> None:
    # Ensure SPI_MISO / ISO1042_TXD are NEVER misclassified as isolated domains
    assert classify_isolated_domain("SPI1_MISO") is None
    assert classify_isolated_domain("FLASH_MISO") is None
    assert classify_isolated_domain("ISO1042_TXD") is None
    assert classify_isolated_domain("GND_ISO_CAN") == "ISO_CAN"
    assert classify_isolated_domain("ISO_5V_CAN") == "ISO_CAN"
    assert classify_isolated_domain("GND_ISO_485") == "ISO_485"
    assert classify_isolated_domain("RS485_A_ISO") == "ISO_485"
    assert classify_isolated_domain("GNDI1") == "ISO1"

    def _make_iso_board(
        *,
        iso_can_x0: float = 1200.0,
        iso_485_y0: float = 1200.0,
        leak_gnd_in_agnd: bool = False,
        leak_gnd_in_iso: bool = False,
    ) -> ParsedPcb:
        layers = {lid: {"layerName": f"L{lid}"} for lid in (1, 2, 15, 16, 17, 18)}
        pours = [
            PcbPour("p_gnd", "GND", 15, "POUR_L2_GND", (50.0, 50.0, 950.0, 1950.0),
                    polygon=[(50.0, 50.0), (950.0, 50.0), (950.0, 1950.0), (50.0, 1950.0)], order=2),
            PcbPour("p_agnd", "AGND", 15, "POUR_L2_AGND", (100.0, 100.0, 450.0, 450.0),
                    polygon=[(100.0, 100.0), (450.0, 100.0), (450.0, 450.0), (100.0, 450.0)], order=0),
            PcbPour("p_can", "GND_ISO_CAN", 15, "POUR_L2_ISO_CAN", (iso_can_x0, 100.0, 1900.0, 900.0),
                    polygon=[(iso_can_x0, 100.0), (1900.0, 100.0), (1900.0, 900.0), (iso_can_x0, 900.0)], order=0),
            PcbPour("p_485", "GND_ISO_485", 15, "POUR_L2_ISO_485", (1200.0, iso_485_y0, 1900.0, 1900.0),
                    polygon=[(1200.0, iso_485_y0), (1900.0, iso_485_y0), (1900.0, 1900.0), (1200.0, 1900.0)], order=0),
        ]
        vias = [
            PcbVia("v_gnd_ok", "GND", 700.0, 700.0, 8.0, 14.0),
            PcbVia("v_agnd_ok", "AGND", 250.0, 250.0, 8.0, 14.0),
            PcbVia("v_can_ok", "GND_ISO_CAN", 1500.0, 500.0, 8.0, 14.0),
            PcbVia("v_485_ok", "GND_ISO_485", 1500.0, 1500.0, 8.0, 14.0),
        ]
        if leak_gnd_in_agnd:
            vias.append(PcbVia("v_leak_agnd", "GND", 280.0, 280.0, 8.0, 14.0))
        if leak_gnd_in_iso:
            vias.append(PcbVia("v_leak_iso", "GND", 1550.0, 550.0, 8.0, 14.0))

        tracks = [
            PcbTrack("t_miso", "SPI1_MISO", 1, 600.0, 600.0, 750.0, 600.0, 5.0),
            PcbTrack("t_can", "ISO_5V_CAN", 1, 1400.0, 400.0, 1600.0, 400.0, 10.0),
            PcbTrack("t_485", "ISO_5V_485", 1, 1400.0, 1500.0, 1600.0, 1500.0, 10.0),
        ]
        # Field-side terminal block CN5 inside ISO_485 with non-*ISO*-named bus net `RS485_A_BUS`
        # must be attributed to ISO_485 rather than falsely flagged as PRIMARY colliding with GND_ISO_485.
        comps = {
            "CN5": PcbComponent(
                "cn5",
                "CN5",
                1,
                1650.0,
                1650.0,
                0.0,
                pads=[
                    PcbPad("1", "cn5_1", "RS485_A_BUS", 12, 1650.0, 1650.0, 60.0, 60.0, 35.0),
                    PcbPad("2", "cn5_2", "GND_ISO_485", 12, 1750.0, 1650.0, 60.0, 60.0, 35.0),
                ],
                bbox=(1620.0, 1620.0, 1780.0, 1680.0),
            )
        }
        return ParsedPcb(
            title="Iso10L",
            uuid="iso10l",
            board_bbox=(0.0, 0.0, 2000.0, 2000.0),
            board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 2000.0), (0.0, 2000.0)],
            cutouts=[],
            layers=layers,
            nets={"GND", "AGND", "SPI1_MISO", "GND_ISO_CAN", "ISO_5V_CAN", "GND_ISO_485", "ISO_5V_485", "RS485_A_BUS"},
            components=comps,
            tracks=tracks,
            vias=vias,
            regions=[],
            pours=pours,
            poured_count=4,
            silk_texts=[],
        )

    # Clean isolation (>= 250 mil primary<->iso, 300 mil inter-iso, 0 via leaks)
    rep_ok = audit_pcb_geometry(_make_iso_board())
    iso_s = rep_ok["summary"]["isolation_audit"]
    assert set(iso_s["domains_detected"].keys()) == {"ISO_CAN", "ISO_485"}
    assert "SPI1_MISO" not in iso_s["domains_detected"]["ISO_CAN"]
    assert "RS485_A_BUS" in iso_s["domains_detected"]["ISO_485"]
    assert iso_s["primary_to_isolated_min_mil"]["ISO_CAN"] >= 200.0
    assert iso_s["inter_isolated_min_mil"]["ISO_485<->ISO_CAN"] >= 250.0
    assert iso_s["domain_via_leaks"] == 0
    assert not any(f["gate"] in {"P1_ISOLATION_CLEARANCE", "P1_DOMAIN_VIA_LEAK"} for f in rep_ok["findings"])

    # Primary <-> ISO_CAN breach (30 mil < 80 mil)
    rep_pri_bad = audit_pcb_geometry(_make_iso_board(iso_can_x0=980.0))
    assert any(f["gate"] == "P1_ISOLATION_CLEARANCE" and "PRIMARY <-> ISO_CAN" in f["item"] for f in rep_pri_bad["findings"])

    # Inter-isolated ISO_CAN <-> ISO_485 breach (20 mil < 40 mil)
    rep_inter_bad = audit_pcb_geometry(_make_iso_board(iso_485_y0=920.0))
    assert any(f["gate"] == "P1_ISOLATION_CLEARANCE" and "ISO_485<->ISO_CAN" in f["item"] for f in rep_inter_bad["findings"])

    # Primary GND via intruding into AGND and GND_ISO_CAN -> MUST flag P1_DOMAIN_VIA_LEAK!
    rep_leaks = audit_pcb_geometry(_make_iso_board(leak_gnd_in_agnd=True, leak_gnd_in_iso=True))
    leak_findings = [f for f in rep_leaks["findings"] if f["gate"] == "P1_DOMAIN_VIA_LEAK"]
    assert len(leak_findings) == 2, leak_findings
    assert rep_leaks["summary"]["isolation_audit"]["domain_via_leaks"] == 2
    assert rep_leaks["passed"] is False


def test_p3_footprint_thermal_via_min_od_audit() -> None:
    def _make_fp_via_board(n_layers: int, fp_via_od: float, fp_via_hole: float) -> ParsedPcb:
        layers = {1: {}, 2: {}, 15: {}, 16: {}}
        if n_layers >= 6:
            layers[17] = {}
            layers[18] = {}
        return ParsedPcb(
            title=f"FpVia{n_layers}L",
            uuid="fpv",
            board_bbox=(0.0, 0.0, 1000.0, 1000.0),
            board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
            cutouts=[],
            layers=layers,
            nets={"GND"},
            components={},
            tracks=[],
            vias=[],
            regions=[],
            pours=[],
            poured_count=0,
            silk_texts=[],
            footprint_vias=[
                PcbVia("fv1", "GND", 400.0, 400.0, fp_via_hole, fp_via_od),
                PcbVia("fv2", "GND", 430.0, 400.0, fp_via_hole, fp_via_od),
            ],
        )

    # 6L+ SYS_LIB WSON-10 11.812 mil thermal vias (< 13.4 mil) -> caught!
    rep6_bad = audit_pcb_geometry(_make_fp_via_board(6, 11.812, 7.874))
    assert any(f["gate"] == "P3_FOOTPRINT_VIA_MIN_OD" for f in rep6_bad["findings"])
    assert rep6_bad["summary"]["footprint_via_audit"]["violations"] == 2

    # 6L+ widened 14.0/8.0 mil -> clean!
    rep6_ok = audit_pcb_geometry(_make_fp_via_board(6, 14.0, 8.0))
    assert not any(f["gate"] == "P3_FOOTPRINT_VIA_MIN_OD" for f in rep6_ok["findings"])
    assert rep6_ok["summary"]["footprint_via_audit"]["violations"] == 0

    # 4L 18.0 mil thermal vias (< 20.0 mil) -> caught; 20.0 mil -> clean!
    rep4_bad = audit_pcb_geometry(_make_fp_via_board(4, 18.0, 10.0))
    assert any(f["gate"] == "P3_FOOTPRINT_VIA_MIN_OD" for f in rep4_bad["findings"])
    rep4_ok = audit_pcb_geometry(_make_fp_via_board(4, 20.0, 10.0))
    assert not any(f["gate"] == "P3_FOOTPRINT_VIA_MIN_OD" for f in rep4_ok["findings"])


def test_p17_split_pour_boundary_outside_via_pinch_and_pruned_outer_copper() -> None:
    src = Source("synthetic://v52", "fab", "6L JLC06161H-3313")
    bp = BoardPlan(
        stackup="JLC06161H-3313",
        fabrication=Fabrication(3.5, 3.5, 12.0, 8.0, 10.0, 3.0, src),
        anchors=(),
        proximity=(),
        nets=(),
    )

    # Inner split pour VTT_0V675 on L17: x=[300..700], y=[300..700]
    split_poly = [(300.0, 300.0), (700.0, 300.0), (700.0, 700.0), (300.0, 700.0)]
    # 12 cleanly stitched outer L1 "pruned" GND zones (each 160x160 mil with a GND via -> 0 dead, 0 unstitched, 0 slivers)
    pruned_islands = []
    stitch_vias = []
    for idx in range(12):
        ix0 = 60.0 + (idx % 4) * 240.0
        iy0 = 100.0 + (idx // 4) * 260.0
        pruned_islands.append(
            PouredIsland(
                pour_id="p_l1_pruned",
                pour_name="POUR_L1_GND_PRUNED",
                net="GND",
                layer_id=1,
                bbox=(ix0, iy0, ix0 + 160.0, iy0 + 160.0),
                polygon=[(ix0, iy0), (ix0 + 160.0, iy0), (ix0 + 160.0, iy0 + 160.0), (ix0, iy0 + 160.0)],
                width_mil=160.0,
                height_mil=160.0,
                area_sq_mil=25600.0,
            )
        )
        stitch_vias.append(PcbVia(f"vg_p{idx}", "GND", ix0 + 80.0, iy0 + 80.0, 8.0, 14.0))

    pcb = ParsedPcb(
        title="SplitPinchAndPruned",
        uuid="sp_pruned",
        board_bbox=(0.0, 0.0, 1400.0, 1200.0),
        board_outline=[(0.0, 0.0), (1400.0, 0.0), (1400.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"GND", "VTT_0V675", "VDD_1V35_DDR"},
        components={},
        tracks=[],
        vias=[
            *stitch_vias,
            # Foreign via at x=708.5 (8.5 mil outside edge x=700; via_r=7.0 -> copper gap = 1.5 mil < 3.5 mil!) -> PINCH!
            PcbVia("v_pinch", "VDD_1V35_DDR", 708.5, 500.0, 8.0, 14.0),
            # Foreign via cleanly INSIDE pour at x=500 -> EasyEDA auto-carves antipad -> NO pinch!
            PcbVia("v_inside", "VDD_1V35_DDR", 500.0, 500.0, 8.0, 14.0),
            # Foreign via cleanly FAR outside pour at x=725 (copper gap 18 mil >> 3.5 mil) -> NO pinch!
            PcbVia("v_safe_out", "VDD_1V35_DDR", 725.0, 500.0, 8.0, 14.0),
        ],
        regions=[],
        pours=[
            PcbPour("p_vtt", "VTT_0V675", 17, "POUR_L4_VTT", (300.0, 300.0, 700.0, 700.0), polygon=split_poly),
            PcbPour("p_l1", "GND", 1, "POUR_L1_GND_PRUNED", (20.0, 20.0, 1380.0, 1180.0)),
        ],
        poured_count=12,
        silk_texts=[],
        poured_islands=pruned_islands,
    )

    rep = audit_pcb_geometry(pcb, board_plan=bp)
    # 1) Pruned outer GND pour (12 islands, 0 dead, 0 unstitched, 0 slivers) MUST PASS P17!
    assert not any(f["gate"] == "P17_POUR_COPPER_ISLANDS" for f in rep["findings"]), rep["findings"]
    # 2) Outside-edge foreign via `v_pinch` MUST trigger P17_POUR_BOUNDARY_VIA_PINCH (and ONLY v_pinch)!
    pinches = [f for f in rep["findings"] if f["gate"] == "P17_POUR_BOUNDARY_VIA_PINCH"]
    assert len(pinches) == 1, pinches
    assert rep["summary"]["pour_boundary_pinch_audit"]["count"] == 1
    assert rep["summary"]["pour_boundary_pinch_audit"]["samples"][0]["via_id"] == "v_pinch"


# ---------------------------------------------------------------------------
# 3. si_pi_engine.py: micro-amp refs & realistic low-current rail estimates
# ---------------------------------------------------------------------------


def test_si_pi_excludes_microamp_refs_and_uses_realistic_low_current_rails() -> None:
    # Direct estimator checks
    assert _infer_rail_peak_current_a("AUD_VMID") <= 0.01
    assert _infer_rail_peak_current_a("ADC_VREF") <= 0.01
    assert _infer_rail_peak_current_a("VREF_DDR_0V675") <= 0.01
    assert _infer_rail_peak_current_a("VBG_1V2") <= 0.01
    assert _infer_rail_peak_current_a("MIC_VBIAS") <= 0.01
    assert _infer_rail_peak_current_a("VBUS_DBG") <= 0.1
    assert _infer_rail_peak_current_a("UART1_3V3") <= 0.1
    assert _infer_rail_peak_current_a("VCC5V_ANA_FILT") <= 0.25
    assert _infer_rail_peak_current_a("AVDD_3V3") <= 0.25
    assert _infer_rail_peak_current_a("VDDA_1V8") <= 0.25
    assert _infer_rail_peak_current_a("VBUS_5V") == 1.5

    pcb = ParsedPcb(
        title="PiLowCurrentTest",
        uuid="pi_lc",
        board_bbox=(0.0, 0.0, 1200.0, 1000.0),
        board_outline=[(0.0, 0.0), (1200.0, 0.0), (1200.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers={1: {}, 2: {}},
        nets={"AUD_VMID", "ADC_VREF", "VBG_OUT", "MIC_VBIAS", "VBUS_DBG", "VCC5V_ANA_FILT", "AVDD_3V3", "VBUS_5V"},
        components={},
        tracks=[
            # Micro-amp refs at 3.5 mil -> must NEVER emit PI warnings
            PcbTrack("t1", "AUD_VMID", 1, 100.0, 100.0, 400.0, 100.0, 3.5),
            PcbTrack("t2", "ADC_VREF", 1, 100.0, 150.0, 400.0, 150.0, 3.5),
            PcbTrack("t3", "VBG_OUT", 1, 100.0, 200.0, 400.0, 200.0, 3.5),
            PcbTrack("t4", "MIC_VBIAS", 1, 100.0, 250.0, 400.0, 250.0, 3.5),
            # Low-current utility / filtered analog rails at 3.5 mil (I_max ~ 0.56A >= 0.75 * 0.25A) -> 0 warnings!
            PcbTrack("t5", "VBUS_DBG", 1, 100.0, 300.0, 500.0, 300.0, 3.5),
            PcbTrack("t6", "VCC5V_ANA_FILT", 1, 100.0, 350.0, 500.0, 350.0, 3.5),
            PcbTrack("t7", "AVDD_3V3", 1, 100.0, 400.0, 500.0, 400.0, 3.5),
            # Real 1.5 A power rail at 3.5 mil -> MUST still trigger warning!
            PcbTrack("t8", "VBUS_5V", 1, 100.0, 450.0, 500.0, 450.0, 3.5),
        ],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    pi = audit_pcb_power_integrity(pcb)
    rail_map = {r["rail"]: r for r in pi["rails"]}
    for ref_net in ("AUD_VMID", "ADC_VREF", "VBG_OUT", "MIC_VBIAS"):
        assert ref_net not in rail_map
    assert rail_map["VBUS_DBG"]["assumed_peak_current_a"] <= 0.1
    assert rail_map["VCC5V_ANA_FILT"]["assumed_peak_current_a"] <= 0.25
    assert rail_map["AVDD_3V3"]["assumed_peak_current_a"] <= 0.25
    warned_rails = [w["rail"] for w in pi["pi_warnings"]]
    assert warned_rails == ["VBUS_5V"], pi["pi_warnings"]


# ---------------------------------------------------------------------------
# 4. pcb_inspector.py: dynamic power_layer_id on 8L / 10L / 12L
# ---------------------------------------------------------------------------


def test_pcb_inspector_power_view_dynamic_8l_10l_12l() -> None:
    def _make_ml_board(layer_defs: dict[int, dict], pours: list[PcbPour] | None = None) -> ParsedPcb:
        comps = {
            f"U{i}": PcbComponent(
                f"u{i}", f"U{i}", 1, 200.0 + i * 100.0, 300.0, 0.0,
                pads=[
                    PcbPad("1", f"p{i}_1", "VDD_3V3", 1, 200.0 + i * 100.0, 300.0, 20.0, 20.0),
                    PcbPad("2", f"p{i}_2", "GND", 1, 200.0 + i * 100.0, 340.0, 20.0, 20.0),
                ],
                bbox=(180.0 + i * 100.0, 280.0, 220.0 + i * 100.0, 360.0),
            )
            for i in range(8)
        }
        return ParsedPcb(
            title="MLPower",
            uuid="mlp",
            board_bbox=(0.0, 0.0, 1400.0, 1000.0),
            board_outline=[(0.0, 0.0), (1400.0, 0.0), (1400.0, 1000.0), (0.0, 1000.0)],
            cutouts=[],
            layers=layer_defs,
            nets={"VDD_3V3", "GND"},
            components=comps,
            tracks=[],
            vias=[],
            regions=[],
            pours=list(pours or ()),
            poured_count=0,
            silk_texts=[],
        )

    # 8L via MasterLayerProfile default -> L5 = layer 18 (NOT hardcoded 17!)
    pcb8 = _make_ml_board({lid: {} for lid in (1, 15, 16, 17, 18, 19, 20, 2)})
    pw8 = inspect_pcb_spatial(pcb8, view="power")
    assert pw8["power_layer_id"] == 18
    assert pw8["power_layer_ids"] == [18]
    assert pw8["suggested_split_power_plan"]["power_layer_id"] == 18

    # 10L with explicit poured power planes on L19 & L20 -> derived directly from pcb.pours!
    pcb10 = _make_ml_board(
        {lid: {} for lid in (1, 15, 16, 17, 18, 19, 20, 21, 22, 2)},
        pours=[
            PcbPour("pg15", "GND", 15, "L2_GND", (20.0, 20.0, 1380.0, 980.0)),
            PcbPour("pp19", "VDD_3V3", 19, "L6_PWR_3V3", (20.0, 20.0, 1380.0, 980.0)),
            PcbPour("pp20a", "VDD_1V8", 20, "L7_PWR_1V8", (20.0, 20.0, 600.0, 980.0)),
            PcbPour("pp20b", "VDD_1V2", 20, "L7_PWR_1V2", (650.0, 20.0, 1380.0, 980.0)),
        ],
    )
    pw10 = inspect_pcb_spatial(pcb10, view="power")
    assert set(pw10["power_layer_ids"]) == {19, 20}
    assert pw10["power_layer_id"] in {19, 20}
    assert 17 not in pw10["power_layer_ids"]

    # 12L with named power layers in pcb.layers (and no pours yet) -> derives [19, 20]!
    layers12 = {lid: {"layerName": f"Inner{lid - 14}"} for lid in range(15, 25)}
    layers12[1] = {"layerName": "TopLayer"}
    layers12[2] = {"layerName": "BottomLayer"}
    layers12[19] = {"layerName": "Inner5_PWR1"}
    layers12[20] = {"layerName": "Inner6_PWR2"}
    pcb12 = _make_ml_board(layers12)
    pw12 = inspect_pcb_spatial(pcb12, view="power")
    assert pw12["power_layer_ids"] == [19, 20]
    assert pw12["suggested_split_power_plan"]["power_layer_id"] == 19
    assert plan_split_power_planes(pcb12)["power_layer_ids"] == [19, 20]


# ---------------------------------------------------------------------------
# 5. showcase.py: non-rectangular polygon outlines & milled cutouts
# ---------------------------------------------------------------------------


def test_showcase_renders_non_rectangular_polygon_outline_and_cutouts() -> None:
    # L-shaped notched 6-vertex custom board outline + both rect & polygonal milled cutouts
    l_outline = [
        (0.0, 0.0),
        (1600.0, 0.0),
        (1600.0, 700.0),
        (900.0, 700.0),
        (900.0, 1200.0),
        (0.0, 1200.0),
    ]
    hex_cutout = [
        (250.0, 200.0),
        (400.0, 200.0),
        (450.0, 300.0),
        (400.0, 400.0),
        (250.0, 400.0),
        (200.0, 300.0),
    ]
    pcb = ParsedPcb(
        title="CustomLShapeBoard",
        uuid="lshape",
        board_bbox=(0.0, 0.0, 1600.0, 1200.0),
        board_outline=l_outline,
        cutouts=[(1100.0, 150.0, 1300.0, 450.0), hex_cutout],
        layers={1: {}, 2: {}, 15: {}, 16: {}},
        nets={"GND"},
        components={},
        tracks=[],
        vias=[],
        regions=[],
        pours=[PcbPour("p1", "GND", 15, "L2_GND", (0.0, 0.0, 1600.0, 1200.0))],
        poured_count=1,
        silk_texts=[],
    )
    svg = _render_interactive_pcb_svg(pcb, {})
    root = ElementTree.fromstring(svg)
    assert root.tag.endswith("svg")
    # Even-odd substrate path punches both cutouts cleanly out of the non-rectangular outline
    assert 'fill-rule="evenodd"' in svg
    assert 'id="board-outline-clip"' in svg
    assert 'clip-path="url(#board-outline-clip)"' in svg
    # Both rectangular and arbitrary polygon cutouts rendered under data-layer="slots"
    ns = "{http://www.w3.org/2000/svg}"
    slots_g = next(el for el in root.iter(f"{ns}g") if el.attrib.get("data-layer") == "slots")
    slot_tags = [child.tag.split("}")[-1] for child in slots_g]
    assert "rect" in slot_tags and "polygon" in slot_tags


# ---------------------------------------------------------------------------
# 6. AGENTS.md hard invariants (<= 4,400 B, unshackled v5.2 copy, clean-room)
# ---------------------------------------------------------------------------


def test_agents_md_v52_size_unshackled_and_cleanroom() -> None:
    agents_bytes = (REPO_ROOT / "AGENTS.md").read_bytes()
    assert len(agents_bytes) <= 4400, f"AGENTS.md exceeds 4,400 B budget: {len(agents_bytes)} B"
    txt = agents_bytes.decode("utf-8")
    for required in (
        "outline_polygon_mm",
        "outline_preset",
        "cutouts_mm",
        'density_mode="commercial"',
        "parts --live --batch",
        "lcsc-pins --live --batch",
        'outer_layer_gnd_pour="pruned"',
        "Freerouting",
        "builtin",
        "`53` tools",
        "docs/REFERENCE_AND_HISTORY.md",
    ):
        assert required in txt, f"Missing v5.2 directive {required!r} in AGENTS.md"
    # Ensure zero legacy industrial constraints or clean-room leaks exist in AGENTS.md
    for legacy in ("5 岛", "5-Island", "4 边", "4-Edge", "220VAC"):
        assert legacy not in txt
    assert re.search(r"(?:g" "aoch" "ang|junc" "heng\\.l" "iu|GZ" "DZ00" "98)", txt, re.IGNORECASE) is None
