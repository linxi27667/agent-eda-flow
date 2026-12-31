"""Comprehensive tests for Wave 7.8 Module 1 (`hs_diff_geometry.py`)."""

from __future__ import annotations

import ast
import math
from pathlib import Path

import pytest

from agent_eda_flow import hs_diff_geometry as hdg
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbTrack, PcbVia


def _make_pcb(
    *,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
    components: dict[str, PcbComponent] | None = None,
    footprint_vias: list[PcbVia] | None = None,
) -> ParsedPcb:
    return ParsedPcb(
        title="test",
        uuid="u-test",
        board_bbox=(0.0, 0.0, 1000.0, 1000.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers={1: {"name": "TopLayer"}, 2: {"name": "BottomLayer"}, 15: {"name": "Inner1"}},
        nets={t.net for t in (tracks or []) if t.net},
        components=components or {},
        tracks=tracks or [],
        vias=vias or [],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
        footprint_vias=footprint_vias or [],
    )


def _tracks_from_polyline(
    net: str,
    layer_id: int,
    pts: list[list[float]] | list[tuple[float, float]],
    width: float = 5.0,
    prefix: str = "t",
) -> list[PcbTrack]:
    out: list[PcbTrack] = []
    for i in range(len(pts) - 1):
        out.append(
            PcbTrack(
                track_id=f"{prefix}_{i}",
                net=net,
                layer_id=layer_id,
                x1=float(pts[i][0]),
                y1=float(pts[i][1]),
                x2=float(pts[i + 1][0]),
                y2=float(pts[i + 1][1]),
                width=width,
            )
        )
    return out


# ---------------------------------------------------------------------------
# 0. Clean-Room AST Check & Unit Helpers
# ---------------------------------------------------------------------------


def test_no_black_box_router_imports_or_names() -> None:
    src_path = Path(hdg.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden_imports = {"heapq", "astar", "dijkstra", "bfs", "lee_router", "networkx"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0].lower()
                assert root not in forbidden_imports, f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0].lower()
            assert root not in forbidden_imports, f"Forbidden import-from: {node.module}"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            low = node.name.lower()
            for tok in ("dijkstra", "astar", "a_star", "maze", "bfs", "lee_"):
                assert tok not in low, f"Forbidden router helper name: {node.name}"


def test_unit_helpers() -> None:
    assert math.isclose(hdg.MIL_PER_MM, 1.0 / 0.0254, rel_tol=1e-12)
    assert math.isclose(hdg.mm_to_mil(25.4), 1000.0, rel_tol=1e-9)
    assert math.isclose(hdg.mil_to_mm(1000.0), 25.4, rel_tol=1e-9)
    assert math.isclose(hdg.mil_to_mm(hdg.mm_to_mil(3.75)), 3.75, rel_tol=1e-12)


# ---------------------------------------------------------------------------
# 1. make_rounded45_spine & make_rounded45_pair
# ---------------------------------------------------------------------------


def test_make_rounded45_spine_basic_and_exact_arc_length() -> None:
    spine = [(0.0, 0.0), (100.0, 0.0), (150.0, 50.0), (250.0, 50.0)]
    res = hdg.make_rounded45_spine(spine, width_mil=5.0, radius_mil=20.0)
    assert res["arc_count"] == 2
    arcs = [leg for leg in res["legs"] if leg["kind"] == "arc"]
    assert len(arcs) == 2
    assert math.isclose(arcs[0]["sweep_deg"], 45.0, abs_tol=1e-3)
    assert math.isclose(arcs[1]["sweep_deg"], -45.0, abs_tol=1e-3)
    assert math.isclose(arcs[0]["length_mil"], 20.0 * math.pi / 4.0, abs_tol=1e-3)
    assert res["diagonal_total_mil"] > 0.0
    assert len(res["polyline"]) >= 6


def test_make_rounded45_spine_inside_radius_collapse_guard() -> None:
    spine = [(0.0, 0.0), (100.0, 0.0), (150.0, 50.0)]
    # offset=5.5, width=5.0 -> require radius > 5.5 + 2.5 + 1e-4 = 8.0001
    with pytest.raises(ValueError, match="inside-radius collapse guard"):
        hdg.make_rounded45_spine(spine, width_mil=5.0, radius_mil=8.0, offset_mil=5.5)
    with pytest.raises(ValueError, match="inside-radius collapse guard"):
        hdg.make_rounded45_spine(spine, width_mil=5.0, radius_mil=7.5, offset_mil=-5.5)
    ok = hdg.make_rounded45_spine(spine, width_mil=5.0, radius_mil=8.5, offset_mil=5.5)
    assert ok["arc_count"] == 1


def test_make_rounded45_spine_rejects_bad_geometry() -> None:
    with pytest.raises(ValueError, match="octilinear"):
        hdg.make_rounded45_spine([(0.0, 0.0), (100.0, 30.0)], width_mil=5.0, radius_mil=10.0)
    with pytest.raises(ValueError, match="reverses 180"):
        hdg.make_rounded45_spine([(0.0, 0.0), (50.0, 0.0), (10.0, 0.0)], width_mil=5.0, radius_mil=10.0)
    with pytest.raises(ValueError, match="simple"):
        hdg.make_rounded45_spine(
            [(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (50.0, 50.0), (50.0, -20.0)],
            width_mil=5.0,
            radius_mil=10.0,
        )
    with pytest.raises(ValueError, match="leaves only"):
        hdg.make_rounded45_spine(
            [(0.0, 0.0), (10.0, 0.0), (10.0, 100.0)],
            width_mil=5.0,
            radius_mil=15.0,
        )
    with pytest.raises(ValueError, match="diagonal_total_mil"):
        hdg.make_rounded45_spine(
            [(0.0, 0.0), (100.0, 100.0)],
            width_mil=5.0,
            radius_mil=10.0,
            max_diagonal_mil=50.0,
        )


def test_make_rounded45_pair_shared_arc_centers_and_symmetric_skew() -> None:
    # Symmetric S-bend (+45° then -45°): exact 0 skew and identical arc centers at both bends.
    spine = [(0.0, 0.0), (80.0, 0.0), (140.0, 60.0), (220.0, 60.0)]
    pair = hdg.make_rounded45_pair(
        spine,
        width_mil=5.0,
        gap_mil=6.0,
        radius_mil=25.0,
        layer_id=1,
        pos_net="USB_DP",
        neg_net="USB_DN",
    )
    assert math.isclose(pair["pitch_mil"], 11.0, abs_tol=1e-4)
    assert math.isclose(pair["pair_skew_mil"], 0.0, abs_tol=1e-3)
    pos_arcs = [leg for leg in pair["pos"]["legs"] if leg["kind"] == "arc"]
    neg_arcs = [leg for leg in pair["neg"]["legs"] if leg["kind"] == "arc"]
    assert len(pos_arcs) == len(neg_arcs) == 2
    for pa, na in zip(pos_arcs, neg_arcs, strict=True):
        assert math.hypot(pa["arc_center"][0] - na["arc_center"][0], pa["arc_center"][1] - na["arc_center"][1]) < 1e-4
        assert math.isclose(abs(pa["radius_mil"] - na["radius_mil"]), 11.0, abs_tol=1e-4)
    assert len(pair["tracks"]) == 2
    assert {t["net"] for t in pair["tracks"]} == {"USB_DP", "USB_DN"}
    assert all("points_mil" in t and "width_mil" in t and t["layer_id"] == 1 for t in pair["tracks"])


def test_make_rounded45_pair_unbalanced_bend_skew_and_collapse_guard() -> None:
    spine = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0)]
    pair = hdg.make_rounded45_pair(spine, width_mil=5.0, gap_mil=6.0, radius_mil=25.0)
    # Single 90° left turn -> outer leg is longer by pitch * (pi/2).
    expected_skew = 11.0 * (math.pi / 2.0)
    assert math.isclose(pair["pair_skew_mil"], expected_skew, abs_tol=1e-2)
    with pytest.raises(ValueError, match="inside-radius collapse guard"):
        hdg.make_rounded45_pair(spine, width_mil=5.0, gap_mil=6.0, radius_mil=8.0)


