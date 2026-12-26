from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_eda_flow.bga_fanout import synthesize_bga_fanout
from agent_eda_flow.board_plan import BoardPlan, Fabrication, PourPlan, Source
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbRegion,
    PcbVia,
    PouredIsland,
)
from agent_eda_flow.pcb_router import (
    _adaptive_finer_grid_escape_subpass,
    _p11_safe_hole_gap,
    _rescue_unrouted_fine_grid,
    _rescue_unrouted_fine_grid_once,
    pathfinder_negotiated_fine_grid_rescue,
    synthesize_post_route_fanout_and_pours,
)
from agent_eda_flow.pcb_writer import (
    PcbPatch,
    PourSpec,
    RegionSpec,
    TrackSpec,
    ViaSpec,
    apply_patch_to_container_text,
)
from agent_eda_flow.signoff_engine import audit_via_wall_antipad_slots


def _layers_dict(layer_ids: tuple[int, ...]) -> dict[int, dict[str, Any]]:
    return {lid: {"layerId": lid, "use": True} for lid in layer_ids}


def _fab_12l_vippo() -> Fabrication:
    return Fabrication(
        min_track_mil=3.5,
        copper_clearance_mil=3.5,
        edge_clearance_mil=12.0,
        min_drill_mil=8.0,
        min_hole_gap_mil=9.0,
        min_annular_ring_mil=3.0,
        source=Source("test", "1", "12L VIPPO"),
    )


def _make_bga(
    designator: str,
    *,
    rows: int,
    cols: int,
    pitch_mil: float,
    cx: float,
    cy: float,
    net_fn: Any,
) -> tuple[PcbComponent, list[PcbPad]]:
    pads: list[PcbPad] = []
    for r in range(rows):
        for c in range(cols):
            px = round(cx + (c - 0.5 * (cols - 1)) * pitch_mil, 3)
            py = round(cy + (r - 0.5 * (rows - 1)) * pitch_mil, 3)
            pads.append(PcbPad(f"R{r}C{c}", f"{designator}_{r}_{c}", net_fn(r, c), 1, px, py, 12.0, 12.0))
    hw = 0.5 * cols * pitch_mil + 8.0
    hh = 0.5 * rows * pitch_mil + 8.0
    comp = PcbComponent(
        comp_id=f"c_{designator}",
        designator=designator,
        layer_id=1,
        x=cx,
        y=cy,
        angle=0.0,
        footprint_name=f"BGA-{rows * cols}_0.65mm",
        mpn="SOC_BGA",
        lcsc="",
        value="SOC_BGA",
        pads=pads,
        bbox=(cx - hw, cy - hh, cx + hw, cy + hh),
    )
    return comp, pads


# ---------------------------------------------------------------------------
# 1. Wave 3 Fine-Pitch QFN/FPC Plane Dogbone Deferral
# ---------------------------------------------------------------------------


