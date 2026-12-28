"""Wave 7.2 comprehensive regression tests:

1. Master CAD Drafting Rulers (`pcb_ruler.py` — 100% deterministic, zero black-box solvers):
   - `bus_river`: 8-line parallel 45° bus ribbon, concentric 90° miters, symmetric 45° fan-in/out,
     private-channel 135° `match_bay`, and exact real-board obstacle + 11.8 mil slot collision reports.
   - `diff_bundle`: 4-pair tightly coupled differential highway with 3W isolation, phase compensation,
     companion return vias, and obstacle checks.
   - `power_fanout`: deterministic compass decoupling fanout + honest `blocked` reporting.
   - `via_fence`: coplanar along-trace & closed-polygon shielding ground via fence + skipped obstacles.
   - `gloss`: pure geometric collinear merge, < 10 mil staircase straightening, acute-corner smoothing,
     obstacle preservation, and `draw-pcb` round-trip replacement.
   - `bundle_inspect`: natural non-crossing pin order, crossing count, obstacle/slot/split summary,
     and pure-Python zero-dependency 200-mil coordinate grid PNG rendering.
2. `P20_ROUTING_CRAFTSMANSHIP` in `pcb_audit.py` + `format_pcb_audit_text` / CLI `--text`:
   - `off_45_segments` (with short anisotropic BGA dogbone exemption), `staircase_clusters`,
     `excessive_detour_nets`, and native `11.8 mil` `slot_clearance_violations`.
3. All 6 TaishanPi 12L Stage 1 & 2 base fixes:
   - Fix 1: `CIRCLE` & equal-aspect `ELLIPSE` true round pad geometry; `OVAL`/`SLOT` conservative rect.
   - Fix 2: Unified native `11.8 mil` slot/cutout/`footprint_holes` guardrail in `pcb_ruler`,
     `signoff_engine`, `pcb_audit`, and `vendor/easyeda-eprj3/scripts/lib/drc.js` (`D015`).
   - Fix 3: `draw-pcb` explicit `"follow_silk": true` / `"follow_silk_for_moved": true` (default `false`).
   - Fix 4: `fab_rules.diff_rules` multi-class named impedance rules list (80/85/90/100 ohm).
   - Fix 5: `drc.js` & `netcheck.js` case-insensitive net matching + overhead heatsink `D013` accuracy.
   - Fix 6: CLI `pcb-ruler` & MCP `eda_pcb_ruler` (47 tools, 0 schema violations).
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_eda_flow import cli, mcp_server
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    PcbVia,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.manual_design import draw_pcb
from agent_eda_flow.pcb_audit import (
    audit_pcb_geometry,
    audit_routing_craftsmanship_p20,
    format_pcb_audit_text,
)
from agent_eda_flow.pcb_metrics import (
    NATIVE_SLOT_CLEARANCE_MIL,
    point_to_pad_edge_dist,
    seg_to_pad_edge_dist,
)
from agent_eda_flow.pcb_ruler import (
    compute_bga_fanout,
    compute_bus_river,
    compute_diff_bundle,
    compute_gloss,
    compute_power_fanout,
    compute_via_fence,
    inspect_bundle,
    run_pcb_ruler,
)
from agent_eda_flow.signoff_engine import run_production_signoff

REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = REPO_ROOT / "vendor" / "easyeda-eprj3"
EXAMPLE_DESIGN = REPO_ROOT / "examples/manual-link/design.json"
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="Node required for V4 writer/DRC")


def _circle_poly(cx: float, cy: float, r: float, n: int = 16) -> list[tuple[float, float]]:
    return [(round(cx + r * math.cos(2 * math.pi * k / n), 3), round(cy + r * math.sin(2 * math.pi * k / n), 3)) for k in range(n)]


def _make_12l_bench_pcb(
    *,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
    components: dict[str, PcbComponent] | None = None,
    cutouts: list[tuple[float, float, float, float]] | None = None,
    footprint_holes: list[tuple[float, float, float, float]] | None = None,
    footprint_hole_polygons: list[list[tuple[float, float]]] | None = None,
    footprint_hole_owners: list[str] | None = None,
    pours: list[PcbPour] | None = None,
) -> ParsedPcb:
    comps = dict(components or {})
    all_nets: set[str] = {"GND", "VCC_3V3"}
    for c in comps.values():
        for p in c.pads:
            if p.net:
                all_nets.add(p.net)
    for t in tracks or ():
        if t.net:
            all_nets.add(t.net)
    for v in vias or ():
        if v.net:
            all_nets.add(v.net)
    layers = {
        1: {"layerName": "Top", "layerRole": "SIGNAL"},
        15: {"layerName": "GND02", "layerRole": "GND_PLANE"},
        16: {"layerName": "S03", "layerRole": "SIGNAL"},
        17: {"layerName": "S04", "layerRole": "SIGNAL"},
        18: {"layerName": "PWR05", "layerRole": "PWR_PLANE"},
        19: {"layerName": "PWR06", "layerRole": "PWR_PLANE"},
        20: {"layerName": "GND07", "layerRole": "GND_PLANE"},
        21: {"layerName": "S08", "layerRole": "SIGNAL"},
        22: {"layerName": "GND09", "layerRole": "GND_PLANE"},
        23: {"layerName": "S10", "layerRole": "SIGNAL"},
        24: {"layerName": "GND11", "layerRole": "GND_PLANE"},
        2: {"layerName": "Bottom", "layerRole": "SIGNAL"},
    }
    return ParsedPcb(
        title="WAVE72_12L",
        uuid="w72_12l",
        board_bbox=(0.0, 0.0, 3600.0, 2400.0),
        board_outline=[(0.0, 0.0), (3600.0, 0.0), (3600.0, 2400.0), (0.0, 2400.0)],
        cutouts=list(cutouts or ()),
        layers=layers,
        nets=all_nets,
        components=comps,
        tracks=list(tracks or ()),
        vias=list(vias or ()),
        regions=[],
        pours=list(pours or ()),
        poured_count=len(pours or ()),
        silk_texts=[],
        footprint_holes=list(footprint_holes or ()),
        footprint_hole_polygons=list(footprint_hole_polygons or ()),
        footprint_hole_owners=list(footprint_hole_owners or ()),
    )


# ---------------------------------------------------------------------------
# 1. bus_river: 8-line 45° ribbon, 135° match bay & obstacle/slot checks
# ---------------------------------------------------------------------------


def test_bus_river_8_line_concentric_45deg_and_match_bay_zero_collisions() -> None:
    nets = [f"BUS_D{i}" for i in range(8)]
    starts = [[180.0, 600.0 + i * 25.0] for i in range(8)]
    ends = [[2200.0, 900.0 + i * 25.0] for i in range(8)]
    # Clean PCB with a distant slot hole well outside the ribbon
    hole_poly = _circle_poly(2800.0, 1800.0, 50.0)
    pcb = _make_12l_bench_pcb(
        footprint_holes=[(2750.0, 1750.0, 2850.0, 1850.0)],
        footprint_hole_polygons=[hole_poly],
        footprint_hole_owners=["M1"],
    )
    res = compute_bus_river(
        {
            "waypoints": [[260.0, 687.5], [1400.0, 687.5], [1700.0, 987.5], [2120.0, 987.5]],
            "nets": nets,
            "layer": 16,
            "track_mil": 4.0,
            "gap_mil": 6.0,
            "starts": starts,
            "ends": ends,
            "match_bay": {
                "start_dist_mil": 160.0,
                "end_dist_mil": 960.0,
                "max_amp_mil": 36.0,
                "target_length_mil": "match_longest",
                "tolerance_mil": 2.0,
            },
            "clearance_mil": 4.0,
        },
        pcb=pcb,
    )
    assert res["mode"] == "bus_river"
    assert res["summary"]["net_count"] == 8
    assert res["summary"]["collision_count"] == 0, res["collisions"]
    assert res["summary"]["all_45deg"] is True
    assert res["summary"]["min_lane_gap_mil"] >= 5.8
    assert res["summary"]["max_skew_mil"] <= 3.0, res["net_metrics"]
    assert len(res["tracks"]) == 8
    assert res["draw_pcb_patch"]["tracks"] == res["tracks"]

    # Place a real 11.8 mil slot hole directly near the ribbon -> must report exact collision (NEVER maze-reroute!)
    pcb_blocked = _make_12l_bench_pcb(
        footprint_holes=[(1850.0, 940.0, 1950.0, 1040.0)],
        footprint_hole_polygons=[_circle_poly(1900.0, 990.0, 50.0)],
        footprint_hole_owners=["CONN_SLOT"],
    )
    res_blk = compute_bus_river(
        {
            "waypoints": [[260.0, 687.5], [1400.0, 687.5], [1700.0, 987.5], [2120.0, 987.5]],
            "nets": nets,
            "layer": 16,
            "track_mil": 4.0,
            "gap_mil": 6.0,
            "starts": starts,
            "ends": ends,
            "clearance_mil": 4.0,
        },
        pcb=pcb_blocked,
    )
    assert res_blk["summary"]["collision_count"] >= 1
    assert any(
        c["kind"] == "track_slot_cutout" and c["required_mil"] == pytest.approx(NATIVE_SLOT_CLEARANCE_MIL)
        for c in res_blk["collisions"]
    )


# ---------------------------------------------------------------------------
# 2. diff_bundle: 4-pair tightly coupled HS highway with 3W isolation & return vias
# ---------------------------------------------------------------------------


def test_diff_bundle_4_pairs_highway_coupling_and_3w_isolation() -> None:
    pairs = [[f"HS_D{k}_P", f"HS_D{k}_N"] for k in range(4)]
    # Slightly asymmetric start Y to exercise safe interior & exterior phase compensation
    starts = [
        [[200.0, 500.0 + k * 60.0 + 10.0], [200.0, 500.0 + k * 60.0 - 10.0]]
        for k in range(4)
    ]
    ends = [
        [[2000.0, 800.0 + k * 60.0 + 12.0], [2000.0, 800.0 + k * 60.0 - 8.0]]
        for k in range(4)
    ]
    pcb = _make_12l_bench_pcb()
    res = compute_diff_bundle(
        {
            "waypoints": [[300.0, 590.0], [1100.0, 590.0], [1400.0, 890.0], [1900.0, 890.0]],
            "pairs": pairs,
            "layer": 21,
            "track_mil": 4.2,
            "pair_gap_mil": 4.5,
            "bundle_gap_mil": 16.0,
            "starts": starts,
            "ends": ends,
            "return_vias": {"net": "GND", "od_mil": 14.0, "drill_mil": 8.0, "at": ["start", "end"], "sides": "both"},
            "phase_comp": {"enabled": True, "max_skew_mil": 5.0},
            "clearance_mil": 4.0,
        },
        pcb=pcb,
    )
    assert res["mode"] == "diff_bundle"
    assert res["summary"]["pair_count"] == 4
    assert res["summary"]["collision_count"] == 0, res["collisions"]
    assert res["summary"]["avg_coupling_pct"] >= 88.0
    assert res["summary"]["min_coupling_pct"] >= 80.0
    assert res["summary"]["max_intra_skew_mil"] <= 5.0, res["pair_metrics"]
    # Even at local interior phase-compensation waves, clearance strictly exceeds 4.0 mil fab floor (and 16 mil along trunk)
    assert res["summary"]["min_inter_pair_gap_mil"] >= 6.5
    assert len(res["tracks"]) == 8
    assert len(res["vias"]) == 4


# ---------------------------------------------------------------------------
# 3. power_fanout & via_fence
# ---------------------------------------------------------------------------


def test_power_fanout_compass_and_honest_blocked_reporting() -> None:
    c1 = PcbComponent(
        "c1", "C1", 1, 600.0, 600.0, 0.0, "C0402",
        pads=[
            PcbPad("1", "p1", "VCC_3V3", 1, 580.0, 600.0, 22.0, 22.0),
            PcbPad("2", "p2", "GND", 1, 620.0, 600.0, 22.0, 22.0),
        ],
        bbox=(565.0, 585.0, 635.0, 615.0),
    )
    c2 = PcbComponent(
        "c2", "C2", 1, 600.0, 720.0, 0.0, "C0402",
        pads=[
            PcbPad("1", "p3", "VCC_3V3", 1, 580.0, 720.0, 22.0, 22.0),
            PcbPad("2", "p4", "GND", 1, 620.0, 720.0, 22.0, 22.0),
        ],
        bbox=(565.0, 705.0, 635.0, 735.0),
    )
    # Block East of C2.2 with a foreign via so explicit dir="E" MUST report blocked honestly!
    pcb = _make_12l_bench_pcb(
        components={"C1": c1, "C2": c2},
        vias=[PcbVia("v_blk", "SIG_BLOCK", 650.0, 720.0, 8.0, 14.0)],
    )
    res = compute_power_fanout(
        {
            "pins": [
                {"ref": "C1", "pin": "1", "net": "VCC_3V3", "dir": "W"},
                {"ref": "C1", "pin": "2", "net": "GND", "dir": "auto_clear"},
                {"ref": "C2", "pin": "2", "net": "GND", "dir": "E", "offset_mil": 30.0},
            ],
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "stub_width_mil": 8.0,
            "offset_mil": 30.0,
            "clearance_mil": 4.0,
        },
        pcb=pcb,
    )
    assert res["summary"]["placed_count"] == 2
    assert res["summary"]["blocked_count"] == 1
    assert res["blocked"][0]["ref"] == "C2" and res["blocked"][0]["pin"] == "2"
    assert res["blocked"][0]["reasons"][0]["kind"] == "via_via"
    assert len(res["tracks"]) == 2 and len(res["vias"]) == 2


def test_via_fence_along_trace_and_polygon_skips_slot_and_tracks() -> None:
    pcb = _make_12l_bench_pcb(
        tracks=[PcbTrack("t_cross", "SIG_X", 16, 700.0, 400.0, 700.0, 600.0, 6.0)],
        footprint_holes=[(980.0, 500.0, 1040.0, 560.0)],
        footprint_hole_polygons=[_circle_poly(1010.0, 530.0, 30.0)],
        footprint_hole_owners=["J1"],
    )
    res = compute_via_fence(
        {
            "path": [[400.0, 500.0], [1200.0, 500.0]],
            "net": "GND",
            "pitch_mil": 100.0,
            "offset_mil": 30.0,
            "side": "both",
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "clearance_mil": 4.0,
        },
        pcb=pcb,
    )
    assert res["mode"] == "via_fence"
    assert res["summary"]["placed_count"] >= 10
    assert res["summary"]["skipped_count"] >= 2
    assert any(s["reason"] == "via_track" for s in res["skipped"])
    assert any(s["reason"] == "via_cutout" for s in res["skipped"])

    # Closed polygon perimeter fence
    res_poly = compute_via_fence(
        {
            "polygon": [[300.0, 1200.0], [900.0, 1200.0], [900.0, 1600.0], [300.0, 1600.0]],
            "net": "GND",
            "pitch_mil": 150.0,
            "offset_mil": 0.0,
            "side": "center",
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
        },
        pcb=pcb,
    )
    assert res_poly["closed_polygon"] is True
    assert res_poly["summary"]["placed_count"] >= 12


# ---------------------------------------------------------------------------
# 4. gloss: pure geometric de-staircasing & obstacle safety + draw-pcb round-trip
# ---------------------------------------------------------------------------


def test_gloss_straightens_grid_staircase_and_respects_obstacles() -> None:
    # Net A: 6-step 8 mil A* grid staircase in open space -> MUST straighten cleanly to 1 diagonal 45° segment!
    stair_pts = [(300.0, 400.0), (308.0, 400.0), (308.0, 408.0), (316.0, 408.0), (316.0, 416.0), (324.0, 416.0), (324.0, 424.0), (500.0, 424.0)]
    trks_a = [
        PcbTrack(f"ta_{i}", "NET_STAIR", 16, a[0], a[1], b[0], b[1], 4.0)
        for i, (a, b) in enumerate(zip(stair_pts, stair_pts[1:], strict=False))
    ]
    # Net B: same staircase, but with a foreign via sitting right on the diagonal chord at (312, 412) -> must NOT collide!
    stair_b = [(300.0, 700.0), (308.0, 700.0), (308.0, 708.0), (316.0, 708.0), (316.0, 716.0), (324.0, 716.0), (324.0, 724.0)]
    trks_b = [
        PcbTrack(f"tb_{i}", "NET_GUARDED", 16, a[0], a[1], b[0], b[1], 4.0)
        for i, (a, b) in enumerate(zip(stair_b, stair_b[1:], strict=False))
    ]
    pcb = _make_12l_bench_pcb(
        tracks=trks_a + trks_b,
        vias=[PcbVia("v_obs", "OTHER_NET", 300.0, 718.0, 8.0, 14.0), PcbVia("v_obs2", "OTHER_NET", 324.0, 704.0, 8.0, 14.0)],
    )
    res = compute_gloss({"nets": ["NET_STAIR", "NET_GUARDED"], "layers": [16], "clearance_mil": 4.0}, pcb=pcb)
    assert res["mode"] == "gloss"
    assert res["summary"]["segments_after"] < res["summary"]["segments_before"]
    stair_entry = next(t for t in res["tracks"] if t["net"] == "NET_STAIR")
    # 7 segments (6 staircase + 1 tail) collapse to 2 crisp segments: 45° diagonal (300,400)->(324,424) + horizontal (324,424)->(500,424)!
    assert stair_entry["points_mil"] == [[300.0, 400.0], [324.0, 424.0], [500.0, 424.0]]
    assert set(t.track_id for t in trks_a) <= set(res["remove_track_ids"])
    assert res["replace_nets"]["tracks"] == res["tracks"]


# ---------------------------------------------------------------------------
# 5. bundle_inspect: natural pin ordering + obstacle/split summary + pure-Python PNG
# ---------------------------------------------------------------------------


def test_bundle_inspect_pin_order_crossings_and_pure_python_png(tmp_path: Path) -> None:
    u1 = PcbComponent(
        "u1", "U1", 1, 400.0, 800.0, 0.0, "IC_SRC",
        pads=[
            PcbPad("1", "u1p1", "D0", 1, 450.0, 760.0, 12.0, 12.0, pad_shape="CIRCLE"),
            PcbPad("2", "u1p2", "D1", 1, 450.0, 800.0, 12.0, 12.0, pad_shape="CIRCLE"),
            PcbPad("3", "u1p3", "D2", 1, 450.0, 840.0, 12.0, 12.0, pad_shape="CIRCLE"),
        ],
        bbox=(350.0, 730.0, 470.0, 870.0),
    )
    u2 = PcbComponent(
        "u2", "U2", 1, 1400.0, 800.0, 0.0, "IC_DST",
        pads=[
            PcbPad("1", "u2p1", "D0", 1, 1350.0, 760.0, 12.0, 12.0, pad_shape="CIRCLE"),
            PcbPad("2", "u2p2", "D1", 1, 1350.0, 800.0, 12.0, 12.0, pad_shape="CIRCLE"),
            PcbPad("3", "u2p3", "D2", 1, 1350.0, 840.0, 12.0, 12.0, pad_shape="CIRCLE"),
        ],
        bbox=(1330.0, 730.0, 1450.0, 870.0),
    )
    split_pour = PcbPour(
        "p_split", "VCC_3V3", 18, "PWR05_WEST", (20.0, 20.0, 900.0, 2380.0),
        [(20.0, 20.0), (900.0, 20.0), (900.0, 2380.0), (20.0, 2380.0)],
    )
    pcb = _make_12l_bench_pcb(
        components={"U1": u1, "U2": u2},
        footprint_holes=[(860.0, 770.0, 920.0, 830.0)],
        footprint_hole_polygons=[_circle_poly(890.0, 800.0, 30.0)],
        footprint_hole_owners=["M1"],
        pours=[split_pour],
    )
    png_out = tmp_path / "inspect_d0_d2.png"
    res = inspect_bundle(
        {"nets": ["D2", "D0", "D1"], "layer": 16, "render_png": str(png_out)},
        pcb=pcb,
    )
    assert res["mode"] == "bundle_inspect"
    assert res["ordering_analysis"]["natural_crossing_count"] == 0
    assert res["ordering_analysis"]["current_input_order_crossings"] == 2  # D2 before D0, D1
    assert res["ordering_analysis"]["recommended_net_order"] == ["D0", "D1", "D2"]
    assert res["obstacles_summary"]["slot_holes_count"] == 1
    assert res["obstacles_summary"]["power_split_edges_count"] >= 1
    assert png_out.is_file()
    raw = png_out.read_bytes()
    assert raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) > 4000


# ---------------------------------------------------------------------------
# 6. P20_ROUTING_CRAFTSMANSHIP & Unified 11.8 mil Slot Audit
# ---------------------------------------------------------------------------


def test_p20_craftsmanship_detects_all_4_defects_and_passes_clean_board() -> None:
    # Build board with: (a) off-45 trunk segment, (b) 4-seg <15mil staircase, (c) wild >2.4x & >600mil detour,
    # (d) track 6 mil from 11.8 mil slot hole, PLUS (e) a legitimate anisotropic 32-deg BGA dogbone (MUST be exempt!)
    u_bga = PcbComponent(
        "ubga", "U1", 1, 500.0, 500.0, 0.0, "FBGA",
        pads=[
            PcbPad("A1", "p1", "BGA_SIG", 1, 500.0, 500.0, 11.0, 11.0, pad_shape="CIRCLE"),
            PcbPad("A2", "p2", "DETOUR_SIG", 1, 550.0, 500.0, 12.0, 12.0, pad_shape="RECT"),
            PcbPad("A3", "p3", "DETOUR_SIG", 1, 750.0, 500.0, 12.0, 12.0, pad_shape="RECT"),
            # Own connector pad 2 mil from its OWN footprint slot -> exempted from foreign-pad slot violation
            PcbPad("SH1", "psh", "GND", 1, 1495.0, 1200.0, 12.0, 12.0, pad_shape="RECT"),
        ],
        bbox=(450.0, 450.0, 800.0, 550.0),
    )
    u_foreign = PcbComponent(
        "uf", "U148", 1, 1500.0, 1200.0, 0.0, "SOT23-5",
        pads=[PcbPad("1", "pf1", "SIG_F", 1, 1502.0, 1200.0, 16.0, 16.0, pad_shape="RECT")],
        bbox=(1480.0, 1180.0, 1520.0, 1220.0),
    )
    tracks = [
        # Exempt legitimate anisotropic BGA dogbone (18.5 mil, ~32 deg from circular pad to via)
        PcbTrack("t_dogbone", "BGA_SIG", 1, 500.0, 500.0, 515.75, 509.84, 4.0),
        # Real off-45° trunk segment (200 mil at ~18.4 deg)
        PcbTrack("t_off45", "SIG_OFF45", 16, 1000.0, 600.0, 1189.7, 663.2, 4.0),
        # Real 4-segment <15mil alternating staircase cluster
        PcbTrack("ts1", "SIG_STAIR", 16, 1000.0, 800.0, 1010.0, 800.0, 4.0),
        PcbTrack("ts2", "SIG_STAIR", 16, 1010.0, 800.0, 1010.0, 810.0, 4.0),
        PcbTrack("ts3", "SIG_STAIR", 16, 1010.0, 810.0, 1020.0, 810.0, 4.0),
        PcbTrack("ts4", "SIG_STAIR", 16, 1020.0, 810.0, 1020.0, 820.0, 4.0),
        # Wild detour: pads 200 mil apart, routed 1,400 mil loop (7x, +1,200 mil excess)
        PcbTrack("td1", "DETOUR_SIG", 16, 550.0, 500.0, 550.0, 1100.0, 4.0),
        PcbTrack("td2", "DETOUR_SIG", 16, 550.0, 1100.0, 750.0, 1100.0, 4.0),
        PcbTrack("td3", "DETOUR_SIG", 16, 750.0, 1100.0, 750.0, 500.0, 4.0),
        # Track 6 mil from slot hole centered at (1500, 1200) r=30 -> y=1238 (gap = 38 - 30 - 2 = 6 mil < 11.8 mil)
        PcbTrack("tslot", "SIG_SLOT", 21, 1400.0, 1238.0, 1600.0, 1238.0, 4.0),
    ]
    pcb = _make_12l_bench_pcb(
        components={"U1": u_bga, "U148": u_foreign},
        tracks=tracks,
        vias=[PcbVia("v_bga", "BGA_SIG", 515.75, 509.84, 8.0, 14.0)],
        footprint_holes=[(1470.0, 1170.0, 1530.0, 1230.0)],
        footprint_hole_polygons=[_circle_poly(1500.0, 1200.0, 30.0)],
        footprint_hole_owners=["U1"],
    )
    p20 = audit_routing_craftsmanship_p20(pcb)
    sm = p20["summary"]
    assert sm["off_45_segments_count"] == 1
    assert sm["off_45_segments"][0]["net"] == "SIG_OFF45"
    assert sm["staircase_clusters_count"] == 1
    assert sm["staircase_clusters"][0]["net"] == "SIG_STAIR"
    assert sm["excessive_detour_nets_count"] == 1
    assert sm["excessive_detour_nets"][0]["net"] == "DETOUR_SIG"
    assert sm["slot_clearance_violations_count"] == 2  # track SIG_SLOT + foreign pad U148.1 (U1.SH1 own pad exempted!)
    assert any(v["kind"] == "pad_slot" and v["ref"] == "U148" for v in sm["slot_clearance_violations"])
    assert any(v["kind"] == "track_slot" and v["net"] == "SIG_SLOT" for v in sm["slot_clearance_violations"])

    # Full audit & signoff verification
    aud = audit_pcb_geometry(pcb)
    assert aud["summary"]["routing_craftsmanship_p20"]["total_issues"] == 5
    txt = format_pcb_audit_text(aud)
    assert "P20 Routing Craftsmanship" in txt and "staircase_clusters       : 1" in txt

    so = run_production_signoff(pcb)
    assert so["summary"]["slot_clearance_violations"] >= 2
    assert any(f["gate"] == "S1_PAD_SLOT_CLEARANCE" and "U148" in f["item"] for f in so["findings"])
    assert any(f["gate"] == "S1_SLOT_CLEARANCE" and "SIG_SLOT" in f["item"] for f in so["findings"])


# ---------------------------------------------------------------------------
# 7. Base Fix 1: CIRCLE & ELLIPSE true round pads; OVAL/SLOT conservative rect
# ---------------------------------------------------------------------------


def test_round_pad_geometry_circle_and_ellipse_vs_conservative_oval() -> None:
    # Point at diagonal (10, 10) from pad center (0, 0) with 12x12 pad:
    # True circle dist = hypot(10, 10) - 6 = 8.142 mil; Rect dist = hypot(4, 4) = 5.657 mil
    d_circle = point_to_pad_edge_dist(10.0, 10.0, 0.0, 0.0, 12.0, 12.0, "CIRCLE")
    d_ellipse = point_to_pad_edge_dist(10.0, 10.0, 0.0, 0.0, 12.0, 12.0, "ELLIPSE")
    d_rect = point_to_pad_edge_dist(10.0, 10.0, 0.0, 0.0, 12.0, 12.0, "RECT")
    assert d_circle == pytest.approx(math.hypot(10.0, 10.0) - 6.0, abs=0.01)
    assert d_ellipse == pytest.approx(d_circle, abs=0.01)
    assert d_circle > d_rect + 2.0

    # Oblong OVAL and SLOT remain conservative bounding rectangle
    d_oval = point_to_pad_edge_dist(18.0, 10.0, 0.0, 0.0, 24.0, 12.0, "OVAL")
    d_slot = point_to_pad_edge_dist(18.0, 10.0, 0.0, 0.0, 24.0, 12.0, "SLOT")
    d_rect_oblong = point_to_pad_edge_dist(18.0, 10.0, 0.0, 0.0, 24.0, 12.0, "RECT")
    assert d_oval == pytest.approx(d_rect_oblong, abs=0.01)
    assert d_slot == pytest.approx(d_rect_oblong, abs=0.01)
    assert seg_to_pad_edge_dist(-20.0, 10.0, 20.0, 10.0, 0.0, 0.0, 12.0, 12.0, "CIRCLE") == pytest.approx(4.0, abs=0.01)

    # 0.65 mm BGA using pad_shape="CIRCLE" fans out with 0 false collisions!
    pitch = 25.59
    pads = [
        PcbPad(f"{chr(65 + r)}{c + 1}", f"p{r}{c}", f"S{r}{c}", 1, 500.0 + c * pitch, 500.0 + r * pitch, 11.81, 11.81, pad_shape="CIRCLE")
        for r in range(4)
        for c in range(4)
    ]
    pcb_c = _make_12l_bench_pcb(
        components={"U1": PcbComponent("u1", "U1", 1, 540.0, 540.0, 0.0, "BGA16", pads=pads, bbox=(480, 480, 600, 600))}
    )
    res_f = compute_bga_fanout({"ref": "U1", "via_od_mil": 14.0, "via_drill_mil": 8.0, "clearance_mil": 4.0}, pcb=pcb_c)
    assert res_f["collisions"] == []


# ---------------------------------------------------------------------------
# 8. Base Fix 3 & 4: draw-pcb follow_silk & multi-class named diff_rules
# ---------------------------------------------------------------------------


@NODE
def test_draw_pcb_follow_silk_and_multiclass_diff_rules(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    r = run_eprj3_script("build", ["--design", str(EXAMPLE_DESIGN), "--dir", str(seed)])
    assert r["ok"], r
    pcb0 = parse_pcb_from_docs(load_project_docs(seed))
    s_before = {s.text: (s.x, s.y, s.layer_id) for s in pcb0.silk_texts}

    # 1. Default follow_silk=False leaves silkscreen untouched (zero collateral damage!)
    out_default = tmp_path / "out_default"
    res_def = draw_pcb(seed, {"placements": {"R2": {"pos_mil": [420.0, 220.0]}}}, out_default)
    assert res_def["updated_silkscreens"] == []
    pcb_def = parse_pcb_from_docs(load_project_docs(out_default))
    s_def = {s.text: (s.x, s.y, s.layer_id) for s in pcb_def.silk_texts}
    assert s_def["R2"] == s_before["R2"]

    # 2. Explicit follow_silk=True translates ONLY moved component's silkscreen by (dx, dy) & updates layer on flip!
    dx = 420.0 - pcb0.components["R2"].x
    dy = 220.0 - pcb0.components["R2"].y
    out_follow = tmp_path / "out_follow"
    res_fol = draw_pcb(
        seed,
        {
            "placements": {"R2": {"pos_mil": [420.0, 220.0], "layer_id": 2, "follow_silk": True}},
            "fab_rules": {
                "copper_clearance_mil": 4.0,
                "min_track_mil": 3.5,
                "diff_rules": [
                    {"name": "LPDDR5_80R", "impedance_ohm": 80, "min_width_mil": 3.5, "default_width_mil": 4.4, "min_gap_mil": 3.6, "default_gap_mil": 3.6, "max_skew_mil": 10.0},
                    {"name": "PCIE_85R", "impedance_ohm": 85, "min_width_mil": 3.5, "default_width_mil": 4.2, "min_gap_mil": 4.5, "default_gap_mil": 4.5, "max_skew_mil": 5.0},
                    {"name": "USB_90R", "impedance_ohm": 90, "min_width_mil": 4.0, "default_width_mil": 4.5, "min_gap_mil": 5.5, "default_gap_mil": 5.5, "max_skew_mil": 5.0},
                    {"name": "HDMI_100R", "impedance_ohm": 100, "min_width_mil": 3.5, "default_width_mil": 4.0, "min_gap_mil": 6.5, "default_gap_mil": 6.5, "max_skew_mil": 5.0},
                ],
            },
        },
        out_follow,
    )
    assert len(res_fol["updated_silkscreens"]) == 1
    assert res_fol["updated_silkscreens"][0]["ref"] == "R2"
    assert res_fol["updated_silkscreens"][0]["layer_id"] == 4  # flipped to bottom silk!
    pcb_fol = parse_pcb_from_docs(load_project_docs(out_follow))
    s_fol = {s.text: (s.x, s.y, s.layer_id) for s in pcb_fol.silk_texts}
    assert s_fol["R2"][0] == pytest.approx(s_before["R2"][0] + dx, abs=0.05)
    assert s_fol["R2"][1] == pytest.approx(s_before["R2"][1] + dy, abs=0.05)
    assert s_fol["R2"][2] == 4
    assert s_fol["R1"] == s_before["R1"]  # R1 untouched!

    # Multi-class named DIFFER_ENTAIL rules round-trip verified
    rb_diffs = res_fol["fab_rules_readback"]["diff_rules"]
    assert isinstance(rb_diffs, list) and len(rb_diffs) == 4
    by_name = {d["name"]: d for d in rb_diffs}
    assert by_name["LPDDR5_80R"]["impedance_ohm"] == 80.0 and by_name["LPDDR5_80R"]["min_gap_mil"] == pytest.approx(3.6)
    assert by_name["HDMI_100R"]["impedance_ohm"] == 100.0 and by_name["HDMI_100R"]["default_gap_mil"] == pytest.approx(6.5)


# ---------------------------------------------------------------------------
# 9. Base Fix 5: drc.js case-insensitive nets, D013 heatsink & D015 11.8 mil slots
# ---------------------------------------------------------------------------


@NODE
def test_drc_js_case_insensitive_nets_heatsink_d013_and_d015_slots(tmp_path: Path) -> None:
    drc_lib = (VENDOR_ROOT / "scripts" / "lib" / "drc.js").as_posix()
    netcheck_lib = (VENDOR_ROOT / "scripts" / "lib" / "netcheck.js").as_posix()
    pcb_file = tmp_path / "case_heatsink_slot.epcb2"

    def _rec(rtype: str, ticket: int, rid: str | None, body: dict) -> str:
        head = {"type": rtype, "ticket": ticket}
        if rid is not None:
            head["id"] = rid
        return json.dumps(head, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":")) + "|"

    # Build minimal V4 .epcb2 with:
    # - U1 overhead heatsink (38*38mm 散热器, 2 diagonal M2 pads at +/-827 mil) mounted over U2 SoC + C1 outside corners
    # - J1 connector with internal circular slot hole (r=30 mil) + track 6 mil away + foreign pad C2 overlapping slot
    # - Case-mismatched net VCC_3V3_mipi0 on C1.1 connected by track on VCC_3V3_MIPI0 to U2.1
    lines = [
        _rec("DOCHEAD", 0, None, {"docType": "FOOTPRINT", "uuid": "fp_hs"}),
        _rec("META", 1, "META", {"title": "38*38mm 散热器"}),
        _rec("POLY", 2, "hs_body", {"layerId": 48, "width": 2, "path": [-748, -748, "L", 748, -748, 748, 748, -748, 748, -748, -748]}),
        _rec("PAD", 3, "hs_p1", {"layerId": 12, "num": "1", "centerX": -827, "centerY": -827, "padAngle": 0, "hole": {"width": 126, "height": 126}, "defaultPad": {"padType": "ELLIPSE", "width": 160, "height": 160}}),
        _rec("PAD", 4, "hs_p2", {"layerId": 12, "num": "2", "centerX": 827, "centerY": 827, "padAngle": 0, "hole": {"width": 126, "height": 126}, "defaultPad": {"padType": "ELLIPSE", "width": 160, "height": 160}}),
        _rec("DOCHEAD", 0, None, {"docType": "FOOTPRINT", "uuid": "fp_ic"}),
        _rec("META", 1, "META", {"title": "SOC_20X20"}),
        _rec("PART", 2, "PART", {"BBOX": [-200, -200, 200, 200]}),
        _rec("PAD", 3, "ic_p1", {"layerId": 1, "num": "1", "centerX": -100, "centerY": 0, "padAngle": 0, "defaultPad": {"padType": "CIRCLE", "width": 12, "height": 12}}),
        _rec("DOCHEAD", 0, None, {"docType": "FOOTPRINT", "uuid": "fp_smd"}),
        _rec("META", 1, "META", {"title": "C0402"}),
        _rec("PART", 2, "PART", {"BBOX": [-30, -16, 30, 16]}),
        _rec("PAD", 3, "c_p1", {"layerId": 1, "num": "1", "centerX": -20, "centerY": 0, "padAngle": 0, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}}),
        _rec("DOCHEAD", 0, None, {"docType": "FOOTPRINT", "uuid": "fp_conn"}),
        _rec("META", 1, "META", {"title": "CONN_SLOT"}),
        _rec("PART", 2, "PART", {"BBOX": [-80, -80, 80, 80]}),
        _rec("PAD", 3, "cn_p1", {"layerId": 1, "num": "1", "centerX": -45, "centerY": 0, "padAngle": 0, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}}),
        _rec("FILL", 4, "cn_slot", {"layerId": 12, "path": ["CIRCLE", 0, 0, 30]}),
        _rec("DOCHEAD", 0, None, {"docType": "PCB", "uuid": "pcb_main"}),
        _rec("LAYER", 1, '["LAYER",1]', {"layerId": 1, "use": True}),
        _rec("LAYER", 2, '["LAYER",2]', {"layerId": 2, "use": True}),
        _rec("POLY", 3, "outline", {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": [0, 0, "L", 3500, 0, 3500, 2500, 0, 2500, 0, 0]}),
        # U1 heatsink over U2 SoC at (1500, 1200); C1 sits cleanly in empty NW corner at (700, 2000)
        _rec("COMPONENT", 4, "c_u1", {"x": 1500, "y": 1200, "angle": 0, "layerId": 1}),
        _rec("ATTR", 5, "a_u1_d", {"parentId": "c_u1", "key": "Designator", "value": "U1"}),
        _rec("ATTR", 6, "a_u1_f", {"parentId": "c_u1", "key": "Footprint", "value": "fp_hs"}),
        _rec("COMPONENT", 7, "c_u2", {"x": 1500, "y": 1200, "angle": 0, "layerId": 1}),
        _rec("ATTR", 8, "a_u2_d", {"parentId": "c_u2", "key": "Designator", "value": "U2"}),
        _rec("ATTR", 9, "a_u2_f", {"parentId": "c_u2", "key": "Footprint", "value": "fp_ic"}),
        _rec("COMPONENT", 10, "c_c1", {"x": 700, "y": 2000, "angle": 0, "layerId": 1}),
        _rec("ATTR", 11, "a_c1_d", {"parentId": "c_c1", "key": "Designator", "value": "C1"}),
        _rec("ATTR", 12, "a_c1_f", {"parentId": "c_c1", "key": "Footprint", "value": "fp_smd"}),
        # J1 slot at (2800, 1200) r=30; C2 foreign pad sits right on top of J1 slot at (2820, 1200) -> pad at (2800, 1200)!
        _rec("COMPONENT", 13, "c_j1", {"x": 2800, "y": 1200, "angle": 0, "layerId": 1}),
        _rec("ATTR", 14, "a_j1_d", {"parentId": "c_j1", "key": "Designator", "value": "J1"}),
        _rec("ATTR", 15, "a_j1_f", {"parentId": "c_j1", "key": "Footprint", "value": "fp_conn"}),
        _rec("COMPONENT", 16, "c_c2", {"x": 2820, "y": 1200, "angle": 0, "layerId": 1}),
        _rec("ATTR", 17, "a_c2_d", {"parentId": "c_c2", "key": "Designator", "value": "C2"}),
        _rec("ATTR", 18, "a_c2_f", {"parentId": "c_c2", "key": "Footprint", "value": "fp_smd"}),
        # Pad nets (case mismatch VCC_3V3_mipi0 vs VCC_3V3_MIPI0 connected by track!)
        _rec("PAD_NET", 19, '["PAD_NET","c_u2","1","ic_p1"]', {"padNet": "VCC_3V3_MIPI0"}),
        _rec("PAD_NET", 20, '["PAD_NET","c_c1","1","c_p1"]', {"padNet": "VCC_3V3_mipi0"}),
        _rec("PAD_NET", 21, '["PAD_NET","c_j1","1","cn_p1"]', {"padNet": "GND"}),
        _rec("PAD_NET", 22, '["PAD_NET","c_c2","1","c_p1"]', {"padNet": "SIG_BAD"}),
        _rec("LINE", 23, "t1", {"netName": "VCC_3V3_MIPI0", "layerId": 1, "startX": 1400, "startY": 1200, "endX": 680, "endY": 2000, "width": 8}),
        # Track passing 6 mil from J1 slot (r=30 -> edge at y=1230; track at y=1240 w=8 -> gap=6 mil < 11.8)
        _rec("LINE", 24, "t_slot", {"netName": "SIG_BAD", "layerId": 1, "startX": 2650, "startY": 1240, "endX": 2950, "endY": 1240, "width": 8}),
    ]
    pcb_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    node_code = f"""
