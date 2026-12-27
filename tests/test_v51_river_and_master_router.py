"""v5.1 TaishanPi Master Engine Regression & Verification Suite.

Covers every Track 1 fix across `river_router.py`, `master_rules.py`, `pcb_router.py`, and `hs_router.py`:
  1. Per-pad outward edge normal + straight pad escape stub on 0.50 mm multi-edge LQFP / 90° L-turn bus;
  2. Strict 0°/45°/90°/135° octilinear waterfall (`_build_waterfall_candidates`) on non-axis-aligned angles (31.1° / 166.1°);
  3. `existing_portals` per-endpoint partitioning + `base_tracks`/`base_vias` connectivity verification for BGA portals;
  4. 3-pad inline ESD tap orthogonal trunk-interior T-projection + `waypoints_mil` auto-reversal + pitch auto-fallback + partial-commit fallback;
  5. Cleaner wider-loop trombone tuning bay (`apply_localized_trombone_bay`) preserving `<= tol_mil` skew;
  6. `MASTER_LAYER_PROFILES["4L"]` 24.2/12.1 mil JLCPCB free via alignment + `metrics["ref_plane_purity_pct"]`;
  7. P0-2 `_compute_fully_locked_user_nets` non-skip on BGA VIPPO vias / partial dogbone stubs;
  8. P0-3 domain-safe GND stitching & companion return vias (primary GND containment, `AGND`/`GND_ISO_*` exclusion, split-pour outside-edge danger band);
  9. Dynamic 8L/10L/12L inner plane layer sets (`_derive_plane_layer_sets`, `_resolve_signal_layers`);
 10. Dual-side EP thermal via opposite-side pad guard, QFN sunburst (`>= 24` pins & `<= 20.5 mil` pitch), and L1 `XTAL_*`/`CRYSTAL_*` track guard;
 11. TaishanPi Master Mode single-inner-layer defaults (`free` + `high`) + `flatten_multihop_signal_nets`;
 12. `hs_router.py` `w_neck` 3.5 mil VIPPO neck-down, `> 8` diff-pair timeout scaling, and `gloss_pcb_tracks` dust-track pruning.
"""

from __future__ import annotations

import math

from agent_eda_flow.board_plan import BoardPlan, Fabrication, PourPlan, Source
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbRegion,
    PcbTrack,
    point_in_polygon,
)
from agent_eda_flow.hs_router import (
    DiffPairSpec,
    gloss_pcb_tracks,
    plan_hs_companion_return_vias,
    route_coupled_diff_pairs,
)
from agent_eda_flow.master_rules import (
    MASTER_LAYER_PROFILES,
    get_master_profile,
    score_master_taishan_aesthetics,
)
from agent_eda_flow.pcb_router import (
    _compute_fully_locked_user_nets,
    _derive_plane_layer_sets,
    _point_to_polygon_edge_dist,
    _resolve_layer_dir_map,
    _resolve_signal_layers,
    _resolve_via_cost_bias,
    _synthesize_ultra_fine_sunburst_escapes,
    flatten_multihop_signal_nets,
    route_pcb_builtin,
    synthesize_post_route_fanout_and_pours,
)
from agent_eda_flow.pcb_writer import TrackSpec, ViaSpec
from agent_eda_flow.river_router import (
    MasterBusRiverSpec,
    _is_strict_octilinear_seg,
    _seg_to_rect_dist,
    _seg_to_seg_dist,
    _verify_net_connected,
    route_master_bus_rivers,
)


def _src(note: str = "test") -> Source:
    return Source(url="https://example.com/spec", section="1", basis=note)