# ---------------------------------------------------------------------------
# 2. fit_round_tune
# ---------------------------------------------------------------------------


def test_fit_round_tune_rejects_flat_top_pitch_mismatch() -> None:
    with pytest.raises(ValueError, match="pitch_mil == 2.0 \\* radius_mil"):
        hdg.fit_round_tune(
            [{"width_mil": 5.0, "span_mil": 200.0}],
            target_extra_mil=30.0,
            pitches_mil=[24.0],
            radii_mil=[10.0],
        )
    with pytest.raises(ValueError, match="pitch_mil == 2.0 \\* radius_mil"):
        hdg.fit_round_tune(
            [{"width_mil": 5.0, "span_mil": 200.0, "pitch_mil": 30.0, "radius_mil": 10.0}],
            target_extra_mil=30.0,
        )
    with pytest.raises(ValueError, match="flat-top meander forbidden"):
        hdg.fit_round_tune(
            [{"width_mil": 5.0, "span_mil": 200.0, "flat_top_mil": 5.0}],
            target_extra_mil=30.0,
        )
    with pytest.raises(ValueError, match="pitch_mil == 2.0 \\* radius_mil"):
        hdg.fit_round_tune([], pitches_mil=[26.0], radii_mil=[10.0])


def test_fit_round_tune_tall_and_shallow_sorting() -> None:
    # Tall meander (extra=60 mil > knee for R=10 -> 22.83 mil with N=1)
    cands = hdg.fit_round_tune(
        [{"name": "D0", "width_mil": 5.0, "span_mil": 200.0}],
        target_extra_mil=60.0,
        pitches_mil=[20.0, 24.0],
        radii_mil=[10.0, 12.0],
        min_leg_gap_mil=12.0,
        max_amplitude_mil=50.0,
        max_units=4,
    )
    assert cands
    assert all(c["flat_top_mil"] == 0.0 for c in cands)
    assert all(math.isclose(c["pitch_mil"], 2.0 * c["radius_mil"], abs_tol=1e-6) for c in cands)
    best = cands[0]
    assert math.isclose(best["added_mil"], 60.0, abs_tol=0.05)
    assert cands == sorted(cands, key=lambda c: (round(c["abs_error_mil"], 6), round(c["compactness"], 6), c["units"], c["radius_mil"], c["item_index"]))

    # Shallow meander (extra=5 mil < knee)
    shallow = hdg.fit_round_tune(
        [{"name": "D1", "width_mil": 5.0, "span_mil": 200.0}],
        target_extra_mil=5.0,
        radii_mil=[10.0],
        min_leg_gap_mil=12.0,
        max_amplitude_mil=50.0,
        max_units=2,
    )
    assert shallow
    assert shallow[0]["style"] == "round_shallow"
    assert math.isclose(shallow[0]["added_mil"], 5.0, abs_tol=0.05)


