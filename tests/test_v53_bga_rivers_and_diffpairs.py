"""v5.3 BGA-Portal Bus Rivers & Coupled Diff-Pair Upgrade Regression Suite.

Fully self-contained synthetic tests (zero external files or private paths):
  1. Dual-BGA portal preservation (`portals_list_by_net`) + backward-compatible
     `portals_by_net` 3-tuple + cross-BGA same-layer matching (`U1 <-> U2`) feeding
     `route_master_bus_rivers()` with zero BGA-end extra vias;
  2. Wide DDR (`>= 20` nets) byte-lane stratification across dual BGAs and
     `discover_parallel_bus_rivers()` byte-lane sub-river splitting (while leaving
     `<= 18`-net buses unsplit);
  3. BGA `poured_plane_nets` + `AVCC`/`DVCC` promotion directly to `plane_vias`
     (including Ring-0 balls and custom rail names) while preserving non-poured
     Ring-0 L1 escape signals;
  4. River router waterfall portal-to-spine entry (`|dy| > |dx|`), BGA-moat safe
     spine trim, Case 0B 2-via crossing underpass for permuted silicon pinouts,
     and BGA-portal non-contiguous partial commit (`>= max(3, ceil(0.45 * N))`);
  5. `hs_router` BGA VIPPO diff-pair reuse (both radial Ring-0/Ring-1 and deep
     inner-ring pairs) and cross-layer `all_cu_layers` via-to-track clearance safety.
"""

from __future__ import annotations

from typing import Any

from agent_eda_flow.bga_fanout import (
    plan_bga_bus_escape_portals,
    synthesize_bga_fanout,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbTrack,
)
from agent_eda_flow.hs_router import (
    DiffPairSpec,
    _ObstacleContext,
    route_coupled_diff_pairs,
)
from agent_eda_flow.pcb_writer import TrackSpec, ViaSpec
from agent_eda_flow.river_router import (
    _RiverObstacleIndex,
    _seg_to_point_dist,
    _seg_to_seg_dist,
    discover_parallel_bus_rivers,
    route_master_bus_rivers,
)


def _layers_dict(layer_ids: tuple[int, ...]) -> dict[int, dict[str, Any]]:
    return {lid: {"layerId": lid, "use": True} for lid in layer_ids}


def _make_bga_comp(
    *,
    designator: str,
    rows: int,
    cols: int,
    pitch_mil: float,
    cx: float,
    cy: float,
    ball_net_fn: Any,
    pad_d: float = 12.0,
) -> tuple[PcbComponent, list[PcbPad]]:
    pads: list[PcbPad] = []
    for r in range(rows):
        for c in range(cols):
            px = round(cx + (c - 0.5 * (cols - 1)) * pitch_mil, 3)
            py = round(cy + (r - 0.5 * (rows - 1)) * pitch_mil, 3)
            net = ball_net_fn(r, c)
            pads.append(PcbPad(f"R{r}C{c}", f"{designator}_{r}_{c}", net, 1, px, py, pad_d, pad_d))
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
        mpn=f"IC_{designator}",
        lcsc="",
        value=f"IC_{designator}",
        pads=pads,
        bbox=(cx - half_w, cy - half_h, cx + half_w, cy + half_h),
    )
    return comp, pads


def _assert_zero_copper_clearances(
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    *,
    fab_clr: float = 3.5,
    tol: float = 0.15,
) -> None:
    by_lid: dict[int, list[TrackSpec]] = {}
    for tr in tracks:
        by_lid.setdefault(tr.layer_id, []).append(tr)
    for lid, tlist in by_lid.items():
        for i, a in enumerate(tlist):
            for b in tlist[i + 1 :]:
                if a.net == b.net:
                    continue
                d = _seg_to_seg_dist(a.x1, a.y1, a.x2, a.y2, b.x1, b.y1, b.x2, b.y2)
                req = 0.5 * (a.width + b.width) + fab_clr - tol
                assert d >= req, f"Track-track short L{lid}: {a.net} vs {b.net} d={d:.2f} < {req:.2f}"
    for tr in tracks:
        for v in vias:
            if v.net == tr.net:
                continue
            d = _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, v.x, v.y)
            req = 0.5 * (tr.width + v.via_d) + fab_clr - tol
            assert d >= req, (
                f"Track-via short L{tr.layer_id}: {tr.net} vs via {v.net}@({v.x:.1f},{v.y:.1f}) "
                f"d={d:.2f} < {req:.2f}"
            )