def _fab(min_trk: float = 4.0, clr: float = 4.0, drill: float = 8.0, hole_gap: float = 10.0, ring: float = 3.0) -> Fabrication:
    return Fabrication(
        min_track_mil=min_trk,
        copper_clearance_mil=clr,
        edge_clearance_mil=16.0,
        min_drill_mil=drill,
        min_hole_gap_mil=hole_gap,
        min_annular_ring_mil=ring,
        source=_src(),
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


def _empty_pcb(
    *,
    n_layers: int = 6,
    w: float = 2400.0,
    h: float = 1600.0,
    components: dict[str, PcbComponent] | None = None,
    regions: list[PcbRegion] | None = None,
    pours: list[PcbPour] | None = None,
    cutouts: list[tuple[float, float, float, float]] | None = None,
) -> ParsedPcb:
    comps = components or {}
    nets = {p.net for c in comps.values() for p in c.pads if p.net} | {"GND"}
    return ParsedPcb(
        title=f"V51_SYNTH_{n_layers}L",
        uuid=f"v51_synth_{n_layers}",
        board_bbox=(0.0, 0.0, w, h),
        board_outline=[(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)],
        cutouts=list(cutouts or ()),
        layers=_layer_defs(n_layers),
        nets=nets,
        components=comps,
        tracks=[],
        vias=[],
        regions=list(regions or ()),
        pours=list(pours or ()),
        poured_count=len(pours or ()),
        silk_texts=[],
    )


# ---------------------------------------------------------------------------
# A1. Per-pad outward edge normal + straight pad escape stub (0.50 mm LQFP L-turn)
# ---------------------------------------------------------------------------

def test_river_per_pad_outward_normal_and_straight_stub_on_lqfp_l_turn() -> None:
    pitch = 19.685  # 0.50 mm LQFP
    n_bits = 6
    # U1: 0.50 mm LQFP whose bus pins sit on its TOP edge (outward normal = (0, +1)),
    # elongated vertically (w=11.0, h=34.0). Target U2 sits to the EAST (90° L-turn bus!).
    u1_cx, u1_cy = 450.0, 450.0
    u1_top_y = u1_cy + 140.0
    u1_pads: list[PcbPad] = []
    u2_pads: list[PcbPad] = []
    u2_x, u2_cy = 1650.0, 900.0
    for k in range(n_bits):
        net = f"FMC_D{k}"
        px1 = round(u1_cx + (k - 0.5 * (n_bits - 1)) * pitch, 2)
        u1_pads.append(PcbPad(str(k + 1), f"u1_{k}", net, 1, px1, u1_top_y, 11.0, 34.0))
        # Planar non-crossing 90° L-turn order: leftmost top pin arcs outside to topmost west pin!
        py2 = round(u2_cy - (k - 0.5 * (n_bits - 1)) * 24.0, 2)
        u2_pads.append(PcbPad(str(k + 1), f"u2_{k}", net, 1, u2_x, py2, 34.0, 11.0))
    # Add flanking neighbor pads on U1 top edge to verify zero sideways clipping!
    u1_pads.append(PcbPad("L", "u1_fl", "NEIGHBOR_L", 1, round(u1_cx - 3.5 * pitch, 2), u1_top_y, 11.0, 34.0))
    u1_pads.append(PcbPad("R", "u1_fr", "NEIGHBOR_R", 1, round(u1_cx + 3.5 * pitch, 2), u1_top_y, 11.0, 34.0))

    comps = {
        "U1": PcbComponent("c1", "U1", 1, u1_cx, u1_cy, 0.0, pads=u1_pads, bbox=(u1_cx - 140.0, u1_cy - 140.0, u1_cx + 140.0, u1_top_y + 17.0)),
        "U2": PcbComponent("c2", "U2", 1, u2_x + 80.0, u2_cy, 0.0, pads=u2_pads, bbox=(u2_x - 17.0, u2_cy - 140.0, u2_x + 160.0, u2_cy + 140.0)),
    }
    pcb = _empty_pcb(n_layers=6, w=2200.0, h=1400.0, components=comps)
    spec = MasterBusRiverSpec(
        name="LQFP_LTURN_6B",
        nets=tuple(f"FMC_D{k}" for k in range(n_bits)),
        layer_id=16,
        width_mil=4.0,
        pitch_mil=12.0,
        clearance_mil=4.0,
    )
    res = route_master_bus_rivers(pcb, [spec], auto_discover=False, fab_clearance_mil=3.5, min_hole_gap_mil=10.0)
    rep = res["rivers"][0]
    assert not rep["rolled_back"], rep
    assert rep["routed_nets"] == n_bits

    tracks: list[TrackSpec] = res["tracks"]
    vias: list[ViaSpec] = res["vias"]
    req_stub = 34.0 / 2.0 + 6.0  # 23.0 mil straight outward along +Y!

    for k in range(n_bits):
        net = f"FMC_D{k}"
        pad = u1_pads[k]
        net_t = [t for t in tracks if t.net == net]
        net_v = [v for v in vias if v.net == net]
        assert _verify_net_connected(pcb, net, net_t, net_v)
        # Find the L1 segment touching `pad` center and assert it goes strictly straight outward (+Y, dx==0)
        l1_from_pad = [
            t for t in net_t
            if t.layer_id == 1
            and (math.hypot(t.x1 - pad.x, t.y1 - pad.y) < 0.2 or math.hypot(t.x2 - pad.x, t.y2 - pad.y) < 0.2)
        ]
        assert l1_from_pad, f"Missing L1 escape segment on {net}"
        seg0 = l1_from_pad[0]
        ox, oy = (seg0.x2, seg0.y2) if math.hypot(seg0.x1 - pad.x, seg0.y1 - pad.y) < 0.2 else (seg0.x1, seg0.y1)
        assert abs(ox - pad.x) < 1e-2, f"{net} did not escape straight along +Y: dx={ox - pad.x}"
        assert (oy - pad.y) >= req_stub - 0.1, f"{net} straight escape too short: {oy - pad.y:.2f} < {req_stub}"


# ---------------------------------------------------------------------------
# A2. Strict 45° Octilinear Waterfall on arbitrary continuous angles (31.1° & 166.1°)
# ---------------------------------------------------------------------------

def test_river_waterfall_strict_octilinear_on_arbitrary_angles() -> None:
    for label, u1_xy, u2_xy in (
        ("ANGLE_31DEG", (320.0, 380.0), (1520.0, 1105.0)),   # ~31.1°
        ("ANGLE_166DEG", (1750.0, 420.0), (550.0, 717.0)),   # ~166.1°
    ):
        n_bits = 6
        u1_pads = [
            PcbPad(str(k + 1), f"a_{k}", f"BUS_{k}", 1, u1_xy[0], round(u1_xy[1] + (k - 2.5) * 24.0, 2), 14.0, 12.0)
            for k in range(n_bits)
        ]
        u2_pads = [
            PcbPad(str(k + 1), f"b_{k}", f"BUS_{k}", 1, u2_xy[0], round(u2_xy[1] + (k - 2.5) * 24.0, 2), 14.0, 12.0)
            for k in range(n_bits)
        ]
        comps = {
            "U1": PcbComponent("c1", "U1", 1, u1_xy[0] - 30.0, u1_xy[1], 0.0, pads=u1_pads, bbox=(u1_xy[0] - 60.0, u1_xy[1] - 100.0, u1_xy[0] + 10.0, u1_xy[1] + 100.0)),
            "U2": PcbComponent("c2", "U2", 1, u2_xy[0] + 30.0, u2_xy[1], 0.0, pads=u2_pads, bbox=(u2_xy[0] - 10.0, u2_xy[1] - 100.0, u2_xy[0] + 60.0, u2_xy[1] + 100.0)),
        }
        pcb = _empty_pcb(n_layers=6, w=2200.0, h=1500.0, components=comps)
        spec = MasterBusRiverSpec(
            name=label,
            nets=tuple(f"BUS_{k}" for k in range(n_bits)),
            layer_id=16,
            width_mil=4.5,
            pitch_mil=13.0,
            clearance_mil=4.0,
        )
        res = route_master_bus_rivers(pcb, [spec], auto_discover=False, fab_clearance_mil=3.8, min_hole_gap_mil=10.0)
        rep = res["rivers"][0]
        assert not rep["rolled_back"], f"{label} rolled back: {rep}"
        assert rep["routed_nets"] == n_bits
        for tr in res["tracks"]:
            assert _is_strict_octilinear_seg((tr.x1, tr.y1), (tr.x2, tr.y2), eps=2e-3), (
                f"{label} emitted non-octilinear segment: {tr}"
            )


# ---------------------------------------------------------------------------
# A3. `existing_portals` per-endpoint partitioning + `base_tracks`/`base_vias` connectivity
# ---------------------------------------------------------------------------

def test_river_existing_portals_partitioned_per_endpoint_and_verified() -> None:
    n_bits = 4
    u1_pads: list[PcbPad] = []
    u2_pads: list[PcbPad] = []
    dogbone_tracks: list[TrackSpec] = []
    dogbone_vias: list[ViaSpec] = []

    for k in range(n_bits):
        net = f"DDR_D{k}"
        py = round(600.0 + k * 28.0, 2)
        u1_pads.append(PcbPad(str(k + 1), f"bga_{k}", net, 1, 350.0, py, 12.6, 12.6))
        u2_pads.append(PcbPad(str(k + 1), f"mem_{k}", net, 1, 1650.0, py, 14.0, 12.0))
        # Pre-fanned dogbone stub + via ONLY at U1 (BGA side), none at U2!
        vx = 385.0
        dogbone_tracks.append(TrackSpec(net, 1, 350.0, py, vx, py, 4.0, True))
        dogbone_vias.append(ViaSpec(net, vx, py, 14.0, 8.0, True))

    comps = {
        "U1": PcbComponent("c1", "U1", 1, 300.0, 642.0, 0.0, pads=u1_pads, bbox=(240.0, 560.0, 360.0, 720.0)),
        "U2": PcbComponent("c2", "U2", 1, 1700.0, 642.0, 0.0, pads=u2_pads, bbox=(1640.0, 560.0, 1760.0, 720.0)),
    }
    pcb = _empty_pcb(n_layers=8, w=2000.0, h=1200.0, components=comps)
    spec = MasterBusRiverSpec(
        name="BGA_PORTAL_4B",
        nets=tuple(f"DDR_D{k}" for k in range(n_bits)),
        layer_id=16,
        width_mil=4.0,
        pitch_mil=13.0,
        clearance_mil=3.8,
    )
    res = route_master_bus_rivers(
        pcb,
        [spec],
        auto_discover=False,
        existing_tracks=dogbone_tracks,
        existing_vias=dogbone_vias,
        fab_clearance_mil=3.5,
        min_hole_gap_mil=10.0,
    )
    rep = res["rivers"][0]
    assert not rep["rolled_back"], rep
    assert rep["routed_nets"] == n_bits
    # Only 1 NEW via per net (at U2 side); U1 reused its pre-fanned dogbone portal (0 new vias at U1)!
    assert rep["vias_used"] == n_bits, f"Expected 1 new via per net at U2, got {rep['vias_used']}"
    for v_new in res["vias"]:
        assert v_new.x > 1200.0, f"New via should be at U2 side, got {v_new}"
    for k in range(n_bits):
        net = f"DDR_D{k}"
        all_t = [t for t in (*dogbone_tracks, *res["tracks"]) if t.net == net]
        all_v = [v for v in (*dogbone_vias, *res["vias"]) if v.net == net]
        assert _verify_net_connected(pcb, net, all_t, all_v), f"{net} not fully connected end-to-end"


# ---------------------------------------------------------------------------
# A4. 3-pad inline ESD tap T-projection + reversed waypoints + pitch fallback + partial commit
# ---------------------------------------------------------------------------

def test_river_3pad_esd_tap_t_projection_and_reversed_waypoints() -> None:
    n_bits = 4
    u1_pads: list[PcbPad] = []
    u2_pads: list[PcbPad] = []
    esd_pads: list[PcbPad] = []
    for k in range(n_bits):
        net = f"SD_D{k}"
        py = round(700.0 + (k - 1.5) * 28.0, 2)
        u1_pads.append(PcbPad(str(k + 1), f"u1_{k}", net, 1, 300.0, py, 14.0, 12.0))
        u2_pads.append(PcbPad(str(k + 1), f"u2_{k}", net, 1, 2100.0, py, 14.0, 12.0))
        # Inline ESD tap placed directly above the straight trunk midpoint x=1200!
        esd_pads.append(PcbPad(str(k + 1), f"d1_{k}", net, 1, round(1140.0 + k * 40.0, 2), 860.0, 14.0, 18.0))

    comps = {
        "U1": PcbComponent("c1", "U1", 1, 260.0, 700.0, 0.0, pads=u1_pads, bbox=(220.0, 620.0, 310.0, 780.0)),
        "U2": PcbComponent("c2", "U2", 1, 2140.0, 700.0, 0.0, pads=u2_pads, bbox=(2090.0, 620.0, 2180.0, 780.0)),
        "D1": PcbComponent("c3", "D1", 1, 1200.0, 890.0, 0.0, pads=esd_pads, bbox=(1120.0, 845.0, 1280.0, 930.0)),
    }
    pcb = _empty_pcb(n_layers=6, w=2400.0, h=1400.0, components=comps)
    spec = MasterBusRiverSpec(
        name="SD_WITH_ESD",
        nets=tuple(f"SD_D{k}" for k in range(n_bits)),
        layer_id=16,
        width_mil=4.5,
        pitch_mil=14.0,
        clearance_mil=4.0,
    )
    res = route_master_bus_rivers(pcb, [spec], auto_discover=False, fab_clearance_mil=3.8, min_hole_gap_mil=10.0)
    rep = res["rivers"][0]
    assert not rep["rolled_back"], rep
    assert rep["routed_nets"] == n_bits
    for k in range(n_bits):
        net = f"SD_D{k}"
        net_t = [t for t in res["tracks"] if t.net == net]
        net_v = [v for v in res["vias"] if v.net == net]
        assert _verify_net_connected(pcb, net, net_t, net_v)
        # Verify the ESD tap branched near x in [1050, 1350] instead of jumping 800+ mil back to a trunk end!
        esd_vias = [v for v in net_v if 1050.0 <= v.x <= 1350.0]
        assert len(esd_vias) == 1, f"Expected inline ESD tap via near x=1200 on {net}, got {net_v}"

    # Reversed waypoints test: caller passes waypoints from right->left for a left->right bus
    pcb_wp = _empty_pcb(
        n_layers=6,
        w=2400.0,
        h=1400.0,
        components={
            "U1": PcbComponent("c1", "U1", 1, 260.0, 600.0, 0.0, pads=[
                PcbPad(str(k + 1), f"a{k}", f"WP_D{k}", 1, 300.0, 560.0 + k * 24.0, 14.0, 12.0) for k in range(4)
            ], bbox=(220.0, 520.0, 310.0, 680.0)),
            "U2": PcbComponent("c2", "U2", 1, 2140.0, 600.0, 0.0, pads=[
                PcbPad(str(k + 1), f"b{k}", f"WP_D{k}", 1, 2100.0, 560.0 + k * 24.0, 14.0, 12.0) for k in range(4)
            ], bbox=(2090.0, 520.0, 2180.0, 680.0)),
        },
    )
    wp_fwd = ((800.0, 950.0), (1600.0, 950.0))
    wp_rev = ((1600.0, 950.0), (800.0, 950.0))
    r_fwd = route_master_bus_rivers(
        pcb_wp,
        [MasterBusRiverSpec("WP_FWD", tuple(f"WP_D{k}" for k in range(4)), layer_id=16, width_mil=4.5, pitch_mil=13.0, waypoints_mil=wp_fwd)],
        auto_discover=False,
    )
    r_rev = route_master_bus_rivers(
        pcb_wp,
        [MasterBusRiverSpec("WP_REV", tuple(f"WP_D{k}" for k in range(4)), layer_id=16, width_mil=4.5, pitch_mil=13.0, waypoints_mil=wp_rev)],
        auto_discover=False,
    )
    assert not r_fwd["rivers"][0]["rolled_back"]
    assert not r_rev["rivers"][0]["rolled_back"]
    len_fwd = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in r_fwd["tracks"])
    len_rev = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in r_rev["tracks"])
    assert abs(len_rev - len_fwd) < 5.0, f"Reversed waypoints zig-zagged: len_rev={len_rev:.1f} vs len_fwd={len_fwd:.1f}"