# ---------------------------------------------------------------------------
# 3. plan_bus_tune
# ---------------------------------------------------------------------------


def test_plan_bus_tune_avoids_passive_neighbor_and_supports_axes() -> None:
    # Passive neighbor sits at +20 mil above active lane D0 -> D0 must bulge toward -Y (-1)!
    res = hdg.plan_bus_tune(
        {
            "origin_mil": [0.0, 0.0],
            "axis": "+X",
            "layer_id": 1,
            "span_mil": 200.0,
            "clearance_mil": 5.0,
            "min_leg_gap_mil": 12.0,
            "max_amplitude_mil": 50.0,
            "max_offset_mil": 100.0,
            "offset_step_mil": 5.0,
            "guard_mil": 10.0,
            "max_units": 6,
            "lanes": [
                {"name": "D0", "net": "D0", "width_mil": 5.0, "offset_mil": 0.0, "extra_mil": 40.0},
                {"name": "CLK", "net": "CLK", "width_mil": 5.0, "offset_mil": 20.0, "extra_mil": 0.0},
            ],
        }
    )
    assert res["ok"] is True
    assert res["conflicts"] == []
    d0 = next(ln for ln in res["lanes"] if ln["name"] == "D0")
    clk = next(ln for ln in res["lanes"] if ln["name"] == "CLK")
    assert d0["status"] == "ok"
    assert clk["status"] == "passive"
    assert d0["side"] == -1
    assert math.isclose(d0["added_mil"], 40.0, abs_tol=0.5)
    assert all(p[1] < 10.0 for p in d0["spine"])

    # Also confirm +Y axis and differential pair support.
    res_y = hdg.plan_bus_tune(
        {
            "origin_mil": [10.0, 20.0],
            "axis": "+Y",
            "layer_id": 1,
            "span_mil": 240.0,
            "clearance_mil": 4.0,
            "min_leg_gap_mil": 12.0,
            "max_amplitude_mil": 50.0,
            "max_offset_mil": 100.0,
            "offset_step_mil": 5.0,
            "guard_mil": 10.0,
            "max_units": 6,
            "lanes": [
                {
                    "name": "USB",
                    "pos_net": "USB_P",
                    "neg_net": "USB_N",
                    "width_mil": 5.0,
                    "gap_mil": 6.0,
                    "offset_mil": 0.0,
                    "extra_mil": 35.0,
                },
                {"name": "REF", "net": "REF", "width_mil": 5.0, "offset_mil": -25.0, "extra_mil": 0.0},
            ],
        }
    )
    assert res_y["ok"] is True
    usb = next(ln for ln in res_y["lanes"] if ln["name"] == "USB")
    assert len(usb["tracks"]) == 2
    assert {t["net"] for t in usb["tracks"]} == {"USB_P", "USB_N"}
    assert math.isclose(usb["added_mil"], 35.0, abs_tol=0.5)


