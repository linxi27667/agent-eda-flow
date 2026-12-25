"""Wave 4 (`v4.6`) regression suite:
1. BGA + 0.5 mm ESD/FPC neck-down coupled diff-pair routing + single-pass smooth serpentine tuning;
2. `P18_DIFF_PAIR_COUPLING` positive/negative & backwards-compat audit gate;
3. Fine-grid multi-layer Negotiated-Congestion PathFinder mid-path blocker rip-up & reroute;
4. BGA/QFN inner-ring wide-power local safe neck-down + `verify_board_plan` validation;
5. Multi-crystal topology anti-crossing check (`detect_crystal_sector_crossings`) & split-plane priority connectivity.
"""

from __future__ import annotations

import math

from agent_eda_flow.bga_fanout import synthesize_bga_fanout
from agent_eda_flow.board_plan import (
    BoardPlan,
    DiffPairPlan,
    Fabrication,
    NetRule,
    Source,
    verify_board_plan,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    PcbVia,
)
from agent_eda_flow.hs_router import (
    DiffPairSpec,
    compute_diff_pair_coupling_metrics,
    route_coupled_diff_pairs,
)
from agent_eda_flow.pcb_audit import audit_pcb_geometry, compute_unrouted_nets
from agent_eda_flow.pcb_placer import detect_crystal_sector_crossings, discover_crystal_clusters
from agent_eda_flow.pcb_router import (
    _rescue_unrouted_fine_grid,
    pathfinder_negotiated_fine_grid_rescue,
    prune_redundant_pingpong_vias,
    tune_diff_pair_lengths,
)
from agent_eda_flow.pcb_writer import TrackSpec, ViaSpec


def _src(note: str = "test") -> Source:
    return Source(url="https://example.com/spec", section="1", basis=note)


def _fab_8l() -> Fabrication:
    return Fabrication(
        min_track_mil=3.5,
        copper_clearance_mil=3.5,
        edge_clearance_mil=16.0,
        min_drill_mil=8.0,
        min_hole_gap_mil=8.0,
        min_annular_ring_mil=3.0,
        source=_src("JLC 8L 3.5/3.5 mil 14/8 mil free via"),
    )


def _layers_8l() -> dict[int, dict[str, object]]:
    return {lid: {"layerId": lid, "use": True} for lid in (1, 2, 15, 16, 17, 18, 19, 20)}


def _comp(
    des: str,
    x: float,
    y: float,
    pads: list[PcbPad],
    bbox: tuple[float, float, float, float],
    *,
    fp: str = "QFN",
    mpn: str = "",
    value: str = "",
    lid: int = 1,
) -> PcbComponent:
    return PcbComponent(
        comp_id=f"c_{des}",
        designator=des,
        layer_id=lid,
        x=x,
        y=y,
        angle=0.0,
        footprint_name=fp,
        mpn=mpn,
        lcsc="",
        value=value,
        pads=pads,
        bbox=bbox,
    )