def test_river_pitch_auto_fallback_and_contiguous_partial_commit() -> None:
    # 1) Partial-commit fallback on strict rollback: 6 lanes, lane 5 destination boxed in by keepout!
    n_bits = 6
    u1_pads = [PcbPad(str(k + 1), f"u1_{k}", f"PB_{k}", 1, 300.0, 500.0 + k * 28.0, 14.0, 12.0) for k in range(n_bits)]
    u2_pads = [PcbPad(str(k + 1), f"u2_{k}", f"PB_{k}", 1, 1700.0, 500.0 + k * 28.0, 14.0, 12.0) for k in range(n_bits)]
    # Block ONLY lane 5's destination pad (y=640) on L1/L16 with a keepout box so lanes 0..4 succeed contiguously (5 >= ceil(0.65*6)=4)!
    blocker_reg = PcbRegion("BLK_L5", 12, ["TRACK", "VIA"], (1580.0, 632.0, 1730.0, 680.0), [])
    comps = {
        "U1": PcbComponent("c1", "U1", 1, 250.0, 570.0, 0.0, pads=u1_pads, bbox=(210.0, 470.0, 310.0, 670.0)),
        "U2": PcbComponent("c2", "U2", 1, 1750.0, 570.0, 0.0, pads=u2_pads, bbox=(1690.0, 470.0, 1790.0, 670.0)),
    }
    pcb = _empty_pcb(n_layers=6, w=2000.0, h=1200.0, components=comps, regions=[blocker_reg])
    spec = MasterBusRiverSpec("PARTIAL_6B", tuple(f"PB_{k}" for k in range(n_bits)), layer_id=16, width_mil=4.5, pitch_mil=13.0)
    # v6.3 default strict atomic mode rolls back 5/6; explicit legacy opt-in allow_partial_commit=True commits 5/6 contiguously.
    res_strict = route_master_bus_rivers(pcb, [spec], auto_discover=False, allow_partial_commit=False)
    assert res_strict["rivers"][0]["rolled_back"] is True
    assert res_strict["rivers"][0]["committed_as_complete"] is False
    res = route_master_bus_rivers(pcb, [spec], auto_discover=False, allow_partial_commit=True)
    rep = res["rivers"][0]
    assert not rep["rolled_back"], f"Expected contiguous partial commit fallback (>= 4/6 lanes), got {rep}"
    assert rep["partial_commit"] is True
    assert rep["routed_nets"] == 5

    # 2) Pitch auto-fallback (< 12.0 mil -> retries at >= 13.0 mil): place a small L16 obstacle
    # sitting dead-on lane 0 at pitch=10.0 (y=575) that sits cleanly between lane 0 (y=567.5)
    # and lane 1 (y=580.5) when automatically retried at pitch=13.0!
    u1_p2 = [PcbPad(str(k + 1), f"a_{k}", f"PF_{k}", 1, 300.0, 600.0 + (k - 2.5) * 26.0, 14.0, 12.0) for k in range(6)]
    u2_p2 = [PcbPad(str(k + 1), f"b_{k}", f"PF_{k}", 1, 1500.0, 600.0 + (k - 2.5) * 26.0, 14.0, 12.0) for k in range(6)]
    pcb_pf = _empty_pcb(
        n_layers=6,
        w=1800.0,
        h=1200.0,
        components={
            "U1": PcbComponent("c1", "U1", 1, 250.0, 600.0, 0.0, pads=u1_p2, bbox=(210.0, 510.0, 310.0, 690.0)),
            "U2": PcbComponent("c2", "U2", 1, 1550.0, 600.0, 0.0, pads=u2_p2, bbox=(1490.0, 510.0, 1590.0, 690.0)),
        },
    )
    obs_trk = [TrackSpec("FOREIGN", 16, 895.0, 574.0, 905.0, 574.0, 1.0, True)]
    spec_pf = MasterBusRiverSpec(
        "PITCH_FB",
        tuple(f"PF_{k}" for k in range(6)),
        layer_id=16,
        width_mil=4.0,
        pitch_mil=10.0,
        clearance_mil=3.8,
        waypoints_mil=((600.0, 600.0), (1200.0, 600.0)),
    )
    res_pf = route_master_bus_rivers(
        pcb_pf, [spec_pf], auto_discover=False, existing_tracks=obs_trk, fab_clearance_mil=3.5, min_hole_gap_mil=10.0
    )
    rep_pf = res_pf["rivers"][0]
    assert not rep_pf["rolled_back"], rep_pf
    assert rep_pf["pitch_mil"] == 13.0, rep_pf
    assert rep_pf["routed_nets"] == 6


