"""Regression tests for v4.6 PCB/Fab/Sign-off hardening (`PP14`, `PP15`, `PP16`, `PP18`).

All fixtures are synthetic and self-contained (zero external paths or hardware files required).
"""

from __future__ import annotations

import json

import shapely as sg
from shapely.geometry import GeometryCollection, LineString, Point, Polygon, box

from agent_eda_flow import copper_geometry
from agent_eda_flow.artwork_lvs import inspect as lvs_inspect
from agent_eda_flow.board_plan import Anchor, BoardPlan, Fabrication, Proximity, Source
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
)
from agent_eda_flow.gerber_ir import parse_rs274x_gerber
from agent_eda_flow.pcb_inspector import inspect_pcb_spatial
from agent_eda_flow.pcb_placer import (
    auto_place_pcb,
    discover_crystal_clusters,
    solve_an2867_crystal_sandwich,
)
from agent_eda_flow.pcb_writer import (
    PcbPatch,
    TrackSpec,
    ViaSpec,
    apply_patch_to_container_text,
)
from agent_eda_flow.si_pi_engine import audit_pcb_power_integrity


def _make_minimal_pcb_container(
    *,
    tracks: list[dict] | None = None,
    vias: list[dict] | None = None,
) -> str:
    lines = [
        json.dumps({"type": "DOCHEAD", "ticket": 1})
        + "||"
        + json.dumps({"docType": "PCB", "uuid": "pcb_v46"})
        + "|",
        json.dumps({"type": "META", "ticket": 2, "id": "meta1"})
        + "||"
        + json.dumps({"title": "PCB1"})
        + "|",
        json.dumps({"type": "NET", "ticket": 3, "id": '["NET","SIG_A"]'})
        + "||"
        + json.dumps({"netType": None, "retLine": True})
        + "|",
        json.dumps({"type": "NET", "ticket": 4, "id": '["NET","GND"]'})
        + "||"
        + json.dumps({"netType": None, "retLine": True})
        + "|",
    ]
    ticket = 5
    for idx, tr in enumerate(tracks or ()):
        lines.append(
            json.dumps({"type": "LINE", "ticket": ticket, "id": f"trk_{idx}"})
            + "||"
            + json.dumps(tr)
            + "|"
        )
        ticket += 1
    for idx, v in enumerate(vias or ()):
        lines.append(
            json.dumps({"type": "VIA", "ticket": ticket, "id": f"via_{idx}"})
            + "||"
            + json.dumps(v)
            + "|"
        )
        ticket += 1
    return "\n".join(lines) + "\n"


def _parse_container_records(text: str) -> tuple[list[dict], list[dict]]:
    tracks: list[dict] = []
    vias: list[dict] = []
    for ln in text.splitlines():
        if "||" not in ln:
            continue
        h_s, rest = ln.split("||", 1)
        b_s = rest[:-1] if rest.endswith("|") else rest
        head = json.loads(h_s)
        if not b_s.strip():
            continue
        body = json.loads(b_s)
        if head.get("type") == "LINE":
            tracks.append(body)
        elif head.get("type") == "VIA":
            vias.append(body)
    return tracks, vias


# ---------------------------------------------------------------------------
# PP15: pcb_writer deduplication against preserved locked vias & tracks
# ---------------------------------------------------------------------------