def test_wave3_defers_fine_pitch_qfn_and_fpc_plane_dogbones_but_keeps_ep_and_coarse() -> None:
    # 0.35 mm (13.78 mil) QFN-25 (24 perimeter pins + 90x90 EP thermal pad)
    qfn_pads: list[PcbPad] = [
        PcbPad("EP", "q_ep", "GND", 1, 500.0, 500.0, 90.0, 90.0),
    ]
    pitch_qfn = 13.78
    for i in range(6):
        off = (i - 2.5) * pitch_qfn
        qfn_pads.append(PcbPad(f"L{i}", f"ql_{i}", "GND" if i % 2 == 0 else f"Q_SIG_L{i}", 1, 410.0, 500.0 + off, 20.0, 7.5))
        qfn_pads.append(PcbPad(f"R{i}", f"qr_{i}", "VCC_3V3" if i % 2 == 0 else f"Q_SIG_R{i}", 1, 590.0, 500.0 + off, 20.0, 7.5))
        qfn_pads.append(PcbPad(f"B{i}", f"qb_{i}", f"Q_SIG_B{i}", 1, 500.0 + off, 410.0, 7.5, 20.0))
        qfn_pads.append(PcbPad(f"T{i}", f"qt_{i}", f"Q_SIG_T{i}", 1, 500.0 + off, 590.0, 7.5, 20.0))
    u_qfn = PcbComponent(
        "c_u5", "U5", 1, 500.0, 500.0, 0.0,
        footprint_name="QFN-24_P0.35-EP",
        pads=qfn_pads,
        bbox=(400.0, 400.0, 600.0, 600.0),
    )

    # 0.50 mm (19.68 mil) FPC-12 connector with alternating GND & signal pins
    fpc_pads: list[PcbPad] = []
    for i in range(12):
        py = 380.0 + i * 19.68
        fpc_pads.append(PcbPad(str(i + 1), f"j6_{i}", "GND" if i % 3 == 0 else f"FPC_D{i}", 1, 200.0, py, 24.0, 10.0))
    j_fpc = PcbComponent(
        "c_j6", "J6", 1, 200.0, 490.0, 0.0,
        footprint_name="FPC-12_P0.50",
        pads=fpc_pads,
        bbox=(185.0, 370.0, 215.0, 610.0),
    )

    # Coarse 2-pin decoupling cap on GND (MUST NOT be deferred in Wave 3!)
    c_pads = [
        PcbPad("1", "c1_1", "GND", 1, 900.0, 500.0, 26.0, 28.0),
        PcbPad("2", "c1_2", "VCC_3V3", 1, 955.0, 500.0, 26.0, 28.0),
    ]
    c_decap = PcbComponent(
        "c_c1", "C1", 1, 927.5, 500.0, 0.0,
        footprint_name="C0603",
        pads=c_pads,
        bbox=(885.0, 485.0, 970.0, 515.0),
    )

    lids_6l = (1, 2, 15, 16, 17, 18)
    all_pads = [*qfn_pads, *fpc_pads, *c_pads]
    pcb = ParsedPcb(
        title="DEFER_FP_6L",
        uuid="defer_fp_6l",
        board_bbox=(0.0, 0.0, 1200.0, 1000.0),
        board_outline=[(0.0, 0.0), (1200.0, 0.0), (1200.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=_layers_dict(lids_6l),
        nets={p.net for p in all_pads if p.net},
        components={"U5": u_qfn, "J6": j_fpc, "C1": c_decap},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    bp = BoardPlan(
        stackup="JLC06161H-3313",
        fabrication=_fab_12l_vippo(),
        anchors=(),
        proximity=(),
        nets=(),
        routing_layers=(1, 16, 2),
        plane_layers=(15, 17, 18),
        pours=(
            PourPlan(net="GND", layer_id=15, name="L2_GND", order=0),
            PourPlan(net="VCC_3V3", layer_id=17, name="L4_3V3", order=0),
            PourPlan(net="GND", layer_id=18, name="L5_GND", order=0),
        ),
    )

    # Wave 3: defer_fine_pitch_plane_pads=True
    w3 = synthesize_post_route_fanout_and_pours(
        pcb,
        existing_tracks=[],
        existing_vias=[],
        include_plane_fanout=True,
        defer_fine_pitch_plane_pads=True,
        include_perimeter_stitch=False,
        include_interior_stitch=False,
        include_pours=False,
        only_plane_nets={"GND", "VCC_3V3"},
        board_plan=bp,
    )
    # EP thermal vias MUST be placed and locked!
    assert w3["stats"]["ep_thermal_vias_added"] >= 4
    ep_vias = [v for v in w3["fanout_vias"] if 460.0 <= v.x <= 540.0 and 460.0 <= v.y <= 540.0]
    assert len(ep_vias) >= 4
    assert all(v.locked is True for v in ep_vias)

    # Coarse C1 GND & VCC_3V3 dogbones MUST be placed (unlocked for PathFinder flexibility!)
    c1_vias = [v for v in w3["fanout_vias"] if 840.0 <= v.x <= 1020.0 and 440.0 <= v.y <= 560.0]
    assert len(c1_vias) >= 2
    assert all(v.locked is False for v in c1_vias)

    # Fine-pitch QFN (6 perimeter plane pads) + FPC (4 GND pads) MUST be deferred!
    assert w3["stats"]["deferred_fine_pitch_plane_pads"] == 10
    # Zero non-EP dogbone vias placed in front of J6 FPC pins!
    j6_front_vias = [v for v in w3["fanout_vias"] if 140.0 <= v.x <= 265.0 and 350.0 <= v.y <= 630.0]
    assert len(j6_front_vias) == 0

    # Wave 5 (after signal routing): defer_fine_pitch_plane_pads=False fans out ALL deferred pads!
    w5 = synthesize_post_route_fanout_and_pours(
        pcb,
        existing_tracks=w3["fanout_tracks"],
        existing_vias=w3["fanout_vias"],
        include_plane_fanout=True,
        defer_fine_pitch_plane_pads=False,
        include_perimeter_stitch=False,
        include_interior_stitch=False,
        include_pours=False,
        only_plane_nets={"GND", "VCC_3V3"},
        board_plan=bp,
    )
    assert w5["stats"]["deferred_fine_pitch_plane_pads"] == 0
    assert w5["stats"]["plane_pads_unconnected"] == 0
    assert w5["stats"]["plane_pads_connected"] == w5["stats"]["plane_pads_total"]


# ---------------------------------------------------------------------------
# 2. Wave 4.5 PathFinder Relocates Unlocked Plane Dogbone While Protecting Locked Vias
# ---------------------------------------------------------------------------


def test_pathfinder_relocates_unlocked_plane_dogbone_and_preserves_locked_ep_and_bga() -> None:
    # Signal pad `SIG_ESC` on U1 is trapped in a narrow corridor sealed directly in front by an
    # unlocked Wave 3 GND dogbone via + stub belonging to nearby cap C1.
    # A locked EP thermal via sits nearby and MUST remain 100% untouched.
    p_src = PcbPad("1", "s1", "SIG_ESC", 1, 300.0, 500.0, 12.0, 12.0)
    p_dst = PcbPad("1", "d1", "SIG_ESC", 1, 650.0, 500.0, 16.0, 16.0)
    p_cap_gnd = PcbPad("1", "cg1", "GND", 1, 345.0, 524.0, 20.0, 20.0)
    p_cap_vcc = PcbPad("2", "cv1", "VCC_3V3", 1, 345.0, 564.0, 20.0, 20.0)
    p_ep = PcbPad("EP", "ep1", "GND", 1, 180.0, 500.0, 90.0, 90.0)

    # Box in p_src on top/bottom/left with keepout walls leaving ONLY right exit through x=335..355, y=500!
    regs = [
        PcbRegion("WALL_TOP", 12, ["TRACK", "VIA"], (240.0, 515.0, 325.0, 620.0), []),
        PcbRegion("WALL_BOT", 12, ["TRACK", "VIA"], (240.0, 380.0, 380.0, 485.0), []),
        PcbRegion("WALL_LEFT", 12, ["TRACK", "VIA"], (240.0, 470.0, 282.0, 530.0), []),
    ]

    # Unlocked Wave 3 GND dogbone right in the mouth of the escape corridor at (330, 500)
    unlocked_gnd_via = ViaSpec(net="GND", x=330.0, y=500.0, via_d=14.0, hole_d=8.0, locked=False)
    unlocked_gnd_trk = TrackSpec(net="GND", layer_id=1, x1=345.0, y1=524.0, x2=330.0, y2=500.0, width=6.0, locked=False)
    # Locked EP thermal via that PathFinder MUST NEVER move
    locked_ep_via = ViaSpec(net="GND", x=180.0, y=500.0, via_d=14.0, hole_d=8.0, locked=True)

    pcb = ParsedPcb(
        title="PF_PLANE_RELOC",
        uuid="pf_plane_reloc",
        board_bbox=(0.0, 0.0, 900.0, 900.0),
        board_outline=[(0.0, 0.0), (900.0, 0.0), (900.0, 900.0), (0.0, 900.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18)),
        nets={"SIG_ESC", "GND", "VCC_3V3"},
        components={
            "U1": PcbComponent("cu1", "U1", 1, 240.0, 500.0, 0.0, pads=[p_src, p_ep], bbox=(135.0, 455.0, 310.0, 545.0)),
            "U2": PcbComponent("cu2", "U2", 1, 650.0, 500.0, 0.0, pads=[p_dst], bbox=(635.0, 485.0, 665.0, 515.0)),
            "C1": PcbComponent("cc1", "C1", 1, 345.0, 544.0, 0.0, pads=[p_cap_gnd, p_cap_vcc], bbox=(330.0, 510.0, 360.0, 578.0)),
        },
        tracks=[],
        vias=[],
        regions=regs,
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    fab = _fab_12l_vippo()
    bp = BoardPlan(
        stackup="JLC06161H-3313",
        fabrication=fab,
        anchors=(),
        proximity=(),
        nets=(),
        routing_layers=(1, 16, 2),
        plane_layers=(15, 17, 18),
        pours=(PourPlan(net="GND", layer_id=15, name="L2_GND", order=0),),
    )

    new_t, new_v, stats = pathfinder_negotiated_fine_grid_rescue(
        pcb,
        [("SIG_ESC", p_src, p_dst, 4.0)],
        [unlocked_gnd_trk],
        [unlocked_gnd_via, locked_ep_via],
        [p_src, p_dst, p_cap_gnd, p_cap_vcc, p_ep],
        14.0,
        8.0,
        locked_nets=set(),
        signal_layers=(1, 16, 2),
        clearance_mil=3.5,
        fabrication=fab,
        movable_plane_nets={"GND"},
        board_plan=bp,
        budget_s=15.0,
        max_rounds=4,
        max_rip_blockers=6,
    )
    assert stats["rescued"] == 1 and stats["still_unrouted"] == 0, stats
    assert stats["plane_dogbones_relocated"] >= 1, stats
    # Locked EP thermal via MUST remain untouched at (180.0, 500.0)
    assert any(v.net == "GND" and v.locked and abs(v.x - 180.0) < 0.1 and abs(v.y - 500.0) < 0.1 for v in new_v)
    # Relocated GND dogbone via must still exist for C1's GND pad (not dropped into thin air!)
    reloc_gnd_vias = [v for v in new_v if v.net == "GND" and not v.locked]
    assert len(reloc_gnd_vias) >= 1
    assert any(t.net == "SIG_ESC" for t in new_t)


# ---------------------------------------------------------------------------
# 3. Uncapped Adaptive Relaxation (> 32 nets) & Endpoint-Phased Finer-Grid Escape
# ---------------------------------------------------------------------------


def test_finer_grid_subpass_rescues_off_phase_secondary_bga_and_uncapped_relaxation() -> None:
    # Primary 0.65 mm BGA U1 at (500, 600) sets global 4.265 mil grid phase;
    # Secondary 0.65 mm BGA U2 at (1202.0, 601.1) sits ~2.0 mil off-phase!
    pitch = 0.65 / 0.0254  # 25.59055 mil
    u1, u1_pads = _make_bga(
        "U1", rows=8, cols=8, pitch_mil=pitch, cx=500.0, cy=600.0,
        net_fn=lambda r, c: f"DDR_D{r}" if (c == 5 and 1 <= r <= 6) else ("GND" if (r + c) % 3 == 0 else f"U1_{r}_{c}"),
    )
    u2, u2_pads = _make_bga(
        "U2", rows=8, cols=8, pitch_mil=pitch, cx=1202.0, cy=601.1,
        net_fn=lambda r, c: f"DDR_D{r}" if (c == 2 and 1 <= r <= 6) else ("GND" if (r + c) % 3 == 0 else f"U2_{r}_{c}"),
    )
    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    all_pads = [*u1_pads, *u2_pads]
    pcb = ParsedPcb(
        title="DUAL_BGA_PHASE",
        uuid="dual_bga_phase",
        board_bbox=(0.0, 0.0, 1700.0, 1200.0),
        board_outline=[(0.0, 0.0), (1700.0, 0.0), (1700.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers=_layers_dict(lids_12l),
        nets={p.net for p in all_pads if p.net},
        components={"U1": u1, "U2": u2},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    fab = _fab_12l_vippo()
    fan = synthesize_bga_fanout(
        pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 21, 23, 2),
        plane_layers=(15, 18, 19, 20, 22, 24),
        min_hole_gap_mil=_p11_safe_hole_gap(fab, is_6plus=True),
    )
    edges = []
    for r in range(1, 7):
        pa = next(p for p in u1_pads if p.net == f"DDR_D{r}")
        pb = next(p for p in u2_pads if p.net == f"DDR_D{r}")
        edges.append((f"DDR_D{r}", pa, pb, 3.5))

    nt, nv, rem = _adaptive_finer_grid_escape_subpass(
        pcb,
        edges,
        fan["tracks"],
        fan["vias"],
        all_pads,
        14.0,
        8.0,
        clearance_mil=3.5,
        fabrication=fab,
        signal_layers=(1, 16, 17, 21, 23, 2),
        max_budget_s=15.0,
    )
    assert len(rem) == 0, f"Finer-grid phase-aligned sub-pass should connect all 6 off-phase BGA-to-BGA nets: {rem}"
    assert len(nt) > 0

    # Also verify > 32 stuck edges does NOT skip relaxation under via_cost_bias='high'
    p_a_list, p_b_list, many_edges = [], [], []
    for k in range(36):
        y = 140.0 + k * 24.0
        pa_k = PcbPad(f"A{k}", f"pa_{k}", f"MANY_{k}", 1, 180.0, y, 12.0, 12.0)
        pb_k = PcbPad(f"B{k}", f"pb_{k}", f"MANY_{k}", 1, 900.0, y, 12.0, 12.0)
        p_a_list.append(pa_k)
        p_b_list.append(pb_k)
        many_edges.append((f"MANY_{k}", pa_k, pb_k, 4.0))
    curtain_regs = [
        PcbRegion("C1", 1, ["TRACK"], (420.0, 80.0, 460.0, 1060.0), []),
        PcbRegion("C2", 2, ["TRACK"], (420.0, 80.0, 460.0, 1060.0), []),
        PcbRegion("C3", 1, ["TRACK"], (620.0, 80.0, 660.0, 1060.0), []),
        PcbRegion("C4", 16, ["TRACK"], (620.0, 80.0, 660.0, 1060.0), []),
    ]
    pcb_many = ParsedPcb(
        title="MANY_RELAX",
        uuid="many_relax",
        board_bbox=(0.0, 0.0, 1100.0, 1140.0),
        board_outline=[(0.0, 0.0), (1100.0, 0.0), (1100.0, 1140.0), (0.0, 1140.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18)),
        nets={f"MANY_{k}" for k in range(36)},
        components={
            "U1": PcbComponent("cu1", "U1", 1, 180.0, 560.0, 0.0, pads=p_a_list, bbox=(165.0, 125.0, 195.0, 1000.0)),
            "U2": PcbComponent("cu2", "U2", 1, 900.0, 560.0, 0.0, pads=p_b_list, bbox=(885.0, 125.0, 915.0, 1000.0)),
        },
        tracks=[],
        vias=[],
        regions=curtain_regs,
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    nt_m, _nv_m, su_m = _rescue_unrouted_fine_grid(
        pcb_many,
        many_edges,
        [],
        [],
        [*p_a_list, *p_b_list],
        14.0,
        8.0,
        has_fine_pitch=True,
        clearance_mil=3.5,
        fabrication=fab,
        signal_layers=(1, 16, 2),
        via_cost_bias="high",
    )
    assert len(su_m) == 0, f"Expected all 36 multi-hop nets routed with uncapped relaxation, stuck={len(su_m)}"
    assert len(nt_m) > 0


# ---------------------------------------------------------------------------
# 4. Clean TaishanPi Outer Copper (Consolidated Masks <= 60, BGA Envelopes,
#    Post-Rebuild Consolidation, and Idempotent Clear in pcb_writer)
# ---------------------------------------------------------------------------


def test_clean_taishanpi_pruned_copper_no_sliver_explosion_and_consolidated_cleanup() -> None:
    pitch = 0.65 / 0.0254
    u1, u1_pads = _make_bga(
        "U1", rows=8, cols=8, pitch_mil=pitch, cx=450.0, cy=500.0,
        net_fn=lambda r, c: "GND" if (r + c) % 4 == 0 else f"BG_{r}_{c}",
    )
    comps: dict[str, PcbComponent] = {"U1": u1}
    all_pads: list[PcbPad] = list(u1_pads)

    # Add 40 scattered 0402 passives + tracks that previously created hundreds of ugly micro-sliver boxes!
    tracks: list[TrackSpec] = []
    for k in range(40):
        px = 820.0 + (k % 10) * 58.0
        py = 220.0 + (k // 10) * 52.0
        pa = PcbPad("1", f"r{k}_1", f"N_{k}", 1, px, py, 20.0, 22.0)
        pb = PcbPad("2", f"r{k}_2", "GND", 1, px + 36.0, py, 20.0, 22.0)
        comps[f"R{k + 1}"] = PcbComponent(
            f"cr{k}", f"R{k + 1}", 1, px + 18.0, py, 0.0,
            footprint_name="R0402",
            pads=[pa, pb],
            bbox=(px - 12.0, py - 14.0, px + 48.0, py + 14.0),
        )
        all_pads.extend((pa, pb))
        tracks.append(TrackSpec(f"N_{k}", 1, px, py, px, py + 24.0, 4.5, True))

    # Add GND THT anchor + 1 genuine un-stitchable boxed dead pocket on L1 blocked on L2 by an SMD pad
    gnd_tht = PcbPad("1", "j_gnd", "GND", 12, 160.0, 160.0, 44.0, 44.0, hole_d=24.0)
    bot_blk = PcbPad("1", "b_blk", "SIG_BOT", 2, 1100.0, 760.0, 90.0, 90.0)
    comps["J1"] = PcbComponent("cj1", "J1", 1, 160.0, 160.0, 0.0, pads=[gnd_tht], bbox=(135.0, 135.0, 185.0, 185.0))
    comps["U2"] = PcbComponent("cu2", "U2", 2, 1100.0, 760.0, 0.0, pads=[bot_blk], bbox=(1050.0, 710.0, 1150.0, 810.0))
    all_pads.extend((gnd_tht, bot_blk))
    tracks.extend([
        TrackSpec("BOX_1", 1, 1060.0, 720.0, 1140.0, 720.0, 6.0, True),
        TrackSpec("BOX_2", 1, 1140.0, 720.0, 1140.0, 800.0, 6.0, True),
        TrackSpec("BOX_3", 1, 1140.0, 800.0, 1060.0, 800.0, 6.0, True),
        TrackSpec("BOX_4", 1, 1060.0, 800.0, 1060.0, 720.0, 6.0, True),
    ])

    # Include stale PRUNED_NO_POUR region from an older run -> must be ignored!
    stale_reg = PcbRegion(
        "stale_1", 1, ["POUR", "COPPER", "PLANE"], (1200.0, 700.0, 1300.0, 800.0),
        [(1200.0, 700.0), (1300.0, 700.0), (1300.0, 800.0), (1200.0, 800.0)],
        name="PRUNED_NO_POUR_L1_999",
    )

    pcb = ParsedPcb(
        title="CLEAN_TAISHAN_12L",
        uuid="clean_taishan_12l",
        board_bbox=(0.0, 0.0, 1600.0, 1000.0),
        board_outline=[(0.0, 0.0), (1600.0, 0.0), (1600.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)),
        nets={p.net for p in all_pads if p.net} | {"BOX_1", "BOX_2", "BOX_3", "BOX_4"},
        components=comps,
        tracks=[],
        vias=[],
        regions=[stale_reg],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    for force_fb in (False, True):
        res = synthesize_post_route_fanout_and_pours(
            pcb,
            existing_tracks=tracks,
            existing_vias=[],
            include_plane_fanout=False,
            include_perimeter_stitch=True,
            include_interior_stitch=True,
            include_pours=True,
            outer_layer_gnd_pour="pruned",
            pruned_outer_force_pure_fallback=force_fb,
        )
        pruned_regs = [r for r in res["cleanup_regions"] if r.name.startswith("PRUNED_NO_POUR_")]
        assert 1 <= len(pruned_regs) <= 60, f"Expected clean consolidated masks (<=60), got {len(pruned_regs)}"
        # Must include clean rectangular BGA envelope covering U1 on L1!
        u1_bx0, u1_by0, u1_bx1, u1_by1 = u1.bbox
        assert any(
            r.layer_id == 1
            and len(r.polygon) == 4
            and min(pt[0] for pt in r.polygon) <= u1_bx0
            and max(pt[0] for pt in r.polygon) >= u1_bx1
            and min(pt[1] for pt in r.polygon) <= u1_by0
            and max(pt[1] for pt in r.polygon) >= u1_by1
            for r in pruned_regs
        ), "Expected clean single rectangular BGA envelope keepout under U1 on L1"

    # Post-rebuild `pcb.poured_islands`: adjacent dead islands consolidate with pad_m=4.0 + "POUR" prohibit!
    pcb.poured_islands = [
        PouredIsland(
            pour_id="p1", pour_name="POUR_L1_GND", net="GND", layer_id=1,
            bbox=(100.0, 100.0, 360.0, 360.0),
            polygon=[(100.0, 100.0), (360.0, 100.0), (360.0, 360.0), (100.0, 360.0)],
            width_mil=260.0, height_mil=260.0, area_sq_mil=67600.0,
        ),
        # Two adjacent tiny dead slivers 6 mil apart -> MUST consolidate into 1 clean box padded by 4.0 mil!
        PouredIsland(
            pour_id="p1", pour_name="POUR_L1_GND", net="GND", layer_id=1,
            bbox=(1350.0, 820.0, 1365.0, 845.0),
            polygon=[(1350.0, 820.0), (1365.0, 820.0), (1365.0, 845.0), (1350.0, 845.0)],
            width_mil=15.0, height_mil=25.0, area_sq_mil=375.0,
        ),
        PouredIsland(
            pour_id="p1", pour_name="POUR_L1_GND", net="GND", layer_id=1,
            bbox=(1371.0, 820.0, 1386.0, 845.0),
            polygon=[(1371.0, 820.0), (1386.0, 820.0), (1386.0, 845.0), (1371.0, 845.0)],
            width_mil=15.0, height_mil=25.0, area_sq_mil=375.0,
        ),
    ]
    res_reb = synthesize_post_route_fanout_and_pours(
        pcb,
        existing_tracks=tracks,
        existing_vias=[],
        include_plane_fanout=False,
        include_perimeter_stitch=False,
        include_interior_stitch=False,
        include_pours=True,
        outer_layer_gnd_pour="both",
    )
    clean_regs = [r for r in res_reb["cleanup_regions"] if r.name.startswith("CLEAN_ISLAND_L1_")]
    assert len(clean_regs) == 1, f"Adjacent dead islands should consolidate into 1 CLEAN_ISLAND box, got {len(clean_regs)}"
    assert "POUR" in clean_regs[0].prohibit_types
    xs_c = [pt[0] for pt in clean_regs[0].polygon]
    ys_c = [pt[1] for pt in clean_regs[0].polygon]
    assert min(xs_c) <= 1346.5 and max(xs_c) >= 1389.5 and min(ys_c) <= 816.5 and max(ys_c) >= 848.5

    # When `include_rebuilt_island_cleanup=False` (used by `run_pcb_route_file`), stale poured_islands are skipped!
    res_skip = synthesize_post_route_fanout_and_pours(
        pcb,
        existing_tracks=tracks,
        existing_vias=[],
        include_plane_fanout=False,
        include_perimeter_stitch=False,
        include_interior_stitch=False,
        include_pours=True,
        include_rebuilt_island_cleanup=False,
        outer_layer_gnd_pour="both",
    )
    assert not any(r.name.startswith("CLEAN_ISLAND_") for r in res_skip["cleanup_regions"])

    # Verify pcb_writer clears stale PRUNED_NO_POUR_* and CLEAN_ISLAND_* when clear_existing_pours=True
    sample_doc = "\n".join([
        '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"u1"}|',
        '{"type":"REGION","ticket":2,"id":"r_stale"}||{"layerId":1,"prohibitType":["POUR","COPPER","PLANE"],"path":[[0,0,"L",10,0,10,10,0,10,0,0]],"locked":true,"regionType":"PROHIBIT","name":"PRUNED_NO_POUR_L1_1"}|',
        '{"type":"REGION","ticket":3,"id":"r_real"}||{"layerId":1,"prohibitType":["TRACK","POUR"],"path":[[0,0,"L",10,0,10,10,0,10,0,0]],"locked":true,"regionType":"PROHIBIT","name":"XTAL_AN2867_KEEP"}|',
    ])
    patched = apply_patch_to_container_text(
        sample_doc,
        PcbPatch(
            clear_existing_pours=True,
            pours=[PourSpec(net="GND", layer_id=1, polygon=[(0, 0), (100, 0), (100, 100), (0, 100)], name="POUR_L1_GND")],
            regions=[RegionSpec(layer_id=1, polygon=[(10, 10), (30, 10), (30, 30), (10, 30)], prohibit_types=["POUR", "COPPER", "PLANE"], name="PRUNED_NO_POUR_L1_NEW")],
        ),
    )
    assert "PRUNED_NO_POUR_L1_1" not in patched
    assert "PRUNED_NO_POUR_L1_NEW" in patched
    assert "XTAL_AN2867_KEEP" in patched


# ---------------------------------------------------------------------------
# 5. Offline P11 Hole-Gap Parity (Zero P11_VIA_DRILL_WALL on 14/8 mil 12L Board)
# ---------------------------------------------------------------------------


def test_p11_hole_gap_parity_prevents_drill_wall_errors_on_14_8_mil_vias() -> None:
    fab = _fab_12l_vippo()  # min_hole_gap_mil = 9.0 -> P11 requires >= 10.0 -> _p11_safe_hole_gap >= 10.5
    assert _p11_safe_hole_gap(fab, is_6plus=True) >= 10.5

    # 8 tight parallel nets at 18.0 mil pitch (where old 9.2 mil gap could place 18.0 mil c-c = 10.0 mil wall
    # or 17.6 mil c-c = 9.6 mil P11 error; new 10.5 mil gap forces >= 18.5 mil c-c -> 0 P11 errors!)
    pads_a, pads_b, edges = [], [], []
    for i in range(8):
        y = 300.0 + i * 18.0
        pa = PcbPad(f"A{i}", f"a_{i}", f"P11_SIG_{i}", 1, 200.0, y, 12.0, 12.0)
        pb = PcbPad(f"B{i}", f"b_{i}", f"P11_SIG_{i}", 1, 700.0, y, 12.0, 12.0)
        pads_a.append(pa)
        pads_b.append(pb)
        edges.append((f"P11_SIG_{i}", pa, pb, 3.5))

    # Block L1 in the middle so every net MUST drop vias to inner layers
    regs = [PcbRegion("BLK_L1", 1, ["TRACK"], (400.0, 100.0, 500.0, 600.0), [])]
    pcb = ParsedPcb(
        title="P11_PARITY",
        uuid="p11_parity",
        board_bbox=(0.0, 0.0, 900.0, 700.0),
        board_outline=[(0.0, 0.0), (900.0, 0.0), (900.0, 700.0), (0.0, 700.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)),
        nets={f"P11_SIG_{i}" for i in range(8)} | {"GND"},
        components={
            "U1": PcbComponent("cu1", "U1", 1, 200.0, 370.0, 0.0, pads=pads_a, bbox=(185.0, 285.0, 215.0, 460.0)),
            "U2": PcbComponent("cu2", "U2", 1, 700.0, 370.0, 0.0, pads=pads_b, bbox=(685.0, 285.0, 715.0, 460.0)),
        },
        tracks=[],
        vias=[],
        regions=regs,
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    nt, nv, su = _rescue_unrouted_fine_grid_once(
        pcb,
        edges,
        [],
        [],
        [*pads_a, *pads_b],
        14.0,
        8.0,
        has_fine_pitch=True,
        clearance_mil=3.5,
        fabrication=fab,
        signal_layers=(1, 16, 17, 21, 23, 2),
        via_cost_bias="balanced",
    )
    assert len(su) == 0 and len(nv) >= 16

    # Also drop GND stitching vias around those signal vias -> MUST still have 0 P11 drill wall errors!
    fp = synthesize_post_route_fanout_and_pours(
        pcb,
        existing_tracks=nt,
        existing_vias=nv,
        include_plane_fanout=False,
        include_perimeter_stitch=True,
        include_interior_stitch=True,
        include_pours=True,
        board_plan=BoardPlan(
            stackup="JLC12161H-1080",
            fabrication=fab,
            anchors=(),
            proximity=(),
            nets=(),
            routing_layers=(1, 16, 17, 21, 23, 2),
            plane_layers=(15, 18, 19, 20, 22, 24),
        ),
    )
    all_v = [*nv, *fp["fanout_vias"]]
    pcb_post = ParsedPcb(
        title=pcb.title,
        uuid=pcb.uuid,
        board_bbox=pcb.board_bbox,
        board_outline=pcb.board_outline,
        cutouts=[],
        layers=pcb.layers,
        nets=pcb.nets,
        components=pcb.components,
        tracks=[],
        vias=[PcbVia(f"v{i}", v.net, v.x, v.y, v.hole_d, v.via_d) for i, v in enumerate(all_v)],
        regions=regs,
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    vw = audit_via_wall_antipad_slots(pcb_post)
    assert len(vw["drill_wall_errors"]) == 0, f"Unexpected P11 drill wall errors: {vw['drill_wall_errors']}"


# ---------------------------------------------------------------------------
# 6. Cross-Track Contract & Repository Guardrails
# ---------------------------------------------------------------------------


def test_cross_track_bga_portals_list_contract_and_repo_guardrails() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    router_src = (repo_root / "src" / "agent_eda_flow" / "pcb_router.py").read_text(encoding="utf-8")
    assert 'bga_portal_res_bi.get("portals_list_by_net")' in router_src
    assert 'bga_portal_res_bi.get("portals_by_net")' in router_src

    # Verify zero-dependency & AGENTS.md size invariants
    pyproj = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in pyproj
    agents_md = repo_root / "AGENTS.md"
    if agents_md.exists():
        assert agents_md.stat().st_size <= 4500

    from agent_eda_flow.mcp_server import TOOLS

    assert len(TOOLS) == 53


# ---------------------------------------------------------------------------
# 7. Fine-Pitch QFN Moat Guard & Delta-Only Multi-Pad PathFinder Rip-Up
# ---------------------------------------------------------------------------


def test_fine_pitch_moat_guard_steers_foreign_net_off_qfn_l1_pin_front() -> None:
    # 0.40 mm (15.75 mil) QFN-16 centered at (500, 500) on L1; a foreign signal net `TRANSIT_NET`
    # routes horizontally across y=575 (just 10 mil above QFN top pins at y=565).
    # On 6L+, the moat guard (+120 L1 transit cost) must steer `TRANSIT_NET` off the L1 pin front
    # (either detouring around the 22-mil moat or dropping onto inner layer L16), leaving QFN pins unbricked!
    qfn_pads: list[PcbPad] = []
    for i in range(4):
        off = (i - 1.5) * 15.75
        qfn_pads.append(PcbPad(f"T{i}", f"qt_{i}", f"Q_T{i}", 1, 500.0 + off, 550.0, 8.0, 26.0))
        qfn_pads.append(PcbPad(f"B{i}", f"qb_{i}", f"Q_B{i}", 1, 500.0 + off, 450.0, 8.0, 26.0))
        qfn_pads.append(PcbPad(f"L{i}", f"ql_{i}", f"Q_L{i}", 1, 450.0, 500.0 + off, 26.0, 8.0))
        qfn_pads.append(PcbPad(f"R{i}", f"qr_{i}", f"Q_R{i}", 1, 550.0, 500.0 + off, 26.0, 8.0))
    u_qfn = PcbComponent(
        "c_u16", "U16", 1, 500.0, 500.0, 0.0,
        footprint_name="QFN-16_P0.40",
        pads=qfn_pads,
        bbox=(437.0, 437.0, 563.0, 563.0),
    )
    pa = PcbPad("1", "tr_a", "TRANSIT_NET", 1, 260.0, 574.0, 16.0, 16.0)
    pb = PcbPad("1", "tr_b", "TRANSIT_NET", 1, 740.0, 574.0, 16.0, 16.0)
    pcb = ParsedPcb(
        title="MOAT_GUARD_6L",
        uuid="moat_guard_6l",
        board_bbox=(0.0, 0.0, 1000.0, 1000.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18)),
        nets={p.net for p in qfn_pads} | {"TRANSIT_NET"},
        components={
            "U16": u_qfn,
            "J1": PcbComponent("cj1", "J1", 1, 260.0, 574.0, 0.0, pads=[pa], bbox=(245.0, 560.0, 275.0, 588.0)),
            "J2": PcbComponent("cj2", "J2", 1, 740.0, 574.0, 0.0, pads=[pb], bbox=(725.0, 560.0, 755.0, 588.0)),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    nt, _nv, su = _rescue_unrouted_fine_grid_once(
        pcb,
        [("TRANSIT_NET", pa, pb, 4.0)],
        [],
        [],
        [*qfn_pads, pa, pb],
        14.0,
        8.0,
        has_fine_pitch=True,
        clearance_mil=3.5,
        fabrication=_fab_12l_vippo(),
        signal_layers=(1, 16, 2),
        via_cost_bias="high",
    )
    assert len(su) == 0 and len(nt) >= 1
    # Verify NO L1 segment of `TRANSIT_NET` slices right across U16's top pin front (`x in 460..540, y in 563..582`)!
    l1_guillotine = [
        t for t in nt
        if t.layer_id == 1
        and min(t.x1, t.x2) <= 530.0
        and max(t.x1, t.x2) >= 470.0
        and min(t.y1, t.y2) <= 582.0
        and max(t.y1, t.y2) >= 563.0
    ]
    assert len(l1_guillotine) == 0, f"Foreign net should not guillotine QFN L1 pin moat: {l1_guillotine}"


def test_pathfinder_delta_ripup_ignores_unrelated_preexisting_open_on_blocker_net() -> None:
    # Multi-pad power net `PWR_BUS` has 3 pads: P1 <-> P2 are connected by an unlocked L1 track
    # that seals `SIG_TRAPPED`, while P3 sits far away already disconnected (unrelated pre-existing open!).
    # Delta-only rip-up must rip & reroute ONLY the broken P1<->P2 link so `SIG_TRAPPED` succeeds!
    p_src = PcbPad("1", "s1", "SIG_TRAPPED", 1, 300.0, 500.0, 12.0, 12.0)
    p_dst = PcbPad("1", "d1", "SIG_TRAPPED", 1, 650.0, 500.0, 16.0, 16.0)
    pwr_1 = PcbPad("1", "pw1", "PWR_BUS", 1, 332.0, 620.0, 16.0, 16.0)
    pwr_2 = PcbPad("2", "pw2", "PWR_BUS", 1, 332.0, 380.0, 16.0, 16.0)
    # P3 sits completely boxed in inside an unreachable keepout pocket so it is ALREADY open!
    pwr_3 = PcbPad("3", "pw3", "PWR_BUS", 1, 820.0, 820.0, 16.0, 16.0)

    regs = [
        PcbRegion("WALL_TOP", 12, ["TRACK", "VIA"], (240.0, 515.0, 322.0, 595.0), []),
        PcbRegion("WALL_BOT", 12, ["TRACK", "VIA"], (240.0, 405.0, 322.0, 485.0), []),
        PcbRegion("WALL_LEFT", 12, ["TRACK", "VIA"], (240.0, 470.0, 282.0, 530.0), []),
        # Seal P3 inside a closed 4-wall keepout box so PWR_BUS has a permanent unrelated pre-existing open
        PcbRegion("SEAL_T", 12, ["TRACK", "VIA"], (770.0, 845.0, 870.0, 865.0), []),
        PcbRegion("SEAL_B", 12, ["TRACK", "VIA"], (770.0, 775.0, 870.0, 795.0), []),
        PcbRegion("SEAL_L", 12, ["TRACK", "VIA"], (770.0, 775.0, 795.0, 865.0), []),
        PcbRegion("SEAL_R", 12, ["TRACK", "VIA"], (845.0, 775.0, 870.0, 865.0), []),
    ]
    blk_trk = TrackSpec("PWR_BUS", 1, 332.0, 380.0, 332.0, 620.0, 6.0, locked=False)
    pcb = ParsedPcb(
        title="PF_DELTA_RIP",
        uuid="pf_delta_rip",
        board_bbox=(0.0, 0.0, 920.0, 920.0),
        board_outline=[(0.0, 0.0), (920.0, 0.0), (920.0, 920.0), (0.0, 920.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18)),
        nets={"SIG_TRAPPED", "PWR_BUS"},
        components={
            "U1": PcbComponent("cu1", "U1", 1, 300.0, 500.0, 0.0, pads=[p_src], bbox=(290.0, 490.0, 310.0, 510.0)),
            "U2": PcbComponent("cu2", "U2", 1, 650.0, 500.0, 0.0, pads=[p_dst], bbox=(640.0, 490.0, 660.0, 510.0)),
            "C1": PcbComponent("cc1", "C1", 1, 332.0, 620.0, 0.0, pads=[pwr_1], bbox=(320.0, 608.0, 344.0, 632.0)),
            "C2": PcbComponent("cc2", "C2", 1, 332.0, 380.0, 0.0, pads=[pwr_2], bbox=(320.0, 368.0, 344.0, 392.0)),
            "C3": PcbComponent("cc3", "C3", 1, 820.0, 820.0, 0.0, pads=[pwr_3], bbox=(808.0, 808.0, 832.0, 832.0)),
        },
        tracks=[],
        vias=[],
        regions=regs,
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    new_t, _new_v, stats = pathfinder_negotiated_fine_grid_rescue(
        pcb,
        [("SIG_TRAPPED", p_src, p_dst, 4.0)],
        [blk_trk],
        [],
        [p_src, p_dst, pwr_1, pwr_2, pwr_3],
        14.0,
        8.0,
        locked_nets=set(),
        signal_layers=(1, 16, 2),
        clearance_mil=3.5,
        fabrication=_fab_12l_vippo(),
        budget_s=15.0,
        max_rounds=4,
        max_rip_blockers=6,
    )
    assert stats["rescued"] == 1 and stats["still_unrouted"] == 0, stats
    assert any(t.net == "SIG_TRAPPED" for t in new_t)
    assert any(t.net == "PWR_BUS" for t in new_t)