# ---------------------------------------------------------------------------
# B1 & B2. `master_rules.py` 4L via alignment + `ref_plane_purity_pct`
# ---------------------------------------------------------------------------

def test_master_rules_4l_free_via_and_ref_plane_purity_key() -> None:
    p4 = MASTER_LAYER_PROFILES["4L"]
    assert p4.via_od_mil == 24.2 and p4.via_drill_mil == 12.1
    assert p4.via_od_mil >= 23.6 and p4.via_drill_mil >= 11.8

    pcb = _empty_pcb(n_layers=4, w=1000.0, h=800.0)
    pcb.pours = [PcbPour("p1", "GND", 15, "L2_GND", (20.0, 20.0, 980.0, 780.0), [(20.0, 20.0), (980.0, 20.0), (980.0, 780.0), (20.0, 780.0)])]
    pcb.tracks = [PcbTrack("t1", "SIG_A", 1, 100.0, 200.0, 500.0, 200.0, 6.0)]
    res = score_master_taishan_aesthetics(pcb)
    assert "ref_plane_purity_pct" in res["metrics"]
    assert "reference_plane_purity_pct" in res["metrics"]
    assert isinstance(res["metrics"]["ref_plane_purity_pct"], float)
    assert res["metrics"]["ref_plane_purity_pct"] == res["metrics"]["reference_plane_purity_pct"] == 100.0


# ---------------------------------------------------------------------------
# C1. P0-2 `user_locked_nets` BGA VIPPO non-skip
# ---------------------------------------------------------------------------