def test_pp15_writer_deduplicates_cloned_locked_vias_and_tracks() -> None:
    src = _make_minimal_pcb_container(
        tracks=[
            {
                "partitionId": "",
                "groupId": 0,
                "netName": "SIG_A",
                "layerId": 1,
                "startX": 100.0,
                "startY": 200.0,
                "endX": 300.0,
                "endY": 200.0,
                "width": 6.0,
                "locked": True,
                "zIndex": -1,
            },
            {
                "partitionId": "",
                "groupId": 0,
                "netName": "SIG_A",
                "layerId": 1,
                "startX": 300.0,
                "startY": 200.0,
                "endX": 400.0,
                "endY": 300.0,
                "width": 6.0,
                "locked": False,
                "zIndex": -1,
            },
        ],
        vias=[
            {
                "partitionId": "",
                "groupId": 0,
                "netName": "SIG_A",
                "ruleName": "viaSize",
                "centerX": 100.0,
                "centerY": 200.0,
                "holeDiameter": 8.0,
                "viaDiameter": 14.0,
                "viaType": "NORMAL",
                "locked": True,
                "zIndex": -1,
            },
            {
                "partitionId": "",
                "groupId": 0,
                "netName": "GND",
                "ruleName": "viaSize",
                "centerX": 500.0,
                "centerY": 500.0,
                "holeDiameter": 8.0,
                "viaDiameter": 14.0,
                "viaType": "NORMAL",
                "locked": False,
                "zIndex": -1,
            },
        ],
    )

    patch = PcbPatch(
        clear_existing_tracks=True,
        clear_existing_vias=True,
        # clear_locked_tracks / clear_locked_vias default to False!
        tracks=[
            # Re-emitted locked track with reversed endpoints -> must be deduplicated
            TrackSpec("SIG_A", 1, 300.0, 200.0, 100.0, 200.0, 6.0, locked=False),
            # Genuinely new track + its own duplicate -> keep exactly one
            TrackSpec("SIG_A", 1, 300.0, 200.0, 450.0, 200.0, 6.0, locked=False),
            TrackSpec("SIG_A", 1, 450.0, 200.0, 300.0, 200.0, 6.0, locked=False),
        ],
        vias=[
            # Exact clone of preserved locked via -> must be skipped
            ViaSpec("SIG_A", 100.0, 200.0, via_d=14.0, hole_d=8.0, locked=False),
            # Slightly rounded overlapping clone of preserved locked via (0.04 mil) -> must be skipped
            ViaSpec("SIG_A", 100.03, 200.02, via_d=16.0, hole_d=8.0, locked=False),
            # Genuinely new via + duplicate -> keep exactly one
            ViaSpec("GND", 600.0, 600.0, via_d=14.0, hole_d=8.0, locked=False),
            ViaSpec("GND", 600.0, 600.0, via_d=14.0, hole_d=8.0, locked=False),
            # Separate via at a legal distance -> keep
            ViaSpec("GND", 620.0, 600.0, via_d=14.0, hole_d=8.0, locked=False),
        ],
    )

    out_txt = apply_patch_to_container_text(src, patch)
    out_tracks, out_vias = _parse_container_records(out_txt)

    assert len(out_tracks) == 2
    assert any(t["locked"] is True and t["startX"] == 100.0 for t in out_tracks)
    assert any(t["locked"] is False and t["endX"] == 450.0 for t in out_tracks)

    assert len(out_vias) == 3
    sig_vias = [v for v in out_vias if v["netName"] == "SIG_A"]
    assert len(sig_vias) == 1
    assert sig_vias[0]["locked"] is True
    assert sig_vias[0]["viaDiameter"] == 14.0
    gnd_vias = sorted(v["centerX"] for v in out_vias if v["netName"] == "GND")
    assert gnd_vias == [600.0, 620.0]


# ---------------------------------------------------------------------------
# PP18: Gerber G36/G37 bow-tie repair & mixed-dimension GEOS overlay hardening
# ---------------------------------------------------------------------------


def test_pp18_bowtie_g36_region_and_mixed_dimension_overlay_heal() -> None:
    # Self-intersecting bow-tie G36/G37 contour (invalid without make_valid/buffer(0))
    bowtie_gerber = (
        "%FSLAX44Y44*%"
        "%MOMM*%"
        "%ADD10C,0.2*%"
        "G75*"
        "G36*"
        "X0Y0D02*"
        "X20000Y20000D01*"
        "X20000Y0D01*"
        "X0Y20000D01*"
        "X0Y0D01*"
        "G37*"
        "M02*"
    )
    layer = parse_rs274x_gerber(bowtie_gerber, 15, "Synthetic_InnerLayer1.G1")
    assert not layer.errors
    assert not layer.gaps

    images = copper_geometry.prepare({15: layer}, [], 250)
    copper = copper_geometry.reconstruct(images, [], direction=0)
    assert copper.component_count >= 1
    total_area_mm2 = sum(p.area for p in copper.parts[15]) / (1_000_000**2)
    # Two triangles of base 2 mm (vertical edge at x=0/2), height 1 mm -> area = 2.0 mm^2
    assert abs(total_area_mm2 - 2.0) < 0.05

    # Mixed-dimension GeometryCollection (polygon + stray LineString + Point) must NOT raise GEOSException
    mixed = GeometryCollection(
        [
            box(0, 0, 1000, 1000),
            LineString([(1000, 0), (1500, 0)]),
            Point(2000, 2000),
        ]
    )
    res = copper_geometry._safe_binary_overlay(
        sg.difference, mixed, box(200, 200, 400, 400), grid_size=copper_geometry.GRID_NM
    )
    assert res.is_valid
    assert res.geom_type in {"Polygon", "MultiPolygon"}
    assert abs(res.area - (1_000_000 - 40_000)) < 1.0

    # Empty intersection must return empty Polygon
    inter_empty = copper_geometry._safe_binary_overlay(
        sg.intersection, box(0, 0, 100, 100), Polygon(), grid_size=copper_geometry.GRID_NM
    )
    assert inter_empty.is_empty