# ---------------------------------------------------------------------------
# 1. Dual-BGA Portal Preservation (`portals_list_by_net`) & Same-Layer Matching
# ---------------------------------------------------------------------------


def test_dual_bga_portals_list_preserves_both_bgas_and_matches_same_layer():
    pitch = 0.65 / 0.0254  # 25.59 mil
    ddr_rows = [2, 3, 4, 5, 6, 7]

    def _u1_net(r: int, c: int) -> str:
        # Inner column c=7 facing East toward U2
        if c == 7 and r in ddr_rows:
            return f"LPDDR4_DQ{r - 2}"
        if (r + c) % 4 == 0:
            return "GND"
        return f"U1_S_{r}_{c}"

    def _u2_net(r: int, c: int) -> str:
        # Inner column c=2 facing West toward U1 (different ring/side, same bus!)
        if c == 2 and r in ddr_rows:
            return f"LPDDR4_DQ{r - 2}"
        if (r + c) % 4 == 0:
            return "GND"
        return f"U2_S_{r}_{c}"

    u1, u1_pads = _make_bga_comp(
        designator="U1", rows=10, cols=10, pitch_mil=pitch, cx=650.0, cy=900.0, ball_net_fn=_u1_net
    )
    u2, u2_pads = _make_bga_comp(
        designator="U2", rows=10, cols=10, pitch_mil=pitch, cx=1550.0, cy=900.0, ball_net_fn=_u2_net
    )
    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    sig_layers = (1, 16, 17, 19, 21, 23, 2)
    plane_layers = (15, 18, 20, 22, 24)
    pcb = ParsedPcb(
        title="DUAL_BGA_12L",
        uuid="dual_bga_12l",
        board_bbox=(0.0, 0.0, 2200.0, 1800.0),
        board_outline=[(0.0, 0.0), (2200.0, 0.0), (2200.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers=_layers_dict(lids_12l),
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
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        poured_plane_nets={"GND"},
        min_hole_gap_mil=8.0,
    )
    assert fan["ok"] is True

    pres = plan_bga_bus_escape_portals(
        pcb,
        fanout_tracks=fan["tracks"],
        fanout_vias=fan["vias"],
        layer_assignments=fan["layer_assignments"],
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        exclude_nets={"GND"},
    )
    assert pres["ok"] is True
    assert "portals_list_by_net" in pres
    assert pres["stats"]["dual_bga_matched_nets"] == 6
    assert pres["stats"]["dual_bga_same_layer_nets"] == 6

    ddr_nets = [f"LPDDR4_DQ{i}" for i in range(6)]
    shared_lids: set[int] = set()
    for n in ddr_nets:
        # Backward compatibility: `portals_by_net[n]` stays a 3-tuple `(lid, x, y)`
        p_lid, p_x, p_y = pres["portals_by_net"][n]
        assert p_lid in {16, 17, 19, 21, 23}
        assert p_x > 0.0 and p_y > 0.0

        # New `portals_list_by_net[n]` preserves BOTH U1 and U2 portals on the SAME layer!
        plist = pres["portals_list_by_net"][n]
        assert len(plist) == 2, f"Expected 2 dual-BGA portals for {n}, got {plist}"
        lids_n = {pt[0] for pt in plist}
        assert len(lids_n) == 1, f"Dual-BGA portals for {n} mismatched layers: {plist}"
        shared_lids.update(lids_n)
        xs = sorted(pt[1] for pt in plist)
        assert xs[0] > u1.bbox[2] and xs[1] < u2.bbox[0]

    assert len(shared_lids) == 1
    shared_lid = next(iter(shared_lids))

    # Feed `portals_list_by_net` directly into `route_master_bus_rivers`
    rv = route_master_bus_rivers(
        pcb,
        [],
        auto_discover=True,
        existing_tracks=[*fan["tracks"], *pres["tracks"]],
        existing_vias=fan["vias"],
        bga_portals=pres["portals_list_by_net"],
        fab_clearance_mil=3.5,
        min_hole_gap_mil=8.0,
    )
    ddr_r = next(r for r in rv["rivers"] if any(n.startswith("LPDDR4_DQ") for n in r["nets"]))
    assert ddr_r["rolled_back"] is False
    assert ddr_r["layer_id"] == shared_lid
    assert ddr_r["routed_nets"] == 6
    # Dual-BGA same-layer monotonic river must add ZERO extra vias at BOTH ends!
    assert len(rv["vias"]) == 0
    _assert_zero_copper_clearances(
        [*fan["tracks"], *pres["tracks"], *rv["tracks"]],
        [*fan["vias"], *rv["vias"]],
        fab_clr=3.5,
    )


# ---------------------------------------------------------------------------
# 2. Wide DDR Byte-Lane Layer Stratification & Sub-River Splitting
# ---------------------------------------------------------------------------


def test_wide_ddr_byte_lane_stratification_and_subriver_split():
    pitch = 0.65 / 0.0254
    # 22 DDR nets spanning B0 (8), B1 (8), and CA (6) across U1 <-> U2
    ddr_names = (
        [f"DDR_CH0_DQA{i}" for i in range(8)]
        + [f"DDR_CH0_DQA{i}" for i in range(8, 16)]
        + [f"DDR_CH0_CAA{i}" for i in range(6)]
    )
    pos_map: dict[tuple[int, int], str] = {}
    idx = 0
    for c in (9, 8, 7):
        for r in range(2, 10):
            if idx < len(ddr_names):
                pos_map[(r, c)] = ddr_names[idx]
                idx += 1

    u2_pos_map = {(r, 11 - c): net for (r, c), net in pos_map.items()}

    u1, u1_pads = _make_bga_comp(
        designator="U1",
        rows=12,
        cols=12,
        pitch_mil=pitch,
        cx=650.0,
        cy=900.0,
        ball_net_fn=lambda r, c: pos_map.get((r, c), "GND" if (r + c) % 4 == 0 else f"U1_{r}_{c}"),
    )
    u2, u2_pads = _make_bga_comp(
        designator="U2",
        rows=12,
        cols=12,
        pitch_mil=pitch,
        cx=1650.0,
        cy=900.0,
        ball_net_fn=lambda r, c: u2_pos_map.get((r, c), "GND" if (r + c) % 4 == 0 else f"U2_{r}_{c}"),
    )
    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    sig_layers = (1, 16, 17, 19, 21, 23, 2)
    plane_layers = (15, 18, 20, 22, 24)
    pcb = ParsedPcb(
        title="WIDE_DDR_12L",
        uuid="wide_ddr_12l",
        board_bbox=(0.0, 0.0, 2400.0, 1800.0),
        board_outline=[(0.0, 0.0), (2400.0, 0.0), (2400.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers=_layers_dict(lids_12l),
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
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        poured_plane_nets={"GND"},
        min_hole_gap_mil=8.0,
    )
    la = fan["layer_assignments"]
    b0_lids = {la[f"DDR_CH0_DQA{i}"] for i in range(8)}
    b1_lids = {la[f"DDR_CH0_DQA{i}"] for i in range(8, 16)}
    ca_lids = {la[f"DDR_CH0_CAA{i}"] for i in range(6)}
    assert len(b0_lids) == 1 and len(b1_lids) == 1 and len(ca_lids) == 1
    # Distinct byte-lane/CA tiers should be stratified onto distinct inner layers on 12L
    assert len(b0_lids | b1_lids | ca_lids) >= 2

    pres = plan_bga_bus_escape_portals(
        pcb,
        fanout_tracks=fan["tracks"],
        fanout_vias=fan["vias"],
        layer_assignments=la,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        exclude_nets={"GND"},
    )
    assert pres["stats"]["dual_bga_matched_nets"] > 0
    assert pres["stats"]["dual_bga_same_layer_nets"] == pres["stats"]["dual_bga_matched_nets"]

    discovered = discover_parallel_bus_rivers(pcb, exclude_nets={"GND"})
    ddr_subrivers = [s for s in discovered if "DDR" in s.name.upper()]
    assert len(ddr_subrivers) == 3, f"Expected 3 DDR byte-lane/CA sub-rivers, got {[s.name for s in ddr_subrivers]}"
    assert all(len(s.nets) <= 12 for s in ddr_subrivers)
    assert sum(len(s.nets) for s in ddr_subrivers) == 22


# ---------------------------------------------------------------------------
# 3. BGA Split-Pour `poured_plane_nets` & `AVCC`/`DVCC` -> Direct `plane_vias`
# ---------------------------------------------------------------------------


def test_bga_poured_plane_nets_and_avcc_promote_directly_to_plane_vias():
    pitch = 0.65 / 0.0254

    def _ball_net(r: int, c: int) -> str:
        # Ring-0 balls of poured power rails AND custom non-PWR_NET_RE rail name!
        if r == 0 and c == 1:
            return "VDD_LOG_S0"
        if r == 0 and c == 2:
            return "VDD_NPU_S0"
        if r == 0 and c == 3:
            return "VCC_3V3_S0"
        if r == 0 and c == 4:
            return "AVCC_1V8_S0"
        if r == 0 and c == 5:
            return "CUSTOM_RAIL_CORE"
        # Regular Ring-0 non-poured signal -> MUST stay L1 outer escape (0 fanout vias)
        if r == 0 and c == 6:
            return "GPIO_OUT_6"
        # Inner-ring poured rails
        if r == 3 and c in (3, 4):
            return "VDD_LOG_S0"
        if r == 4 and c in (3, 4):
            return "AVCC_1V8_S0"
        if r == 5 and c in (3, 4):
            return "CUSTOM_RAIL_CORE"
        if (r + c) % 4 == 0:
            return "GND"
        return f"SIG_{r}_{c}"

    u1, u1_pads = _make_bga_comp(
        designator="U1", rows=8, cols=8, pitch_mil=pitch, cx=800.0, cy=800.0, ball_net_fn=_ball_net
    )
    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    pcb = ParsedPcb(
        title="BGA_PLANE_VIAS_12L",
        uuid="bga_plane_vias_12l",
        board_bbox=(0.0, 0.0, 1800.0, 1600.0),
        board_outline=[(0.0, 0.0), (1800.0, 0.0), (1800.0, 1600.0), (0.0, 1600.0)],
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

    poured = {"GND", "VDD_LOG_S0", "VDD_NPU_S0", "VCC_3V3_S0", "AVCC_1V8_S0", "CUSTOM_RAIL_CORE"}
    fan = synthesize_bga_fanout(
        pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
        poured_plane_nets=poured,
        min_hole_gap_mil=8.0,
    )
    assert fan["ok"] is True

    # Count expected poured balls on U1
    expected_plane_balls = sum(1 for p in u1_pads if p.net in poured)
    assert fan["stats"]["plane_vias"] == expected_plane_balls

    # Every poured rail ball (including Ring 0 & custom name!) gets a VIPPO plane via and ZERO L1 escape stubs
    for rail in ("VDD_LOG_S0", "VDD_NPU_S0", "VCC_3V3_S0", "AVCC_1V8_S0", "CUSTOM_RAIL_CORE"):
        expected_cnt = sum(1 for p in u1_pads if p.net == rail)
        vias_cnt = sum(1 for v in fan["vias"] if v.net == rail)
        trks_cnt = sum(1 for t in fan["tracks"] if t.net == rail)
        assert vias_cnt == expected_cnt, f"{rail}: expected {expected_cnt} plane vias, got {vias_cnt}"
        assert trks_cnt == 0, f"{rail} should drop directly to inner plane with 0 outer stubs, got {trks_cnt}"

    # Regular Ring-0 signal GPIO_OUT_6 stays on L1 with 0 vias
    assert fan["layer_assignments"]["GPIO_OUT_6"] == 1
    assert not any(v.net == "GPIO_OUT_6" for v in fan["vias"])


# ---------------------------------------------------------------------------
# 4. Waterfall Portal Entry, BGA-Moat Safe Spine Trim, Underpass & Partial Commit
# ---------------------------------------------------------------------------


def test_river_waterfall_portal_entry_moat_trim_and_bga_partial_commit():
    pitch = 0.65 / 0.0254
    bus_rows = [1, 2, 3, 4, 5, 6, 7, 8]

    def _u1_net(r: int, c: int) -> str:
        if c == 8 and r in bus_rows:
            return f"RGMII_D{r - 1}"
        if (r + c) % 4 == 0:
            return "GND"
        return f"U1_X_{r}_{c}"

    u1, u1_pads = _make_bga_comp(
        designator="U1", rows=10, cols=10, pitch_mil=pitch, cx=600.0, cy=900.0, ball_net_fn=_u1_net
    )

    # Destination SMD IC U2 shifted +140 mil in Y (triggers angled waterfall / moat jog entry!)
    # Block lane #3 (`RGMII_D3`) at U2 with a tight foreign-net corral so it CANNOT connect,
    # verifying non-contiguous BGA partial commit (>= ceil(0.45 * 8) = 4, commits 7/8 lanes)!
    u2_pads: list[PcbPad] = []
    blocker_tracks: list[TrackSpec] = []
    blocker_vias: list[ViaSpec] = []
    for i in range(8):
        py = round(1040.0 + (i - 3.5) * 28.0, 2)
        u2_pads.append(PcbPad(str(i + 1), f"u2_{i}", f"RGMII_D{i}", 1, 1550.0, py, 14.0, 14.0))
        if i == 3:
            # Surround U2 pad #3 tightly on all layers with a closed foreign-net track + via fence
            # so lane 3 is genuinely impossible while lanes 0,1,2,4,5,6,7 remain wide open!
            for lid_b in (1, 16, 17, 19, 2):
                blocker_tracks.extend([
                    TrackSpec("BLOCKER_NET", lid_b, 1536.0, py - 11.0, 1564.0, py - 11.0, 4.0, True),
                    TrackSpec("BLOCKER_NET", lid_b, 1536.0, py + 11.0, 1564.0, py + 11.0, 4.0, True),
                    TrackSpec("BLOCKER_NET", lid_b, 1536.0, py - 11.0, 1536.0, py + 11.0, 4.0, True),
                    TrackSpec("BLOCKER_NET", lid_b, 1564.0, py - 11.0, 1564.0, py + 11.0, 4.0, True),
                ])
    u2 = PcbComponent(
        comp_id="c_u2",
        designator="U2",
        layer_id=1,
        x=1550.0,
        y=1040.0,
        angle=0.0,
        footprint_name="QFN-8",
        mpn="PHY",
        lcsc="",
        value="PHY",
        pads=u2_pads,
        bbox=(1530.0, 910.0, 1570.0, 1170.0),
    )

    lids_8l = (1, 2, 15, 16, 17, 18, 19, 20)
    sig_layers = (1, 16, 17, 19, 2)
    plane_layers = (15, 18, 20)
    pcb = ParsedPcb(
        title="RIVER_WATERFALL_PARTIAL_8L",
        uuid="river_wf_partial",
        board_bbox=(0.0, 0.0, 2100.0, 1800.0),
        board_outline=[(0.0, 0.0), (2100.0, 0.0), (2100.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers=_layers_dict(lids_8l),
        nets={p.net for p in (*u1_pads, *u2_pads) if p.net} | {"BLOCKER_NET"},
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
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        poured_plane_nets={"GND"},
        min_hole_gap_mil=8.0,
    )
    pres = plan_bga_bus_escape_portals(
        pcb,
        fanout_tracks=fan["tracks"],
        fanout_vias=fan["vias"],
        layer_assignments=fan["layer_assignments"],
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        exclude_nets={"GND"},
    )
    assert all(f"RGMII_D{i}" in pres["portals_list_by_net"] for i in range(8))

    rv = route_master_bus_rivers(
        pcb,
        [],
        auto_discover=True,
        existing_tracks=[*fan["tracks"], *pres["tracks"], *blocker_tracks],
        existing_vias=[*fan["vias"], *blocker_vias],
        bga_portals=pres["portals_list_by_net"],
        fab_clearance_mil=3.5,
        min_hole_gap_mil=8.0,
        allow_partial_commit=True,
    )
    rgmii_r = next(r for r in rv["rivers"] if any(n.startswith("RGMII_D") for n in r["nets"]))
    assert rgmii_r["rolled_back"] is False
    assert rgmii_r["partial_commit"] is True
    assert rgmii_r["routed_nets"] == 7, f"Expected 7/8 non-contiguous partial commit, got {rgmii_r}"
    assert "RGMII_D3" not in rv["routed_nets"]
    for i in (0, 1, 2, 4, 5, 6, 7):
        assert f"RGMII_D{i}" in rv["routed_nets"]

    # BGA-moat safe spine trim: NO river track may penetrate back inside the U1 VIPPO array!
    for tr in rv["tracks"]:
        assert min(tr.x1, tr.x2) >= u1.bbox[2] - 2.0, (
            f"River track {tr.net} intruded into U1 BGA bbox ({u1.bbox[2]:.1f}): ({tr.x1:.1f},{tr.x2:.1f})"
        )

    _assert_zero_copper_clearances(
        [*fan["tracks"], *pres["tracks"], *rv["tracks"]],
        [*fan["vias"], *blocker_vias, *rv["vias"]],
        fab_clr=3.5,
    )


def test_river_case0b_crossing_underpass_for_permuted_bga_pinout():
    pitch = 0.65 / 0.0254
    bus_rows = [2, 3, 4, 5, 6, 7]
    # U2 has swapped silicon pinout order (lanes 1<->2 and 4<->5 crossed)
    u2_order = [0, 2, 1, 3, 5, 4]

    def _u1_net(r: int, c: int) -> str:
        if c == 7 and r in bus_rows:
            return f"EMMC_D{r - 2}"
        if (r + c) % 4 == 0:
            return "GND"
        return f"U1_P_{r}_{c}"

    def _u2_net(r: int, c: int) -> str:
        if c == 2 and r in bus_rows:
            return f"EMMC_D{u2_order[r - 2]}"
        if (r + c) % 4 == 0:
            return "GND"
        return f"U2_P_{r}_{c}"

    u1, u1_pads = _make_bga_comp(
        designator="U1", rows=10, cols=10, pitch_mil=pitch, cx=600.0, cy=900.0, ball_net_fn=_u1_net
    )
    u2, u2_pads = _make_bga_comp(
        designator="U2", rows=10, cols=10, pitch_mil=pitch, cx=1600.0, cy=900.0, ball_net_fn=_u2_net
    )
    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    sig_layers = (1, 16, 17, 19, 21, 23, 2)
    plane_layers = (15, 18, 20, 22, 24)
    pcb = ParsedPcb(
        title="RIVER_PERMUTED_BGA_12L",
        uuid="river_permuted_12l",
        board_bbox=(0.0, 0.0, 2200.0, 1800.0),
        board_outline=[(0.0, 0.0), (2200.0, 0.0), (2200.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers=_layers_dict(lids_12l),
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
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        poured_plane_nets={"GND"},
        min_hole_gap_mil=8.0,
    )
    pres = plan_bga_bus_escape_portals(
        pcb,
        fanout_tracks=fan["tracks"],
        fanout_vias=fan["vias"],
        layer_assignments=fan["layer_assignments"],
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        exclude_nets={"GND"},
    )
    rv = route_master_bus_rivers(
        pcb,
        [],
        auto_discover=True,
        existing_tracks=[*fan["tracks"], *pres["tracks"]],
        existing_vias=fan["vias"],
        bga_portals=pres["portals_list_by_net"],
        fab_clearance_mil=3.5,
        min_hole_gap_mil=8.0,
    )
    emmc_r = next(r for r in rv["rivers"] if any(n.startswith("EMMC_D") for n in r["nets"]))
    assert emmc_r["rolled_back"] is False
    # Case 0B underpass should recover beyond the 4-net planar LIS bound!
    assert emmc_r["routed_nets"] >= 5, f"Expected Case 0B underpass to route >=5/6 nets, got {emmc_r}"
    # Every routed net obeys <= 2 vias per net
    for n in rv["routed_nets"]:
        v_cnt = sum(1 for v in rv["vias"] if v.net == n)
        assert v_cnt <= 2, f"Net {n} exceeded 2 vias/net: {v_cnt}"
    _assert_zero_copper_clearances(
        [*fan["tracks"], *pres["tracks"], *rv["tracks"]],
        [*fan["vias"], *rv["vias"]],
        fab_clr=3.5,
    )


# ---------------------------------------------------------------------------
# 5. `hs_router` BGA VIPPO Diff-Pair Reuse & Cross-Layer Via Clearance Safety
# ---------------------------------------------------------------------------


def test_hs_router_bga_vippo_diff_pair_reuse_and_radial_colayer_fanout():
    pitch = 0.65 / 0.0254  # 25.59 mil

    def _u1_net(r: int, c: int) -> str:
        # Radial Ring-0 (c=9) + Ring-1 (c=8) diff pair on East edge (exact RK3588 HDMI0_TX_D0 pattern!)
        if r == 3 and c == 9:
            return "HDMI0_TX_D0_P"
        if r == 3 and c == 8:
            return "HDMI0_TX_D0_N"
        # Deep inner-ring (Ring-1 + Ring-2) diff pair on East edge
        if r == 6 and c == 8:
            return "USB3_RX_P"
        if r == 6 and c == 7:
            return "USB3_RX_N"
        if (r + c) % 4 == 0:
            return "GND"
        return f"U1_D_{r}_{c}"

    u1, u1_pads = _make_bga_comp(
        designator="U1", rows=10, cols=10, pitch_mil=pitch, cx=650.0, cy=900.0, ball_net_fn=_u1_net
    )

    # Destination connector J1 to the East with matching polarity
    j1_pads = [
        PcbPad("1", "j1_1", "HDMI0_TX_D0_P", 1, 1650.0, round(900.0 - 1.5 * pitch - 10.0, 2), 14.0, 14.0),
        PcbPad("2", "j1_2", "HDMI0_TX_D0_N", 1, 1650.0, round(900.0 - 1.5 * pitch + 10.0, 2), 14.0, 14.0),
        PcbPad("3", "j1_3", "USB3_RX_P", 1, 1650.0, round(900.0 + 1.5 * pitch - 10.0, 2), 14.0, 14.0),
        PcbPad("4", "j1_4", "USB3_RX_N", 1, 1650.0, round(900.0 + 1.5 * pitch + 10.0, 2), 14.0, 14.0),
    ]
    j1 = PcbComponent(
        comp_id="c_j1",
        designator="J1",
        layer_id=1,
        x=1650.0,
        y=900.0,
        angle=0.0,
        footprint_name="HDR-4",
        mpn="CONN",
        lcsc="",
        value="CONN",
        pads=j1_pads,
        bbox=(1630.0, 800.0, 1670.0, 1000.0),
    )

    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    sig_layers = (1, 16, 17, 19, 21, 23, 2)
    plane_layers = (15, 18, 20, 22, 24)
    pcb = ParsedPcb(
        title="BGA_VIPPO_DP_12L",
        uuid="bga_vippo_dp_12l",
        board_bbox=(0.0, 0.0, 2100.0, 1800.0),
        board_outline=[(0.0, 0.0), (2100.0, 0.0), (2100.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers=_layers_dict(lids_12l),
        nets={p.net for p in (*u1_pads, *j1_pads) if p.net},
        components={"U1": u1, "J1": j1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    dp_mates = {
        "HDMI0_TX_D0_P": "HDMI0_TX_D0_N",
        "HDMI0_TX_D0_N": "HDMI0_TX_D0_P",
        "USB3_RX_P": "USB3_RX_N",
        "USB3_RX_N": "USB3_RX_P",
    }
    fan = synthesize_bga_fanout(
        pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=sig_layers,
        plane_layers=plane_layers,
        poured_plane_nets={"GND"},
        diff_pair_mates=dp_mates,
        min_hole_gap_mil=8.0,
    )
    assert fan["ok"] is True

    # Both legs of the radial Ring-0/Ring-1 pair AND the inner-ring pair must have VIPPO vias!
    for dn in dp_mates:
        assert any(v.net == dn for v in fan["vias"]), f"Missing VIPPO via for {dn}"

    dp_specs = [
        DiffPairSpec(
            pos_net="HDMI0_TX_D0_P",
            neg_net="HDMI0_TX_D0_N",
            width_mil=4.0,
            gap_mil=5.0,
            layers=(1, 16, 17, 19, 21, 23),
            max_skew_mil=25.0,
            clearance_mil=3.5,
            via_od_mil=14.0,
            via_drill_mil=8.0,
        ),
        DiffPairSpec(
            pos_net="USB3_RX_P",
            neg_net="USB3_RX_N",
            width_mil=4.0,
            gap_mil=5.0,
            layers=(1, 16, 17, 19, 21, 23),
            max_skew_mil=25.0,
            clearance_mil=3.5,
            via_od_mil=14.0,
            via_drill_mil=8.0,
        ),
    ]
    res = route_coupled_diff_pairs(
        pcb,
        dp_specs,
        existing_tracks=fan["tracks"],
        existing_vias=fan["vias"],
        fab_clearance_mil=3.5,
        fab_min_track_mil=3.5,
        via_od_mil=14.0,
        via_drill_mil=8.0,
    )
    assert len(res["pairs"]) == 2
    for pr in res["pairs"]:
        assert pr["routed"] is True, f"Diff pair failed: {pr}"
        assert pr.get("bga_perimeter_breakout") is True

    # Existing BGA VIPPO vias were reused: ZERO duplicate vias added inside U1 bbox!
    for v in res["vias"]:
        assert not (u1.bbox[0] <= v.x <= u1.bbox[2] and u1.bbox[1] <= v.y <= u1.bbox[3]), (
            f"Duplicate via dropped inside BGA despite existing VIPPO via: {v}"
        )

    _assert_zero_copper_clearances(
        [*fan["tracks"], *res["tracks"]],
        [*fan["vias"], *res["vias"]],
        fab_clr=3.5,
    )


def test_cross_layer_via_clearance_guards_all_copper_layers():
    """Through-hole via_clear() in both hs_router and river_router must reject shorts on foreign inner layers."""
    lids_12l = (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)
    foreign_trk = PcbTrack("ft1", "FOREIGN_L23", 23, 400.0, 500.0, 700.0, 500.0, 4.0)
    pcb = ParsedPcb(
        title="XLAYER_VIA_GUARD",
        uuid="xlayer_via_guard",
        board_bbox=(0.0, 0.0, 1200.0, 1000.0),
        board_outline=[(0.0, 0.0), (1200.0, 0.0), (1200.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=_layers_dict(lids_12l),
        nets={"FOREIGN_L23", "MY_SIG"},
        components={},
        tracks=[foreign_trk],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    # Query `via_clear` with layers=(1, 16) ONLY (omitting L23) -> MUST still reject via at (550, 500)!
    foreign_ts = TrackSpec("FOREIGN_L23", 23, 400.0, 500.0, 700.0, 500.0, 4.0, True)
    hs_obs = _ObstacleContext(pcb, [foreign_ts], [])
    assert hs_obs.via_clear(550.0, 500.0, 14.0, 8.0, {"MY_SIG"}, clr=3.5, layers=(1, 16)) is False
    assert hs_obs.via_clear(550.0, 540.0, 14.0, 8.0, {"MY_SIG"}, clr=3.5, layers=(1, 16)) is True

    rv_obs = _RiverObstacleIndex(pcb, [foreign_ts], [])
    assert rv_obs.via_clear(550.0, 500.0, 14.0, 8.0, {"MY_SIG"}, clr=3.5, layers=(1, 16)) is False
    assert rv_obs.via_clear(550.0, 540.0, 14.0, 8.0, {"MY_SIG"}, clr=3.5, layers=(1, 16)) is True
    # Also verify `clone()` preserves full cross-layer via clearance fidelity!
    rv_clone = rv_obs.clone()
    assert rv_clone.via_clear(550.0, 500.0, 14.0, 8.0, {"MY_SIG"}, clr=3.5, layers=(1, 16)) is False
    assert rv_clone.via_clear(550.0, 540.0, 14.0, 8.0, {"MY_SIG"}, clr=3.5, layers=(1, 16)) is True