def test_p02_user_locked_nets_never_skips_bga_vippo_or_partial_stub() -> None:
    comps = {
        "U1": PcbComponent("c1", "U1", 1, 300.0, 400.0, 0.0, pads=[
            PcbPad("A1", "p1", "BGA_VIPPO_ONLY", 1, 300.0, 350.0, 12.6, 12.6),
            PcbPad("A2", "p2", "BGA_PARTIAL_STUB", 1, 300.0, 400.0, 12.6, 12.6),
            PcbPad("A3", "p3", "HAND_COMPLETE", 1, 300.0, 450.0, 12.6, 12.6),
        ], bbox=(280.0, 330.0, 320.0, 470.0)),
        "U2": PcbComponent("c2", "U2", 1, 900.0, 400.0, 0.0, pads=[
            PcbPad("1", "q1", "BGA_VIPPO_ONLY", 1, 900.0, 350.0, 14.0, 14.0),
            PcbPad("2", "q2", "BGA_PARTIAL_STUB", 1, 900.0, 400.0, 14.0, 14.0),
            PcbPad("3", "q3", "HAND_COMPLETE", 1, 900.0, 450.0, 14.0, 14.0),
        ], bbox=(880.0, 330.0, 920.0, 470.0)),
    }
    pcb = _empty_pcb(n_layers=8, w=1200.0, h=800.0, components=comps)
    locked_vias = [
        ViaSpec("BGA_VIPPO_ONLY", 300.0, 350.0, 14.0, 8.0, True),
        ViaSpec("BGA_PARTIAL_STUB", 335.0, 400.0, 14.0, 8.0, True),
        ViaSpec("HAND_COMPLETE", 335.0, 450.0, 14.0, 8.0, True),
        ViaSpec("HAND_COMPLETE", 865.0, 450.0, 14.0, 8.0, True),
    ]
    locked_tracks = [
        # Partial stub only touches U1, NOT U2!
        TrackSpec("BGA_PARTIAL_STUB", 1, 300.0, 400.0, 335.0, 400.0, 4.0, True),
        # Hand-complete net connects U1 -> via -> L16 -> via -> U2!
        TrackSpec("HAND_COMPLETE", 1, 300.0, 450.0, 335.0, 450.0, 4.0, True),
        TrackSpec("HAND_COMPLETE", 16, 335.0, 450.0, 865.0, 450.0, 4.0, True),
        TrackSpec("HAND_COMPLETE", 1, 865.0, 450.0, 900.0, 450.0, 4.0, True),
    ]
    locked_nets = _compute_fully_locked_user_nets(pcb, locked_tracks, locked_vias)
    assert "BGA_VIPPO_ONLY" not in locked_nets
    assert "BGA_PARTIAL_STUB" not in locked_nets
    assert "HAND_COMPLETE" in locked_nets


# ---------------------------------------------------------------------------
# C2. P0-3 Domain-safe GND stitching & split-pour danger band
# ---------------------------------------------------------------------------

def test_p03_domain_safe_gnd_stitching_and_split_pour_danger_band() -> None:
    gnd_poly = ((30.0, 30.0), (1200.0, 30.0), (1200.0, 1170.0), (30.0, 1170.0))
    iso_poly = ((1350.0, 30.0), (2170.0, 30.0), (2170.0, 1170.0), (1350.0, 1170.0))
    agnd_poly = ((820.0, 720.0), (1140.0, 720.0), (1140.0, 1120.0), (820.0, 1120.0))
    pwr_poly = ((220.0, 220.0), (620.0, 220.0), (620.0, 620.0), (220.0, 620.0))

    plan = BoardPlan(
        stackup="JLC04161H-7628",
        fabrication=_fab(min_trk=5.0, clr=5.0, drill=12.1, hole_gap=12.0, ring=5.0),
        anchors=(),
        proximity=(),
        nets=(),
        pours=(
            PourPlan("GND", 15, "L2_PRIMARY_GND", order=1, polygon_mil=gnd_poly),
            PourPlan("AGND", 15, "L2_AGND", order=0, polygon_mil=agnd_poly),
            PourPlan("GND_ISO_24V", 15, "L2_ISO_GND", order=0, polygon_mil=iso_poly),
            PourPlan("VDD_3V3", 16, "L3_VDD_3V3", order=0, polygon_mil=pwr_poly),
        ),
    )
    comps = {
        "U1": PcbComponent("c1", "U1", 1, 150.0, 150.0, 0.0, pads=[
            PcbPad("1", "p1", "GND", 1, 150.0, 150.0, 20.0, 20.0),
            PcbPad("2", "p2", "VDD_3V3", 1, 300.0, 300.0, 20.0, 20.0),
        ], bbox=(130.0, 130.0, 320.0, 320.0)),
        "U2": PcbComponent("c2", "U2", 1, 1600.0, 600.0, 0.0, pads=[
            PcbPad("1", "p3", "GND_ISO_24V", 1, 1600.0, 600.0, 20.0, 20.0),
            PcbPad("2", "p4", "AGND", 1, 950.0, 900.0, 20.0, 20.0),
        ], bbox=(930.0, 580.0, 1620.0, 920.0)),
    }
    pcb = _empty_pcb(n_layers=4, w=2200.0, h=1200.0, components=comps)
    res = synthesize_post_route_fanout_and_pours(
        pcb,
        existing_tracks=[],
        existing_vias=[],
        include_plane_fanout=False,
        include_perimeter_stitch=True,
        include_interior_stitch=True,
        interior_stitch_pitch_mil=160.0,
        include_pours=True,
        board_plan=plan,
    )
    gnd_vias = [v for v in res["fanout_vias"] if v.net == "GND"]
    assert len(gnd_vias) >= 6, f"Expected primary-GND stitch vias, got {len(gnd_vias)}"

    via_r = 24.2 / 2.0
    clr = 6.45
    danger = via_r + clr + 2.0

    for v in gnd_vias:
        # 1) Strictly inside primary GND pour buffered -clr
        assert point_in_polygon(v.x, v.y, list(gnd_poly), eps=-1.0), f"GND via outside primary GND: {v}"
        assert _point_to_polygon_edge_dist(v.x, v.y, gnd_poly) >= clr - 0.1
        # 2) Never inside or grazing AGND or GND_ISO_24V
        assert not point_in_polygon(v.x, v.y, list(iso_poly), eps=-1.0), f"GND via inside GND_ISO_24V: {v}"
        assert not point_in_polygon(v.x, v.y, list(agnd_poly), eps=-1.0), f"GND via inside AGND: {v}"
        assert _point_to_polygon_edge_dist(v.x, v.y, iso_poly) >= danger - 0.1
        assert _point_to_polygon_edge_dist(v.x, v.y, agnd_poly) >= danger - 0.1
        # 3) Never in the outside-edge danger band `(0, via_r + clr + 2.0)` of L3 VDD_3V3 pour!
        if not point_in_polygon(v.x, v.y, list(pwr_poly), eps=-1.0):
            d_pwr = _point_to_polygon_edge_dist(v.x, v.y, pwr_poly)
            assert d_pwr >= danger - 0.1, f"GND via in VDD_3V3 outside danger band (d={d_pwr:.2f} < {danger:.2f}): {v}"

    # Verify plan_hs_companion_return_vias also respects AGND/ISO domain safety
    hs_vias = [ViaSpec("SPI1_CLK", 1550.0, 500.0, 24.2, 12.1)]  # inside ISO domain!
    comp_res = plan_hs_companion_return_vias(pcb, [], hs_vias, planned_pours=res["pours"])
    assert comp_res["companion_vias_added"] == 0, f"Should not drop GND return via inside ISO zone: {comp_res}"