def test_plan_bus_tune_reports_conflict_when_boxed_in() -> None:
    res = hdg.plan_bus_tune(
        {
            "origin_mil": [0.0, 0.0],
            "axis": "+X",
            "layer_id": 1,
            "span_mil": 150.0,
            "clearance_mil": 6.0,
            "min_leg_gap_mil": 12.0,
            "max_amplitude_mil": 40.0,
            "max_offset_mil": 50.0,
            "offset_step_mil": 5.0,
            "guard_mil": 10.0,
            "max_units": 4,
            "lanes": [
                {"name": "UPPER", "net": "UPPER", "width_mil": 5.0, "offset_mil": 14.0, "extra_mil": 0.0},
                {"name": "ACT", "net": "ACT", "width_mil": 5.0, "offset_mil": 0.0, "extra_mil": 40.0},
                {"name": "LOWER", "net": "LOWER", "width_mil": 5.0, "offset_mil": -14.0, "extra_mil": 0.0},
            ],
        }
    )
    assert res["ok"] is False
    assert any(c["lane"] == "ACT" for c in res["conflicts"])


# ---------------------------------------------------------------------------
# 4. audit_round_tune
# ---------------------------------------------------------------------------


def test_audit_round_tune_passes_true_round_and_catches_flat_top() -> None:
    # True round-crest meander from fit_round_tune -> must pass clean.
    cand = hdg.fit_round_tune(
        [{"name": "CLEAN", "width_mil": 5.0, "span_mil": 200.0}],
        target_extra_mil=60.0,
        radii_mil=[10.0],
        max_units=2,
    )[0]
    poly = [[0.0, 0.0]] + [[p[0] + 20.0, p[1]] for p in cand["polyline"]] + [[220.0, 0.0]]
    clean_pcb = _make_pcb(tracks=_tracks_from_polyline("CLEAN", 1, poly, width=5.0))
    res_clean = hdg.audit_round_tune(clean_pcb)
    assert res_clean["ok"] is True
    assert res_clean["flat_top_count"] == 0

    # Flat-top rounded meander: right shoulder (-90°), vertical up, 90° CW arc, 20-mil FLAT TOP,
    # 90° CW arc, vertical down, right shoulder (-90°).
    def _arc(cx: float, cy: float, r: float, a0_deg: float, sweep_deg: float, steps: int = 10) -> list[tuple[float, float]]:
        out = []
        for k in range(steps + 1):
            a = math.radians(a0_deg + sweep_deg * (k / steps))
            out.append((cx + r * math.cos(a), cy + r * math.sin(a)))
        return out

    flat_pts = (
        [(0.0, 0.0)]
        + _arc(20.0, 10.0, 10.0, -90.0, 90.0)
        + _arc(40.0, 40.0, 10.0, 180.0, -90.0)
        + _arc(60.0, 40.0, 10.0, 90.0, -90.0)  # 20 mil flat top from x=40..60 at y=50
        + _arc(80.0, 10.0, 10.0, 180.0, 90.0)
        + [(100.0, 0.0)]
    )
    bad_pcb = _make_pcb(tracks=_tracks_from_polyline("BAD", 1, flat_pts, width=5.0))
    res_bad = hdg.audit_round_tune(bad_pcb)
    assert res_bad["ok"] is False
    assert res_bad["flat_top_count"] >= 1
    assert res_bad["findings"][0]["kind"] == "rounded_flat_top"
    assert math.isclose(res_bad["findings"][0]["flat_length_mil"], 20.0, abs_tol=0.5)

    # Also verify plain S-bend (no consecutive same-sign turns) passes clean.
    s_bend = hdg.make_rounded45_spine([(0.0, 0.0), (80.0, 0.0), (140.0, 60.0), (220.0, 60.0)], width_mil=5.0, radius_mil=20.0)
    sb_pcb = _make_pcb(tracks=_tracks_from_polyline("SB", 1, s_bend["polyline"], width=5.0, prefix="sb"))
    assert hdg.audit_round_tune(sb_pcb)["ok"] is True

    # Also detect 45°-chamfered trapezoid flat-top meander.
    trap_pts = [(0.0, 0.0), (20.0, 0.0), (40.0, 20.0), (65.0, 20.0), (85.0, 0.0), (110.0, 0.0)]
    trap_pcb = _make_pcb(tracks=_tracks_from_polyline("TRAP", 1, trap_pts, width=5.0))
    res_trap = hdg.audit_round_tune(trap_pcb)
    assert res_trap["ok"] is False
    assert res_trap["findings"][0]["kind"] == "trapezoid_flat_top"


