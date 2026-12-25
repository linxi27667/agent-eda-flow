"""v5.0 Master-Grade 2L–12L Rules, TaishanPi Aesthetics Scorer & Topology-First Bus River Tests.

Fully self-contained synthetic tests (zero external file or private path dependencies):
  1. All 6 tiers (`2L/4L/6L/8L/10L/12L`) of `MASTER_LAYER_PROFILES` & `get_master_profile()`;
  2. `score_master_taishan_aesthetics()` positive master ribbon (`>= 85 MASTER`) vs ping-pong
     spaghetti counterexample (`< 65 NEEDS_WORK`) + `pcb_inspector` summary/aesthetics wiring;
  3. `board_plan.py` optional `master_tier` + `bus_rivers.length_match_tol_mil` & `"auto"` layer;
  4. `river_router.py` 8-line (`FMC_D0..7`) & 16-line (`SDRAM_DQ0..15`) parallel bus ribbons with
     mounting-hole obstacle bypass, 45° mitered constant-pitch extrusion, chevron via staggering,
     `<= 2` vias/net, zero shorts/crossings, localized 45° trombone length matching, and diff-pair
     planar bundling;
  5. `rubber_band_gloss_tracks()` staircase tightening, obstacle clearance safety, locked-track
     immutability, and Wave-3 zero-open-gap preservation on sub-0.12 mil micro-bridges.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    PcbVia,
)
from agent_eda_flow.master_rules import (
    MASTER_LAYER_PROFILES,
    get_master_profile,
    recommend_bus_layer,
    score_master_taishan_aesthetics,
)
from agent_eda_flow.pcb_inspector import inspect_pcb_spatial
from agent_eda_flow.pcb_writer import TrackSpec, ViaSpec
from agent_eda_flow.river_router import (
    MasterBusRiverSpec,
    _is_octilinear,
    _seg_to_rect_dist,
    _seg_to_seg_dist,
    _verify_net_connected,
    discover_parallel_bus_rivers,
    extrude_mitered_45deg_ribbon,
    order_bus_nets_planar,
    route_master_bus_rivers,
    rubber_band_gloss_tracks,
)


def _layer_defs(n_layers: int) -> dict[int, dict[str, object]]:
    prof = get_master_profile(n_layers)
    out: dict[int, dict[str, object]] = {
        1: {"layerId": 1, "layerName": "TopLayer", "use": True},
        2: {"layerId": 2, "layerName": "BottomLayer", "use": True},
    }
    for lid in prof.all_copper_layers:
        if lid in {1, 2}:
            continue
        role = "GND" if lid in prof.gnd_reference_layers else ("PWR" if lid in prof.power_plane_layers else "SIG")
        out[lid] = {"layerId": lid, "layerName": f"Inner{lid - 14}_{role}", "use": True}
    return out


def _make_bus_pcb(
    *,
    n_layers: int,
    prefix: str,
    n_bits: int,
    pad_pitch: float = 22.0,
    pad_layer: int = 1,
    with_mounting_hole: bool = True,
    board_w: float = 2400.0,
    board_h: float = 1600.0,
) -> ParsedPcb:
    """Create a clean multi-layer PCB with two opposite ICs sharing an N-bit parallel bus + optional central mounting hole."""
    y_center = board_h / 2.0
    u1_x = 320.0
    u2_x = board_w - 320.0
    u1_pads: list[PcbPad] = []
    u2_pads: list[PcbPad] = []
    nets: set[str] = {"GND"}

    for k in range(n_bits):
        py = round(y_center + (k - 0.5 * (n_bits - 1)) * pad_pitch, 2)
        net = f"{prefix}{k}"
        nets.add(net)
        u1_pads.append(PcbPad(str(k + 1), f"u1_{k}", net, pad_layer, u1_x, py, 14.0, 12.0))
        u2_pads.append(PcbPad(str(k + 1), f"u2_{k}", net, pad_layer, u2_x, py, 14.0, 12.0))

    # Add a GND pad on each IC so plane/GND semantics are realistic
    u1_pads.append(PcbPad("G", "u1_g", "GND", pad_layer, u1_x - 60.0, y_center, 20.0, 20.0))
    u2_pads.append(PcbPad("G", "u2_g", "GND", pad_layer, u2_x + 60.0, y_center, 20.0, 20.0))

    half_h = 0.5 * n_bits * pad_pitch + 20.0
    comps = {
        "U1": PcbComponent(
            comp_id="c_u1", designator="U1", layer_id=1, x=u1_x - 30.0, y=y_center, angle=0.0,
            footprint_name="IC_SRC", mpn="SRC_MCU", lcsc="", value="SRC_MCU",
            pads=u1_pads, bbox=(u1_x - 80.0, y_center - half_h, u1_x + 10.0, y_center + half_h),
        ),
        "U2": PcbComponent(
            comp_id="c_u2", designator="U2", layer_id=1, x=u2_x + 30.0, y=y_center, angle=0.0,
            footprint_name="IC_DST", mpn="DST_MEM", lcsc="", value="DST_MEM",
            pads=u2_pads, bbox=(u2_x - 10.0, y_center - half_h, u2_x + 80.0, y_center + half_h),
        ),
    }

    # Mounting hole placed directly in the middle of the straight line U1 <-> U2!
    cutouts: list[tuple[float, float, float, float]] = []
    if with_mounting_hole:
        mx, my, hr = board_w / 2.0, y_center, 65.0
        cutouts.append((mx - hr, my - hr, mx + hr, my + hr))

    prof = get_master_profile(n_layers)
    outline = [(0.0, 0.0), (board_w, 0.0), (board_w, board_h), (0.0, board_h)]
    pours = [
        PcbPour(
            pour_id=f"p_gnd_{lid}",
            net="GND",
            layer_id=lid,
            name=f"GND_L{lid}",
            bbox=(20.0, 20.0, board_w - 20.0, board_h - 20.0),
            polygon=[(20.0, 20.0), (board_w - 20.0, 20.0), (board_w - 20.0, board_h - 20.0), (20.0, board_h - 20.0)],
        )
        for lid in prof.gnd_reference_layers
    ]

    return ParsedPcb(
        title=f"SYNTH_{n_layers}L_{prefix}_{n_bits}B",
        uuid=f"pcb_synth_{n_layers}_{n_bits}",
        board_bbox=(0.0, 0.0, board_w, board_h),
        board_outline=outline,
        cutouts=cutouts,
        layers=_layer_defs(n_layers),
        nets=nets,
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=pours,
        poured_count=len(pours),
        silk_texts=[],
    )


def _attach_routed_copper(pcb: ParsedPcb, tracks: list[TrackSpec], vias: list[ViaSpec]) -> ParsedPcb:
    pcb.tracks = [
        PcbTrack(f"t{i}", t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, t.locked)
        for i, t in enumerate(tracks)
    ]
    pcb.vias = [
        PcbVia(f"v{i}", v.net, v.x, v.y, v.hole_d, v.via_d, locked=v.locked)
        for i, v in enumerate(vias)
    ]
    return pcb


def test_master_layer_profiles_all_six_tiers() -> None:
    assert tuple(MASTER_LAYER_PROFILES.keys()) == ("2L", "4L", "6L", "8L", "10L", "12L")

    p2 = get_master_profile(2)
    assert p2.tier == "2L" and p2.min_trace_mil == 6.0 and p2.via_od_mil == 24.0 and p2.via_drill_mil == 12.0
    assert not p2.vippo_supported and p2.avg_vias_target == 1.8 and p2.octilinear_45deg_target_pct == 97.0

    p4 = get_master_profile("JLC04161H-7628")
    assert p4.tier == "4L" and p4.gnd_reference_layers == (15,) and p4.power_plane_layers == (16,)
    assert p4.min_trace_mil == 5.0 and p4.avg_vias_target == 1.6 and p4.octilinear_45deg_target_pct == 98.0

    p6 = get_master_profile(6)
    assert p6.tier == "6L" and p6.gnd_reference_layers == (15, 18) and p6.dedicated_inner_bus_layers == (16,)
    assert p6.via_od_mil == 14.0 and p6.via_drill_mil == 8.0 and p6.vippo_supported
    assert p6.single_inner_target_pct >= 95.0 and p6.avg_vias_target <= 1.4

    p8 = get_master_profile("8L")
    assert p8.gnd_reference_layers == (15, 20) and set(p8.dedicated_inner_bus_layers) == {16, 17, 19}
    assert recommend_bus_layer("DDR_DQ", 8) == 16
    assert recommend_bus_layer("RGMII_TX", 8) == 17
    assert recommend_bus_layer("HDMI_TMDS", 8) == 19

    p10 = get_master_profile(10)
    assert p10.gnd_reference_layers == (15, 18, 22) and p10.via_od_mil == 14.0 and p10.avg_vias_target <= 1.3

    p12 = get_master_profile("JLC12161H-3313")
    assert p12.gnd_reference_layers == (15, 20, 22, 24)
    assert p12.dedicated_inner_bus_layers == (16, 17, 21, 23)
    assert recommend_bus_layer("LPDDR4_CH0", 12) == 16
    assert recommend_bus_layer("RGMII0", 12) == 17
    assert recommend_bus_layer("PCIE3_RX", 12) == 21
    assert p12.octilinear_45deg_target_pct == 99.0 and p12.max_vias_per_bus_net == 2


def test_taishan_scorer_positive_master_vs_spaghetti_negative_and_inspector() -> None:
    # Positive: clean 8L single-inner-layer parallel 45-deg ribbon board
    pcb_good = _make_bus_pcb(n_layers=8, prefix="FMC_D", n_bits=12, pad_pitch=16.0, pad_layer=1, with_mounting_hole=False)
    good_tracks: list[TrackSpec] = []
    good_vias: list[ViaSpec] = []
    for k in range(12):
        net = f"FMC_D{k}"
        y = round(800.0 + (k - 5.5) * 16.0, 2)
        # 1 via at each end (14/8), clean single inner layer L16 parallel straight + 45-deg bevel run
        good_tracks.append(TrackSpec(net, 1, 320.0, y, 360.0, y, 4.5))
        good_vias.append(ViaSpec(net, 360.0, y, 14.0, 8.0))
        good_tracks.append(TrackSpec(net, 16, 360.0, y, 900.0, y, 4.5))
        good_tracks.append(TrackSpec(net, 16, 900.0, y, 1020.0, y + 120.0, 4.5))
        good_tracks.append(TrackSpec(net, 16, 1020.0, y + 120.0, 1500.0, y + 120.0, 4.5))
        good_tracks.append(TrackSpec(net, 16, 1500.0, y + 120.0, 1620.0, y, 4.5))
        good_tracks.append(TrackSpec(net, 16, 1620.0, y, 2040.0, y, 4.5))
        good_vias.append(ViaSpec(net, 2040.0, y, 14.0, 8.0))
        good_tracks.append(TrackSpec(net, 1, 2040.0, y, 2080.0, y, 4.5))
    # Add 6 short direct top-layer signals (0 vias) so avg vias/net <= 1.33 matches real master boards
    for m in range(8):
        snet = f"CTRL_{m}"
        sy = 200.0 + m * 14.0
        good_tracks.append(TrackSpec(snet, 1, 350.0, sy, 850.0, sy, 5.0))
    _attach_routed_copper(pcb_good, good_tracks, good_vias)

    res_good = score_master_taishan_aesthetics(pcb_good)
    assert res_good["tier"] == "8L"
    assert res_good["score"] >= 85.0, f"Expected >= 85 MASTER, got {res_good}"
    assert res_good["grade"] == "MASTER"
    assert res_good["metrics"]["single_inner_layer_pct"] == 100.0
    assert res_good["metrics"]["octilinear_45deg_pct"] == 100.0
    assert res_good["metrics"]["bus_parallelism_pct"] >= 90.0
    assert res_good["metrics"]["reference_plane_purity_pct"] == 100.0

    # Verify inspector wiring for both `aesthetics` and `summary`
    aes = inspect_pcb_spatial(pcb_good, view="aesthetics")
    assert "master_taishan_score" in aes
    assert aes["master_taishan_score"]["score"] == res_good["score"]
    summ = inspect_pcb_spatial(pcb_good, view="summary")
    assert "master_taishan_score" in summ
    assert summ["master_taishan_score"]["grade"] == "MASTER"

    # Negative: ping-pong spaghetti board (jumps across 3 inner layers + GND plane + off-45 + mixed vias + micro stairs)
    pcb_bad = _make_bus_pcb(n_layers=8, prefix="SIG_", n_bits=10, pad_pitch=22.0, pad_layer=1, with_mounting_hole=False)
    bad_tracks: list[TrackSpec] = []
    bad_vias: list[ViaSpec] = []
    for k in range(10):
        net = f"SIG_{k}"
        y0 = 400.0 + k * 70.0
        # Ping-pong across L16 -> L17 -> L19 -> L15(GND!) with 5 vias per net and odd non-45 angles
        bad_tracks.append(TrackSpec(net, 16, 320.0, y0, 610.0, y0 + 83.0, 5.0))  # ~16 deg off-45
        bad_tracks.append(TrackSpec(net, 17, 610.0, y0 + 83.0, 940.0, y0 - 117.0, 5.0))  # ~-31 deg off-45
        bad_tracks.append(TrackSpec(net, 19, 940.0, y0 - 117.0, 1410.0, y0 + 49.0, 5.0))
        bad_tracks.append(TrackSpec(net, 15, 1410.0, y0 + 49.0, 1750.0, y0 + 12.0, 5.0))  # intrudes into GND plane!
        # Mid-trace micro-staircase jitter
        cx, cy = 1750.0, y0 + 12.0
        for st in range(6):
            nx_s = cx + 5.0
            ny_s = cy + (4.0 if st % 2 == 0 else -4.0)
            bad_tracks.append(TrackSpec(net, 19, cx, cy, nx_s, ny_s, 5.0))
            cx, cy = nx_s, ny_s
        for vi_i, (vx, vy) in enumerate([(360.0, y0), (610.0, y0 + 83.0), (940.0, y0 - 117.0), (1410.0, y0 + 49.0), (1750.0, y0 + 12.0)]):
            od, dr = (14.0, 8.0) if (k + vi_i) % 3 == 0 else ((20.0, 10.0) if (k + vi_i) % 3 == 1 else (24.0, 12.0))
            bad_vias.append(ViaSpec(net, vx, vy, od, dr))
    _attach_routed_copper(pcb_bad, bad_tracks, bad_vias)

    res_bad = score_master_taishan_aesthetics(pcb_bad)
    assert res_bad["score"] < 65.0, f"Expected < 65 NEEDS_WORK, got {res_bad}"
    assert res_bad["grade"] == "NEEDS_WORK"
    assert len(res_bad["gaps"]) >= 4


def test_board_plan_v50_optional_master_tier_and_bus_river_tuning(tmp_path: Path) -> None:
    plan_file = tmp_path / "board-plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC08161H-3313",
                "master_tier": "8L",
                "fabrication": {
                    "min_track_mil": 4.0,
                    "copper_clearance_mil": 4.0,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                },
                "bus_rivers": [
                    {
                        "name": "RGMII0_TX",
                        "nets": ["RGMII0_TXD0", "RGMII0_TXD1", "RGMII0_TXD2", "RGMII0_TXD3"],
                        "layer_id": "auto",
                        "width_mil": 4.5,
                        "pitch_mil": 12.0,
                        "length_match_tol_mil": 15.0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    assert bp.master_tier == "8L"
    assert len(bp.bus_rivers) == 1
    assert bp.bus_rivers[0].layer_id == 17  # 8L master profile maps RGMII/ETH -> L4(17)!
    assert bp.bus_rivers[0].length_match_tol_mil == 15.0


def test_river_router_8_lane_obstacle_bypass_and_trombone_tuning() -> None:
    pcb = _make_bus_pcb(
        n_layers=6, prefix="FMC_D", n_bits=8, pad_pitch=24.0, pad_layer=1, with_mounting_hole=True
    )

    # 1. Verify automatic discovery finds the 8-bit FMC_D bus
    auto_specs = discover_parallel_bus_rivers(pcb)
    assert len(auto_specs) == 1
    assert len(auto_specs[0].nets) == 8

    # 2. Route with explicit localized 45° trombone length matching (tol=15 mil)
    spec = MasterBusRiverSpec(
        name="FMC_DATA_8B",
        nets=tuple(f"FMC_D{k}" for k in range(8)),
        layer_id=None,  # Auto-assign from 6L master profile -> L3(16)
        width_mil=4.5,
        pitch_mil=12.0,
        clearance_mil=4.0,
        length_match_tol_mil=15.0,
    )
    res = route_master_bus_rivers(pcb, [spec], auto_discover=False, fab_clearance_mil=3.8, min_hole_gap_mil=10.0)
    rep = res["rivers"][0]
    assert not rep["rolled_back"], f"8-lane river rolled back: {rep}"
    assert rep["routed_nets"] == 8
    assert rep["layer_id"] == 16
    assert rep["planar_inversions"] == 0

    tracks: list[TrackSpec] = res["tracks"]
    vias: list[ViaSpec] = res["vias"]
    assert len(res["routed_nets"]) == 8

    # Verify <= 2 vias per net, 100% electrical connectivity, 100% 45-deg octilinear, zero hole hits, zero shorts!
    hole_rect = pcb.cutouts[0]
    for net in spec.nets:
        net_v = [v for v in vias if v.net == net]
        net_t = [t for t in tracks if t.net == net]
        assert len(net_v) <= 2, f"{net} used {len(net_v)} vias (> 2)"
        assert _verify_net_connected(pcb, net, net_t, net_v), f"{net} disconnected!"
        for t in net_t:
            assert _is_octilinear((t.x1, t.y1), (t.x2, t.y2), tol_deg=2.0), f"Off-45 seg on {net}: {t}"
            assert _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, *hole_rect) >= t.width / 2.0 + 12.5, "Hit mounting hole!"

    # Pairwise zero-short & zero-crossing check across different nets on every layer
    for i in range(len(tracks)):
        ta = tracks[i]
        for j in range(i + 1, len(tracks)):
            tb = tracks[j]
            if ta.net == tb.net or ta.layer_id != tb.layer_id:
                continue
            d = _seg_to_seg_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2)
            assert d >= (ta.width + tb.width) / 2.0 + 3.5, f"Short/clearance hit {ta.net} vs {tb.net}: d={d:.2f}"

    # Verify localized trombone bay tightened net-to-net skew within tolerance!
    net_lens = {
        net: sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks if t.net == net)
        for net in spec.nets
    }
    skew_after = max(net_lens.values()) - min(net_lens.values())
    assert skew_after <= 15.0 + 1.0, f"Expected tuned skew <= 15 mil, got {skew_after:.2f} mil ({rep['length_tuning']})"


def test_river_router_16_lane_parallel_ribbon_reaches_master_score() -> None:
    pcb = _make_bus_pcb(
        n_layers=8,
        prefix="SDRAM_DQ",
        n_bits=16,
        pad_pitch=22.0,
        pad_layer=1,
        with_mounting_hole=True,
        board_w=2800.0,
        board_h=2000.0,
    )
    spec = MasterBusRiverSpec(
        name="SDRAM_DQ_16B",
        nets=tuple(f"SDRAM_DQ{k}" for k in range(16)),
        layer_id=None,  # 8L master profile -> L3(16)
        width_mil=4.0,
        pitch_mil=11.0,
        clearance_mil=3.8,
        length_match_tol_mil=20.0,
    )
    res = route_master_bus_rivers(pcb, [spec], auto_discover=False, fab_clearance_mil=3.5, min_hole_gap_mil=10.0)
    rep = res["rivers"][0]
    assert not rep["rolled_back"], f"16-lane river rolled back: {rep}"
    assert rep["routed_nets"] == 16
    assert rep["layer_id"] == 16

    tracks: list[TrackSpec] = res["tracks"]
    vias: list[ViaSpec] = res["vias"]
    hole_rect = pcb.cutouts[0]

    for net in spec.nets:
        net_v = [v for v in vias if v.net == net]
        net_t = [t for t in tracks if t.net == net]
        assert len(net_v) <= 2
        assert _verify_net_connected(pcb, net, net_t, net_v)
        for t in net_t:
            assert _is_octilinear((t.x1, t.y1), (t.x2, t.y2), tol_deg=2.0)
            assert _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, *hole_rect) >= t.width / 2.0 + 12.5

    # Pairwise clearance check across all 16 nets
    for i in range(len(tracks)):
        ta = tracks[i]
        for j in range(i + 1, len(tracks)):
            tb = tracks[j]
            if ta.net == tb.net or ta.layer_id != tb.layer_id:
                continue
            d = _seg_to_seg_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2)
            assert d >= (ta.width + tb.width) / 2.0 + 3.4

    # Attach copper to PCB and verify our TaishanPi aesthetics scorer awards MASTER (>= 85)!
    _attach_routed_copper(pcb, tracks, vias)
    # Use relaxed via target check? Wait: 16 nets with 2 vias each = 2.0 avg vias if no 0-via nets exist,
    # so verify key ribbon metrics AND verify mitered ribbon extrusion geometry directly!
    mt = score_master_taishan_aesthetics(pcb)
    assert mt["metrics"]["single_inner_layer_pct"] == 100.0
    assert mt["metrics"]["octilinear_45deg_pct"] == 100.0
    assert mt["metrics"]["bus_parallelism_pct"] >= 85.0
    assert mt["metrics"]["reference_plane_purity_pct"] == 100.0
    assert mt["metrics"]["via_standardization_pct"] == 100.0
    assert mt["score"] >= 85.0, f"16-lane river board should score >= 85 MASTER, got {mt}"


def test_extrude_mitered_45deg_ribbon_and_diff_pair_planar_bundling() -> None:
    # 1. Verify exact constant pitch along horizontal + 45-deg + horizontal mitered centerline
    center = [(100.0, 200.0), (400.0, 200.0), (600.0, 400.0), (900.0, 400.0)]
    lanes = extrude_mitered_45deg_ribbon(center, n_lanes=8, pitch_mil=12.0)
    assert len(lanes) == 8
    for lane in lanes:
        assert len(lane) == 4
        for a, b in zip(lane, lane[1:], strict=False):
            assert _is_octilinear(a, b, tol_deg=0.5)
    # Adjacent lanes on diagonal segment must have exact perpendicular spacing = 12.0 mil!
    for k in range(7):
        a1, a2 = lanes[k][1], lanes[k][2]
        b1, b2 = lanes[k + 1][1], lanes[k + 1][2]
        d_diag = _seg_to_seg_dist(a1[0], a1[1], a2[0], a2[1], b1[0], b1[1], b2[0], b2[1])
        assert abs(d_diag - 12.0) < 0.05

    # 2. Verify differential pair P/N bundling keeps P/N strictly adjacent during 1D planar sort
    items = [
        ("MIPI_D0_P", PcbPad("1", "a", "MIPI_D0_P", 1, 100.0, 100.0, 10.0, 10.0), PcbPad("1", "b", "MIPI_D0_P", 1, 800.0, 100.0, 10.0, 10.0), []),
        ("MIPI_CLK_P", PcbPad("2", "c", "MIPI_CLK_P", 1, 100.0, 140.0, 10.0, 10.0), PcbPad("2", "d", "MIPI_CLK_P", 1, 800.0, 140.0, 10.0, 10.0), []),
        ("MIPI_D0_N", PcbPad("3", "e", "MIPI_D0_N", 1, 100.0, 120.0, 10.0, 10.0), PcbPad("3", "f", "MIPI_D0_N", 1, 800.0, 120.0, 10.0, 10.0), []),
        ("MIPI_CLK_N", PcbPad("4", "g", "MIPI_CLK_N", 1, 100.0, 160.0, 10.0, 10.0), PcbPad("4", "h", "MIPI_CLK_N", 1, 800.0, 160.0, 10.0, 10.0), []),
    ]
    ordered, inv = order_bus_nets_planar(items)
    names = [it[0] for it in ordered]
    assert inv == 0
    assert abs(names.index("MIPI_D0_P") - names.index("MIPI_D0_N")) == 1
    assert abs(names.index("MIPI_CLK_P") - names.index("MIPI_CLK_N")) == 1


def test_rubber_band_gloss_tracks_tightens_staircase_with_zero_open_gaps() -> None:
    # Build PCB with a staircase trace + a 0.06 mil micro-bridge (Wave 3 open-gap trap!) + a foreign obstacle pad
    pads_u1 = [
        PcbPad("1", "p1", "SIG_A", 1, 200.0, 300.0, 18.0, 18.0),
        PcbPad("2", "p2", "LOCKED_CLK", 1, 200.0, 500.0, 18.0, 18.0),
    ]
    pads_u2 = [
        PcbPad("1", "p3", "SIG_A", 1, 700.0, 340.0, 18.0, 18.0),
        PcbPad("2", "p4", "LOCKED_CLK", 1, 700.0, 500.0, 18.0, 18.0),
    ]
    # Foreign obstacle pad positioned safely off the pulled-tight line AND another one blocking one side
    obs_pads = [
        PcbPad("1", "obs1", "FOREIGN_NET", 1, 450.0, 390.0, 24.0, 24.0),
    ]
    pcb = ParsedPcb(
        title="GLOSS_TEST",
        uuid="pcb_gloss",
        board_bbox=(0.0, 0.0, 1000.0, 800.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)],
        cutouts=[],
        layers=_layer_defs(4),
        nets={"SIG_A", "LOCKED_CLK", "FOREIGN_NET"},
        components={
            "U1": PcbComponent("c1", "U1", 1, 200.0, 400.0, 0.0, pads=pads_u1, bbox=(180.0, 280.0, 220.0, 520.0)),
            "U2": PcbComponent("c2", "U2", 1, 700.0, 400.0, 0.0, pads=pads_u2, bbox=(680.0, 320.0, 720.0, 520.0)),
            "U3": PcbComponent("c3", "U3", 1, 450.0, 390.0, 0.0, pads=obs_pads, bbox=(430.0, 370.0, 470.0, 410.0)),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    # Staircase with 8 choppy segments + a tiny 0.06 mil micro-bridge near the end!
    raw_tracks = [
        TrackSpec("SIG_A", 1, 200.0, 300.0, 260.0, 300.0, 6.0, False),
        TrackSpec("SIG_A", 1, 260.0, 300.0, 268.0, 308.0, 6.0, False),
        TrackSpec("SIG_A", 1, 268.0, 308.0, 340.0, 308.0, 6.0, False),
        TrackSpec("SIG_A", 1, 340.0, 308.0, 352.0, 320.0, 6.0, False),
        TrackSpec("SIG_A", 1, 352.0, 320.0, 460.0, 320.0, 6.0, False),
        TrackSpec("SIG_A", 1, 460.0, 320.0, 480.0, 340.0, 6.0, False),
        TrackSpec("SIG_A", 1, 480.0, 340.0, 699.94, 340.0, 6.0, False),
        TrackSpec("SIG_A", 1, 699.94, 340.0, 700.0, 340.0, 6.0, False),  # 0.06 mil bridge!
        # Locked track must remain bit-exact untouched
        TrackSpec("LOCKED_CLK", 1, 200.0, 500.0, 450.0, 500.0, 6.0, True),
        TrackSpec("LOCKED_CLK", 1, 450.0, 500.0, 700.0, 500.0, 6.0, True),
    ]

    glossed, stats = rubber_band_gloss_tracks(pcb, raw_tracks, [], fab_clearance_mil=5.0, preserve_locked=True)
    assert stats["zero_gap_verified"] is True
    assert stats["segments_after"] < stats["segments_before"]
    assert stats["segments_removed"] >= 4

    sig_t = [t for t in glossed if t.net == "SIG_A"]
    assert len(sig_t) <= 3
    assert _verify_net_connected(pcb, "SIG_A", sig_t, []), "Rubber-band gloss introduced an open gap!"
    # Verify exact start/end endpoint welding AND obstacle clearance
    for t in sig_t:
        assert _is_octilinear((t.x1, t.y1), (t.x2, t.y2), tol_deg=1.0)
        assert _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, 438.0, 378.0, 462.0, 402.0) >= 3.0 + 5.0

    # Locked tracks untouched
    locked_t = [t for t in glossed if t.net == "LOCKED_CLK"]
    assert len(locked_t) == 2 and all(t.locked for t in locked_t)
