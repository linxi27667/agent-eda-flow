"""Unit tests for Wave 7.8 Module 2: fanout_channel_gate."""

from __future__ import annotations

import ast
import math
from pathlib import Path

from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbRegion,
    PcbTrack,
    PcbVia,
)
from agent_eda_flow.fanout_channel_gate import (
    audit_fanout_gate,
    audit_native_clearance_parity,
    measure_channel_capacity,
    mil_to_mm,
    mm_to_mil,
    pad_edge_distance_mil,
    propose_near_fanout,
    propose_return_vias,
    trace_distance_mil,
)


def _make_pcb(
    *,
    components: dict[str, PcbComponent] | None = None,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
    regions: list[PcbRegion] | None = None,
    outline: list[tuple[float, float]] | None = None,
    layers: dict[int, dict] | None = None,
) -> ParsedPcb:
    poly = (
        outline
        if outline is not None
        else [(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)]
    )
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return ParsedPcb(
        title="TestW78",
        uuid="u_w78",
        board_bbox=(min(xs), min(ys), max(xs), max(ys)) if poly else (0.0, 0.0, 0.0, 0.0),
        board_outline=poly,
        cutouts=[],
        layers=layers if layers is not None else {1: {"layerId": 1}, 2: {"layerId": 2}},
        nets=set(),
        components=components or {},
        tracks=tracks or [],
        vias=vias or [],
        regions=regions or [],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def _make_comp(
    des: str,
    pads: list[PcbPad],
    *,
    footprint: str = "",
    layer_id: int = 1,
    x: float = 0.0,
    y: float = 0.0,
    value: str = "",
    mpn: str = "",
) -> PcbComponent:
    return PcbComponent(
        comp_id=f"cid_{des}",
        designator=des,
        layer_id=layer_id,
        x=x,
        y=y,
        angle=0.0,
        footprint_name=footprint,
        value=value,
        mpn=mpn,
        pads=pads,
    )


def test_unit_helpers_roundtrip() -> None:
    assert math.isclose(mil_to_mm(100.0), 2.54, rel_tol=1e-12)
    assert math.isclose(mm_to_mil(2.54), 100.0, rel_tol=1e-12)
    assert math.isclose(mm_to_mil(0.3), 11.811023622, rel_tol=1e-7)


def test_zero_black_box_router_imports() -> None:
    src_path = Path(__file__).resolve().parents[1] / "src" / "agent_eda_flow" / "fanout_channel_gate.py"
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules: set[str] = set()
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
                imported_names.add(alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
            imported_names.update(alias.name for alias in node.names)
    assert "heapq" not in imported_modules
    assert "deque" not in imported_names
    for forbidden in ("dijkstra", "astar", "a_star", "lee_maze", "bfs"):
        assert forbidden not in source.lower()


def test_trace_distance_straight_and_arc_exact() -> None:
    # Straight segment distance
    assert math.isclose(trace_distance_mil((5.0, 3.0), (0.0, 0.0), (10.0, 0.0)), 3.0, abs_tol=1e-12)
    assert math.isclose(trace_distance_mil((13.0, 4.0), (0.0, 0.0), (10.0, 0.0)), 5.0, abs_tol=1e-12)

    # Quarter-circle CCW arc centered at (0, 0), radius 100 from (100, 0) to (0, 100)
    r = 100.0
    ang_on = math.radians(45.0)
    p_on = ((r + 12.5) * math.cos(ang_on), (r + 12.5) * math.sin(ang_on))
    d_on = trace_distance_mil(p_on, (100.0, 0.0), (0.0, 100.0), sweep_deg=90.0)
    assert math.isclose(d_on, 12.5, abs_tol=1e-10)

    # Point strictly inside radial band (r - 7.25)
    p_in = ((r - 7.25) * math.cos(math.radians(30.0)), (r - 7.25) * math.sin(math.radians(30.0)))
    d_in = trace_distance_mil(p_in, (100.0, 0.0), (0.0, 100.0), sweep_deg=90.0)
    assert math.isclose(d_in, 7.25, abs_tol=1e-10)

    # Point outside angular span snaps to nearest endpoint (100, 0)
    d_out = trace_distance_mil((110.0, -24.0), (100.0, 0.0), (0.0, 100.0), sweep_deg=90.0)
    assert math.isclose(d_out, math.hypot(10.0, -24.0), abs_tol=1e-10)

    # CW semicircle (-180 deg) centered at (0, 0), radius 50 from (50, 0) to (-50, 0) through (0, -50)
    d_semi_on = trace_distance_mil((0.0, -60.0), (50.0, 0.0), (-50.0, 0.0), sweep_deg=-180.0)
    assert math.isclose(d_semi_on, 10.0, abs_tol=1e-10)
    d_semi_off = trace_distance_mil((0.0, 60.0), (50.0, 0.0), (-50.0, 0.0), sweep_deg=-180.0)
    assert math.isclose(d_semi_off, math.hypot(50.0, 60.0), abs_tol=1e-10)


def test_pad_edge_distance_rotated_oval_round_rect_ellipse() -> None:
    # Rotated oval (stadium) 60x20 rotated 30 deg CCW -> spine half-len 20, cap radius 10
    ang = math.radians(30.0)
    cx, cy = 100.0, 200.0
    pad_oval = PcbPad(
        "1", "e1", "SIG", 1, cx, cy, width=60.0, height=20.0,
        pad_local_w=60.0, pad_local_h=20.0, pad_shape="OVAL", pad_angle=30.0,
    )
    # 15 mil past the endcap center along the major axis => 5.0 mil outside boundary
    p_major = (cx + (20.0 + 15.0) * math.cos(ang), cy + (20.0 + 15.0) * math.sin(ang))
    assert math.isclose(pad_edge_distance_mil(p_major, pad_oval), 5.0, abs_tol=1e-10)
    # 15 mil perpendicular above the endcap center => 5.0 mil outside boundary
    p_perp = (cx + 20.0 * math.cos(ang) - 15.0 * math.sin(ang), cy + 20.0 * math.sin(ang) + 15.0 * math.cos(ang))
    assert math.isclose(pad_edge_distance_mil(p_perp, pad_oval), 5.0, abs_tol=1e-10)
    # Diagonal off endcap center by radius 10 => exact boundary 0.0
    p_cap = (
        cx + 20.0 * math.cos(ang) + 10.0 * math.cos(ang + math.pi / 4.0),
        cy + 20.0 * math.sin(ang) + 10.0 * math.sin(ang + math.pi / 4.0),
    )
    assert math.isclose(pad_edge_distance_mil(p_cap, pad_oval), 0.0, abs_tol=1e-10)
    # Inside pad => 0.0
    assert math.isclose(pad_edge_distance_mil((cx + 5.0 * math.cos(ang), cy + 5.0 * math.sin(ang)), pad_oval), 0.0, abs_tol=1e-10)

    # Round pad
    pad_round = PcbPad("2", "e2", "SIG", 1, 50.0, 50.0, width=20.0, height=20.0, pad_shape="CIRCLE")
    assert math.isclose(pad_edge_distance_mil((65.0, 50.0), pad_round), 5.0, abs_tol=1e-10)

    # Rotated RECT 40x20 rotated 45 deg CCW
    pad_rect = PcbPad(
        "3", "e3", "SIG", 1, 0.0, 0.0, width=40.0, height=20.0,
        pad_local_w=40.0, pad_local_h=20.0, pad_shape="RECT", pad_angle=45.0,
    )
    c45, s45 = math.cos(math.radians(45.0)), math.sin(math.radians(45.0))
    # Corner (20, 10) rotated +45 deg, offset by (3, 4) outward => distance 5.0
    px_r = (23.0) * c45 - (14.0) * s45
    py_r = (23.0) * s45 + (14.0) * c45
    assert math.isclose(pad_edge_distance_mil((px_r, py_r), pad_rect), 5.0, abs_tol=1e-10)

    # Non-circular ELLIPSE 40x20 (a=20, b=10)
    pad_ell = PcbPad("4", "e4", "SIG", 1, 0.0, 0.0, width=40.0, height=20.0, pad_shape="ELLIPSE")
    assert math.isclose(pad_edge_distance_mil((26.0, 0.0), pad_ell), 6.0, abs_tol=1e-10)
    assert math.isclose(pad_edge_distance_mil((0.0, 14.5), pad_ell), 4.5, abs_tol=1e-10)
    assert math.isclose(pad_edge_distance_mil((5.0, 5.0), pad_ell), 0.0, abs_tol=1e-10)


def test_clearance_parity_outline_mounting_vs_usbc_vs_via() -> None:
    # M3 H1 mounting hole pad ring reaches y = 10.0 (< 11.8 mil) -> HARD ERROR
    h1 = _make_comp(
        "H1",
        [PcbPad("1", "h1", "GND", 12, 100.0, 110.0, width=200.0, height=200.0, hole_d=126.0, pad_shape="CIRCLE")],
        footprint="HOLE_M3",
        x=100.0,
        y=110.0,
    )
    # USB-C shell/retention leg sitting 2.0 mil from bottom edge -> ADVISORY (not error!)
    j_usb = _make_comp(
        "J1",
        [PcbPad("SH1", "s1", "GND", 12, 500.0, 12.0, width=20.0, height=20.0, hole_d=10.0, pad_shape="RECT")],
        footprint="USB-C-16P",
        x=500.0,
        y=12.0,
    )
    # Free via center at x = 19.0, via_d = 16.0 => radius 8.0 => edge gap = 11.0 mil (< 11.8 mil) -> HARD ERROR
    v_edge = PcbVia("v1", "SIG1", 19.0, 400.0, hole_d=8.0, via_d=16.0)
    # Legal interior via
    v_ok = PcbVia("v2", "SIG2", 200.0, 400.0, hole_d=8.0, via_d=16.0)

    pcb = _make_pcb(components={"H1": h1, "J1": j_usb}, vias=[v_edge, v_ok])
    rep = audit_native_clearance_parity(pcb, outline_min_mil=11.8, edge_connector_refs=["J1"])

    assert rep["ok"] is False
    assert rep["error_count"] == 2
    assert rep["warning_count"] == 1
    assert {e["kind"] for e in rep["outline_errors"]} == {"pad", "via"}
    assert any(e.get("ref") == "H1" and e["is_mounting_hole"] is True for e in rep["outline_errors"])
    assert any(e.get("id") == "v1" and math.isclose(e["gap_mil"], 11.0, abs_tol=1e-3) for e in rep["outline_errors"])
    assert len(rep["outline_advisories"]) == 1
    assert rep["outline_advisories"][0]["ref"] == "J1"
    assert rep["outline_advisories"][0]["is_shell_or_retention"] is True


def test_clearance_parity_rf_prohibit_overlap() -> None:
    rf_keepout = PcbRegion(
        region_id="reg_rf",
        layer_id=12,
        prohibit_types=["COPPER", "TRACK"],
        bbox=(400.0, 500.0, 700.0, 700.0),
        polygon=[(400.0, 500.0), (700.0, 500.0), (700.0, 700.0), (400.0, 700.0)],
        name="RF_ANT_KEEPOUT",
    )
    bad_track = PcbTrack("t_rf", "ANT_2G4_MAIN", 1, 350.0, 600.0, 550.0, 600.0, width=10.0)
    ok_track = PcbTrack("t_ok", "SPI_CLK", 1, 100.0, 200.0, 300.0, 200.0, width=6.0)
    pcb = _make_pcb(tracks=[bad_track, ok_track], regions=[rf_keepout])

    rep = audit_native_clearance_parity(pcb)
    assert rep["ok"] is False
    assert len(rep["prohibit_overlaps"]) == 1
    assert rep["prohibit_overlaps"][0]["net"] == "ANT_2G4_MAIN"
    assert rep["prohibit_overlaps"][0]["region_name"] == "RF_ANT_KEEPOUT"


def test_clearance_parity_foreign_track_to_via() -> None:
    # Via at (300, 300), via_d=16 (r=8), hole_d=8 (r=4).
    # Track on foreign net at y=314, width=6 (hw=3):
    #   track-to-via ring gap = 14 - 8 - 3 = 3.0 mil (< 4.0 mil -> ERROR)
    #   track-to-via drill gap = 14 - 4 - 3 = 7.0 mil (< 8.0 mil -> ERROR)
    via_a = PcbVia("va", "NET_A", 300.0, 300.0, hole_d=8.0, via_d=16.0)
    tr_b = PcbTrack("tb", "NET_B", 2, 200.0, 314.0, 400.0, 314.0, width=6.0)
    # Same-net track touching via center is NOT an error.
    tr_same = PcbTrack("ta", "NET_A", 1, 200.0, 300.0, 300.0, 300.0, width=6.0)
    pcb = _make_pcb(tracks=[tr_b, tr_same], vias=[via_a])

    rep = audit_native_clearance_parity(pcb, track_via_min_mil=4.0, hole_copper_min_mil=8.0)
    assert rep["ok"] is False
    assert len(rep["track_via_errors"]) == 1
    assert math.isclose(rep["track_via_errors"][0]["gap_mil"], 3.0, abs_tol=1e-3)
    assert len(rep["hole_copper_errors"]) == 1
    assert math.isclose(rep["hole_copper_errors"][0]["gap_mil"], 7.0, abs_tol=1e-3)


def test_measure_channel_capacity_no_fragment_summing() -> None:
    # Cut from (200, 200) to (300, 200) => length 100 mil.
    # Obstacle pad centered at (250, 200), width 20 => blocks [40, 60].
    # Two contiguous open spans: [0, 40] (40 mil) and [60, 100] (40 mil).
    # Total open = 80 mil, longest contiguous = 40 mil. Required = 50 mil => MUST BE BLOCKED!
    blocker_comp = _make_comp(
        "U9",
        [PcbPad("1", "p1", "GND", 1, 250.0, 200.0, width=20.0, height=40.0, pad_shape="RECT")],
    )
    # Foreign track crosses at x = 225 (width 6 => blocks [22, 28] inside left span).
    # Left span splits into [0, 22] (22) and [28, 40] (12), right stays [60, 100] (40).
    foreign_tr = PcbTrack("tf", "CLK", 1, 225.0, 100.0, 225.0, 300.0, width=6.0)
    # Own net track crossing at x = 280 MUST NOT reduce free_mil.
    own_tr = PcbTrack("to", "USB_DP", 1, 280.0, 100.0, 280.0, 300.0, width=6.0)

    pcb = _make_pcb(components={"U9": blocker_comp}, tracks=[foreign_tr, own_tr])
    channels = [
        {
            "name": "USB_PAIR",
            "layer_id": 1,
            "nets": ["USB_DP", "USB_DM"],
            "cuts": [[[200.0, 200.0], [300.0, 200.0]]],
            "widths_mil": [10.0, 10.0],
            "gaps_mil": [10.0],
            "edge_mil": 10.0,  # required = 10 + 10 + 10 + 20 = 50.0
            "reserve": None,
            "required": True,
        }
    ]
    res = measure_channel_capacity(pcb, channels)
    assert res["ok"] is False
    assert res["blocked_required"] == 1
    ch0 = res["results"][0]
    assert math.isclose(ch0["required_mil"], 50.0, abs_tol=1e-3)
    assert math.isclose(ch0["layout_mil"], 40.0, abs_tol=1e-3)
    assert math.isclose(ch0["free_mil"], 40.0, abs_tol=1e-3)
    assert ch0["bottleneck"]["layout_spans_mil"] == [40.0, 40.0]
    assert ch0["bottleneck"]["free_spans_mil"] == [40.0, 22.0, 12.0]
    assert any("U9.1" in obs for obs in ch0["bottleneck"]["layout_obstacles"])


def test_propose_near_fanout_avoids_backside_pad_and_preserves_channel() -> None:
    # Source SMD pad U1.1 on Top (layer 1) at (300, 300), round d=16.
    u1 = _make_comp(
        "U1",
        [PcbPad("1", "e1", "NET_SIG", 1, 300.0, 300.0, width=16.0, height=16.0, pad_shape="CIRCLE")],
    )
    # Huge backside pad on Bottom (layer 2) blocking East/North/South/SE/NE around (330, 300)!
    # A PTH via punches through Top AND Bottom, so it MUST avoid this backside pad.
    u_bot = _make_comp(
        "U2",
        [PcbPad("1", "e2", "GND", 2, 340.0, 300.0, width=60.0, height=120.0, pad_shape="RECT")],
        layer_id=2,
    )
    # Required channel along West side (x = 278, y in [280, 320]) needing 28 mil open width.
    # Putting a 16-mil via at West (around x=278, y=300) would split the 40-mil cut into 12+12 (<28)!
    channels = [
        {
            "name": "WEST_BUS",
            "layer_id": 1,
            "nets": ["OTHER_BUS"],
            "cuts": [[[278.0, 280.0], [278.0, 320.0]]],
            "widths_mil": [8.0, 8.0],
            "gaps_mil": [4.0],
            "edge_mil": 4.0,  # required = 28.0 mil
            "reserve": None,
            "required": True,
        }
    ]
    pcb = _make_pcb(components={"U1": u1, "U2": u_bot})
    cfg = {
        "ring_gap_mil": 6.0,
        "drill_gap_mil": 8.0,
        "hole_to_hole_mil": 10.0,
        "edge_mil": 11.8,
        "step_mil": 2.0,
        "search_mil": 60.0,
    }
    res = propose_near_fanout(
        pcb, "U1.1", width_mil=6.0, drill_mil=8.0, diam_mil=16.0, cfg=cfg, required_channels=channels, bends=True
    )
    assert res["ok"] is True
    assert res["found"] is True
    pv = res["proposed_via"]
    # Must NOT collide with backside pad U2.1
    assert pad_edge_distance_mil((pv["x"], pv["y"]), u_bot.pads[0]) - 8.0 >= 6.0 - 1e-3
    # Verify required channel WEST_BUS stays unblocked after adding proposed via & tracks!
    pcb_after = _make_pcb(
        components={"U1": u1, "U2": u_bot},
        tracks=[
            PcbTrack("t_new", "NET_SIG", t["layerId"], t["x1"], t["y1"], t["x2"], t["y2"], t["width"])
            for t in res["tracks"]
        ],
        vias=[PcbVia("v_new", "NET_SIG", pv["x"], pv["y"], hole_d=pv["hole_d"], via_d=pv["via_d"])],
    )
    ch_after = measure_channel_capacity(pcb_after, channels)
    assert ch_after["ok"] is True
    assert res["rejected_counts"]["pad_foreign"] > 0


def test_audit_fanout_gate_flags_closer_sample() -> None:
    u1 = _make_comp(
        "U1",
        [PcbPad("1", "e1", "SIG_X", 1, 400.0, 400.0, width=16.0, height=16.0, pad_shape="CIRCLE")],
    )
    # Existing escape via sits 60 mil away even though ~22 mil away is completely open!
    far_via = PcbVia("v_far", "SIG_X", 460.0, 400.0, hole_d=8.0, via_d=16.0)
    stub = PcbTrack("t1", "SIG_X", 1, 400.0, 400.0, 460.0, 400.0, width=6.0)
    route_bot = PcbTrack("t2", "SIG_X", 2, 460.0, 400.0, 560.0, 400.0, width=6.0)

    pcb = _make_pcb(components={"U1": u1}, tracks=[stub, route_bot], vias=[far_via])
    cfg = {
        "ring_gap_mil": 6.0,
        "drill_gap_mil": 8.0,
        "hole_to_hole_mil": 10.0,
        "edge_mil": 11.8,
        "step_mil": 2.0,
        "search_mil": 80.0,
        "closer_delta_mil": 2.0,
    }
    rep = audit_fanout_gate(pcb, cfg)
    assert rep["ok"] is False
    assert rep["checked_vias"] == 1
    assert len(rep["closer_samples"]) == 1
    cs = rep["closer_samples"][0]
    assert cs["via_id"] == "v_far"
    assert cs["pin_ref"] == "U1.1"
    assert cs["proposed_dist_mil"] < cs["current_dist_mil"] - 20.0
    assert math.isclose(cs["current_dist_mil"], 60.0, abs_tol=1e-3)


def test_propose_return_vias_shared_gnd_covers_two_signals() -> None:
    # Two nearby signal vias separated by 36 mil -> midpoint sits 18 mil (<= 26 mil) from BOTH!
    sv1 = PcbVia("sv1", "HS_TXP", 400.0, 400.0, hole_d=8.0, via_d=16.0)
    sv2 = PcbVia("sv2", "HS_TXN", 436.0, 400.0, hole_d=8.0, via_d=16.0)
    # Existing GND via far away (200 mil away)
    gv_far = PcbVia("gv0", "GND", 600.0, 400.0, hole_d=8.0, via_d=16.0)
    pcb = _make_pcb(vias=[sv1, sv2, gv_far])

    res = propose_return_vias(
        pcb,
        signal_nets=["HS_TXP", "HS_TXN"],
        ground_net="GND",
        diam_mil=16.0,
        drill_mil=8.0,
        gap_mil=6.3,
        max_dist_mil=26.0,
        search_radius_mil=63.0,
        step_mil=2.0,
    )
    assert res["ok"] is True
    assert res["uncovered_before"] == 2
    assert res["uncovered_after"] == 0
    assert len(res["proposed_vias"]) == 1
    pv = res["proposed_vias"][0]
    assert set(pv["covers"]) == {"sv1", "sv2"}
    assert pv["max_covered_dist_mil"] <= 26.0
    assert pv["min_clearance_mil"] >= 6.3 - 1e-3
    assert math.isclose(pv["x"], 418.0, abs_tol=2.0)
    # Must offset perpendicular from y=400 so ring clearance to both sv1/sv2 stays >= 6.3 mil (center dist >= 22.3).
    assert abs(pv["y"] - 400.0) >= 13.0
    assert math.hypot(pv["x"] - 400.0, pv["y"] - 400.0) >= 22.3 - 1e-3
    assert math.hypot(pv["x"] - 436.0, pv["y"] - 400.0) >= 22.3 - 1e-3


def test_clearance_parity_drill_to_pad_and_via_and_track_outline() -> None:
    u_pad = _make_comp(
        "U1",
        [PcbPad("1", "p1", "NET_A", 2, 300.0, 310.0, width=16.0, height=16.0, pad_shape="RECT")],
    )
    # Via at (300, 300), hole_d=8 (r=4) -> distance to pad bottom edge (y=302) is 2.0 mil.
    # Drill-to-pad clearance = 2.0 - 4.0 = -2.0 mil (< 8.0 mil -> ERROR).
    v1 = PcbVia("v1", "NET_B", 300.0, 300.0, hole_d=8.0, via_d=16.0)
    # Second foreign via at (318, 300), via_d=16 (r=8) -> drill-to-via = 18 - 4 - 8 = 6.0 (< 8.0 -> ERROR).
    v2 = PcbVia("v2", "NET_C", 318.0, 300.0, hole_d=8.0, via_d=16.0)
    # Track running 8.0 mil from bottom outline (y=11.0, w=6.0 => gap = 8.0 < 11.8 -> ERROR).
    tr_edge = PcbTrack("te", "SIG", 1, 100.0, 11.0, 200.0, 11.0, width=6.0)
    # USB-C active electrical pin overhanging outside board edge (y=-2.0) -> HARD ERROR.
    j_usb = _make_comp(
        "J2",
        [PcbPad("A6", "a6", "USB_DP", 1, 600.0, -2.0, width=12.0, height=20.0, pad_shape="RECT")],
        footprint="USB-C-16P",
    )

    pcb = _make_pcb(components={"U1": u_pad, "J2": j_usb}, tracks=[tr_edge], vias=[v1, v2])
    rep = audit_native_clearance_parity(pcb, outline_min_mil=11.8, track_via_min_mil=4.0, hole_copper_min_mil=8.0)
    assert rep["ok"] is False
    hc_kinds = {e["kind"] for e in rep["hole_copper_errors"]}
    assert "via_drill_to_pad" in hc_kinds
    assert "via_drill_to_via" in hc_kinds
    assert any(e["kind"] == "track" for e in rep["outline_errors"])
    assert any(e.get("reason") == "edge_connector_electrical_overhang" for e in rep["outline_errors"])


def test_measure_channel_capacity_with_reserve_and_prohibit() -> None:
    prohibit = PcbRegion(
        region_id="rk",
        layer_id=1,
        prohibit_types=["TRACK"],
        bbox=(200.0, 190.0, 230.0, 210.0),
        polygon=[(200.0, 190.0), (230.0, 190.0), (230.0, 210.0), (200.0, 210.0)],
        name="KEEP_LEFT",
    )
    pcb = _make_pcb(regions=[prohibit])
    # Cut length 100 from (200, 200) to (300, 200).
    # Prohibit blocks [0, 30], reserve blocks [70, 100] -> open span is [30, 70] = 40 mil.
    res = measure_channel_capacity(
        pcb,
        [
            {
                "name": "CH_RES",
                "layer_id": 1,
                "nets": ["SIG"],
                "cuts": [[[200.0, 200.0], [300.0, 200.0]]],
                "widths_mil": [10.0],
                "gaps_mil": [0.0],
                "edge_mil": 15.0,  # required = 40.0
                "reserve": [[(270.0, 190.0), (300.0, 190.0), (300.0, 210.0), (270.0, 210.0)]],
                "required": True,
            }
        ],
    )
    assert res["ok"] is True
    assert math.isclose(res["results"][0]["layout_mil"], 40.0, abs_tol=1e-3)


def test_audit_fanout_gate_pad_contact_and_edge_violation() -> None:
    u1 = _make_comp(
        "U1",
        [PcbPad("1", "e1", "NET_A", 1, 15.0, 200.0, width=16.0, height=16.0, pad_shape="CIRCLE")],
    )
    # Via overlaps own SMD pad AND violates board edge (x=18, r=8 => edge gap 10 < 11.8).
    bad_via = PcbVia("v_bad", "NET_A", 18.0, 200.0, hole_d=8.0, via_d=16.0)
    t_bot = PcbTrack("tb", "NET_A", 2, 18.0, 200.0, 120.0, 200.0, width=6.0)
    t_top = PcbTrack("tt", "NET_A", 1, 15.0, 200.0, 18.0, 200.0, width=6.0)
    pcb = _make_pcb(components={"U1": u1}, tracks=[t_top, t_bot], vias=[bad_via])

    rep = audit_fanout_gate(pcb, {"edge_mil": 11.8, "ring_gap_mil": 6.0, "drill_gap_mil": 8.0, "search_mil": 60.0})
    assert rep["ok"] is False
    assert len(rep["edge_violations"]) == 1
    assert len(rep["pad_contacts"]) == 1


def test_propose_return_vias_reports_still_uncovered_when_blocked() -> None:
    sv = PcbVia("sv_blk", "HS_CLK", 500.0, 500.0, hole_d=8.0, via_d=16.0)
    # Large VIA prohibit region around sv covering radius > 26 mil.
    ko = PcbRegion(
        region_id="r_ko",
        layer_id=12,
        prohibit_types=["VIA"],
        bbox=(465.0, 465.0, 535.0, 535.0),
        polygon=[(465.0, 465.0), (535.0, 465.0), (535.0, 535.0), (465.0, 535.0)],
        name="NO_VIA_ZONE",
    )
    pcb = _make_pcb(vias=[sv], regions=[ko])
    res = propose_return_vias(
        pcb,
        signal_nets=["HS_CLK"],
        ground_net="GND",
        max_dist_mil=26.0,
        search_radius_mil=63.0,
        step_mil=4.0,
    )
    assert res["ok"] is False
    assert res["uncovered_before"] == 1
    assert res["uncovered_after"] == 1
    assert res["still_uncovered"][0]["via_id"] == "sv_blk"
    assert res["still_uncovered"][0]["nearest_legal_dist_mil"] is not None
    assert res["still_uncovered"][0]["nearest_legal_dist_mil"] > 26.0