# ---------------------------------------------------------------------------
# 5. sample_pair_windows
# ---------------------------------------------------------------------------


def test_sample_pair_windows_catches_local_decoupling_at_zero_skew() -> None:
    # P bumps up by 20 mil at x=80..120; N bumps down by 20 mil at x=220..260 -> total skew == 0!
    p_pts = [(0.0, 11.0), (80.0, 11.0), (100.0, 31.0), (120.0, 31.0), (140.0, 11.0), (340.0, 11.0)]
    n_pts = [(0.0, 0.0), (200.0, 0.0), (220.0, -20.0), (240.0, -20.0), (260.0, 0.0), (340.0, 0.0)]
    pcb = _make_pcb(
        tracks=_tracks_from_polyline("P", 1, p_pts, width=5.0, prefix="p")
        + _tracks_from_polyline("N", 1, n_pts, width=5.0, prefix="n")
    )
    res = hdg.sample_pair_windows(
        pcb,
        [{"name": "DP", "pos_net": "P", "neg_net": "N", "src_pad": None, "dst_pad": None, "edge_gap_mil": [5.0, 7.0]}],
        step_mil=2.0,
    )
    assert res["ok"] is False
    assert res["decoupled_window_count"] >= 2
    assert math.isclose(res["details"][0]["skew_mil"], 0.0, abs_tol=1e-3)
    dirs = {w["direction"] for w in res["details"][0]["decoupled_windows"]}
    assert dirs == {"pos_to_neg", "neg_to_pos"}
    assert math.isclose(res["details"][0]["layer_stats"]["1"]["median_edge_gap_mil"], 6.0, abs_tol=0.5)