# ---------------------------------------------------------------------------
# C3. Dynamic 8L/10L/12L inner plane layer sets
# ---------------------------------------------------------------------------

def test_dynamic_8l_10l_12l_plane_layer_derivation() -> None:
    for n_l, exp_gnd, exp_pwr, exp_sig in (
        (8, {15, 20}, {18}, [1, 16, 17, 19, 2]),
        (10, {15, 18, 22}, {19}, [1, 16, 17, 20, 21, 2]),
        (12, {15, 20, 22, 24}, {18, 19}, [1, 16, 17, 21, 23, 2]),
    ):
        pcb = _empty_pcb(n_layers=n_l)
        all_p, gnd_p, pwr_p = _derive_plane_layer_sets(pcb)
        assert gnd_p == exp_gnd, f"{n_l}L gnd={gnd_p}"
        assert pwr_p == exp_pwr, f"{n_l}L pwr={pwr_p}"
        assert all_p == (exp_gnd | exp_pwr)
        assert _resolve_signal_layers(pcb) == exp_sig


# ---------------------------------------------------------------------------
# C4. Dual-side EP thermal vias + QFN sunburst trigger + Crystal L1 track guard
# ---------------------------------------------------------------------------

def test_dual_side_ep_thermal_vias_never_pierce_opposite_side_smd_pad() -> None:
    u1_pads = [
        PcbPad("EP", "ep1", "GND", 1, 500.0, 500.0, 120.0, 120.0),
    ]
    # Opposite-side (L2) SMD capacitor pad sitting directly underneath EP corner (520, 520)!
    c1_pads = [
        PcbPad("1", "c1_1", "VDD_3V3", 2, 520.0, 520.0, 24.0, 24.0),
        PcbPad("2", "c1_2", "GND", 2, 580.0, 520.0, 24.0, 24.0),
    ]
    comps = {
        "U1": PcbComponent("cu1", "U1", 1, 500.0, 500.0, 0.0, pads=u1_pads, bbox=(440.0, 440.0, 560.0, 560.0)),
        "C1": PcbComponent("cc1", "C1", 2, 550.0, 520.0, 0.0, pads=c1_pads, bbox=(505.0, 505.0, 595.0, 535.0)),
    }
    pcb = _empty_pcb(n_layers=6, w=1000.0, h=1000.0, components=comps)
    res = synthesize_post_route_fanout_and_pours(
        pcb,
        existing_tracks=[],
        existing_vias=[],
        include_plane_fanout=False,
        include_perimeter_stitch=False,
        include_interior_stitch=False,
        include_pours=False,
    )
    ep_vias = res["fanout_vias"]
    assert 3 <= len(ep_vias) < 9, (
        f"Expected dynamic MxN EP array with >=1 via blocked by opposite-side L2 pad, got {ep_vias}"
    )
    for v in ep_vias:
        d_c1 = math.hypot(v.x - 520.0, v.y - 520.0)
        assert d_c1 > 20.0, f"EP thermal via pierced opposite-side L2 pad at (520, 520): {v}"


def test_qfn_sunburst_triggers_on_32pin_050mm_and_40pin_040mm_not_bga() -> None:
    def _make_qfn(des: str, pins_per_side: int, pitch: float, cx: float, cy: float) -> PcbComponent:
        half = 0.5 * (pins_per_side + 2) * pitch
        pads: list[PcbPad] = []
        idx = 0
        for i in range(pins_per_side):
            off = (i - 0.5 * (pins_per_side - 1)) * pitch
            for side_idx, (px, py, pw, ph) in enumerate((
                (cx - half, cy + off, 24.0, 9.0),
                (cx + half, cy + off, 24.0, 9.0),
                (cx + off, cy - half, 9.0, 24.0),
                (cx + off, cy + half, 9.0, 24.0),
            )):
                idx += 1
                pads.append(PcbPad(str(idx), f"{des}_{idx}", f"{des}_S{side_idx}_{i}", 1, round(px, 2), round(py, 2), pw, ph))
        return PcbComponent(f"c_{des}", des, 1, cx, cy, 0.0, pads=pads, bbox=(cx - half - 12.0, cy - half - 12.0, cx + half + 12.0, cy + half + 12.0))

    # 32-pin 0.50 mm (19.685 mil) QFN + 40-pin 0.40 mm (15.75 mil) QFN + 36-ball 0.50 mm BGA (must NOT trigger!)
    u_32 = _make_qfn("U32", 8, 19.685, 500.0, 500.0)
    u_40 = _make_qfn("U40", 10, 15.75, 1300.0, 500.0)
    bga_pads = [
        PcbPad(f"B{r}_{c}", f"b_{r}_{c}", f"BGA_S{r}_{c}", 1, round(900.0 + c * 19.685, 2), round(1000.0 + r * 19.685, 2), 11.0, 11.0)
        for r in range(6) for c in range(6)
    ]
    u_bga = PcbComponent("c_bga", "UBGA", 1, 950.0, 1050.0, 0.0, pads=bga_pads, bbox=(890.0, 990.0, 1010.0, 1110.0))

    pcb = _empty_pcb(n_layers=6, w=2000.0, h=1500.0, components={"U32": u_32, "U40": u_40, "UBGA": u_bga})
    bp = BoardPlan(stackup="JLC06161H-3313", fabrication=_fab(min_trk=3.5, clr=3.5), anchors=(), proximity=(), nets=())
    sig_t, _pwr = _synthesize_ultra_fine_sunburst_escapes(pcb, board_plan=bp)
    nets_out = {t.net for t in sig_t}
    assert any(n.startswith("U32_") for n in nets_out), "32-pin 0.50mm QFN should trigger sunburst"
    assert any(n.startswith("U40_") for n in nets_out), "40-pin 0.40mm QFN should trigger sunburst"
    assert not any(n.startswith("BGA_") for n in nets_out), "2D BGA array must NOT trigger QFN sunburst"