def _build_bga_esd_fpc_pcb() -> ParsedPcb:
    """8L board with 0.65mm (25.59 mil) BGA U1, SOT-23-6 shunt ESD U14, and 0.5mm FPC CN4."""
    pitch = 25.59
    u1_pads: list[PcbPad] = []
    # 6x6 0.65mm BGA array centered near (600, 600)
    x0, y0 = 600.0 - 2.5 * pitch, 600.0 - 2.5 * pitch
    idx = 0
    for r in range(6):
        for c in range(6):
            idx += 1
            px = round(x0 + c * pitch, 2)
            py = round(y0 + r * pitch, 2)
            net = "GND" if (r + c) % 2 == 0 else f"SIG_{r}_{c}"
            # Place radial Ring-0 / Ring-1 MIPI diff pair on East edge (c=5, c=4, r=3)
            if r == 3 and c == 5:
                net = "MIPI_D0_P"
            elif r == 3 and c == 4:
                net = "MIPI_D0_N"
            u1_pads.append(PcbPad(f"B{r}_{c}", f"u1_{idx}", net, 1, px, py, 12.6, 12.6))
    u1 = _comp("U1", 600.0, 600.0, u1_pads, (x0 - 12.0, y0 - 12.0, x0 + 5 * pitch + 12.0, y0 + 5 * pitch + 12.0), fp="BGA-36_0.65mm", mpn="SOC", value="SOC")
    # Shunt ESD U14 between U1 and CN4 (East-facing pins: P South / N North matching U1 Ring-0/Ring-1 escape!)
    u14_pads = [
        PcbPad("1", "u14_1", "MIPI_D0_P", 1, 1180.0, 562.6, 20.9, 42.2),
        PcbPad("2", "u14_2", "GND", 1, 1180.0, 600.0, 20.9, 42.2),
        PcbPad("3", "u14_3", "MIPI_D0_N", 1, 1180.0, 637.4, 20.9, 42.2),
        PcbPad("4", "u14_4", "NC1", 1, 1090.0, 637.4, 20.9, 42.2),
        PcbPad("5", "u14_5", "VDD_3V3", 1, 1090.0, 600.0, 20.9, 42.2),
        PcbPad("6", "u14_6", "NC2", 1, 1090.0, 562.6, 20.9, 42.2),
    ]
    u14 = _comp("U14", 1135.0, 600.0, u14_pads, (1078.0, 540.0, 1192.0, 660.0), fp="SOT-23-6", mpn="ESD", value="SRV05")
    # 0.5mm (19.685 mil) pitch FPC connector CN4 at East edge
    cn_pads: list[PcbPad] = []
    fpc_p = 19.685
    for k in range(6):
        py = round(550.0 + k * fpc_p, 2)
        net = "GND"
        if k == 2:
            net = "MIPI_D0_P"
        elif k == 3:
            net = "MIPI_D0_N"
        cn_pads.append(PcbPad(str(k + 1), f"cn_{k}", net, 1, 1520.0, py, 39.4, 11.8))
    cn4 = _comp("CN4", 1560.0, 600.0, cn_pads, (1498.0, 535.0, 1620.0, 665.0), fp="FPC-6_0.5mm", mpn="FPC", value="FPC")
    all_nets = {p.net for c in (u1, u14, cn4) for p in c.pads if p.net}
    return ParsedPcb(
        title="BGA_ESD_FPC_8L",
        uuid="bga_esd_fpc",
        board_bbox=(0.0, 0.0, 1800.0, 1200.0),
        board_outline=[(0.0, 0.0), (1800.0, 0.0), (1800.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers=_layers_8l(),
        nets=all_nets,
        components={"U1": u1, "U14": u14, "CN4": cn4},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_bga_and_esd_neckdown_coupled_diff_pair_and_single_pass_smooth_tuning():
    pcb = _build_bga_esd_fpc_pcb()
    fan = synthesize_bga_fanout(
        pcb,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        via_od_mil=14.0,
        via_drill_mil=8.0,
        routing_layers=(1, 16, 19, 2),
        plane_layers=(15, 17, 18, 20),
        poured_plane_nets={"GND", "VDD_3V3"},
        diff_pair_mates={"MIPI_D0_P": "MIPI_D0_N", "MIPI_D0_N": "MIPI_D0_P"},
    )
    spec = DiffPairSpec(
        pos_net="MIPI_D0_P",
        neg_net="MIPI_D0_N",
        width_mil=6.5,
        gap_mil=8.0,
        layers=(1, 16, 19, 2),
        max_skew_mil=15.0,
        clearance_mil=14.0,
    )
    res = route_coupled_diff_pairs(
        pcb,
        [spec],
        existing_tracks=fan["tracks"],
        existing_vias=fan["vias"],
        fab_clearance_mil=3.5,
        fab_min_track_mil=3.5,
        via_od_mil=14.0,
        via_drill_mil=8.0,
        pair_timeout_s=5.0,
        total_timeout_s=15.0,
    )
    assert len(res["pairs"]) == 1
    rep = res["pairs"][0]
    assert rep["routed"] is True, rep
    assert rep["coupling_pct"] >= 70.0, rep
    assert rep["skew_mil"] <= 15.0, rep
    assert rep["vias_pos"] == rep["vias_neg"]
    assert rep["sawtooth_micro_segs"] <= 14

    all_t = list(fan["tracks"]) + list(res["tracks"])
    dp_widths = {round(t.width, 1) for t in all_t if t.net in {"MIPI_D0_P", "MIPI_D0_N"}}
    # Must contain BOTH neck-down escape tracks (3.5/4.0 mil) AND full 6.5 mil coupled impedance trunk!
    assert any(w <= 4.5 for w in dp_widths), dp_widths
    assert any(abs(w - 6.5) <= 0.1 for w in dp_widths), dp_widths

    # Verify tune_diff_pair_lengths refuses to stack tiny <10 mil sawtooth waves on short <70 mil fragments!
    short_frag_tracks = [
        TrackSpec("USB_DP", 1, 100.0, 100.0, 145.0, 100.0, 6.5, False),
        TrackSpec("USB_DP", 1, 145.0, 100.0, 145.0, 140.0, 6.5, False),
        TrackSpec("USB_DN", 1, 100.0, 120.0, 260.0, 120.0, 6.5, False),
    ]
    after_t, tuned_info = tune_diff_pair_lengths(
        short_frag_tracks,
        [],
        (0.0, 0.0, 600.0, 600.0),
        clearance_mil=4.5,
        explicit_pairs={("USB_DP", "USB_DN")},
    )
    assert tuned_info == [], f"Short <70 mil fragments must never be sawtooth-tuned: {tuned_info}"
    assert len(after_t) == len(short_frag_tracks)


def test_p18_diff_pair_coupling_audit_pass_fail_and_backwards_compat():
    fab = _fab_8l()
    plan = BoardPlan(
        stackup="JLC08161H-3313",
        fabrication=fab,
        anchors=(),
        proximity=(),
        nets=(),
        diff_pairs=(
            DiffPairPlan("DP_P", "DP_N", 6.5, 8.0, (1, 16), 15.0, 14.0),
        ),
    )

    def _mk_pcb(tracks: list[PcbTrack]) -> ParsedPcb:
        return ParsedPcb(
            title="P18_TEST",
            uuid="p18_test",
            board_bbox=(0.0, 0.0, 1200.0, 800.0),
            board_outline=[(0.0, 0.0), (1200.0, 0.0), (1200.0, 800.0), (0.0, 800.0)],
            cutouts=[],
            layers=_layers_8l(),
            nets={"DP_P", "DP_N"},
            components={
                "U1": _comp("U1", 150.0, 400.0, [
                    PcbPad("1", "p1", "DP_P", 1, 150.0, 407.25, 14.0, 14.0),
                    PcbPad("2", "p2", "DP_N", 1, 150.0, 392.75, 14.0, 14.0),
                ], (130.0, 370.0, 170.0, 430.0)),
                "CN1": _comp("CN1", 950.0, 400.0, [
                    PcbPad("1", "p3", "DP_P", 1, 950.0, 407.25, 14.0, 14.0),
                    PcbPad("2", "p4", "DP_N", 1, 950.0, 392.75, 14.0, 14.0),
                ], (930.0, 370.0, 970.0, 430.0), fp="FPC"),
            },
            tracks=tracks,
            vias=[],
            regions=[],
            pours=[],
            poured_count=0,
            silk_texts=[],
        )

    # 1) Tightly coupled parallel pair -> PASS with >= 95% coupling and 0 P18 findings
    good_pcb = _mk_pcb([
        PcbTrack("t1", "DP_P", 1, 150.0, 407.25, 950.0, 407.25, 6.5),
        PcbTrack("t2", "DP_N", 1, 150.0, 392.75, 950.0, 392.75, 6.5),
    ])
    rep_good = audit_pcb_geometry(good_pcb, board_plan=plan)
    p18_good = rep_good["summary"]["diff_pair_coupling_summary"]
    assert p18_good["pairs_checked"] == 1
    assert p18_good["avg_coupling_pct"] >= 95.0
    assert p18_good["p18_error_count"] == 0
    assert p18_good["p18_warning_count"] == 0
    assert not any(f["gate"] == "P18_DIFF_PAIR_COUPLING" for f in rep_good["findings"])

    # 2) Degraded uncoupled single-ended pair routed 160 mil apart -> ERROR on P18_DIFF_PAIR_COUPLING
    bad_pcb = _mk_pcb([
        PcbTrack("t1", "DP_P", 1, 150.0, 407.25, 150.0, 620.0, 6.5),
        PcbTrack("t2", "DP_P", 1, 150.0, 620.0, 950.0, 620.0, 6.5),
        PcbTrack("t3", "DP_P", 1, 950.0, 620.0, 950.0, 407.25, 6.5),
        PcbTrack("t4", "DP_N", 1, 150.0, 392.75, 150.0, 180.0, 6.5),
        PcbTrack("t5", "DP_N", 1, 150.0, 180.0, 950.0, 180.0, 6.5),
        PcbTrack("t6", "DP_N", 1, 950.0, 180.0, 950.0, 392.75, 6.5),
    ])
    rep_bad = audit_pcb_geometry(bad_pcb, board_plan=plan)
    p18_bad = rep_bad["summary"]["diff_pair_coupling_summary"]
    assert p18_bad["p18_error_count"] == 1
    assert p18_bad["min_coupling_pct"] < 20.0
    assert any(f["gate"] == "P18_DIFF_PAIR_COUPLING" and f["severity"] == "error" for f in rep_bad["findings"])

    # 3) Backwards compatibility: no board_plan -> 0 P18 findings
    rep_noplan = audit_pcb_geometry(bad_pcb)
    assert rep_noplan["summary"]["diff_pair_coupling_summary"]["pairs_checked"] == 0
    assert not any(f["gate"] == "P18_DIFF_PAIR_COUPLING" for f in rep_noplan["findings"])

    # Verify compute_diff_pair_coupling_metrics sawtooth counter stays 0 on clean tracks
    m_clean = compute_diff_pair_coupling_metrics(
        [PcbTrack("t1", "DP_P", 1, 150.0, 407.25, 950.0, 407.25, 6.5)],
        [PcbTrack("t2", "DP_N", 1, 150.0, 392.75, 950.0, 392.75, 6.5)],
        [], [], [], [], width_mil=6.5, gap_mil=8.0,
    )
    assert m_clean["coupling_pct"] >= 99.0 and m_clean["sawtooth_micro_segs"] == 0


def test_fine_grid_negotiated_congestion_pathfinder_rips_midpath_blockers_and_prunes_vias():
    """Trapped net walled off mid-board on BOTH L1 and L2 by 3 movable blockers; PathFinder must rip & reroute all 4 nets 0-DRC."""
    comps: dict[str, PcbComponent] = {}
    pads_all: list[PcbPad] = []

    def _add_pad(des: str, net: str, x: float, y: float, lid: int = 1) -> PcbPad:
        p = PcbPad("1", f"p_{des}", net, lid, x, y, 20.0, 20.0)
        comps[des] = _comp(des, x, y, [p], (x - 12, y - 12, x + 12, y + 12), fp="R0603", lid=lid)
        pads_all.append(p)
        return p

    pt_a = _add_pad("R1", "NET_TRAPPED", 120.0, 250.0, 1)
    pt_b = _add_pad("R2", "NET_TRAPPED", 680.0, 250.0, 1)

    init_tracks: list[TrackSpec] = []
    init_vias: list[ViaSpec] = []
    # 3 movable blocker nets walling off the full board height y=20..480 on BOTH L1 and L2 at x=370, 400, 430!
    for bi, bx in enumerate((370.0, 400.0, 430.0), start=1):
        bnet = f"BLK_{bi}"
        _add_pad(f"BA{bi}", bnet, bx, 45.0, 1)
        _add_pad(f"BB{bi}", bnet, bx, 455.0, 1)
        init_tracks.append(TrackSpec(bnet, 1, bx, 45.0, bx, 455.0, 6.0, False))
        init_tracks.append(TrackSpec(bnet, 2, bx, 30.0, bx, 470.0, 6.0, False))
        init_vias.append(ViaSpec(bnet, bx, 70.0, 18.0, 10.0, False))
        init_vias.append(ViaSpec(bnet, bx, 430.0, 18.0, 10.0, False))

    pcb = ParsedPcb(
        title="PF_RESCUE",
        uuid="pf_rescue",
        board_bbox=(0.0, 0.0, 800.0, 500.0),
        board_outline=[(0.0, 0.0), (800.0, 0.0), (800.0, 500.0), (0.0, 500.0)],
        cutouts=[],
        layers={1: {"layerId": 1, "use": True}, 2: {"layerId": 2, "use": True}},
        nets={"NET_TRAPPED", "BLK_1", "BLK_2", "BLK_3"},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    fab = Fabrication(5.0, 5.0, 18.0, 10.0, 10.0, 4.0, _src())
    # Confirm direct fine-grid WITHOUT PathFinder rip-up cannot pass through the double-layer wall!
    _t0, _v0, still0 = _rescue_unrouted_fine_grid(
        pcb,
        [("NET_TRAPPED", pt_a, pt_b, 6.0)],
        init_tracks,
        init_vias,
        pads_all,
        18.0,
        10.0,
        has_fine_pitch=True,
        clearance_mil=5.0,
        fabrication=fab,
        signal_layers=(1, 2),
    )
    assert len(still0) == 1, "Setup sanity check: NET_TRAPPED should be blocked before PathFinder rip-up"

    # Now invoke Negotiated-Congestion PathFinder on Fine Grid!
    out_t, out_v, pf_stats = pathfinder_negotiated_fine_grid_rescue(
        pcb,
        [("NET_TRAPPED", pt_a, pt_b, 6.0)],
        init_tracks,
        init_vias,
        pads_all,
        18.0,
        10.0,
        locked_nets=set(),
        signal_layers=(1, 2),
        clearance_mil=5.0,
        fabrication=fab,
        budget_s=20.0,
        max_rounds=3,
        max_rip_blockers=6,
    )
    assert pf_stats["rescued"] == 1, pf_stats
    assert pf_stats["ripups_committed"] >= 1, pf_stats
    # Verify ALL 4 nets are 100% electrically connected via compute_unrouted_nets
    routed_pcb = ParsedPcb(
        **{
            **pcb.__dict__,
            "tracks": [PcbTrack(f"t{i}", t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width) for i, t in enumerate(out_t)],
            "vias": [PcbVia(f"v{i}", v.net, v.x, v.y, v.via_d, v.hole_d) for i, v in enumerate(out_v)],
        }
    )
    unr = compute_unrouted_nets(routed_pcb)
    assert unr["unrouted_net_count"] == 0, unr

    # Verify redundant ping-pong via pruner removes an unnecessary L1 -> L2 -> L1 detour on open board!
    pp_tracks = [
        TrackSpec("SIG_PP", 1, 100.0, 200.0, 200.0, 200.0, 6.0, False),
        TrackSpec("SIG_PP", 2, 200.0, 200.0, 280.0, 200.0, 6.0, False),
        TrackSpec("SIG_PP", 1, 280.0, 200.0, 380.0, 200.0, 6.0, False),
    ]
    pp_vias = [
        ViaSpec("SIG_PP", 200.0, 200.0, 18.0, 10.0, False),
        ViaSpec("SIG_PP", 280.0, 200.0, 18.0, 10.0, False),
    ]
    pruned_t, pruned_v, pr_stats = prune_redundant_pingpong_vias(pcb, pp_tracks, pp_vias, fab_clearance_mil=5.0)
    assert pr_stats["vias_removed"] == 2 and len(pruned_v) == 0
    assert all(t.layer_id == 1 for t in pruned_t)


def test_bga_inner_wide_power_safe_neckdown_and_board_plan_verify():
    """14 mil power rail escaping a 0.65mm BGA via array (11.59 mil channel) must locally neck down to 8–10 mil,
    expand to 14 mil outside, and pass `verify_board_plan` (while external necking MUST still fail!)."""
    pitch = 25.59
    u1_pads: list[PcbPad] = []
    init_tracks: list[TrackSpec] = []
    init_vias: list[ViaSpec] = []
    x0, y0 = 400.0, 400.0
    core_pad: PcbPad | None = None
    idx = 0
    for r in range(4):
        for c in range(4):
            idx += 1
            px = round(x0 + c * pitch, 2)
            py = round(y0 + r * pitch, 2)
            net = "VDD_0V8_CORE" if (r == 1 and c == 2) else f"SIG_{r}_{c}"
            p = PcbPad(f"B{r}_{c}", f"p_{idx}", net, 1, px, py, 12.6, 12.6)
            u1_pads.append(p)
            if net == "VDD_0V8_CORE":
                core_pad = p
            vx, vy = round(px + pitch * 0.5, 2), round(py + pitch * 0.5, 2)
            init_vias.append(ViaSpec(net, vx, vy, 14.0, 8.0, True))
            # L1 dogbone connecting each BGA ball to its fanout via (just as synthesize_bga_fanout emits)
            init_tracks.append(TrackSpec(net, 1, px, py, vx, vy, 8.0 if net == "VDD_0V8_CORE" else 3.5, True))
    assert core_pad is not None
    c1_pad = PcbPad("1", "c1_1", "VDD_0V8_CORE", 1, 720.0, round(y0 + 1.5 * pitch, 2), 24.0, 24.0)
    u1 = _comp("U1", x0 + 1.5 * pitch, y0 + 1.5 * pitch, u1_pads, (x0 - 12, y0 - 12, x0 + 3 * pitch + 12, y0 + 3 * pitch + 12), fp="BGA-16_0.65mm")
    c1 = _comp("C1", 720.0, c1_pad.y, [c1_pad], (705.0, c1_pad.y - 15, 735.0, c1_pad.y + 15), fp="C0603")
    pcb = ParsedPcb(
        title="BGA_PWR_NECK",
        uuid="bga_pwr_neck",
        board_bbox=(0.0, 0.0, 1000.0, 800.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)],
        cutouts=[],
        layers=_layers_8l(),
        nets={p.net for p in (*u1_pads, c1_pad)},
        components={"U1": u1, "C1": c1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    fab = _fab_8l()
    rt, rv, still = _rescue_unrouted_fine_grid(
        pcb,
        [("VDD_0V8_CORE", core_pad, c1_pad, 14.0)],
        init_tracks,
        init_vias,
        [*u1_pads, c1_pad],
        14.0,
        8.0,
        has_fine_pitch=True,
        clearance_mil=3.5,
        fabrication=fab,
        plan_widths={"VDD_0V8_CORE": 14.0},
        signal_layers=(1, 16, 19, 2),
    )
    assert not still, f"Wide power rail with local BGA neck-down must escape cleanly: {still}"
    core_tracks = [
        PcbTrack(f"t{i}", t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width)
        for i, t in enumerate((*init_tracks, *rt))
        if t.net == "VDD_0V8_CORE"
    ]
    assert any(t.width >= 13.9 for t in core_tracks), f"Must expand back to full 14 mil outside BGA: {[t.width for t in core_tracks]}"

    plan = BoardPlan(
        stackup="JLC08161H-3313",
        fabrication=fab,
        anchors=(),
        proximity=(),
        nets=(NetRule("VDD_0V8_CORE", 14.0, True, (1, 16, 19, 2), _src("14 mil core power")),),
    )
    pcb_ok = ParsedPcb(**{**pcb.__dict__, "tracks": core_tracks, "vias": [PcbVia(f"v{i}", v.net, v.x, v.y, v.via_d, v.hole_d) for i, v in enumerate((*init_vias, *rv))]})
    vrep_ok = verify_board_plan(pcb_ok, plan)
    width_fails_ok = [c for c in vrep_ok["checks"] if c["rule"] in {"track_width", "net_width"} and not c["passed"]]
    assert not width_fails_ok, f"Legal BGA-internal power neck-down should pass verify_board_plan: {width_fails_ok}"

    # External necking far outside U1 MUST still be caught & rejected!
    pcb_bad = ParsedPcb(**{**pcb_ok.__dict__, "tracks": [*core_tracks, PcbTrack("bad_ext", "VDD_0V8_CORE", 16, 650.0, 200.0, 920.0, 200.0, 8.0)]})
    vrep_bad = verify_board_plan(pcb_bad, plan)
    width_fails_bad = [c for c in vrep_bad["checks"] if c["rule"] == "track_width" and not c["passed"]]
    assert len(width_fails_bad) >= 1, "External trunk necking outside fine-pitch BGA must still fail verify_board_plan!"


def test_multi_crystal_topology_anti_crossing_and_split_plane_priority():
    """Verify `detect_crystal_sector_crossings` catches crossed dual crystals and `compute_unrouted_nets` honors L5 pour priority."""
    u1_pads = [
        PcbPad("1", "u1_1", "XTAL24_IN", 1, 440.0, 520.0, 14.0, 14.0),
        PcbPad("2", "u1_2", "XTAL24_OUT", 1, 440.0, 545.0, 14.0, 14.0),
        PcbPad("3", "u1_3", "OSC32K_IN", 1, 520.0, 560.0, 14.0, 14.0),
        PcbPad("4", "u1_4", "OSC32K_OUT", 1, 545.0, 560.0, 14.0, 14.0),
        PcbPad("5", "u1_5", "GND", 1, 500.0, 500.0, 14.0, 14.0),
    ]
    x1 = _comp("X1", 500.0, 740.0, [
        PcbPad("1", "x1_1", "XTAL24_IN", 1, 460.0, 720.0, 30.0, 30.0),
        PcbPad("2", "x1_2", "GND", 1, 540.0, 720.0, 30.0, 30.0),
        PcbPad("3", "x1_3", "XTAL24_OUT", 1, 540.0, 760.0, 30.0, 30.0),
        PcbPad("4", "x1_4", "GND", 1, 460.0, 760.0, 30.0, 30.0),
    ], (440.0, 700.0, 560.0, 780.0), fp="SMD-3225_4P", mpn="24MHz", value="24MHz")
    x2 = _comp("X2", 260.0, 520.0, [
        PcbPad("1", "x2_1", "OSC32K_IN", 1, 260.0, 495.0, 30.0, 30.0),
        PcbPad("2", "x2_2", "OSC32K_OUT", 1, 260.0, 545.0, 30.0, 30.0),
    ], (235.0, 475.0, 285.0, 565.0), fp="SMD-3215_2P", mpn="32.768kHz", value="32.768kHz")
    c1 = _comp("C1", 460.0, 650.0, [
        PcbPad("1", "c1_1", "XTAL24_IN", 1, 460.0, 640.0, 18.0, 18.0),
        PcbPad("2", "c1_2", "GND", 1, 460.0, 660.0, 18.0, 18.0),
    ], (448.0, 628.0, 472.0, 672.0), fp="C0402", value="12pF")
    c2 = _comp("C2", 540.0, 650.0, [
        PcbPad("1", "c2_1", "XTAL24_OUT", 1, 540.0, 640.0, 18.0, 18.0),
        PcbPad("2", "c2_2", "GND", 1, 540.0, 660.0, 18.0, 18.0),
    ], (528.0, 628.0, 552.0, 672.0), fp="C0402", value="12pF")
    c3 = _comp("C3", 340.0, 495.0, [
        PcbPad("1", "c3_1", "OSC32K_IN", 1, 350.0, 495.0, 18.0, 18.0),
        PcbPad("2", "c3_2", "GND", 1, 330.0, 495.0, 18.0, 18.0),
    ], (318.0, 483.0, 362.0, 507.0), fp="C0402", value="12pF")
    c4 = _comp("C4", 340.0, 545.0, [
        PcbPad("1", "c4_1", "OSC32K_OUT", 1, 350.0, 545.0, 18.0, 18.0),
        PcbPad("2", "c4_2", "GND", 1, 330.0, 545.0, 18.0, 18.0),
    ], (318.0, 533.0, 362.0, 557.0), fp="C0402", value="12pF")
    u1 = _comp("U1", 500.0, 500.0, u1_pads, (430.0, 430.0, 570.0, 570.0), fp="BGA", value="K230D")
    pcb = ParsedPcb(
        title="DUAL_XTAL",
        uuid="dual_xtal",
        board_bbox=(0.0, 0.0, 1000.0, 1000.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=_layers_8l(),
        nets={"XTAL24_IN", "XTAL24_OUT", "OSC32K_IN", "OSC32K_OUT", "GND"},
        components={"U1": u1, "X1": x1, "X2": x2, "C1": c1, "C2": c2, "C3": c3, "C4": c4},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    clusters = discover_crystal_clusters(pcb)
    assert len(clusters) == 2
    crossed_pos = {d: (c.x, c.y, c.angle, c.layer_id) for d, c in pcb.components.items()}
    assert len(detect_crystal_sector_crossings(pcb, clusters, crossed_pos)) == 1

    # Uncrossed: X1 placed WEST (near its West pins), X2 placed NORTH (near its North pins)
    uncrossed_pos = dict(crossed_pos)
    uncrossed_pos["X1"] = (260.0, 532.0, 270.0, 1)
    uncrossed_pos["X2"] = (532.0, 740.0, 0.0, 1)
    assert len(detect_crystal_sector_crossings(pcb, clusters, uncrossed_pos)) == 0

    # Split power plane priority test on L5 (18): order=0 VDD_0V8_CORE island carves out order=5 VDD_3V3 full pour
    split_pcb = ParsedPcb(
        title="SPLIT_L5",
        uuid="split_l5",
        board_bbox=(0.0, 0.0, 1000.0, 800.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)],
        cutouts=[],
        layers=_layers_8l(),
        nets={"VDD_3V3", "VDD_0V8_CORE"},
        components={
            "U1": _comp("U1", 500.0, 400.0, [
                PcbPad("1", "p1", "VDD_3V3", 1, 450.0, 400.0, 16.0, 16.0),
                PcbPad("2", "p2", "VDD_3V3", 1, 800.0, 400.0, 16.0, 16.0),
                PcbPad("3", "p3", "VDD_0V8_CORE", 1, 500.0, 400.0, 16.0, 16.0),
                PcbPad("4", "p4", "VDD_0V8_CORE", 1, 540.0, 400.0, 16.0, 16.0),
            ], (400.0, 350.0, 820.0, 450.0), fp="BGA"),
        },
        tracks=[],
        vias=[
            PcbVia("v1", "VDD_3V3", 450.0, 400.0, 14.0, 8.0),
            PcbVia("v2", "VDD_3V3", 800.0, 400.0, 14.0, 8.0),
            PcbVia("v3", "VDD_0V8_CORE", 500.0, 400.0, 14.0, 8.0),
            PcbVia("v4", "VDD_0V8_CORE", 540.0, 400.0, 14.0, 8.0),
        ],
        regions=[],
        pours=[
            PcbPour(
                pour_id="pr_core",
                net="VDD_0V8_CORE",
                layer_id=18,
                name="POUR_CORE",
                bbox=(400.0, 300.0, 600.0, 500.0),
                polygon=[(400.0, 300.0), (600.0, 300.0), (600.0, 500.0), (400.0, 500.0)],
                order=0,
            ),
            PcbPour(
                pour_id="pr_3v3",
                net="VDD_3V3",
                layer_id=18,
                name="POUR_3V3",
                bbox=(20.0, 20.0, 980.0, 780.0),
                polygon=[(20.0, 20.0), (980.0, 20.0), (980.0, 780.0), (20.0, 780.0)],
                order=5,
            ),
        ],
        poured_count=2,
        silk_texts=[],
    )
    unr_split = compute_unrouted_nets(split_pcb)
    assert "VDD_0V8_CORE" not in unr_split["unrouted_nets"]
    assert "VDD_3V3" in unr_split["unrouted_nets"], f"VDD_3V3 via carved out by order=0 CORE island must NOT be falsely connected: {unr_split}"
    assert math.isfinite(unr_split["unrouted_net_count"])