def test_sample_pair_windows_via_stagger_vs_station_delta() -> None:
    u1 = PcbComponent(
        comp_id="c1",
        designator="U1",
        layer_id=1,
        x=0.0,
        y=5.5,
        angle=0.0,
        pads=[
            PcbPad(num="1", elem_id="p1", net="P", layer_id=1, x=0.0, y=11.0, width=10.0, height=10.0),
            PcbPad(num="2", elem_id="p2", net="N", layer_id=1, x=0.0, y=0.0, width=10.0, height=10.0),
        ],
    )
    # Case A: Side-by-side transition vias at x=200 (stagger=0!), BUT P detoured +30 mil before via!
    p_tracks = _tracks_from_polyline(
        "P", 1, [(0.0, 11.0), (80.0, 11.0), (80.0, 26.0), (120.0, 26.0), (120.0, 11.0), (200.0, 11.0)], width=5.0, prefix="p1"
    ) + _tracks_from_polyline("P", 2, [(200.0, 11.0), (300.0, 11.0)], width=5.0, prefix="p2")
    n_tracks = _tracks_from_polyline("N", 1, [(0.0, 0.0), (200.0, 0.0)], width=5.0, prefix="n1") + _tracks_from_polyline(
        "N", 2, [(200.0, 0.0), (300.0, 0.0)], width=5.0, prefix="n2"
    )
    vias = [
        PcbVia(via_id="vp", net="P", x=200.0, y=11.0, hole_d=10.0, via_d=18.0),
        PcbVia(via_id="vn", net="N", x=200.0, y=0.0, hole_d=10.0, via_d=18.0),
    ]
    pcb_a = _make_pcb(tracks=p_tracks + n_tracks, vias=vias, components={"U1": u1})
    res_a = hdg.sample_pair_windows(
        pcb_a,
        [{"name": "DP", "pos_net": "P", "neg_net": "N", "src_pad": "U1.1", "dst_pad": None, "edge_gap_mil": None}],
        step_mil=2.0,
        max_stagger_mil=15.0,
        max_station_delta_mil=15.0,
    )
    vc = res_a["details"][0]["via_checks"][0]
    assert math.isclose(vc["via_stagger_mil"], 0.0, abs_tol=1e-3)
    assert math.isclose(vc["station_delta_mil"], 30.0, abs_tol=1e-3)
    assert res_a["via_stagger_violations"] == 0
    assert res_a["station_delta_violations"] == 1

    # Case B: Tangentially staggered transition vias (P at x=200, N at x=225 -> stagger=25 > 15).
    pcb_b = _make_pcb(
        tracks=_tracks_from_polyline("P", 1, [(0.0, 11.0), (200.0, 11.0)], width=5.0, prefix="pb1")
        + _tracks_from_polyline("P", 2, [(200.0, 11.0), (300.0, 11.0)], width=5.0, prefix="pb2")
        + _tracks_from_polyline("N", 1, [(0.0, 0.0), (225.0, 0.0)], width=5.0, prefix="nb1")
        + _tracks_from_polyline("N", 2, [(225.0, 0.0), (300.0, 0.0)], width=5.0, prefix="nb2"),
        vias=[
            PcbVia(via_id="vp", net="P", x=200.0, y=11.0, hole_d=10.0, via_d=18.0),
            PcbVia(via_id="vn", net="N", x=225.0, y=0.0, hole_d=10.0, via_d=18.0),
        ],
        components={"U1": u1},
    )
    res_b = hdg.sample_pair_windows(
        pcb_b,
        [{"name": "DP", "pos_net": "P", "neg_net": "N", "src_pad": "U1.1", "dst_pad": None, "edge_gap_mil": [5.0, 7.0]}],
        step_mil=2.0,
        max_stagger_mil=15.0,
        max_station_delta_mil=15.0,
    )
    assert math.isclose(res_b["details"][0]["via_checks"][0]["via_stagger_mil"], 25.0, abs_tol=1e-3)
    assert res_b["via_stagger_violations"] == 1
    assert res_b["station_delta_violations"] == 1


# ---------------------------------------------------------------------------
# 6. audit_same_layer_and_typec
# ---------------------------------------------------------------------------


