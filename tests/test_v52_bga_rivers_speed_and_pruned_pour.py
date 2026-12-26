from __future__ import annotations

import math
import time
from typing import Any

from agent_eda_flow.bga_fanout import (
    classify_bga_bus_group,
    detect_bga_arrays,
    plan_bga_bus_escape_portals,
    synthesize_bga_fanout,
)
from agent_eda_flow.board_plan import Fabrication, Source
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbRegion,
)
from agent_eda_flow.hs_router import (
    DiffPairSpec,
    LengthGroupSpec,
    _ObstacleContext,
    compute_diff_pair_coupling_metrics,
    plan_bga_diff_pair_perimeter_portal,
    route_coupled_diff_pairs,
    tune_coupled_diff_pair_common_mode,
    tune_length_groups,
)
from agent_eda_flow.master_rules import (
    get_master_profile,
    normalize_outer_gnd_pour_mode,
    score_master_taishan_aesthetics,
)
from agent_eda_flow.pcb_router import (
    _rescue_unrouted_fine_grid,
    _rescue_unrouted_fine_grid_once,
    _seg_to_point_dist,
    _seg_to_seg_dist,
    pathfinder_negotiated_fine_grid_rescue,
    select_bga_aligned_fine_grid,
    synthesize_post_route_fanout_and_pours,
)
from agent_eda_flow.pcb_writer import TrackSpec
from agent_eda_flow.river_router import MasterBusRiverSpec, route_master_bus_rivers


def _layers_dict(layer_ids: tuple[int, ...]) -> dict[int, dict[str, Any]]:
    return {lid: {"layerId": lid, "use": True} for lid in layer_ids}


def _fab_hdi() -> Fabrication:
    return Fabrication(
        min_track_mil=3.5,
        copper_clearance_mil=3.5,
        edge_clearance_mil=16.0,
        min_drill_mil=8.0,
        min_hole_gap_mil=8.0,
        min_annular_ring_mil=3.0,
        source=Source("test", "1", "test"),
    )


def _make_12l_bga_grid(
    *,
    rows: int = 12,
    cols: int = 12,
    pitch_mil: float = 0.65 / 0.0254,
    cx: float = 900.0,
    cy: float = 900.0,
    ball_net_fn: Any,
    designator: str = "U1",
) -> tuple[PcbComponent, list[PcbPad]]:
    pads: list[PcbPad] = []
    for r in range(rows):
        for c in range(cols):
            px = round(cx + (c - 0.5 * (cols - 1)) * pitch_mil, 3)
            py = round(cy + (r - 0.5 * (rows - 1)) * pitch_mil, 3)
            net = ball_net_fn(r, c)
            pads.append(PcbPad(f"R{r}C{c}", f"p_{r}_{c}", net, 1, px, py, 12.0, 12.0))
    half_w = 0.5 * cols * pitch_mil + 8.0
    half_h = 0.5 * rows * pitch_mil + 8.0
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
        bbox=(cx - half_w, cy - half_h, cx + half_w, cy + half_h),
    )
    return comp, pads


# ---------------------------------------------------------------------------
# 1. BGA Ring-Depth Stratification + Functional Bus Co-Layer Assignment
# ---------------------------------------------------------------------------