def test_pp18_unrecoverable_geometry_error_reports_filename_and_primitive_index(monkeypatch) -> None:
    gerber = (
        "%FSLAX44Y44*%%MOMM*%G75*G36*"
        "X0Y0D02*X10000Y0D01*X10000Y10000D01*X0Y10000D01*X0Y0D01*G37*M02*"
    )
    layer = parse_rs274x_gerber(gerber, 15, "InnerPlane_Faulty.G1")

    def _boom(_op, _sag):
        raise sg.errors.GEOSException("synthetic GEOS failure")

    monkeypatch.setattr(copper_geometry, "_shape", _boom)

    class _FakeFab:
        copper_layers = {15: layer}
        drills = []

    pcb = ParsedPcb(
        title="Faulty",
        uuid="f1",
        board_bbox=(0.0, 0.0, 100.0, 100.0),
        board_outline=[(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)],
        cutouts=[],
        layers={15: {}},
        nets=set(),
        components={},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    summary, findings, cu = lvs_inspect(pcb, _FakeFab())
    assert cu is None
    assert findings == []
    assert summary["gap"] == "FAB_GEOMETRY_ERROR"
    assert summary["location"]["file"] == "InnerPlane_Faulty.G1"
    assert summary["location"]["primitive_index"] == 0
    assert "synthetic GEOS failure" in summary["location"]["reason"]


# ---------------------------------------------------------------------------
# PP14: BGA crystal centroid quadrant matching & keepout corridor reservation
# ---------------------------------------------------------------------------


def _make_bga_dual_xtal_pcb() -> ParsedPcb:
    # Square 11x11 mm BGA (~433 x 433 mil) centered at (1500, 1000)
    ux, uy = 1500.0, 1000.0
    hw = 216.0
    u1_pads = [
        # Perimeter anchors defining the 4-side pad array extent
        PcbPad("A1", "p_a1", "GND", 1, ux - hw, uy - hw, 14.0, 14.0),
        PcbPad("T1", "p_t1", "GND", 1, ux + hw, uy - hw, 14.0, 14.0),
        PcbPad("A16", "p_a16", "GND", 1, ux - hw, uy + hw, 14.0, 14.0),
        PcbPad("T16", "p_t16", "GND", 1, ux + hw, uy + hw, 14.0, 14.0),
        # Radial WEST pair (A15/B15): differs in X (NOT Y!) -> must exit WEST (-1, 0)
        PcbPad("A15", "p_24p", "CLK24M_IN", 1, ux - 205.0, uy + 80.0, 14.0, 14.0),
        PcbPad("B15", "p_24n", "CLK24M_OUT", 1, ux - 179.0, uy + 80.0, 14.0, 14.0),
        # Vertical NORTH pair (D15/D16): differs in Y (NOT X!) -> must exit NORTH (0, +1)
        PcbPad("D15", "p_32p", "CLK32K_IN", 1, ux - 95.0, uy + 180.0, 14.0, 14.0),
        PcbPad("D16", "p_32n", "CLK32K_OUT", 1, ux - 95.0, uy + 206.0, 14.0, 14.0),
    ]
    comps = {
        "U1": PcbComponent(
            "u1", "U1", 1, ux, uy, 0.0, footprint_name="BGA-256_P0.65", mpn="SOC_BGA256",
            pads=u1_pads, bbox=(ux - 220.0, uy - 220.0, ux + 220.0, uy + 220.0),
        ),
        "X1": PcbComponent(
            "x1", "X1", 1, 1000.0, 1080.0, 0.0, footprint_name="SMD3225", value="24MHz",
            pads=[
                PcbPad("1", "x1a", "CLK24M_IN", 1, 960.0, 1040.0, 35.0, 35.0),
                PcbPad("3", "x1b", "CLK24M_OUT", 1, 1040.0, 1120.0, 35.0, 35.0),
            ],
            bbox=(930.0, 1010.0, 1070.0, 1150.0),
        ),
        "C44": PcbComponent(
            "c44", "C44", 1, 1160.0, 1030.0, 0.0, footprint_name="C0402", value="12pF",
            pads=[
                PcbPad("1", "c44a", "CLK24M_IN", 1, 1140.0, 1030.0, 20.0, 20.0),
                PcbPad("2", "c44b", "GND", 1, 1180.0, 1030.0, 20.0, 20.0),
            ],
            bbox=(1125.0, 1015.0, 1195.0, 1045.0),
        ),
        "C45": PcbComponent(
            "c45", "C45", 1, 1160.0, 1130.0, 0.0, footprint_name="C0402", value="12pF",
            pads=[
                PcbPad("1", "c45a", "CLK24M_OUT", 1, 1140.0, 1130.0, 20.0, 20.0),
                PcbPad("2", "c45b", "GND", 1, 1180.0, 1130.0, 20.0, 20.0),
            ],
            bbox=(1125.0, 1115.0, 1195.0, 1145.0),
        ),
        "X2": PcbComponent(
            "x2", "X2", 1, 1405.0, 1480.0, 0.0, footprint_name="SMD3215", value="32.768kHz",
            pads=[
                PcbPad("1", "x2a", "CLK32K_IN", 1, 1365.0, 1480.0, 30.0, 35.0),
                PcbPad("2", "x2b", "CLK32K_OUT", 1, 1445.0, 1480.0, 30.0, 35.0),
            ],
            bbox=(1340.0, 1450.0, 1470.0, 1510.0),
        ),
        "C46": PcbComponent(
            "c46", "C46", 1, 1345.0, 1340.0, 0.0, footprint_name="C0402", value="12pF",
            pads=[
                PcbPad("1", "c46a", "CLK32K_IN", 1, 1345.0, 1320.0, 20.0, 20.0),
                PcbPad("2", "c46b", "GND", 1, 1345.0, 1360.0, 20.0, 20.0),
            ],
            bbox=(1330.0, 1305.0, 1360.0, 1375.0),
        ),
        "C47": PcbComponent(
            "c47", "C47", 1, 1465.0, 1340.0, 0.0, footprint_name="C0402", value="12pF",
            pads=[
                PcbPad("1", "c47a", "CLK32K_OUT", 1, 1465.0, 1320.0, 20.0, 20.0),
                PcbPad("2", "c47b", "GND", 1, 1465.0, 1360.0, 20.0, 20.0),
            ],
            bbox=(1450.0, 1305.0, 1480.0, 1375.0),
        ),
        # Unanchored resistor initialized directly inside the X1<->U1 corridor!
        "R3": PcbComponent(
            "r3", "R3", 1, 1240.0, 1080.0, 0.0, footprint_name="R0402", value="10k",
            pads=[
                PcbPad("1", "r3a", "MISC_A", 1, 1220.0, 1080.0, 20.0, 20.0),
                PcbPad("2", "r3b", "GND", 1, 1260.0, 1080.0, 20.0, 20.0),
            ],
            bbox=(1205.0, 1065.0, 1275.0, 1095.0),
        ),
    }
    return ParsedPcb(
        title="BgaDualXtal",
        uuid="bx1",
        board_bbox=(0.0, 0.0, 3000.0, 2200.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2200.0), (0.0, 2200.0)],
        cutouts=[],
        layers={1: {}, 2: {}},
        nets={"GND", "CLK24M_IN", "CLK24M_OUT", "CLK32K_IN", "CLK32K_OUT", "MISC_A"},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_pp14_bga_crystal_centroid_quadrant_and_custom_geometry_corridor() -> None:
    pcb = _make_bga_dual_xtal_pcb()
    clusters = {cl["xtal"]: cl for cl in discover_crystal_clusters(pcb)}
    ic_pose = (1500.0, 1000.0, 0.0, 1)

    p24 = solve_an2867_crystal_sandwich(pcb, clusters["X1"], ic_pose, (60.0, 60.0, 2940.0, 2140.0))
    p32 = solve_an2867_crystal_sandwich(pcb, clusters["X2"], ic_pose, (60.0, 60.0, 2940.0, 2140.0))
    # X1 (A15/B15 radial WEST pair) must sit WEST of U1 (x < 1280)
    assert p24["X1"][0] < 1250.0
    assert abs(p24["X1"][1] - 1080.0) < 40.0
    # X2 (D15/D16 vertical NORTH pair) must sit NORTH of U1 (y > 1250)
    assert p32["X2"][1] > 1250.0
    assert abs(p32["X2"][0] - 1405.0) < 40.0

    # Even with allow_custom_crystal_geometry=True and X1/C44/C45 anchored, unanchored R3 must be
    # kept OUTSIDE the corridor between C44/C45 and U1.A15/B15!
    src = Source("https://example.com", "sec", "basis")
    fab = Fabrication(3.5, 3.5, 15.0, 8.0, 10.0, 3.0, src)
    plan = BoardPlan(
        stackup="JLC08161H-3313",
        fabrication=fab,
        anchors=(
            Anchor("U1", 1500.0, 1000.0, 0),
            Anchor("X1", 1000.0, 1080.0, 0),
            Anchor("C44", 1160.0, 1030.0, 0),
            Anchor("C45", 1160.0, 1130.0, 0),
            Anchor("X2", 1405.0, 1480.0, 0),
            Anchor("C46", 1345.0, 1340.0, 0),
            Anchor("C47", 1465.0, 1340.0, 0),
        ),
        proximity=(Proximity("C44.1", "X1.1", 260.0, src),),
        nets=(),
        allow_custom_crystal_geometry=True,
    )
    placed = auto_place_pcb(pcb, board_plan=plan, iterations=60)
    r3 = placed["placements"]["R3"]
    # Corridor spans x in [1125, 1321], y in [1015, 1145] (padded)
    inside_corridor = (1125.0 < r3.x + 35.0 and r3.x - 35.0 < 1321.0) and (
        1015.0 < r3.y + 15.0 and r3.y - 15.0 < 1145.0
    )
    assert not inside_corridor, f"R3 intruded into X1 crystal corridor at ({r3.x}, {r3.y})"


# ---------------------------------------------------------------------------
# PP16: pi_audit high-Z/ESD stubs & aesthetics meanders + 8L/10L/12L BGA scaling
# ---------------------------------------------------------------------------


def test_pp16_pi_audit_ignores_high_z_and_esd_stubs_but_catches_real_trunk_neck() -> None:
    def _build_board(*, include_thin_trunk_neck: bool) -> ParsedPcb:
        tracks = [
            # Main 20 mil buck trunk from CN1 -> U2
            PcbTrack("t1", "VBUS_5V", 1, 100.0, 500.0, 500.0, 500.0, 20.0),
            PcbTrack("t2", "VBUS_5V", 1, 500.0, 500.0, 900.0, 500.0, 20.0),
            # 4.5 mil high-Z voltage sense tap off trunk to R3 (100kΩ)
            PcbTrack("t_sns", "VBUS_5V", 1, 500.0, 500.0, 500.0, 620.0, 4.5),
            # 4.5 mil ESD clamp tap off trunk to U21 (USBLC6-2SC6)
            PcbTrack("t_esd", "VBUS_5V", 1, 500.0, 500.0, 500.0, 380.0, 4.5),
        ]
        if include_thin_trunk_neck:
            tracks[1] = PcbTrack("t2", "VBUS_5V", 1, 500.0, 500.0, 900.0, 500.0, 4.5)
        comps = {
            "CN1": PcbComponent(
                "cn1", "CN1", 1, 100.0, 500.0, 0.0, mpn="TYPE-C",
                pads=[PcbPad("1", "c1", "VBUS_5V", 1, 100.0, 500.0, 30.0, 30.0)],
                bbox=(70.0, 470.0, 130.0, 530.0),
            ),
            "U2": PcbComponent(
                "u2", "U2", 1, 900.0, 500.0, 0.0, mpn="SY8089AAAC",
                pads=[PcbPad("4", "u2p4", "VBUS_5V", 1, 900.0, 500.0, 25.0, 25.0)],
                bbox=(870.0, 470.0, 930.0, 530.0),
            ),
            "R3": PcbComponent(
                "r3", "R3", 1, 500.0, 620.0, 0.0, value="100kΩ", mpn="0402WGF1003TCE",
                pads=[
                    PcbPad("1", "r3a", "VBUS_5V", 1, 500.0, 620.0, 20.0, 20.0),
                    PcbPad("2", "r3b", "VBUS_DIV", 1, 540.0, 620.0, 20.0, 20.0),
                ],
                bbox=(485.0, 605.0, 555.0, 635.0),
            ),
            "U21": PcbComponent(
                "u21", "U21", 1, 500.0, 380.0, 0.0, mpn="USBLC6-2SC6",
                pads=[PcbPad("5", "u21p5", "VBUS_5V", 1, 500.0, 380.0, 20.0, 20.0)],
                bbox=(480.0, 360.0, 520.0, 400.0),
            ),
        }
        return ParsedPcb(
            title="PiStubTest", uuid="pi46",
            board_bbox=(0.0, 0.0, 1200.0, 1000.0),
            board_outline=[(0.0, 0.0), (1200.0, 0.0), (1200.0, 1000.0), (0.0, 1000.0)],
            cutouts=[], layers={1: {}, 2: {}}, nets={"VBUS_5V", "VBUS_DIV"},
            components=comps, tracks=tracks, vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
        )

    ok_rep = audit_pcb_power_integrity(_build_board(include_thin_trunk_neck=False))
    assert ok_rep["pi_warnings"] == []
    vbus_row = next(r for r in ok_rep["rails"] if r["rail"] == "VBUS_5V")
    assert vbus_row["min_neck_width_mil"] == 20.0
    assert vbus_row["excluded_high_z_stub_count"] == 2

    bad_rep = audit_pcb_power_integrity(_build_board(include_thin_trunk_neck=True))
    assert len(bad_rep["pi_warnings"]) == 1
    assert bad_rep["pi_warnings"][0]["rail"] == "VBUS_5V"


def test_pp16_aesthetics_excludes_tuning_meanders_and_scales_8l_bga_target() -> None:
    # 8-layer BGA-256 board where L1 carries 56% of segments (legal for 8L BGA <= 58%)
    # and SIG_FAST has a serpentine length-tuning trombone with short (<10 mil) hairpin caps
    tracks: list[PcbTrack] = [
        # Trombone meander on L1 (2 hairpin U-bend caps of length 8 mil + parallel 40 mil legs)
        PcbTrack("m0", "SIG_FAST", 1, 100.0, 100.0, 140.0, 100.0, 4.0),
        PcbTrack("m1", "SIG_FAST", 1, 140.0, 100.0, 140.0, 108.0, 4.0),  # cap 1 (8 mil)
        PcbTrack("m2", "SIG_FAST", 1, 140.0, 108.0, 100.0, 108.0, 4.0),
        PcbTrack("m3", "SIG_FAST", 1, 100.0, 108.0, 100.0, 116.0, 4.0),  # cap 2 (8 mil)
        PcbTrack("m4", "SIG_FAST", 1, 100.0, 116.0, 140.0, 116.0, 4.0),
    ]
    # Add 5 more L1 tracks and 8 inner-layer tracks -> 10/18 = 55.6% on L1
    for i in range(5):
        tracks.append(PcbTrack(f"l1_{i}", f"NET_{i}", 1, 200.0, 100.0 + i * 20.0, 300.0, 100.0 + i * 20.0, 4.0))
    for i in range(8):
        lid = 16 if i < 4 else 19
        tracks.append(PcbTrack(f"in_{i}", f"NET_{i}", lid, 200.0, 200.0 + i * 20.0, 300.0, 200.0 + i * 20.0, 4.0))

    bga_pads = [PcbPad(f"P{i}", f"pid{i}", "GND", 1, 500.0 + (i % 16) * 25.0, 500.0 + (i // 16) * 25.0, 12.0, 12.0) for i in range(256)]
    pcb = ParsedPcb(
        title="Bga8LAesthetics",
        uuid="ae8",
        board_bbox=(0.0, 0.0, 2000.0, 1500.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}, 19: {}, 20: {}},
        nets={"GND", "SIG_FAST", *(f"NET_{i}" for i in range(8))},
        components={
            "U1": PcbComponent(
                "u1", "U1", 1, 700.0, 700.0, 0.0, footprint_name="BGA-256_P0.65", mpn="SOC256",
                pads=bga_pads, bbox=(480.0, 480.0, 920.0, 920.0),
            )
        },
        tracks=tracks,
        vias=[],
        regions=[],
        pours=[PcbPour("p1", "GND", 15, [(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)], "POUR_GND")],
        poured_count=1,
        silk_texts=[],
    )
    aes = inspect_pcb_spatial(pcb, view="aesthetics")
    assert aes["board_layers"] == 8
    assert aes["bga_max_pin_count"] == 256
    assert aes["layer_balance_target_pct"] == 58.0
    assert aes["excluded_meander_tracks"] == 2
    assert aes["micro_jitter_tracks"] == 0
    assert aes["micro_jitter_pct"] == 0.0
    assert aes["aesthetics_score"] == 100.0
    assert not any("rebalance load off BottomLayer" in r for r in aes["recommendations"])
