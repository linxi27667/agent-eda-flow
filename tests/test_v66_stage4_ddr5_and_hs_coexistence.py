"""AgentEDA-Flow v6.6 Stage 4 unit & regression tests (positive & negative cases):
  1. `bga_fanout.plan_fine_pitch_perimeter_fanout` (100% sawtooth fanout on 0.5 mm FPC, P4=0).
  2. `pcb_placer.clear_fine_pitch_hs_escape_halos`, `decongest_interface_series_passive_banks`,
     and `legalize_inter_component_pad_clearances` (0 pad collisions, locked_refs respected, P4=0).
  3. `river_router.order_interface_groups_for_bga_waterfall` (wrap-around priority & inside-turn
     concentric waterfall ordering on shared BGA edge).
  4. `river_router.negotiate_group_coexistence` (positive cross-group PathFinder rip-up preserving
     immutable prefix; negative strict atomic rollback on blocked corridor; non-BGA 64-pin linear
     M.2 connector never falsely snapped to host BGA portals).
  5. `pcb_router._compute_component_pad_gaps` O(N) spatial hash exact equivalence on >48-pad BGA
     and `_build_fine_grid_static_cache` consistency.
"""
from __future__ import annotations

import math

from agent_eda_flow import bga_fanout, interface_topology, pcb_placer, pcb_router, river_router
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbTrack, PcbVia
from agent_eda_flow.pcb_writer import TrackSpec, ViaSpec


def _pad(
    ref: str,
    num: str,
    net: str,
    x: float,
    y: float,
    w: float = 12.0,
    h: float = 28.0,
    layer_id: int = 1,
) -> PcbPad:
    return PcbPad(
        num=num,
        elem_id=f"e_{ref}_{num}",
        net=net,
        layer_id=layer_id,
        x=x,
        y=y,
        width=w,
        height=h,
        hole_d=0.0,
    )


def _comp(
    ref: str,
    x: float,
    y: float,
    pads: list[PcbPad],
    *,
    layer_id: int = 1,
    angle: float = 0.0,
    value: str = "",
    footprint_name: str = "SMD",
) -> PcbComponent:
    xs = [p.x - 0.5 * p.width for p in pads] + [p.x + 0.5 * p.width for p in pads]
    ys = [p.y - 0.5 * p.height for p in pads] + [p.y + 0.5 * p.height for p in pads]
    return PcbComponent(
        comp_id=f"c_{ref}",
        designator=ref,
        value=value,
        footprint_name=footprint_name,
        layer_id=layer_id,
        x=x,
        y=y,
        angle=angle,
        pads=pads,
        bbox=(min(xs), min(ys), max(xs), max(ys)),
    )