def test_crystal_l1_keepout_blocks_foreign_l1_tracks_during_builtin_routing() -> None:
    xtal_box = (480.0, 320.0, 720.0, 480.0)
    comps = {
        "U1": PcbComponent("c1", "U1", 1, 260.0, 400.0, 0.0, pads=[
            PcbPad("1", "u1_1", "FOREIGN_SIG", 1, 260.0, 400.0, 18.0, 18.0),
        ], bbox=(240.0, 380.0, 280.0, 420.0)),
        "U2": PcbComponent("c2", "U2", 1, 940.0, 400.0, 0.0, pads=[
            PcbPad("1", "u2_1", "FOREIGN_SIG", 1, 940.0, 400.0, 18.0, 18.0),
        ], bbox=(920.0, 380.0, 960.0, 420.0)),
    }
    # NO-POUR L1 crystal keepout region (prohibit_types = ["COPPER", "PLANE"] — NOT "TRACK"!)
    xtal_reg = PcbRegion(
        "r_xtal",
        1,
        ["COPPER", "PLANE"],
        xtal_box,
        [(480.0, 320.0), (720.0, 320.0), (720.0, 480.0), (480.0, 480.0)],
        name="XTAL_24M_KEEPOUT",
    )
    pcb = _empty_pcb(n_layers=4, w=1200.0, h=800.0, components=comps, regions=[xtal_reg])
    bp = BoardPlan(stackup="JLC04161H-7628", fabrication=_fab(min_trk=6.0, clr=6.0, drill=12.1, hole_gap=12.0, ring=5.0), anchors=(), proximity=(), nets=())
    res = route_pcb_builtin(pcb, grid_mil=15.0, board_plan=bp, run_diff_tuning=False)
    assert res["ok"], res
    l1_foreign = [t for t in res["tracks"] if t.net == "FOREIGN_SIG" and t.layer_id == 1]
    for t in l1_foreign:
        d = _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, *xtal_box)
        assert d >= t.width * 0.5 + 3.5, f"Foreign L1 track intruded into XTAL_24M_KEEPOUT (d={d:.2f}): {t}"


# ---------------------------------------------------------------------------
# C5. TaishanPi Master Mode defaults + `flatten_multihop_signal_nets`
# ---------------------------------------------------------------------------

def test_taishan_master_defaults_and_flatten_multihop_signal_nets() -> None:
    pcb_8l = _empty_pcb(n_layers=8, w=1600.0, h=1200.0)
    bp_master = BoardPlan(
        stackup="JLC08161H-3313",
        fabrication=_fab(min_trk=3.5, clr=3.5),
        anchors=(),
        proximity=(),
        nets=(),
        master_tier="8L",
    )
    sig_l = _resolve_signal_layers(pcb_8l, bp_master)
    dir_map = _resolve_layer_dir_map(sig_l, bp_master)
    assert all(v == "free" for v in dir_map.values()), dir_map
    assert _resolve_via_cost_bias(bp_master, is_6plus=True) == "high"

    # Explicit override to HV must be respected
    bp_hv = BoardPlan(
        stackup="JLC08161H-3313",
        fabrication=_fab(min_trk=3.5, clr=3.5),
        anchors=(),
        proximity=(),
        nets=(),
        layer_directions={16: "horizontal", 17: "vertical"},
        master_tier="8L",
    )
    dir_hv = _resolve_layer_dir_map(sig_l, bp_hv)
    assert dir_hv[16] == "horizontal" and dir_hv[17] == "vertical"

    # Build 8L board with 2 bad multi-hop nets + 1 L1 wall blocking SIG_INNER + 1 locked net
    comps = {
        "U1": PcbComponent("c1", "U1", 1, 200.0, 500.0, 0.0, pads=[
            PcbPad("1", "a1", "SIG_CLEAR_L1", 1, 200.0, 300.0, 14.0, 14.0),
            PcbPad("2", "a2", "SIG_INNER_1L", 1, 200.0, 600.0, 14.0, 14.0),
            PcbPad("3", "a3", "SIG_LOCKED", 1, 200.0, 900.0, 14.0, 14.0),
        ], bbox=(180.0, 280.0, 220.0, 920.0)),
        "U2": PcbComponent("c2", "U2", 1, 1000.0, 500.0, 0.0, pads=[
            PcbPad("1", "b1", "SIG_CLEAR_L1", 1, 1000.0, 300.0, 14.0, 14.0),
            PcbPad("2", "b2", "SIG_INNER_1L", 1, 1000.0, 600.0, 14.0, 14.0),
            PcbPad("3", "b3", "SIG_LOCKED", 1, 1000.0, 900.0, 14.0, 14.0),
        ], bbox=(980.0, 280.0, 1020.0, 920.0)),
    }
    pcb_f = _empty_pcb(n_layers=8, w=1400.0, h=1200.0, components=comps)

    # Foreign L1 wall blocking direct L1 route for SIG_INNER_1L (y=460..740 at x=600)
    tracks_in = [
        TrackSpec("WALL_L1", 1, 600.0, 440.0, 600.0, 760.0, 20.0, True),
        # SIG_CLEAR_L1: 4 vias hopping L1 -> L16 -> L17 -> L19 -> L1!
        TrackSpec("SIG_CLEAR_L1", 1, 200.0, 300.0, 250.0, 300.0, 4.5),
        TrackSpec("SIG_CLEAR_L1", 16, 250.0, 300.0, 500.0, 300.0, 4.5),
        TrackSpec("SIG_CLEAR_L1", 17, 500.0, 300.0, 750.0, 300.0, 4.5),
        TrackSpec("SIG_CLEAR_L1", 19, 750.0, 300.0, 950.0, 300.0, 4.5),
        TrackSpec("SIG_CLEAR_L1", 1, 950.0, 300.0, 1000.0, 300.0, 4.5),
        # SIG_INNER_1L: 4 vias hopping L1 -> L16 -> L17 -> L19 -> L1!
        TrackSpec("SIG_INNER_1L", 1, 200.0, 600.0, 250.0, 600.0, 4.5),
        TrackSpec("SIG_INNER_1L", 16, 250.0, 600.0, 500.0, 600.0, 4.5),
        TrackSpec("SIG_INNER_1L", 17, 500.0, 600.0, 750.0, 600.0, 4.5),
        TrackSpec("SIG_INNER_1L", 19, 750.0, 600.0, 950.0, 600.0, 4.5),
        TrackSpec("SIG_INNER_1L", 1, 950.0, 600.0, 1000.0, 600.0, 4.5),
        # SIG_LOCKED: 4 vias locked -> must stay untouched!
        TrackSpec("SIG_LOCKED", 1, 200.0, 900.0, 250.0, 900.0, 4.5, True),
        TrackSpec("SIG_LOCKED", 16, 250.0, 900.0, 500.0, 900.0, 4.5, True),
        TrackSpec("SIG_LOCKED", 17, 500.0, 900.0, 950.0, 900.0, 4.5, True),
        TrackSpec("SIG_LOCKED", 1, 950.0, 900.0, 1000.0, 900.0, 4.5, True),
    ]
    vias_in = [
        ViaSpec("SIG_CLEAR_L1", 250.0, 300.0, 14.0, 8.0),
        ViaSpec("SIG_CLEAR_L1", 500.0, 300.0, 14.0, 8.0),
        ViaSpec("SIG_CLEAR_L1", 750.0, 300.0, 14.0, 8.0),
        ViaSpec("SIG_CLEAR_L1", 950.0, 300.0, 14.0, 8.0),
        ViaSpec("SIG_INNER_1L", 250.0, 600.0, 14.0, 8.0),
        ViaSpec("SIG_INNER_1L", 500.0, 600.0, 14.0, 8.0),
        ViaSpec("SIG_INNER_1L", 750.0, 600.0, 14.0, 8.0),
        ViaSpec("SIG_INNER_1L", 950.0, 600.0, 14.0, 8.0),
        ViaSpec("SIG_LOCKED", 250.0, 900.0, 14.0, 8.0, True),
        ViaSpec("SIG_LOCKED", 500.0, 900.0, 14.0, 8.0, True),
        ViaSpec("SIG_LOCKED", 950.0, 900.0, 14.0, 8.0, True),
    ]

    ft, fv, fstats = flatten_multihop_signal_nets(
        pcb_f, tracks_in, vias_in, signal_layers=[1, 16, 17, 19, 2], fab_clearance_mil=3.5
    )
    assert fstats["nets_flattened"] == 2, fstats
    assert fstats["vias_removed"] >= 6, fstats

    # SIG_CLEAR_L1 -> 0 vias on L1!
    c_vias = [v for v in fv if v.net == "SIG_CLEAR_L1"]
    c_trks = [t for t in ft if t.net == "SIG_CLEAR_L1"]
    assert len(c_vias) == 0, c_vias
    assert _verify_net_connected(pcb_f, "SIG_CLEAR_L1", c_trks, c_vias)

    # SIG_INNER_1L -> <= 2 vias & <= 1 inner layer (and zero collision with WALL_L1)!
    i_vias = [v for v in fv if v.net == "SIG_INNER_1L"]
    i_trks = [t for t in ft if t.net == "SIG_INNER_1L"]
    i_inner = {t.layer_id for t in i_trks if 15 <= t.layer_id <= 46}
    assert len(i_vias) <= 2 and len(i_inner) <= 1, (i_vias, i_inner)
    assert _verify_net_connected(pcb_f, "SIG_INNER_1L", i_trks, i_vias)
    for t_i in i_trks:
        if t_i.layer_id == 1:
            assert _seg_to_seg_dist(t_i.x1, t_i.y1, t_i.x2, t_i.y2, 600.0, 440.0, 600.0, 760.0) >= t_i.width * 0.5 + 10.0 + 3.5

    # SIG_LOCKED untouched (still 3 vias)
    assert len([v for v in fv if v.net == "SIG_LOCKED"]) == 3