def test_audit_same_layer_and_typec_bridges_and_mismatches() -> None:
    j1 = PcbComponent(
        comp_id="j1",
        designator="J1",
        layer_id=1,
        x=0.0,
        y=0.0,
        angle=0.0,
        pads=[
            PcbPad(num="A6", elem_id="a6", net="USB_DP", layer_id=1, x=0.0, y=0.0, width=10.0, height=20.0),
            PcbPad(num="B6", elem_id="b6", net="USB_DP", layer_id=1, x=0.0, y=40.0, width=10.0, height=20.0),
            PcbPad(num="A7", elem_id="a7", net="USB_DN", layer_id=1, x=20.0, y=0.0, width=10.0, height=20.0),
            PcbPad(num="B7", elem_id="b7", net="USB_DN", layer_id=1, x=20.0, y=40.0, width=10.0, height=20.0),
        ],
    )
    u2 = PcbComponent(
        comp_id="u2",
        designator="U2",
        layer_id=1,
        x=300.0,
        y=20.0,
        angle=0.0,
        pads=[
            PcbPad(num="1", elem_id="u1", net="USB_DP", layer_id=1, x=300.0, y=0.0, width=10.0, height=10.0),
            PcbPad(num="2", elem_id="u2", net="USB_DN", layer_id=1, x=300.0, y=40.0, width=10.0, height=10.0),
        ],
    )
    # Clean short Type-C bridge on L1 + matched L1 routing -> ok=True.
    clean_tracks = (
        _tracks_from_polyline("USB_DP", 1, [(0.0, 0.0), (0.0, 40.0), (300.0, 0.0)], width=5.0, prefix="dp")
        + _tracks_from_polyline("USB_DN", 1, [(20.0, 0.0), (20.0, 40.0), (300.0, 40.0)], width=5.0, prefix="dn")
    )
    pcb_ok = _make_pcb(tracks=clean_tracks, components={"J1": j1, "U2": u2})
    res_ok = hdg.audit_same_layer_and_typec(
        pcb_ok,
        [{"name": "USB", "pos_net": "USB_DP", "neg_net": "USB_DN"}],
        typec_max_bridge_mil=120.0,
        typec_max_offlayer_mil=60.0,
    )
    assert res_ok["ok"] is True

    # Clean L1 bridge transitioning to L2 for the main route to U2 -> zero Type-C off-layer false positives.
    u2_l2 = PcbComponent(
        comp_id="u2",
        designator="U2",
        layer_id=2,
        x=300.0,
        y=20.0,
        angle=0.0,
        pads=[
            PcbPad(num="1", elem_id="u1", net="USB_DP", layer_id=2, x=300.0, y=0.0, width=10.0, height=10.0),
            PcbPad(num="2", elem_id="u2", net="USB_DN", layer_id=2, x=300.0, y=40.0, width=10.0, height=10.0),
        ],
    )
    l2_route_pcb = _make_pcb(
        tracks=(
            _tracks_from_polyline("USB_DP", 1, [(0.0, 0.0), (0.0, 40.0), (50.0, 40.0)], width=5.0, prefix="r_dp1")
            + _tracks_from_polyline("USB_DP", 2, [(50.0, 40.0), (300.0, 0.0)], width=5.0, prefix="r_dp2")
            + _tracks_from_polyline("USB_DN", 1, [(20.0, 0.0), (20.0, 40.0), (50.0, 40.0)], width=5.0, prefix="r_dn1")
            + _tracks_from_polyline("USB_DN", 2, [(50.0, 40.0), (300.0, 40.0)], width=5.0, prefix="r_dn2")
        ),
        vias=[
            PcbVia(via_id="vp", net="USB_DP", x=50.0, y=40.0, hole_d=10.0, via_d=18.0),
            PcbVia(via_id="vn", net="USB_DN", x=50.0, y=40.0, hole_d=10.0, via_d=18.0),
        ],
        components={"J1": j1, "U2": u2_l2},
    )
    res_l2 = hdg.audit_same_layer_and_typec(
        l2_route_pcb,
        [{"name": "USB", "pos_net": "USB_DP", "neg_net": "USB_DN"}],
        typec_max_bridge_mil=120.0,
        typec_max_offlayer_mil=60.0,
    )
    assert res_l2["ok"] is True

    # Bad PCB: A6/B6 bridges 140 mil on L2 off-layer + USB_DN stays only on L1 (layer mismatch + unsync!).
    bad_tracks = (
        _tracks_from_polyline("USB_DP", 2, [(0.0, 0.0), (70.0, 0.0), (70.0, 40.0), (0.0, 40.0)], width=5.0, prefix="bdp2")
        + _tracks_from_polyline("USB_DP", 1, [(0.0, 40.0), (300.0, 0.0)], width=5.0, prefix="bdp1")
        + _tracks_from_polyline("USB_DN", 1, [(20.0, 0.0), (20.0, 40.0), (300.0, 40.0)], width=5.0, prefix="bdn1")
    )
    bad_vias = [
        PcbVia(via_id="v1", net="USB_DP", x=0.0, y=0.0, hole_d=10.0, via_d=18.0),
        PcbVia(via_id="v2", net="USB_DP", x=0.0, y=40.0, hole_d=10.0, via_d=18.0),
    ]
    pcb_bad = _make_pcb(tracks=bad_tracks, vias=bad_vias, components={"J1": j1, "U2": u2})
    res_bad = hdg.audit_same_layer_and_typec(
        pcb_bad,
        [{"name": "USB", "pos_net": "USB_DP", "neg_net": "USB_DN"}],
        typec_max_bridge_mil=120.0,
        typec_max_offlayer_mil=60.0,
    )
    assert res_bad["ok"] is False
    assert res_bad["layer_mismatch_count"] >= 1
    assert res_bad["unsync_transition_count"] >= 1
    kinds = {iss["kind"] for iss in res_bad["typec_issues"]}
    assert "typec_bridge_too_long" in kinds
    assert "typec_offlayer_stub" in kinds