def _pcb_8l(
    components: dict[str, PcbComponent],
    *,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
) -> ParsedPcb:
    nets = {p.net for c in components.values() for p in c.pads if p.net}
    return ParsedPcb(
        title="stage4_unit_test",
        uuid="u_stage4",
        board_bbox=(0.0, 0.0, 2600.0, 2000.0),
        board_outline=[(0.0, 0.0), (2600.0, 0.0), (2600.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers={
            1: {"id": 1, "name": "TopLayer", "type": "SIGNAL", "enabled": True},
            15: {"id": 15, "name": "GND02", "type": "INNER_PLANE", "enabled": True},
            16: {"id": 16, "name": "S03", "type": "SIGNAL", "enabled": True},
            17: {"id": 17, "name": "S04", "type": "SIGNAL", "enabled": True},
            18: {"id": 18, "name": "PWR05", "type": "INNER_PLANE", "enabled": True},
            21: {"id": 21, "name": "S06", "type": "SIGNAL", "enabled": True},
            23: {"id": 23, "name": "S07", "type": "SIGNAL", "enabled": True},
            2: {"id": 2, "name": "BottomLayer", "type": "SIGNAL", "enabled": True},
        },
        nets=nets,
        components=components,
        tracks=list(tracks or []),
        vias=list(vias or []),
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_v66_stage4_fine_pitch_perimeter_fanout_100pct_and_p4_clean() -> None:
    """0.5 mm (19.685 mil) 16-pin FPC fans 100% of targeted signal pins in sawtooth stagger with P4=0."""
    fpc_pads = [
        _pad("FPC1", str(i + 1), f"MIPI_D{i}" if i % 2 == 0 else f"MIPI_D{i - 1}_N", 2300.0, 600.0 + i * 19.685, 36.0, 11.0, 1)
        for i in range(16)
    ]
    fpc = _comp("FPC1", 2320.0, 750.0, fpc_pads, footprint_name="FPC_05MM_16P")
    r_near = _comp(
        "R10",
        2150.0,
        750.0,
        [_pad("R10", "1", "AUX_A", 2138.0, 750.0, 16.0, 18.0, 1), _pad("R10", "2", "AUX_B", 2162.0, 750.0, 16.0, 18.0, 1)],
        footprint_name="R0402",
    )
    pcb = _pcb_8l({"FPC1": fpc, "R10": r_near})
    targets = {p.net for p in fpc_pads}
    res = bga_fanout.plan_fine_pitch_perimeter_fanout(
        pcb,
        target_nets=targets,
        via_od_mil=14.0,
        via_drill_mil=8.0,
        trace_width_mil=3.5,
        clearance_mil=3.58,
        min_hole_gap_mil=9.0,
        min_smd_via_dam_mil=5.5,
    )
    assert res["stats"]["components_fanned"] == 1
    assert res["stats"]["pins_fanned"] == 16, f"Expected 16/16 pins fanned, got {res['stats']}"
    assert len(res["vias"]) == 16
    p4_r = pcb_placer.check_ordinary_smd_pad_via_p4(
        r_near, r_near.x, r_near.y, r_near.angle, r_near.layer_id, res["vias"], min_smd_via_dam_mil=5.5
    )
    assert p4_r["ok"], f"Perimeter fanout violated P4 on R10: {p4_r}"


def test_v66_stage4_halo_cleaner_and_pad_legalizer_clear_collisions() -> None:
    """Escape halo cleaner evicts passives blocking a fine-pitch apron and legalizer resolves pad collisions."""
    fpc_pads = [
        _pad("FPC2", str(i + 1), f"HDMI_D{i}", 2100.0, 500.0 + i * 19.685, 36.0, 11.0, 1)
        for i in range(16)
    ]
    fpc = _comp("FPC2", 2120.0, 650.0, fpc_pads, footprint_name="FPC_05MM_16P")
    # Place two colliding passives right inside FPC2's east escape apron (`x=2120..2208`)!
    c1 = _comp(
        "C1",
        2160.0,
        620.0,
        [_pad("C1", "1", "AUX1", 2148.0, 620.0, 18.0, 20.0, 1), _pad("C1", "2", "GND", 2172.0, 620.0, 18.0, 20.0, 1)],
        footprint_name="C0402",
    )
    c2 = _comp(
        "C2",
        2162.0,
        622.0,
        [_pad("C2", "1", "AUX2", 2150.0, 622.0, 18.0, 20.0, 1), _pad("C2", "2", "GND", 2174.0, 622.0, 18.0, 20.0, 1)],
        footprint_name="C0402",
    )
    pcb = _pcb_8l({"FPC2": fpc, "C1": c1, "C2": c2})
    halo = pcb_placer.clear_fine_pitch_hs_escape_halos(
        pcb,
        {p.net for p in fpc_pads},
        locked_refs={"FPC2"},
        apron_depth_mil=90.0,
        min_smd_via_dam_mil=5.5,
    )
    assert len(halo["escape_aprons"]) >= 1
    assert halo["moved_count"] >= 1, f"Expected halo blockers evicted, got {halo}"

    leg = pcb_placer.legalize_inter_component_pad_clearances(
        pcb,
        locked_refs={"FPC2"},
        min_pad_gap_mil=5.0,
        assembly_margin_mil=8.0,
        min_smd_via_dam_mil=5.5,
    )
    assert leg["before_collisions"] >= 1
    assert leg["after_collisions"] == 0, f"Expected 0 remaining collisions, got {leg}"


def test_v66_stage4_bga_waterfall_group_ordering_wrap_and_inside_turn() -> None:
    """Wrap-around groups precede front-facing buses; same-edge East-turning groups sort rightmost-first."""
    bga_pads: list[PcbPad] = []
    for r in range(8):
        for c in range(8):
            net = "GND"
            if r == 7 and c in (1, 2):
                net = f"LEFT_EAST_{c}"
            elif r == 7 and c in (5, 6):
                net = f"RIGHT_EAST_{c}"
            elif c == 0 and r in (2, 3):
                net = f"WRAP_WEST_{r}"
            elif c == 0 and r in (5, 6):
                net = f"FRONT_WEST_{r}"
            bga_pads.append(_pad("U1", f"P{r}_{c}", net, 1000.0 + c * 25.0, 800.0 + r * 25.0, 12.0, 12.0, 1))
    u1 = _comp("U1", 1087.5, 887.5, bga_pads, footprint_name="BGA64")

    # Targets:
    # - RIGHT_EAST: North-East (x=2200, y=500) -> turns East from x=1125..1150 (inside turn!)
    # - LEFT_EAST:  North-East (x=2200, y=500) -> turns East from x=1025..1050 (outside turn!)
    # - WRAP_WEST:  exits West edge (x=1000), target is East behind U1 (x=2100, y=1400)!
    # - FRONT_WEST: exits West edge (x=1000), target is straight West (x=300, y=950)!
    t_re = _comp("J1", 2200.0, 500.0, [_pad("J1", "1", "RIGHT_EAST_5", 2200.0, 490.0, 14.0, 14.0), _pad("J1", "2", "RIGHT_EAST_6", 2200.0, 510.0, 14.0, 14.0)])
    t_le = _comp("J2", 2200.0, 620.0, [_pad("J2", "1", "LEFT_EAST_1", 2200.0, 610.0, 14.0, 14.0), _pad("J2", "2", "LEFT_EAST_2", 2200.0, 630.0, 14.0, 14.0)])
    t_ww = _comp("J3", 2100.0, 1400.0, [_pad("J3", "1", "WRAP_WEST_2", 2100.0, 1390.0, 14.0, 14.0), _pad("J3", "2", "WRAP_WEST_3", 2100.0, 1410.0, 14.0, 14.0)])
    t_fw = _comp("J4", 300.0, 950.0, [_pad("J4", "1", "FRONT_WEST_5", 300.0, 940.0, 14.0, 14.0), _pad("J4", "2", "FRONT_WEST_6", 300.0, 960.0, 14.0, 14.0)])
    pcb = _pcb_8l({"U1": u1, "J1": t_re, "J2": t_le, "J3": t_ww, "J4": t_fw})

    portals = {
        "LEFT_EAST_1": [(23, 1025.0, 985.0)],
        "LEFT_EAST_2": [(23, 1050.0, 985.0)],
        "RIGHT_EAST_5": [(23, 1125.0, 985.0)],
        "RIGHT_EAST_6": [(23, 1150.0, 985.0)],
        "WRAP_WEST_2": [(21, 990.0, 850.0)],
        "WRAP_WEST_3": [(21, 990.0, 875.0)],
        "FRONT_WEST_5": [(21, 990.0, 925.0)],
        "FRONT_WEST_6": [(21, 990.0, 950.0)],
    }

    class _Grp:
        def __init__(self, name: str, nets: list[str]) -> None:
            self.name = name
            self.copper_nets = nets

    grps = [
        _Grp("FRONT_WEST", ["FRONT_WEST_5", "FRONT_WEST_6"]),
        _Grp("LEFT_EAST", ["LEFT_EAST_1", "LEFT_EAST_2"]),
        _Grp("RIGHT_EAST", ["RIGHT_EAST_5", "RIGHT_EAST_6"]),
        _Grp("WRAP_WEST", ["WRAP_WEST_2", "WRAP_WEST_3"]),
    ]
    ordered = [g.name for g in river_router.order_interface_groups_for_bga_waterfall(pcb, grps, portals)]
    assert ordered.index("RIGHT_EAST") < ordered.index("LEFT_EAST"), f"Inside-turn RIGHT_EAST must precede LEFT_EAST: {ordered}"
    assert ordered.index("WRAP_WEST") < ordered.index("FRONT_WEST"), f"Wrap-around WRAP_WEST must precede FRONT_WEST: {ordered}"


def test_v66_stage4_negotiate_coexistence_commit_rollback_and_non_bga_connector() -> None:
    """Negotiate_group_coexistence commits cleanly with 64-pin linear connector, preserves prefix, and rolls back atomically."""
    # Linear 64-pin M.2 connector (`>= 48` pads, only 2 distinct X columns -> NOT a 2D BGA!)
    m2_pads = [
        _pad("CN9", str(i + 1), "SIG_0" if i == 0 else ("SIG_1" if i == 2 else "GND"), 400.0 + (i % 2) * 50.0, 400.0 + (i // 2) * 20.0, 12.0, 12.0, 1)
        for i in range(64)
    ]
    cn9 = _comp("CN9", 425.0, 720.0, m2_pads, footprint_name="M2_64P")
    # 8x8 real BGA host
    bga_pads = [
        _pad("U1", f"B{r}_{c}", "SIG_0" if (r, c) == (0, 0) else ("SIG_1" if (r, c) == (1, 0) else "GND"), 1400.0 + c * 25.0, 500.0 + r * 25.0, 12.0, 12.0, 1)
        for r in range(8)
        for c in range(8)
    ]
    u1 = _comp("U1", 1487.5, 587.5, bga_pads, footprint_name="BGA64")
    pcb = _pcb_8l({"CN9": cn9, "U1": u1})

    # Pre-existing locked BGA VIPPO vias + inner-layer portal stubs on U1 only
    imm_t = [
        TrackSpec("SIG_0", 16, 1400.0, 500.0, 1385.0, 500.0, 3.5, True),
        TrackSpec("SIG_1", 16, 1400.0, 525.0, 1385.0, 525.0, 3.5, True),
    ]
    imm_v = [
        ViaSpec("SIG_0", 1400.0, 500.0, 14.0, 8.0, True),
        ViaSpec("SIG_1", 1400.0, 525.0, 14.0, 8.0, True),
    ]
    portals = {
        "SIG_0": [(16, 1385.0, 500.0)],
        "SIG_1": [(16, 1385.0, 525.0)],
    }

    res_ok = river_router.negotiate_group_coexistence(
        pcb,
        ["SIG_0", "SIG_1"],
        imm_t,
        imm_v,
        immutable_track_prefix=len(imm_t),
        immutable_via_prefix=len(imm_v),
        bga_portals=portals,
        width_mil=3.5,
        clearance_mil=3.5,
        signal_layers=(1, 16, 17, 21, 23, 2),
        budget_s=15.0,
    )
    assert res_ok["ok"] is True, f"Expected clean commit to linear 64-pin connector CN9, got {res_ok}"
    assert res_ok["tracks"][: len(imm_t)] == imm_t
    assert res_ok["vias"][: len(imm_v)] == imm_v

    # Negative: solid cutout across board forces strict atomic rollback (`ok=False`)
    pcb_blk = _pcb_8l({"CN9": cn9, "U1": u1})
    pcb_blk.cutouts = [(900.0, 0.0, 960.0, 2000.0)]
    res_fail = river_router.negotiate_group_coexistence(
        pcb_blk,
        ["SIG_0", "SIG_1"],
        imm_t,
        imm_v,
        immutable_track_prefix=len(imm_t),
        immutable_via_prefix=len(imm_v),
        bga_portals=portals,
        width_mil=3.5,
        clearance_mil=3.5,
        signal_layers=(1, 16, 17, 21, 23, 2),
        budget_s=8.0,
    )
    assert res_fail["ok"] is False
    assert "tracks" not in res_fail


def test_v66_stage4_spatial_pad_gaps_exact_equivalence_on_large_bga() -> None:
    """O(N) spatial-hashed `_compute_component_pad_gaps` matches brute-force O(N^2) on 10x10 BGA."""
    pads = [
        _pad("U99", f"R{r}C{c}", f"N_{r}_{c}", 500.0 + c * 25.59, 500.0 + r * 25.59, 11.81, 11.81, 1)
        for r in range(10)
        for c in range(10)
    ]
    u99 = _comp("U99", 615.0, 615.0, pads, footprint_name="BGA100")
    pcb = _pcb_8l({"U99": u99})
    gaps = pcb_router._compute_component_pad_gaps(pcb)
    sc = pcb_router._build_fine_grid_static_cache(pcb, is_ultra_fine=True)
    assert len(gaps) == 100
    assert len(sc["bga_bboxes_all"]) == 1
    expected_gap = 25.59 - 11.81
    for p in pads:
        assert math.isclose(gaps[id(p)], expected_gap, abs_tol=1e-6)
        assert math.isclose(sc["pad_gaps"][id(p)], expected_gap, abs_tol=1e-6)
    _ = interface_topology  # keep module smoke-imported


def test_v66_stage4_bga_escape_via_collar_opener_preserves_belly_caps() -> None:
    """Collar opener nudges exterior bulk power/GND caps out of BGA escape apron while preserving interior belly caps."""
    bga_pads = [
        _pad("U1", f"B{r}_{c}", f"SIG_{r}_{c}" if r == 9 else "GND", 1000.0 + c * 25.59, 800.0 + r * 25.59, 11.81, 11.81, 1)
        for r in range(10)
        for c in range(10)
    ]
    u1 = _comp("U1", 1115.0, 915.0, bga_pads, footprint_name="BGA100")
    # Interior belly cap (strictly inside U1 bbox -> MUST NOT MOVE!)
    c_belly = _comp(
        "C10",
        1115.0,
        915.0,
        [_pad("C10", "1", "VDD_CORE", 1105.0, 915.0, 12.0, 12.0, 2), _pad("C10", "2", "GND", 1125.0, 915.0, 12.0, 12.0, 2)],
        layer_id=2,
        footprint_name="C0201",
    )
    # Exterior bulk cap blocking North escape collar of U1 (y = 1055, just outside y_max = 1036!)
    c_ext = _comp(
        "C20",
        1115.0,
        1055.0,
        [_pad("C20", "1", "VCC_3V3", 1099.0, 1055.0, 24.0, 24.0, 2), _pad("C20", "2", "GND", 1131.0, 1055.0, 24.0, 24.0, 2)],
        layer_id=2,
        footprint_name="C0603",
    )
    pcb = _pcb_8l({"U1": u1, "C10": c_belly, "C20": c_ext})
    portals = {f"SIG_9_{c}": [(21, 1000.0 + c * 25.59, 1036.0)] for c in range(10)}
    res = pcb_placer.open_bga_signal_escape_via_collars(
        pcb,
        bga_portals=portals,
        locked_refs={"U1"},
        collar_depth_mil=80.0,
        min_smd_via_dam_mil=5.5,
    )
    moved_refs = set(res["moved_refs"])
    assert "C20" in moved_refs, f"Exterior bulk cap C20 should be nudged out of collar: {res}"
    assert "C10" not in moved_refs, f"Interior belly cap C10 must NEVER be moved: {res}"


def test_v66_stage4_multinet_pathfinder_and_mincut_negotiation_positive_and_negative() -> None:
    """Multi-Net PathFinder resolves crossing nets cleanly (0 conflicts, 0 cleanup); Min-Cut closes blocked net; cutout fails closed."""
    # 4 crossing nets on 2 signal layers (`L16, L17`) with pads on L1 + 0201 passive near middle for P4 check
    comps: dict[str, PcbComponent] = {}
    edges: list[tuple[str, PcbPad, PcbPad, float]] = []
    # Pair A/B cross Pair C/D inside a narrow corridor
    specs = [
        ("N_H1", (400.0, 800.0), (1400.0, 860.0)),
        ("N_H2", (400.0, 840.0), (1400.0, 820.0)),
        ("N_V1", (880.0, 500.0), (940.0, 1200.0)),
        ("N_V2", (920.0, 500.0), (880.0, 1200.0)),
    ]
    for idx, (nk, (x1, y1), (x2, y2)) in enumerate(specs):
        p1 = _pad(f"PA{idx}", "1", nk, x1, y1, 16.0, 16.0, 1)
        p2 = _pad(f"PB{idx}", "1", nk, x2, y2, 16.0, 16.0, 1)
        comps[f"PA{idx}"] = _comp(f"PA{idx}", x1, y1, [p1])
        comps[f"PB{idx}"] = _comp(f"PB{idx}", x2, y2, [p2])
        edges.append((nk, p1, p2, 3.5))
    r_mid = _comp(
        "R50",
        900.0,
        830.0,
        [_pad("R50", "1", "AUX_L", 888.0, 830.0, 14.0, 14.0, 1), _pad("R50", "2", "AUX_R", 912.0, 830.0, 14.0, 14.0, 1)],
        footprint_name="R0402",
    )
    comps["R50"] = r_mid
    pcb = _pcb_8l(comps)
    all_pads = [p for c in pcb.components.values() for p in c.pads]

    # Positive 1: Multi-Net PathFinder resolves all 4 crossing nets cleanly with P4=0
    rt, rv, rep = pcb_router.negotiated_congestion_multi_net_route(
        pcb,
        edges,
        [],
        [],
        all_pads,
        14.0,
        8.0,
        signal_layers=(1, 16, 17, 2),
        clearance_mil=3.5,
        max_rounds=12,
        budget_s=20.0,
    )
    assert rep["ok"] is True and rep["still_unrouted_edges"] == 0, f"Multi-Net PathFinder failed: {rep}"
    p4_chk = pcb_placer.check_ordinary_smd_pad_via_p4(
        r_mid, r_mid.x, r_mid.y, r_mid.angle, r_mid.layer_id, rv, min_smd_via_dam_mil=5.5
    )
    assert p4_chk["ok"], f"Multi-Net PathFinder violated P4 on R50: {p4_chk}"

    # Positive 2: Min-Cut Localized Negotiation closes a blocked net through existing negotiable copper
    edges_map = {e[0]: [e] for e in edges}
    init_t = [t for t in rt if t.net != "N_V2"]
    init_v = [v for v in rv if v.net != "N_V2"]
    mc_t, mc_v, mc_rep = pcb_router.mincut_localized_multi_net_negotiate(
        pcb,
        ["N_V2"],
        edges_map,
        [],
        [],
        init_t,
        init_v,
        all_pads,
        14.0,
        8.0,
        signal_layers=(1, 16, 17, 2),
        clearance_mil=3.5,
        budget_s=20.0,
    )
    assert mc_rep["ok"] is True and mc_rep["closed_count"] == 1, f"Min-Cut failed to close N_V2: {mc_rep}"
    assert any(t.net == "N_V2" for t in mc_t)

    # Negative: solid board-spanning cutout fails closed (`ok=False`)
    pcb_cut = _pcb_8l(comps)
    pcb_cut.cutouts = [(600.0, 0.0, 680.0, 2000.0)]
    _, _, rep_fail = pcb_router.negotiated_congestion_multi_net_route(
        pcb_cut,
        [edges[0]],
        [],
        [],
        all_pads,
        14.0,
        8.0,
        signal_layers=(1, 16, 17, 2),
        clearance_mil=3.5,
        max_rounds=2,
        budget_s=8.0,
    )
    assert rep_fail["ok"] is False and rep_fail["still_unrouted_edges"] >= 1


def test_v66_stage4_bga_vippo_multi_layer_re_escape_bypasses_roofed_layer() -> None:
    """When a BGA net's initial L23 escape portal is walled off by foreign copper, VIPPO re-escape routes cleanly on open L17."""
    bga_pads = [
        _pad("U1", f"B{r}_{c}", "TARGET_SIG" if (r, c) == (7, 3) else "GND", 1000.0 + c * 25.59, 800.0 + r * 25.59, 11.81, 11.81, 1)
        for r in range(8)
        for c in range(8)
    ]
    u1 = _comp("U1", 1090.0, 890.0, bga_pads, footprint_name="BGA64")
    dest = _comp("J9", 1800.0, 1400.0, [_pad("J9", "1", "TARGET_SIG", 1800.0, 1400.0, 18.0, 18.0, 1)], footprint_name="HDR1")
    pcb = _pcb_8l({"U1": u1, "J9": dest})
    all_pads = [p for c in pcb.components.values() for p in c.pads]

    # VIPPO via on B7_3 (1076.77, 979.13) + old single-layer L23 stub + solid L23 wall right outside BGA!
    vx, vy = 1076.77, 979.13
    init_v = [ViaSpec("TARGET_SIG", vx, vy, 14.0, 8.0, True)]
    init_t = [
        TrackSpec("TARGET_SIG", 23, vx, vy, vx, 995.0, 3.5, True),
        # Solid L23 wall boxing in the L23 stub at y=1002 and x=1065/1089
        TrackSpec("WALL_N", 23, 950.0, 1002.0, 1250.0, 1002.0, 4.0, True),
        TrackSpec("WALL_W", 23, 1064.0, 960.0, 1064.0, 1010.0, 4.0, True),
        TrackSpec("WALL_E", 23, 1090.0, 960.0, 1090.0, 1010.0, 4.0, True),
    ]
    out_t, out_v, rep = pcb_router.re_escape_blocked_bga_nets_multi_layer(
        pcb,
        ["TARGET_SIG"],
        init_t,
        init_v,
        all_pads,
        14.0,
        8.0,
        signal_layers=(1, 16, 17, 21, 23, 2),
        clearance_mil=3.5,
        max_rounds=8,
        budget_s=15.0,
    )
    assert rep["ok"] is True and rep["re_escaped_nets"] == 1, f"VIPPO multi-layer re-escape failed: {rep}"
    assert rep["dropped_stubs"] == 1
    assert river_router._verify_net_connected(pcb, "TARGET_SIG", [t for t in out_t if t.net == "TARGET_SIG"], [v for v in out_v if v.net == "TARGET_SIG"])