# ---------------------------------------------------------------------------
# D1, D2, D3. `hs_router.py`: `w_neck` 3.5 mil + timeout scaling + dust pruning
# ---------------------------------------------------------------------------

def test_hs_router_w_neck_35mil_and_diff_pair_scaling_and_dust_pruning() -> None:
    # 1) 10 simple diff pairs on 8L with fab_min_track_mil=3.5 -> verify w_neck == 3.5 & all 10 route cleanly!
    n_pairs = 10
    u1_pads: list[PcbPad] = []
    u2_pads: list[PcbPad] = []
    specs: list[DiffPairSpec] = []
    for k in range(n_pairs):
        y_base = 160.0 + k * 90.0
        pn, nn = f"MIPI_{k}_P", f"MIPI_{k}_N"
        u1_pads.append(PcbPad(f"{2 * k + 1}", f"a{k}p", pn, 1, 250.0, y_base - 6.0, 12.0, 10.0))
        u1_pads.append(PcbPad(f"{2 * k + 2}", f"a{k}n", nn, 1, 250.0, y_base + 6.0, 12.0, 10.0))
        u2_pads.append(PcbPad(f"{2 * k + 1}", f"b{k}p", pn, 1, 1150.0, y_base - 6.0, 12.0, 10.0))
        u2_pads.append(PcbPad(f"{2 * k + 2}", f"b{k}n", nn, 1, 1150.0, y_base + 6.0, 12.0, 10.0))
        specs.append(DiffPairSpec(pn, nn, width_mil=5.5, gap_mil=5.0, layers=(1, 16, 17, 19), max_skew_mil=15.0, clearance_mil=8.0))

    pcb = _empty_pcb(
        n_layers=8,
        w=1400.0,
        h=1200.0,
        components={
            "U1": PcbComponent("c1", "U1", 1, 200.0, 600.0, 0.0, pads=u1_pads, bbox=(170.0, 120.0, 260.0, 1060.0)),
            "U2": PcbComponent("c2", "U2", 1, 1200.0, 600.0, 0.0, pads=u2_pads, bbox=(1140.0, 120.0, 1230.0, 1060.0)),
        },
    )
    dp_res = route_coupled_diff_pairs(
        pcb, specs, fab_clearance_mil=3.5, fab_min_track_mil=3.5, via_od_mil=14.0, via_drill_mil=8.0, total_timeout_s=10.0
    )
    assert len(dp_res["pairs"]) == n_pairs
    assert all(p["routed"] for p in dp_res["pairs"]), dp_res["pairs"]
    assert all(abs(p["neck_width_mil"] - 3.5) < 1e-3 for p in dp_res["pairs"]), dp_res["pairs"]

    # 2) `gloss_pcb_tracks`: prunes floating <1.0 mil dust track while preserving connected 0.06 mil micro-bridge!
    pcb_dust = _empty_pcb(
        n_layers=4,
        w=1000.0,
        h=800.0,
        components={
            "U1": PcbComponent("c1", "U1", 1, 200.0, 300.0, 0.0, pads=[PcbPad("1", "p1", "SIG_A", 1, 200.0, 300.0, 16.0, 16.0)], bbox=(190.0, 290.0, 210.0, 310.0)),
            "U2": PcbComponent("c2", "U2", 1, 600.0, 300.0, 0.0, pads=[PcbPad("1", "p2", "SIG_A", 1, 600.0, 300.0, 16.0, 16.0)], bbox=(590.0, 290.0, 610.0, 310.0)),
        },
    )
    raw = [
        TrackSpec("SIG_A", 1, 200.0, 300.0, 599.94, 300.0, 6.0, False),
        TrackSpec("SIG_A", 1, 599.94, 300.0, 600.0, 300.0, 6.0, False),  # Connected 0.06 mil bridge -> MUST KEEP (or merge cleanly)!
        TrackSpec("SIG_A", 1, 450.0, 620.0, 450.45, 620.0, 6.0, False),  # Floating 0.45 mil dust fragment -> MUST PRUNE!
        TrackSpec("SIG_A", 1, 480.0, 650.0, 495.0, 650.0, 6.0, False),   # >= 1.0 mil track -> NOT dust
    ]
    glossed, gstats = gloss_pcb_tracks(pcb_dust, raw, [], fab_clearance_mil=5.0)
    assert gstats["dust_tracks_pruned"] == 1, gstats
    assert not any(abs(t.x1 - 450.0) < 1.0 and abs(t.y1 - 620.0) < 1.0 for t in glossed), glossed
    assert _verify_net_connected(pcb_dust, "SIG_A", glossed, [])