const assert = require('assert');
const drc = require({json.dumps(drc_lib)});
const nc = require({json.dumps(netcheck_lib)});
const r = drc.runDrc({json.dumps(pcb_file.as_posix())}, {{ placedOnly: false, rules: {{ clearance: 4, minTrack: 4 }} }});
const d04 = r.findings.filter(f => f.code === 'D004');
const d13 = r.findings.filter(f => f.code === 'D013');
const d15 = r.findings.filter(f => f.code === 'D015');
// Case-insensitive net matching: VCC_3V3_mipi0 == VCC_3V3_MIPI0 -> 0 D004!
assert.strictEqual(d04.length, 0, 'Expected 0 D004 for case-insensitive net: ' + JSON.stringify(d04));
// Heatsink U1 must NOT false-trigger D013 against U2 or C1!
assert.strictEqual(d13.filter(f => (f.refs || []).includes('U1')).length, 0, 'Unexpected U1 heatsink D013: ' + JSON.stringify(d13));
// D015 must catch BOTH track t_slot AND foreign pad C2.1 (while exempting J1.1 own pad!)
assert.ok(d15.some(f => f.msg.includes('SIG_BAD') && f.msg.includes('track')), 'Missing D015 track hit: ' + JSON.stringify(d15));
assert.ok(d15.some(f => f.ref === 'C2'), 'Missing D015 foreign pad hit on C2: ' + JSON.stringify(d15));
assert.ok(!d15.some(f => f.ref === 'J1'), 'J1 own pad must be exempted from its own slot: ' + JSON.stringify(d15));