# ---------------------------------------------------------------------------
# 7. audit_acute_tangent_angles
# ---------------------------------------------------------------------------


def test_audit_acute_tangent_angles_detects_acid_traps() -> None:
    # Clean 90° and 135° corners -> ok.
    ok_pcb = _make_pcb(
        tracks=_tracks_from_polyline("OK", 1, [(0.0, 0.0), (50.0, 0.0), (50.0, 50.0), (80.0, 80.0)], width=5.0)
    )
    assert hdg.audit_acute_tangent_angles(ok_pcb, min_angle_deg=90.0)["ok"] is True

    # Acute 45° vertex, acute 60° pad dual-outlet, acute 45° via dual-outlet.
    u_pad = PcbComponent(
        comp_id="u",
        designator="U1",
        layer_id=1,
        x=200.0,
        y=0.0,
        angle=0.0,
        pads=[PcbPad(num="1", elem_id="p1", net="SIG_P", layer_id=1, x=200.0, y=0.0, width=16.0, height=16.0)],
    )
    bad_tracks = (
        # Track vertex 45° hairpin
        _tracks_from_polyline("SIG_V", 1, [(0.0, 0.0), (50.0, 0.0), (20.0, 30.0)], width=5.0, prefix="sv")
        # Pad dual-outlet at 45°
        + [
            PcbTrack("sp1", "SIG_P", 1, 200.0, 0.0, 240.0, 0.0, 5.0),
            PcbTrack("sp2", "SIG_P", 1, 200.0, 0.0, 220.0, 34.641, 5.0),
        ]
        # Via dual-outlet at 45°
        + [
            PcbTrack("sv1", "SIG_VIA", 1, 300.0, 0.0, 340.0, 0.0, 5.0),
            PcbTrack("sv2", "SIG_VIA", 1, 300.0, 0.0, 330.0, 30.0, 5.0),
        ]
    )
    vias = [PcbVia("v1", "SIG_VIA", 300.0, 0.0, 10.0, 18.0)]
    bad_pcb = _make_pcb(tracks=bad_tracks, vias=vias, components={"U1": u_pad})
    res = hdg.audit_acute_tangent_angles(bad_pcb, min_angle_deg=90.0)
    assert res["ok"] is False
    kinds = {f["kind"] for f in res["findings"]}
    assert "track_vertex" in kinds
    assert "pad_outlet" in kinds
    assert "via_outlet" in kinds
    assert res["acute_count"] >= 3

    # Discretized arc meeting a straight track at an acute 60° tangent angle -> exact osculating catch.
    arc_pts = [
        (20.0 * math.cos(math.radians(-90.0 + 5.0 * k)), 20.0 + 20.0 * math.sin(math.radians(-90.0 + 5.0 * k)))
        for k in range(10)
    ]
    # Tangent at (0, 0) along arc is (+1, 0); add straight going toward (+cos 60°, +sin 60°) -> 60° inside angle.
    arc_acute = _tracks_from_polyline("ARC_ACUTE", 1, arc_pts, width=5.0, prefix="aa") + [
        PcbTrack("aa_str", "ARC_ACUTE", 1, 0.0, 0.0, 20.0, 20.0 * math.sqrt(3.0), 5.0)
    ]
    res_arc = hdg.audit_acute_tangent_angles(_make_pcb(tracks=arc_acute), min_angle_deg=90.0)
    assert res_arc["ok"] is False
    assert math.isclose(res_arc["findings"][0]["angle_deg"], 60.0, abs_tol=0.5)