def test_bga_ring_depth_stratification_and_bus_colayer_grouping():
    pitch = 0.65 / 0.0254  # 25.59 mil

    def _ball_net(r: int, c: int) -> str:
        # Ring 0 outer edge signals
        if r == 0 and c in (2, 3, 4):
            return f"GPIO_OUT_{c}"
        # Ring 1-2 functional bus: MIPI CSI0 (upper inner signal layer)
        if r == 2 and 3 <= c <= 6:
            return f"MIPI_CSI0_D{c - 3}"
        # Ring 2 functional bus: RGMII (upper inner signal layer)
        if r == 9 and 3 <= c <= 6:
            return f"RGMII_TXD{c - 3}"
        # Deep Ring 4-5 functional bus: LPDDR4 DQ0..DQ7 (lower inner signal layer)
        if r == 4 and 4 <= c <= 7:
            return f"LPDDR4_DQ{c - 4}"
        if r == 5 and 4 <= c <= 7:
            return f"LPDDR4_DQ{c}"
        if (r + c) % 4 == 0:
            return "GND"
        return f"MISC_{r}_{c}"

    u1, u1_pads = _make_12l_bga_grid(rows=12, cols=12, pitch_mil=pitch, ball_net_fn=_ball_net)
    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    pcb = ParsedPcb(
        title="BGA_STRAT_12L",
        uuid="bga_strat_12l",
        board_bbox=(0.0, 0.0, 2200.0, 1800.0),
        board_outline=[(0.0, 0.0), (2200.0, 0.0), (2200.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers=_layers_dict(lids_12l),
        nets={p.net for p in u1_pads if p.net},
        components={"U1": u1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    assert classify_bga_bus_group("LPDDR4_DQ0") in {"DDR", "LPDDR4"}
    assert classify_bga_bus_group("MIPI_CSI0_D2") in {"MIPI", "MIPI_CSI0"}
    assert classify_bga_bus_group("RGMII_TXD1") in {"ETH", "RGMII"}
    assert classify_bga_bus_group("HDMI_TX2") == "HDMI"
    assert classify_bga_bus_group("PCIE0_RX0") in {"PCIE", "PCIE0"}
    assert classify_bga_bus_group("SDIO_D3") in {"SDIO", "MMC"}
    assert classify_bga_bus_group("FMC_A10") in {"FMC", "FMC_A"}
    assert classify_bga_bus_group("RGB_R4") == "RGB"

    res = synthesize_bga_fanout(
        pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
        min_hole_gap_mil=8.0,
    )
    assert res["ok"] is True
    la = res["layer_assignments"]

    # Ring 0 balls must stay on L1 with zero fanout vias
    for c in (2, 3, 4):
        assert la[f"GPIO_OUT_{c}"] == 1
        assert not any(v.net == f"GPIO_OUT_{c}" for v in res["vias"])

    # Ring 1-3 buses (MIPI, RGMII) must each collapse onto ONE upper inner signal layer (16 or 17)
    mipi_layers = {la[f"MIPI_CSI0_D{i}"] for i in range(4)}
    rgmii_layers = {la[f"RGMII_TXD{i}"] for i in range(4)}
    assert len(mipi_layers) == 1 and next(iter(mipi_layers)) in {16, 17}
    assert len(rgmii_layers) == 1 and next(iter(rgmii_layers)) in {16, 17}

    # Deep Ring 4-5 bus (LPDDR4_DQ0..7) must collapse onto ONE lower inner signal layer (19, 21, or 23)
    ddr_layers = {la[f"LPDDR4_DQ{i}"] for i in range(8)}
    assert len(ddr_layers) == 1 and next(iter(ddr_layers)) in {19, 21, 23}


# ---------------------------------------------------------------------------
# 2. BGA Ordered Bus Escape Portals -> River Router End-to-End Feed
# ---------------------------------------------------------------------------


def test_bga_bus_escape_portals_feed_river_router_cleanly():
    pitch = 0.65 / 0.0254  # 25.59 mil (12.795 mil half-pitch channels, 11.59 mil inter-via gap)
    bga_cx, bga_cy = 700.0, 900.0

    # Place 6-bit LPDDR4 bus along column 7 (ring depth 2 inside 10x10 BGA, facing right toward DRAM U2)
    ddr_rows = [2, 3, 4, 5, 6, 7]

    def _ball_net(r: int, c: int) -> str:
        if c == 7 and r in ddr_rows:
            return f"LPDDR4_DQ{r - 2}"
        if (r + c) % 4 == 0:
            return "GND"
        return f"SIG_{r}_{c}"

    u1, u1_pads = _make_12l_bga_grid(rows=10, cols=10, pitch_mil=pitch, cx=bga_cx, cy=bga_cy, ball_net_fn=_ball_net)

    # Destination DRAM U2 to the right with matching monotonic Y order
    u2_pads: list[PcbPad] = []
    for i in range(6):
        py = round(bga_cy + (ddr_rows[i] - 4.5) * pitch, 3)
        u2_pads.append(PcbPad(str(i + 1), f"u2_{i}", f"LPDDR4_DQ{i}", 1, 1550.0, py, 14.0, 14.0))
    u2 = PcbComponent(
        comp_id="c_u2",
        designator="U2",
        layer_id=1,
        x=1550.0,
        y=bga_cy,
        angle=0.0,
        footprint_name="DRAM_HDR",
        mpn="LPDDR4X",
        lcsc="",
        value="LPDDR4X",
        pads=u2_pads,
        bbox=(1530.0, bga_cy - 100.0, 1570.0, bga_cy + 100.0),
    )

    lids_8l = (1, 2, 15, 16, 17, 18, 19, 20)
    pcb = ParsedPcb(
        title="BGA_RIVER_8L",
        uuid="bga_river_8l",
        board_bbox=(0.0, 0.0, 2100.0, 1800.0),
        board_outline=[(0.0, 0.0), (2100.0, 0.0), (2100.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers=_layers_dict(lids_8l),
        nets={p.net for p in (*u1_pads, *u2_pads) if p.net},
        components={"U1": u1, "U2": u2},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    fan = synthesize_bga_fanout(
        pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 2),
        plane_layers=(15, 18, 20),
        min_hole_gap_mil=8.0,
    )
    assert fan["ok"] is True

    portal_res = plan_bga_bus_escape_portals(
        pcb,
        fanout_tracks=fan["tracks"],
        fanout_vias=fan["vias"],
        layer_assignments=fan["layer_assignments"],
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 2),
        plane_layers=(15, 18, 20),
    )
    assert portal_res["ok"] is True
    ddr_nets = [f"LPDDR4_DQ{i}" for i in range(6)]
    assert all(n in portal_res["portals_by_net"] for n in ddr_nets)
    ddr_portal_objs = [p for p in portal_res["portals"] if p.net in ddr_nets]
    assert len(ddr_portal_objs) == 6

    # All 6 portals must share ONE inner signal layer and lie outside the right BGA moat
    portal_lids = {p.layer_id for p in ddr_portal_objs}
    assert len(portal_lids) == 1
    portal_lid = next(iter(portal_lids))
    assert portal_lid in {16, 17, 19}
    assert all(p.portal_xy[0] > u1.bbox[2] for p in ddr_portal_objs)
    for n in ddr_nets:
        plid, px, py = portal_res["portals_by_net"][n]
        assert plid == portal_lid and px > u1.bbox[2] and py > 0.0

    # Every escape track must clear every foreign BGA via by >= 3.5 mil (proving clean 12.795 mil mid-channel passage)
    for tr in portal_res["tracks"]:
        assert 3.5 <= tr.width <= 4.0
        for fv in fan["vias"]:
            if fv.net == tr.net:
                continue
            d_tv = _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, fv.x, fv.y)
            assert d_tv >= tr.width * 0.5 + fv.via_d * 0.5 + 3.4, (
                f"Escape track {tr.net} infringed via {fv.net}: d={d_tv:.2f}"
            )

    # Feed BGA perimeter portals directly into `route_master_bus_rivers`!
    river_res = route_master_bus_rivers(
        pcb,
        [],
        auto_discover=True,
        existing_tracks=[*fan["tracks"], *portal_res["tracks"]],
        existing_vias=fan["vias"],
        bga_portals=portal_res["portals_by_net"],
        fab_clearance_mil=3.5,
        min_hole_gap_mil=8.0,
    )
    assert len(river_res["rivers"]) >= 1
    ddr_river = next(r for r in river_res["rivers"] if any(n.startswith("LPDDR4_DQ") for n in r["nets"]))
    assert ddr_river["rolled_back"] is False
    assert ddr_river["layer_id"] == portal_lid
    assert ddr_river["routed_nets"] == 6

    # Zero new vias added at the BGA end (vias only at the SMD DRAM U2 end, <= 1 per net!)
    for n in ddr_nets:
        bga_end_vias = [v for v in river_res["vias"] if v.net == n and v.x < u1.bbox[2] + 60.0]
        assert len(bga_end_vias) == 0, f"River should launch directly from BGA portal without adding a BGA-end via: {n}"

    # Zero shorts among all committed river + portal tracks on `portal_lid`
    all_l_trks = [t for t in (*portal_res["tracks"], *river_res["tracks"]) if t.layer_id == portal_lid]
    for i in range(len(all_l_trks)):
        for j in range(i + 1, len(all_l_trks)):
            t1, t2 = all_l_trks[i], all_l_trks[j]
            if t1.net == t2.net:
                continue
            d_tt = _seg_to_seg_dist(t1.x1, t1.y1, t1.x2, t1.y2, t2.x1, t2.y1, t2.x2, t2.y2)
            assert d_tt >= (t1.width + t2.width) * 0.5 + 3.4


# ---------------------------------------------------------------------------
# 3. River Router Automatic Alternate Signal-Layer Fallback
# ---------------------------------------------------------------------------


def test_river_router_automatic_alternate_signal_layer_fallback():
    # River 1 (`FMC_E_WIDE10_RIVER`) runs horizontally across the center on L3(16).
    # River 2 (`AUTO_FMC_A_U1_U2`) crosses vertically right through River 1 and requests L3(16) first —
    # must automatically fall back to an alternate signal layer (L6(2) / L4(17) / L1) and commit cleanly!
    u_left_pads, u_right_pads = [], []
    for i in range(6):
        y = 700.0 + i * 24.0
        u_left_pads.append(PcbPad(str(i + 1), f"hl_{i}", f"FMC_E{i}", 1, 300.0, y, 16.0, 16.0))
        u_right_pads.append(PcbPad(str(i + 1), f"hr_{i}", f"FMC_E{i}", 1, 1700.0, y, 16.0, 16.0))

    u_bot_pads, u_top_pads = [], []
    for i in range(5):
        x = 920.0 + i * 24.0
        u_bot_pads.append(PcbPad(str(i + 1), f"vb_{i}", f"FMC_A{i}", 1, x, 250.0, 16.0, 16.0))
        u_top_pads.append(PcbPad(str(i + 1), f"vt_{i}", f"FMC_A{i}", 1, x, 1300.0, 16.0, 16.0))

    comps = {
        "U1": PcbComponent("c1", "U1", 1, 300.0, 760.0, 0.0, pads=u_left_pads, bbox=(280.0, 680.0, 320.0, 840.0)),
        "U2": PcbComponent("c2", "U2", 1, 1700.0, 760.0, 0.0, pads=u_right_pads, bbox=(1680.0, 680.0, 1720.0, 840.0)),
        "U3": PcbComponent("c3", "U3", 1, 970.0, 250.0, 0.0, pads=u_bot_pads, bbox=(900.0, 230.0, 1040.0, 270.0)),
        "U4": PcbComponent("c4", "U4", 1, 970.0, 1300.0, 0.0, pads=u_top_pads, bbox=(900.0, 1280.0, 1040.0, 1320.0)),
    }
    lids_6l = (1, 2, 15, 16, 17, 18)
    pcb = ParsedPcb(
        title="RIVER_FALLBACK_6L",
        uuid="river_fb_6l",
        board_bbox=(0.0, 0.0, 2000.0, 1600.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1600.0), (0.0, 1600.0)],
        cutouts=[],
        layers=_layers_dict(lids_6l),
        nets={f"FMC_E{i}" for i in range(6)} | {f"FMC_A{i}" for i in range(5)},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    specs = [
        MasterBusRiverSpec(
            name="FMC_E_WIDE10_RIVER",
            nets=tuple(f"FMC_E{i}" for i in range(6)),
            layer_id=16,
            width_mil=4.5,
            pitch_mil=12.0,
            clearance_mil=4.0,
        ),
        MasterBusRiverSpec(
            name="AUTO_FMC_A_U3_U4",
            nets=tuple(f"FMC_A{i}" for i in range(5)),
            layer_id=16,  # Directly collides with FMC_E_WIDE10_RIVER on L3(16)!
            width_mil=4.5,
            pitch_mil=12.0,
            clearance_mil=4.0,
        ),
    ]
    res = route_master_bus_rivers(
        pcb,
        specs,
        auto_discover=False,
        fab_clearance_mil=4.0,
        allow_layer_fallback=True,
    )
    by_name = {r["river"]: r for r in res["rivers"]}
    assert by_name["FMC_E_WIDE10_RIVER"]["rolled_back"] is False
    assert by_name["FMC_E_WIDE10_RIVER"]["layer_id"] == 16

    r2 = by_name["AUTO_FMC_A_U3_U4"]
    assert r2["rolled_back"] is False
    assert r2["initial_layer_id"] == 16
    assert r2["layer_fallback_used"] is True
    assert r2["layer_id"] != 16 and r2["layer_id"] in {1, 2}
    assert r2["routed_nets"] == 5


# ---------------------------------------------------------------------------
# 4. River Router Lowered 60% Partial-Commit Threshold (5/8 & 6/10 Commit!)
# ---------------------------------------------------------------------------


def test_river_router_lowered_60pct_contiguous_partial_commit():
    for n_lanes, blocked_count in ((8, 3), (10, 4)):
        # 5/8 = 62.5% >= 60%, 6/10 = 60.0% >= 60%: both MUST commit instead of rolling back to 0!
        u1_pads, u2_pads = [], []
        for i in range(n_lanes):
            y = 400.0 + i * 28.0
            u1_pads.append(PcbPad(str(i + 1), f"a_{i}", f"RGB_D{i}", 1, 300.0, y, 16.0, 16.0))
            u2_pads.append(PcbPad(str(i + 1), f"b_{i}", f"RGB_D{i}", 1, 1300.0, y, 16.0, 16.0))

        # Place keepouts right around the top `blocked_count` destination pads so ONLY those outer lanes fail
        ko_regions: list[PcbRegion] = []
        for bi in range(n_lanes - blocked_count, n_lanes):
            yb = 400.0 + bi * 28.0
            ko_regions.append(
                PcbRegion(
                    f"KO_{bi}",
                    12,
                    ["TRACK", "VIA"],
                    (1235.0, yb - 12.0, 1280.0, yb + 12.0),
                    [],
                )
            )
        # Also block the top edge of the corridor on L16 so those lanes cannot route around
        y_cut = 400.0 + (n_lanes - blocked_count - 0.35) * 28.0
        ko_regions.append(
            PcbRegion(
                "KO_TOP_CORR",
                16,
                ["TRACK"],
                (700.0, y_cut, 900.0, 950.0),
                [],
            )
        )

        pcb = ParsedPcb(
            title=f"PARTIAL_{n_lanes}",
            uuid=f"partial_{n_lanes}",
            board_bbox=(0.0, 0.0, 1600.0, 1100.0),
            board_outline=[(0.0, 0.0), (1600.0, 0.0), (1600.0, 1100.0), (0.0, 1100.0)],
            cutouts=[],
            layers=_layers_dict((1, 2, 15, 16, 17, 18)),
            nets={f"RGB_D{i}" for i in range(n_lanes)},
            components={
                "U1": PcbComponent("c1", "U1", 1, 300.0, 520.0, 0.0, pads=u1_pads, bbox=(280.0, 380.0, 320.0, 720.0)),
                "U2": PcbComponent("c2", "U2", 1, 1300.0, 520.0, 0.0, pads=u2_pads, bbox=(1280.0, 380.0, 1320.0, 720.0)),
            },
            tracks=[],
            vias=[],
            regions=ko_regions,
            pours=[],
            poured_count=0,
            silk_texts=[],
        )
        spec = MasterBusRiverSpec(
            name=f"RGB_BUS_{n_lanes}",
            nets=tuple(f"RGB_D{i}" for i in range(n_lanes)),
            layer_id=16,
            width_mil=4.5,
            pitch_mil=12.0,
            clearance_mil=4.0,
        )
        res_strict = route_master_bus_rivers(
            pcb,
            [spec],
            auto_discover=False,
            fab_clearance_mil=4.0,
            allow_layer_fallback=False,
        )
        assert res_strict["rivers"][0]["rolled_back"] is True
        res = route_master_bus_rivers(
            pcb,
            [spec],
            auto_discover=False,
            fab_clearance_mil=4.0,
            allow_layer_fallback=False,
            allow_partial_commit=True,
        )
        rep = res["rivers"][0]
        expected_clean = n_lanes - blocked_count
        assert rep["partial_commit"] is True and rep["rolled_back"] is False, (
            f"{n_lanes}-lane bus should partial-commit {expected_clean}/{n_lanes}: {rep}"
        )
        assert expected_clean <= rep["routed_nets"] < n_lanes, rep
        for idx_ok in range(expected_clean):
            assert f"RGB_D{idx_ok}" in res["routed_nets"]
        assert len(res["tracks"]) > 0


# ---------------------------------------------------------------------------
# 5. BGA-Pitch Grid Alignment (`S2 P0-3`) + Fast Flat-Array 3D Fine-Grid A*
# ---------------------------------------------------------------------------


def test_bga_pitch_aligned_grid_and_fast_flat_array_3d_astar():
    pitch_065 = 0.65 / 0.0254  # 25.59055 mil
    u1_065, pads_065 = _make_12l_bga_grid(
        rows=16,
        cols=16,
        pitch_mil=pitch_065,
        cx=1200.0,
        cy=1000.0,
        ball_net_fn=lambda r, c: "GND" if ((r + c) % 5 == 0 and 2 <= r <= 13 and 2 <= c <= 13) else f"SIG_{r}_{c}",
    )
    cand_balls = [
        p for p in pads_065 if p.net.startswith("SIG_") and abs(p.x - 1200.0) < 6.0 * pitch_065 and abs(p.y - 1000.0) < 6.0 * pitch_065
    ][:24]
    dst_pads: list[PcbPad] = []
    edges: list[tuple[str, PcbPad, PcbPad, float]] = []
    for i, bp in enumerate(cand_balls):
        side, k = i % 4, i // 4
        if side == 0:
            dx, dy = 2100.0, 480.0 + k * 140.0
        elif side == 1:
            dx, dy = 300.0, 480.0 + k * 140.0
        elif side == 2:
            dx, dy = 600.0 + k * 160.0, 1720.0
        else:
            dx, dy = 600.0 + k * 160.0, 280.0
        dp = PcbPad(str(i + 1), f"d_{i}", bp.net, 1, dx, dy, 18.0, 18.0)
        dst_pads.append(dp)
        edges.append((bp.net, bp, dp, 4.0))

    u2 = PcbComponent("c2", "U2", 1, 1200.0, 1000.0, 0.0, pads=dst_pads, bbox=(280.0, 260.0, 2120.0, 1740.0))
    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    pcb = ParsedPcb(
        title="BGA256_SPEED",
        uuid="bga256_speed",
        board_bbox=(0.0, 0.0, 2400.0, 2000.0),
        board_outline=[(0.0, 0.0), (2400.0, 0.0), (2400.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers=_layers_dict(lids_12l),
        nets={p.net for p in pads_065},
        components={"U1": u1_065, "U2": u2},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    fab = _fab_hdi()

    # Check S2 P0-3 BGA-pitch grid selection: 0.65 mm -> even divisor 6 -> fg ~= 4.265 mil
    fg_sel, phase_ref = select_bga_aligned_fine_grid(pcb, is_ultra_fine=True)
    assert 4.20 <= fg_sel <= 4.30
    assert phase_ref is not None
    # Verify a ball center AND an exact half-pitch channel midpoint both align cleanly on the grid!
    b0 = pads_065[0]
    mid_x = b0.x + 0.5 * pitch_065
    assert abs(((b0.x - phase_ref[0]) / fg_sel) - round((b0.x - phase_ref[0]) / fg_sel)) < 0.02
    assert abs(((mid_x - phase_ref[0]) / fg_sel) - round((mid_x - phase_ref[0]) / fg_sel)) < 0.02

    # Run fast flat-array 3D fine-grid A* on 256-ball 12L VIPPO BGA
    fan = synthesize_bga_fanout(
        pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 21, 23, 2),
        plane_layers=(15, 18, 19, 20, 22, 24),
    )
    t0 = time.perf_counter()
    nt, nv, su = _rescue_unrouted_fine_grid_once(
        pcb,
        edges,
        fan["tracks"],
        fan["vias"],
        [*pads_065, *dst_pads],
        14.0,
        8.0,
        has_fine_pitch=True,
        clearance_mil=3.5,
        fabrication=fab,
        signal_layers=(1, 16, 17, 21, 23, 2),
        via_cost_bias="balanced",
    )
    dt = time.perf_counter() - t0
    assert len(su) == 0, f"Expected 24/24 routed on 256-ball 12L BGA, stuck={su}"
    assert dt < 8.0, f"Flat-array 3D fine-grid A* too slow: {dt:.2f}s"
    assert len(nt) > 0


# ---------------------------------------------------------------------------
# 6. Adaptive Final-Pass Via-Penalty Relaxation (`via_cost_bias="high"`)
# ---------------------------------------------------------------------------


def test_adaptive_final_pass_via_relaxation_rescues_stuck_tail():
    # Build a 6L board where 2 nets require a triple-layer bridge (L1 -> L3 -> L4 -> L1) across
    # overlapping keepout curtains, while `via_cost_bias="high"` initially penalizes multi-hop vias.
    p_a1 = PcbPad("1", "a1", "STUCK_1", 1, 200.0, 500.0, 18.0, 18.0)
    p_b1 = PcbPad("2", "b1", "STUCK_1", 1, 1200.0, 500.0, 18.0, 18.0)
    p_a2 = PcbPad("3", "a2", "STUCK_2", 1, 200.0, 560.0, 18.0, 18.0)
    p_b2 = PcbPad("4", "b2", "STUCK_2", 1, 1200.0, 560.0, 18.0, 18.0)
    # Create staggered keepout curtains forcing L1 -> L16 -> L2 -> L16 -> L1 hops
    regs = [
        # Block L1 and L2 across x=450..500 (must be on L16)
        PcbRegion("K_L1_1", 1, ["TRACK"], (450.0, 100.0, 500.0, 900.0), []),
        PcbRegion("K_L2_1", 2, ["TRACK"], (450.0, 100.0, 500.0, 900.0), []),
        # Block L1 and L16 across x=700..750 (must hop to L2!)
        PcbRegion("K_L1_2", 1, ["TRACK"], (700.0, 100.0, 750.0, 900.0), []),
        PcbRegion("K_L16_2", 16, ["TRACK"], (700.0, 100.0, 750.0, 900.0), []),
        # Block L1 and L2 across x=950..1000 (must hop back to L16!)
        PcbRegion("K_L1_3", 1, ["TRACK"], (950.0, 100.0, 1000.0, 900.0), []),
        PcbRegion("K_L2_3", 2, ["TRACK"], (950.0, 100.0, 1000.0, 900.0), []),
    ]
    pcb = ParsedPcb(
        title="ADAPTIVE_RELAX",
        uuid="adaptive_relax",
        board_bbox=(0.0, 0.0, 1400.0, 1000.0),
        board_outline=[(0.0, 0.0), (1400.0, 0.0), (1400.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18)),
        nets={"STUCK_1", "STUCK_2"},
        components={
            "U1": PcbComponent("c1", "U1", 1, 200.0, 530.0, 0.0, pads=[p_a1, p_a2], bbox=(180.0, 480.0, 220.0, 580.0)),
            "U2": PcbComponent("c2", "U2", 1, 1200.0, 530.0, 0.0, pads=[p_b1, p_b2], bbox=(1180.0, 480.0, 1220.0, 580.0)),
        },
        tracks=[],
        vias=[],
        regions=regs,
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    fab = _fab_hdi()
    edges = [("STUCK_1", p_a1, p_b1, 4.5), ("STUCK_2", p_a2, p_b2, 4.5)]
    nt, nv, su = _rescue_unrouted_fine_grid(
        pcb,
        edges,
        [],
        [],
        [p_a1, p_b1, p_a2, p_b2],
        14.0,
        8.0,
        has_fine_pitch=True,
        clearance_mil=4.0,
        fabrication=fab,
        signal_layers=(1, 16, 2),
        via_cost_bias="high",
    )
    assert len(su) == 0, f"Adaptive final-pass relaxation should complete both multi-hop nets: {su}"
    assert len(nt) > 0 and len(nv) >= 4

    # Also verify `pathfinder_negotiated_fine_grid_rescue` completes cleanly under `via_cost_bias="high"`
    pf_t, pf_v, pf_stats = pathfinder_negotiated_fine_grid_rescue(
        pcb,
        edges,
        [],
        [],
        [p_a1, p_b1, p_a2, p_b2],
        14.0,
        8.0,
        locked_nets=set(),
        signal_layers=(1, 16, 2),
        clearance_mil=4.0,
        fabrication=fab,
        via_cost_bias="high",
        budget_s=15.0,
        max_rounds=3,
    )
    assert pf_stats["rescued"] == 2
    assert pf_stats["still_unrouted"] == 0
    assert len(pf_t) > 0 and len(pf_v) >= 4


# ---------------------------------------------------------------------------
# 7. Power-Rail Pad-Entry Neck-Down (`S2 P1-8`)
# ---------------------------------------------------------------------------


def test_power_rail_pad_entry_neckdown_preserves_external_trunk_width():
    # Fine-pitch 0.50 mm (19.685 mil) QFP edge: pad width=10 mil, pitch=20 mil -> edge-to-edge gap = 10 mil.
    # Centered launch clearance for a 14 mil rail at 4.0 mil clearance would need 14/2 + 5 + 4 = 16 mil < 20 mil
    # Wait: neighbor pad edge is at 20 - 5 = 15 mil from center, so max legal centered track width = 2*(15 - 4) = 22?
    # Let's make pitch = 19.685 mil and pad width = 12.0 mil -> neighbor edge = 19.685 - 6.0 = 13.685 mil,
    # max centered width = 2*(13.685 - 4.0 - 0.5) = 18.37, or with pad width = 13.0 mil & clr = 4.2 -> max = 16.5;
    # Make pitch = 17.5 mil, pad width = 10.0 mil -> neighbor edge at 12.5 mil, max centered width @ 4.0 clr = 2*(12.5 - 4.0) = 17?
    # Wait: along Y, pads are stacked horizontally (width=10.0, height=28.0) at dx = 17.5 mil, so a vertical trace
    # width `w` needs `w/2 + 4.0 <= 17.5 - 5.0 = 12.5` -> max `w = 17.0`. With dx = 15.0 mil (0.38mm QFN) and pad_w = 8.5 mil:
    # neighbor edge = 15.0 - 4.25 = 10.75 mil -> max centered width at clr=4.0 is `2*(10.75 - 4.0) = 13.5 mil < 16.0 mil`!
    # So a 16.0 mil power rail MUST neck down within <= 35 mil of the pin, then expand to >= 12.0 mil (0.75*16) outside!
    qfn_pads = [
        PcbPad("1", "q1", "SIG_L", 1, 385.0, 500.0, 8.5, 24.0),
        PcbPad("2", "q2", "VDD_3V3_IO", 1, 400.0, 500.0, 8.5, 24.0),
        PcbPad("3", "q3", "SIG_R", 1, 415.0, 500.0, 8.5, 24.0),
        PcbPad("4", "q4", "SIG_X", 1, 430.0, 500.0, 8.5, 24.0),
        PcbPad("5", "q5", "SIG_Y", 1, 445.0, 500.0, 8.5, 24.0),
    ]
    pwr_pin = qfn_pads[1]
    cap_pad = PcbPad("1", "c1_1", "VDD_3V3_IO", 1, 400.0, 860.0, 28.0, 28.0)
    u1 = PcbComponent("cu1", "U1", 1, 415.0, 460.0, 0.0, footprint_name="QFN-32_0.4mm", pads=qfn_pads, bbox=(370.0, 420.0, 460.0, 515.0))
    c1 = PcbComponent("cc1", "C1", 1, 400.0, 860.0, 0.0, footprint_name="C0603", pads=[cap_pad], bbox=(380.0, 840.0, 420.0, 880.0))

    pcb = ParsedPcb(
        title="PWR_NECKDOWN",
        uuid="pwr_neckdown",
        board_bbox=(0.0, 0.0, 900.0, 1100.0),
        board_outline=[(0.0, 0.0), (900.0, 0.0), (900.0, 1100.0), (0.0, 1100.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16)),
        nets={"VDD_3V3_IO", "SIG_L", "SIG_R", "SIG_X", "SIG_Y"},
        components={"U1": u1, "C1": c1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    fab = Fabrication(
        min_track_mil=4.0,
        copper_clearance_mil=4.0,
        edge_clearance_mil=16.0,
        min_drill_mil=8.0,
        min_hole_gap_mil=8.0,
        min_annular_ring_mil=3.0,
        source=Source("test", "1", "test"),
    )
    nt, _nv, su = _rescue_unrouted_fine_grid(
        pcb,
        [("VDD_3V3_IO", pwr_pin, cap_pad, 16.0)],
        [],
        [],
        [*qfn_pads, cap_pad],
        14.0,
        8.0,
        has_fine_pitch=True,
        clearance_mil=4.0,
        fabrication=fab,
        plan_widths={"VDD_3V3_IO": 16.0},
        signal_layers=(1, 2),
        via_cost_bias="balanced",
    )
    assert len(su) == 0, f"16 mil power rail should escape fine-pitch IC pin via <= 35 mil neck-down: {su}"
    pwr_segs = [t for t in nt if t.net == "VDD_3V3_IO"]
    assert len(pwr_segs) >= 2

    # Outside the 35 mil pin-entry halo, NO trunk segment may shrink below 0.75 * 16.0 = 12.0 mil!
    external_segs = [
        t
        for t in pwr_segs
        if max(math.hypot(t.x1 - pwr_pin.x, t.y1 - pwr_pin.y), math.hypot(t.x2 - pwr_pin.x, t.y2 - pwr_pin.y)) > 36.0
    ]
    assert len(external_segs) >= 1
    assert all(t.width >= 12.0 - 1e-3 for t in external_segs), f"External trunk shrank below 0.75*16: {external_segs}"
    assert max(t.width for t in external_segs) >= 15.5, f"External trunk should expand to full 16 mil: {external_segs}"

    # Entry segment touching the fine-pitch pin must be short (<= 36 mil) and cleanly necked (< 16.0 mil)
    entry_segs = [
        t
        for t in pwr_segs
        if min(math.hypot(t.x1 - pwr_pin.x, t.y1 - pwr_pin.y), math.hypot(t.x2 - pwr_pin.x, t.y2 - pwr_pin.y)) <= 12.0
    ]
    assert len(entry_segs) >= 1
    assert any(t.width < 15.5 and math.hypot(t.x2 - t.x1, t.y2 - t.y1) <= 36.0 for t in entry_segs)


# ---------------------------------------------------------------------------
# 8. HS Router: BGA-Perimeter Diff Breakout Portal (`S2 P0-4`) & Coupled Common-Mode Trombone Tuning
# ---------------------------------------------------------------------------


def test_hs_bga_perimeter_diff_breakout_portal_and_coupled_common_mode_tuning():
    # Part A: S2 P0-4 — 0.65mm (25.59 mil) VIPPO BGA (11.59 mil inter-via gap) with a 4.5/5.0 mil diff pair
    # (`2*w + gap = 14.0 mil > 11.59 mil`!). Must neck down through adjacent 11.59 mil channels to perimeter
    # portals outside the BGA moat, then launch coupled centerline A* cleanly!
    pitch = 0.65 / 0.0254
    bga_cx, bga_cy = 500.0, 600.0

    def _bga_dp_net(r: int, c: int) -> str:
        if r == 3 and c == 5:
            return "MIPI_D0_P"
        if r == 4 and c == 5:
            return "MIPI_D0_N"
        if (r + c) % 4 == 0:
            return "GND"
        return f"BG_{r}_{c}"

    u1, u1_pads = _make_12l_bga_grid(rows=8, cols=8, pitch_mil=pitch, cx=bga_cx, cy=bga_cy, ball_net_fn=_bga_dp_net)
    p_pos_bga = next(p for p in u1_pads if p.net == "MIPI_D0_P")
    p_neg_bga = next(p for p in u1_pads if p.net == "MIPI_D0_N")
    cam_pos = PcbPad("1", "j1_1", "MIPI_D0_P", 1, 1300.0, p_pos_bga.y, 16.0, 16.0)
    cam_neg = PcbPad("2", "j1_2", "MIPI_D0_N", 1, 1300.0, p_neg_bga.y, 16.0, 16.0)
    j1 = PcbComponent("cj1", "J1", 1, 1300.0, bga_cy, 0.0, pads=[cam_pos, cam_neg], bbox=(1280.0, bga_cy - 50.0, 1320.0, bga_cy + 50.0))

    pcb = ParsedPcb(
        title="BGA_DP_BREAKOUT",
        uuid="bga_dp_breakout",
        board_bbox=(0.0, 0.0, 1600.0, 1200.0),
        board_outline=[(0.0, 0.0), (1600.0, 0.0), (1600.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18, 19, 20)),
        nets={p.net for p in (*u1_pads, cam_pos, cam_neg)},
        components={"U1": u1, "J1": j1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    fan = synthesize_bga_fanout(
        pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 2),
        plane_layers=(15, 18, 20),
        diff_pair_mates={"MIPI_D0_P": "MIPI_D0_N", "MIPI_D0_N": "MIPI_D0_P"},
    )
    dp_spec = DiffPairSpec(
        pos_net="MIPI_D0_P",
        neg_net="MIPI_D0_N",
        width_mil=4.5,
        gap_mil=5.0,
        layers=(16, 17, 19, 1),
        max_skew_mil=15.0,
        clearance_mil=4.0,
    )

    # Direct unit test of `plan_bga_diff_pair_perimeter_portal`
    bga_info = detect_bga_arrays(pcb)[0]
    obs_dp = _ObstacleContext(pcb, fan["tracks"], fan["vias"], edge_inset_mil=16.0)
    v_pos = next(v for v in fan["vias"] if v.net == "MIPI_D0_P")
    v_neg = next(v for v in fan["vias"] if v.net == "MIPI_D0_N")
    vp_pad = PcbPad("VP", "vp", "MIPI_D0_P", 12, v_pos.x, v_pos.y, v_pos.via_d, v_pos.via_d, hole_d=v_pos.hole_d)
    vn_pad = PcbPad("VN", "vn", "MIPI_D0_N", 12, v_neg.x, v_neg.y, v_neg.via_d, v_neg.via_d, hole_d=v_neg.hole_d)
    portal = plan_bga_diff_pair_perimeter_portal(
        bga_info,
        obs_dp,
        vp_pad,
        vn_pad,
        "MIPI_D0_P",
        "MIPI_D0_N",
        (16, 17, 19),
        trunk_w=4.5,
        trunk_gap=5.0,
        w_neck=3.5,
        via_od=14.0,
        via_drill=8.0,
        fab_clr=3.5,
        trunk_clr=4.0,
        dest_p_xy=(cam_pos.x, cam_pos.y),
        dest_n_xy=(cam_neg.x, cam_neg.y),
    )
    assert portal is not None
    assert portal["portal_pos"].x > u1.bbox[2] and portal["portal_neg"].x > u1.bbox[2]
    assert len(portal["tracks"]) >= 2
    for tr in portal["tracks"]:
        for fv in fan["vias"]:
            if fv.net == tr.net:
                continue
            d_v = _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, fv.x, fv.y)
            assert d_v >= tr.width * 0.5 + fv.via_d * 0.5 + 3.4

    # Full `route_coupled_diff_pairs` integration test
    dp_res = route_coupled_diff_pairs(
        pcb,
        [dp_spec],
        existing_tracks=fan["tracks"],
        existing_vias=fan["vias"],
        fab_clearance_mil=3.5,
        fab_min_track_mil=3.5,
        via_od_mil=14.0,
        via_drill_mil=8.0,
    )
    assert dp_res["pairs"][0]["routed"] is True
    assert "MIPI_D0_P" in dp_res["routed_nets"] and "MIPI_D0_N" in dp_res["routed_nets"]
    assert dp_res["pairs"][0].get("bga_perimeter_breakout") is True

    # Part B: Common-mode coupled trombone tuning for inter-pair MIPI skew (zero coupling loss!)
    tune_pcb = ParsedPcb(
        title="MIPI_CM_TUNE",
        uuid="mipi_cm_tune",
        board_bbox=(0.0, 0.0, 2000.0, 1200.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers=_layers_dict((1, 2, 15, 16, 17, 18)),
        nets={"MIPI_CLK_P", "MIPI_CLK_N", "MIPI_D0_P", "MIPI_D0_N"},
        components={},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    # Pair 1 (CLK): 1200 mil long, tightly coupled (w=4.5, gap=5.0 -> pitch=9.5 mil), locked
    # Pair 2 (D0):  1060 mil long (140 mil shorter!), tightly coupled (w=4.5, gap=5.0 -> pitch=9.5 mil), locked
    init_dp_tracks = [
        TrackSpec("MIPI_CLK_P", 16, 300.0, 800.0, 1500.0, 800.0, 4.5, True),
        TrackSpec("MIPI_CLK_N", 16, 300.0, 809.5, 1500.0, 809.5, 4.5, True),
        TrackSpec("MIPI_D0_P", 16, 300.0, 450.0, 1360.0, 450.0, 4.5, True),
        TrackSpec("MIPI_D0_N", 16, 300.0, 459.5, 1360.0, 459.5, 4.5, True),
    ]
    # Direct unit test of `tune_coupled_diff_pair_common_mode`
    cm_tracks, cm_added = tune_coupled_diff_pair_common_mode(
        tune_pcb,
        init_dp_tracks,
        [],
        "MIPI_D0_P",
        "MIPI_D0_N",
        140.0,
        clearance_mil=4.5,
    )
    assert cm_added >= 120.0
    len_p = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in cm_tracks if t.net == "MIPI_D0_P")
    len_n = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in cm_tracks if t.net == "MIPI_D0_N")
    assert abs(len_p - len_n) <= 2.0, f"Common-mode trombone introduced intra-pair skew: P={len_p:.2f} vs N={len_n:.2f}"

    # Verify via `tune_length_groups` end-to-end
    lg = LengthGroupSpec(
        name="MIPI_CSI0",
        nets=("MIPI_CLK_P", "MIPI_CLK_N", "MIPI_D0_P", "MIPI_D0_N"),
        max_skew_mil=20.0,
    )
    tuned_tracks, lg_rep = tune_length_groups(tune_pcb, init_dp_tracks, [], [lg], clearance_mil=4.5)
    assert len(lg_rep) == 1
    assert lg_rep[0]["converged"] is True, lg_rep[0]
    assert lg_rep[0]["coupled_pairs_tuned"] >= 1
    assert lg_rep[0]["new_spread_mil"] <= 20.0

    # Verify coupling remains intact and zero P/N clearance violations
    p_segs = [t for t in tuned_tracks if t.net == "MIPI_D0_P"]
    n_segs = [t for t in tuned_tracks if t.net == "MIPI_D0_N"]
    coup = compute_diff_pair_coupling_metrics(
        p_segs, n_segs, [], [], [], [], width_mil=4.5, gap_mil=5.0
    )
    assert coup["coupling_pct"] >= 85.0, f"Common-mode tuning broke coupling: {coup}"
    assert coup["skew_mil"] <= 2.0, f"Common-mode tuning introduced intra-pair skew: {coup}"
    assert coup["sawtooth_micro_segs"] == 0, f"Common-mode tuning created sawtooth segments: {coup}"
    for ps in p_segs:
        for ns in n_segs:
            d_pn = _seg_to_seg_dist(ps.x1, ps.y1, ps.x2, ps.y2, ns.x1, ns.y1, ns.x2, ns.y2)
            assert d_pn >= 4.5 + 4.0, f"Common-mode trombone violated P/N gap: {d_pn:.2f}"


# ---------------------------------------------------------------------------
# 9. TaishanPi-Grade Geometry-Pruned Outer GND Copper + Master Rules Audit
# ---------------------------------------------------------------------------


def test_pruned_outer_gnd_pour_shapely_and_pure_fallback_and_master_rules():
    # 8L board with:
    # - Open wide board areas on L1 and L2 (must remain rich poured GND copper!)
    # - Two parallel L1 signal tracks creating a narrow 16 mil sliver corridor (< 24 mil -> MUST be masked!)
    # - A closed L1 signal track box forming an isolated un-stitchable pocket (blocked on opposite side by SMD pad -> MUST be masked!)
    gnd_tht = PcbPad("1", "g1", "GND", 12, 200.0, 200.0, 44.0, 44.0, hole_d=24.0)
    # Bottom-side SMD pad sitting right underneath the L1 boxed pocket so no legal stitch via can punch through!
    bot_blocker = PcbPad("2", "b1", "SIG_BOT", 2, 650.0, 650.0, 90.0, 90.0)
    u1 = PcbComponent("c1", "J1", 1, 200.0, 200.0, 0.0, pads=[gnd_tht], bbox=(170.0, 170.0, 230.0, 230.0))
    u2 = PcbComponent("c2", "U2", 2, 650.0, 650.0, 0.0, pads=[bot_blocker], bbox=(600.0, 600.0, 700.0, 700.0))

    l1_tracks = [
        # Narrow sliver corridor: 2 parallel tracks 36 mil center-to-center (width=6, pour_clr~7 -> copper gap = 16 mil < 24 mil!)
        TrackSpec("SIG_S1", 1, 320.0, 300.0, 1000.0, 300.0, 6.0, True),
        TrackSpec("SIG_S2", 1, 320.0, 336.0, 1000.0, 336.0, 6.0, True),
        # Closed boxed pocket on L1 around (650, 650) with inner copper ~60x60 mil, blocked by bot_blocker SMD pad
        TrackSpec("SIG_B1", 1, 610.0, 610.0, 690.0, 610.0, 6.0, True),
        TrackSpec("SIG_B2", 1, 690.0, 610.0, 690.0, 690.0, 6.0, True),
        TrackSpec("SIG_B3", 1, 690.0, 690.0, 610.0, 690.0, 6.0, True),
        TrackSpec("SIG_B4", 1, 610.0, 690.0, 610.0, 610.0, 6.0, True),
    ]
    lids_8l = (1, 2, 15, 16, 17, 18, 19, 20)
    pcb = ParsedPcb(
        title="PRUNED_OUTER_8L",
        uuid="pruned_outer_8l",
        board_bbox=(0.0, 0.0, 1400.0, 1000.0),
        board_outline=[(0.0, 0.0), (1400.0, 0.0), (1400.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=_layers_dict(lids_8l),
        nets={"GND", "SIG_BOT", "SIG_S1", "SIG_S2", "SIG_B1", "SIG_B2", "SIG_B3", "SIG_B4"},
        components={"J1": u1, "U2": u2},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    # Verify master_rules recognition of `"pruned"`
    prof_12 = get_master_profile(12)
    assert prof_12.supports_outer_gnd_pour_mode("pruned") is True
    assert normalize_outer_gnd_pour_mode("pruned", 12) == "pruned"
    assert normalize_outer_gnd_pour_mode("pruned", 8) == "pruned"

    # Run BOTH Shapely engine AND zero-dep pure-geometry grid fallback
    for force_fb, exp_engine in ((False, "shapely"), (True, "pure_grid")):
        res = synthesize_post_route_fanout_and_pours(
            pcb,
            existing_tracks=l1_tracks,
            existing_vias=[],
            include_plane_fanout=False,
            include_perimeter_stitch=True,
            include_interior_stitch=True,
            include_pours=True,
            outer_layer_gnd_pour="pruned",
            pruned_outer_min_width_mil=24.0,
            pruned_outer_force_pure_fallback=force_fb,
        )
        st = res["stats"]
        assert st["outer_layer_gnd_pour_effective"] == "pruned"
        assert st["pruned_outer_engine"] == exp_engine

        # Must emit full-board outer GND pours on BOTH L1(1) and Bottom(2)
        pour_lids = {p.layer_id for p in res["pours"] if p.net == "GND"}
        assert 1 in pour_lids and 2 in pour_lids

        # Must emit surgical `PRUNED_NO_POUR_L1_*` masks with `POUR` in prohibit_types
        pruned_regs = [r for r in res["cleanup_regions"] if r.name.startswith("PRUNED_NO_POUR_")]
        assert len(pruned_regs) >= 1, f"Expected surgical NO_POUR masks ({exp_engine}): {st}"
        assert all("POUR" in r.prohibit_types for r in pruned_regs)
        assert st["pruned_outer_slivers_masked"] + st["pruned_outer_dead_islands_masked"] >= 1
        assert st["pruned_outer_live_islands"] >= 2  # Wide live red L1 + blue L2 copper preserved!

        # Verify wide open board area at (1200, 850) is NOT masked by any L1 NO_POUR region
        for r in pruned_regs:
            if r.layer_id == 1:
                xs = [pt[0] for pt in r.polygon]
                ys = [pt[1] for pt in r.polygon]
                assert not (min(xs) <= 1200.0 <= max(xs) and min(ys) <= 850.0 <= max(ys))

        # Feed pours + PRUNED_NO_POUR regions into `score_master_taishan_aesthetics` -> recognizes `"pruned"`!
        scored_pcb = ParsedPcb(
            title=pcb.title,
            uuid=pcb.uuid,
            board_bbox=pcb.board_bbox,
            board_outline=pcb.board_outline,
            cutouts=[],
            layers=pcb.layers,
            nets=pcb.nets,
            components=pcb.components,
            tracks=[],
            vias=[],
            regions=[
                PcbRegion(
                    region_id=f"r_{i}",
                    layer_id=r.layer_id,
                    prohibit_types=list(r.prohibit_types),
                    bbox=(
                        min(pt[0] for pt in r.polygon),
                        min(pt[1] for pt in r.polygon),
                        max(pt[0] for pt in r.polygon),
                        max(pt[1] for pt in r.polygon),
                    ),
                    polygon=list(r.polygon),
                    name=r.name,
                )
                for i, r in enumerate(pruned_regs)
            ],
            pours=[
                PcbPour(
                    pour_id=f"pr_{i}",
                    net=p.net,
                    layer_id=p.layer_id,
                    name=p.name,
                    order=p.order,
                    bbox=(
                        min(pt[0] for pt in p.polygon),
                        min(pt[1] for pt in p.polygon),
                        max(pt[0] for pt in p.polygon),
                        max(pt[1] for pt in p.polygon),
                    ),
                    polygon=list(p.polygon),
                )
                for i, p in enumerate(res["pours"])
            ],
            poured_count=0,
            silk_texts=[],
        )
        audit_m = score_master_taishan_aesthetics(scored_pcb)
        assert audit_m["outer_gnd_pour_mode"] == "pruned"
        assert audit_m["outer_gnd_pour_layers"] == [1, 2]
        assert audit_m["outer_nopour_masks_count"] == len(pruned_regs)


# ---------------------------------------------------------------------------
# 9. v5.2.1 Regression Guards (TaishanPi-4M 12L Redraw Closures: P0-1, P0-3, P1-1)
# ---------------------------------------------------------------------------


def test_v521_bga_portal_accepts_obstacle_kwargs_and_grid_prefers_primary_soc() -> None:
    """P0-1 & P0-3: plan_bga_bus_escape_portals accepts obstacle_tracks/vias, and fine-grid selects primary SoC BGA."""
    from agent_eda_flow.pcb_macros import score_pcb_layout
    from agent_eda_flow.pcb_writer import ViaSpec

    # Build a 6L board with BOTH a large 0.65mm (25.59 mil) 10x10 signal-rich SoC BGA
    # AND a smaller 0.50mm (19.68 mil) 6x6 eMMC BGA with mostly NC balls (only 6 signal balls).
    soc_pads: list[PcbPad] = []
    idx = 0
    for r in range(10):
        for c in range(10):
            idx += 1
            net = "GND" if (r + c) % 4 == 0 else f"LPDDR4_DQ{idx % 32}"
            soc_pads.append(PcbPad(f"A{idx}", f"e_s{idx}", net, 1, 1000.0 + c * 25.59, 800.0 + r * 25.59, 14.0, 14.0, 0.0))
    emmc_pads: list[PcbPad] = []
    idx = 0
    for r in range(6):
        for c in range(6):
            idx += 1
            net = f"EMMC_D{idx}" if idx <= 6 else ""
            emmc_pads.append(PcbPad(f"E{idx}", f"e_e{idx}", net, 1, 500.0 + c * 19.68, 800.0 + r * 19.68, 12.0, 12.0, 0.0))

    u_soc = PcbComponent("c_soc", "U1", 1, 1115.0, 915.0, 0.0, pads=soc_pads, bbox=(985.0, 785.0, 1245.0, 1045.0))
    u_emmc = PcbComponent("c_emmc", "U4", 1, 549.0, 849.0, 0.0, pads=emmc_pads, bbox=(488.0, 788.0, 610.0, 910.0))
    # Also attach 80 PRUNED_NO_POUR masks -> score_pcb_layout MUST NOT flag L_EXCESS_KEEPOUTS!
    pruned_masks = [
        PcbRegion(
            region_id=f"pm_{k}",
            layer_id=1,
            prohibit_types=["POUR"],
            bbox=(100.0 + k * 5.0, 100.0, 110.0 + k * 5.0, 110.0),
            polygon=[(100.0 + k * 5.0, 100.0), (110.0 + k * 5.0, 100.0), (110.0 + k * 5.0, 110.0), (100.0 + k * 5.0, 110.0)],
            name=f"PRUNED_NO_POUR_L1_{k}",
        )
        for k in range(80)
    ]
    pcb = ParsedPcb(
        title="DualBgaV521",
        uuid="v521_bga",
        board_bbox=(0.0, 0.0, 2000.0, 1600.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1600.0), (0.0, 1600.0)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets=sorted({p.net for p in (*soc_pads, *emmc_pads) if p.net}),
        components={"U1": u_soc, "U4": u_emmc},
        tracks=[],
        vias=[],
        regions=pruned_masks,
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    # P0-1: obstacle_tracks & obstacle_vias keyword arguments MUST be accepted without TypeError
    res = plan_bga_bus_escape_portals(
        pcb,
        fanout_tracks=[],
        fanout_vias=[],
        obstacle_tracks=[TrackSpec("LOCKED_CLK", 1, 200.0, 200.0, 400.0, 200.0, 6.0)],
        obstacle_vias=[ViaSpec("LOCKED_CLK", 200.0, 200.0, 14.0, 8.0)],
    )
    assert res["ok"] is True

    # P0-3: Primary 0.65mm SoC (25.59 / 6 = 4.265 mil) MUST beat 6-signal 0.50mm eMMC (3.280 mil)!
    fg, ref_xy = select_bga_aligned_fine_grid(pcb, is_ultra_fine=True)
    assert abs(fg - 4.265) <= 0.01, f"Expected 0.65mm SoC fine-grid ~4.265 mil, got {fg}"
    assert ref_xy is not None and ref_xy[0] >= 990.0

    # P1-1: PRUNED_NO_POUR regions MUST NOT trigger L_EXCESS_KEEPOUTS in score_pcb_layout!
    sc = score_pcb_layout(pcb)
    assert not any(f.get("code") == "L_EXCESS_KEEPOUTS" for f in sc["findings"]), sc["findings"]