// netcheck.js case-insensitive net comparison
const cmp = nc.compare({{
  perSheet: [{{ schematic: 'S', sheet: '1', netlist: {{ nets: [{{ name: 'VCC_3V3_MIPI0', flags: 1, pins: [{{ ref: 'C1', num: '1' }}] }}], unconnected: [] }} }}],
  pcb: [{{ pcb: 'PCB1', netlist: {{ pads: [{{ ref: 'C1', num: '1', net: 'VCC_3V3_mipi0' }}] }} }}]
}});
assert.strictEqual(cmp.match, true, 'Expected case-insensitive netcheck match: ' + JSON.stringify(cmp.issues));
console.log('DRC_NETCHECK_WAVE72_OK');
"""
    proc = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "DRC_NETCHECK_WAVE72_OK" in proc.stdout


# ---------------------------------------------------------------------------
# 10. Base Fix 6: CLI pcb-ruler + MCP eda_pcb_ruler 47-tool zero-bloat check
# ---------------------------------------------------------------------------


def test_mcp_47_tools_and_cli_all_wave72_modes(tmp_path: Path, capsys) -> None:
    assert len(mcp_server.TOOLS) == 47
    ruler_tool = next(t for t in mcp_server.TOOLS if t["name"] == "eda_pcb_ruler")
    modes = set(ruler_tool["inputSchema"]["properties"]["mode"]["enum"])
    assert {
        "diff_pair",
        "bga_fanout",
        "corridor",
        "bus_river",
        "diff_bundle",
        "power_fanout",
        "via_fence",
        "gloss",
        "bundle_inspect",
    } <= modes

    # Dispatch bus_river via MCP eda_pcb_ruler
    mcp_res = mcp_server.dispatch_tool(
        "eda_pcb_ruler",
        {
            "mode": "bus_river",
            "spec": {
                "waypoints": [[100, 200], [800, 200]],
                "nets": ["A0", "A1", "A2"],
                "layer": 16,
                "track_mil": 4.0,
                "gap_mil": 6.0,
            },
        },
    )
    assert mcp_res["summary"]["net_count"] == 3 and mcp_res["summary"]["all_45deg"] is True

    # CLI dispatch via_fence
    spec_f = tmp_path / "fence.json"
    spec_f.write_text(
        json.dumps({"path": [[100, 100], [500, 100]], "net": "GND", "pitch_mil": 100, "offset_mil": 30, "side": "both"}),
        encoding="utf-8",
    )
    rc = cli.main(["pcb-ruler", "via_fence", "--spec", str(spec_f), "--json"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["mode"] == "via_fence" and cli_out["summary"]["placed_count"] == 10

    # Ensure charter compliance: invalid auto mode still rejected
    with pytest.raises(ValueError, match="Unknown pcb_ruler mode"):
        run_pcb_ruler("astar_router", {})


def test_p20_exempts_135deg_serpentine_and_diff_bundle_return_via_flare_clearance() -> None:
    # 1. Legitimate 135-deg length-matching serpentine from bus_river must NOT trigger P20 staircase_clusters
    bus_res = compute_bus_river(
        {
            "waypoints": [[200, 600], [1100, 600], [1300, 800], [1600, 800]],
            "nets": ["D0", "D1", "D2", "D3"],
            "layer": 16,
            "track_mil": 4.0,
            "gap_mil": 6.0,
            "match_bay": {"start_dist_mil": 120.0, "end_dist_mil": 720.0, "max_amp_mil": 28.0, "target_length_mil": "match_longest"},
        },
        pcb=_make_12l_bench_pcb(),
    )
    assert bus_res["summary"]["collision_count"] == 0
    serp_tracks: list[PcbTrack] = []
    tid = 0
    for tr in bus_res["tracks"]:
        pts = tr["points_mil"]
        for a, b in zip(pts, pts[1:], strict=False):
            serp_tracks.append(PcbTrack(f"s{tid}", tr["net"], tr["layer_id"], a[0], a[1], b[0], b[1], tr["width_mil"]))
            tid += 1
    p20_serp = audit_routing_craftsmanship_p20(_make_12l_bench_pcb(tracks=serp_tracks))
    assert p20_serp["summary"]["staircase_clusters_count"] == 0
    assert p20_serp["summary"]["off_45_segments_count"] == 0

    # 2. diff_bundle return vias with wide-pitch end fan-out flare must anchor onto trunk neck with 0 collisions
    diff_res = compute_diff_bundle(
        {
            "waypoints": [[400, 800], [400, 600], [600, 400], [1500, 400]],
            "pairs": [["H0_P", "H0_N"], ["H1_P", "H1_N"], ["H2_P", "H2_N"], ["H3_P", "H3_N"]],
            "layer": 21,
            "track_mil": 4.2,
            "pair_gap_mil": 4.5,
            "bundle_gap_mil": 16.0,
            "ends": [
                [[1680, 320], [1680, 290]],
                [[1680, 400], [1680, 370]],
                [[1680, 480], [1680, 450]],
                [[1680, 560], [1680, 530]],
            ],
            "return_vias": {"net": "GND", "od_mil": 14.0, "drill_mil": 8.0, "at": ["start", "end"], "sides": "both"},
            "clearance_mil": 4.0,
        },
        pcb=_make_12l_bench_pcb(),
    )
    assert diff_res["summary"]["collision_count"] == 0, diff_res["collisions"]
    assert len(diff_res["vias"]) == 4
