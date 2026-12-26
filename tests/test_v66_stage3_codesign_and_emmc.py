"""AgentEDA-Flow v6.6 Stage 3 unit & regression tests (positive & negative cases):
  1. Real-time `OrdinarySmdViaGuard` (`P4 >= 5.5 mil` solder-mask dam, body-under-via keepout,
     foreign via clearance, and `P16` passive crystal oscillation zero-via keepout).
  2. Upstream `pcb_placer.optimize_corridor_partner_poses` (auto-rotation reducing
     crossings + inline series resistor / shunt branch corridor alignment + locked_refs respect).
  3. Dynamic M×N QFN thermal/current exposed-pad (EP) via array synthesis in
     `pcb_router.synthesize_post_route_fanout_and_pours` with P4 safety on opposite-side passives.
  4. `river_router.route_master_bus_rivers` generalized multi-layer bus + series resistor +
     shunt branch atomic completion (positive: 100% connected, P4=0; negative: blocked lane
     triggers strict atomic rollback with 0 partial track/via leakage).
  5. `bga_fanout` LPDDR5 `RDQS/WCK/DMI` byte-lane unification & `TYPEC`/`USB3` bus recognition.
"""
from __future__ import annotations

from agent_eda_flow import bga_fanout, interface_topology, pcb_placer, pcb_router, river_router
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbTrack, PcbVia


def _make_pad(
    ref: str,
    num: str,
    net: str,
    x: float,
    y: float,
    w: float = 14.0,
    h: float = 14.0,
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


def _make_comp(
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


def _make_6l_pcb(
    components: dict[str, PcbComponent],
    *,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
) -> ParsedPcb:
    nets = {p.net for c in components.values() for p in c.pads if p.net}
    return ParsedPcb(
        title="stage3_unit_test",
        uuid="u_stage3",
        board_bbox=(0.0, 0.0, 2000.0, 1500.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)],
        cutouts=[],
        layers={
            1: {"id": 1, "name": "TopLayer", "type": "SIGNAL", "enabled": True},
            15: {"id": 15, "name": "GND02", "type": "INNER_PLANE", "enabled": True},
            16: {"id": 16, "name": "S03", "type": "SIGNAL", "enabled": True},
            17: {"id": 17, "name": "S04", "type": "SIGNAL", "enabled": True},
            18: {"id": 18, "name": "PWR05", "type": "INNER_PLANE", "enabled": True},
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


def test_v66_ordinary_smd_via_guard_blocks_p4_and_p16_allows_clean_via() -> None:
    """Positive & negative checks for real-time P4 (5.5 mil dam + body-under-via) and P16 (crystal)."""
    r1 = _make_comp(
        "R1",
        500.0,
        500.0,
        [
            _make_pad("R1", "1", "SIG_A", 480.0, 500.0, 22.0, 24.0, 1),
            _make_pad("R1", "2", "SIG_B", 520.0, 500.0, 22.0, 24.0, 1),
        ],
        footprint_name="R0402",
    )
    y1 = _make_comp(
        "Y1",
        1000.0,
        500.0,
        [
            _make_pad("Y1", "1", "OSC_IN", 960.0, 465.0, 32.0, 32.0, 1),
            _make_pad("Y1", "2", "GND", 1040.0, 465.0, 32.0, 32.0, 1),
            _make_pad("Y1", "3", "OSC_OUT", 1040.0, 535.0, 32.0, 32.0, 1),
            _make_pad("Y1", "4", "GND", 960.0, 535.0, 32.0, 32.0, 1),
        ],
        value="24MHz",
        footprint_name="SMD3225_4P",
    )
    pcb = _make_6l_pcb({"R1": r1, "Y1": y1})
    guard = pcb_placer.OrdinarySmdViaGuard(pcb, min_smd_via_dam_mil=5.5)

    assert not guard.via_ok(480.0, 500.0, 14.0, "SIG_A")
    assert not guard.via_ok(459.0, 500.0, 14.0, "SIG_A")
    assert not guard.via_ok(500.0, 500.0, 14.0, "SIG_A")
    assert not guard.via_ok(1000.0, 500.0, 14.0, "SIG_X")
    assert guard.via_ok(454.5, 500.0, 14.0, "SIG_A")
    assert guard.via_ok(200.0, 200.0, 14.0, "SIG_X")


def test_v66_optimize_corridor_partner_poses_rotates_and_aligns_series() -> None:
    """Partner IC oriented backwards is rotated cleanly and off-corridor series resistor is pulled inline."""
    u1_pads: list[PcbPad] = []
    for i in range(8):
        net = "CLK_SRC" if i == 7 else f"EMMC_D{i}"
        u1_pads.append(_make_pad("U1", f"A{i+1}", net, 1100.0, 680.0 + i * 20.0, 12.0, 12.0, 1))
    for i in range(8, 24):
        u1_pads.append(_make_pad("U1", f"B{i}", "GND", 1220.0 + (i - 8) * 15.0, 750.0, 12.0, 12.0, 1))
    u1 = _make_comp("U1", 1200.0, 750.0, u1_pads, footprint_name="BGA_HOST")

    u2_pads: list[PcbPad] = []
    for i in range(8):
        net = "EMMC_CLK" if i == 7 else f"EMMC_D{i}"
        u2_pads.append(_make_pad("U2", f"P{i+1}", net, 670.0 - i * 20.0, 820.0, 12.0, 12.0, 1))
    for i in range(8, 20):
        u2_pads.append(_make_pad("U2", f"G{i}", "GND", 560.0, 680.0 + (i - 8) * 10.0, 12.0, 12.0, 1))
    u2 = _make_comp("U2", 600.0, 750.0, u2_pads, footprint_name="BGA_EMMC")

    r1 = _make_comp(
        "R1",
        600.0,
        200.0,
        [
            _make_pad("R1", "1", "CLK_SRC", 585.0, 200.0, 16.0, 16.0, 1),
            _make_pad("R1", "2", "EMMC_CLK", 615.0, 200.0, 16.0, 16.0, 1),
        ],
        value="22R",
        footprint_name="R0201",
    )

    pcb = _make_6l_pcb({"U1": u1, "U2": u2, "R1": r1})
    disc = interface_topology.discover_interface_topologies(pcb)
    assert disc["groups"], "Expected synthetic eMMC interface group discovery"

    res = pcb_placer.optimize_corridor_partner_poses(
        pcb,
        disc["groups"],
        locked_refs={"U1"},
        relocate_series_and_branches=True,
    )
    assert res["ok"] is True
    assert "U2" in res["rotated_partners"], f"Expected U2 auto-rotation, got {res['decision_trace']}"
    assert "R1" in res["relocated_passives"], f"Expected R1 inline alignment, got {res['decision_trace']}"
    assert "U1" not in res["updated_placements"]
    rx_new, ry_new, _rang, _rlid = res["updated_placements"]["R1"]
    assert ry_new > 550.0, f"Expected R1 moved close to corridor, got ({rx_new}, {ry_new})"


def test_v66_qfn_dynamic_ep_via_array_and_opposite_side_p4_guard() -> None:
    """Large QFN exposed thermal pad gets >= 4 thermal/current vias while respecting opposite-side SMD P4."""
    qfn_pads: list[PcbPad] = [
        _make_pad("U10", "41", "GND", 1000.0, 750.0, 160.0, 160.0, 1),
    ]
    for i in range(10):
        qfn_pads.append(_make_pad("U10", str(i + 1), f"NET_{i}", 900.0, 660.0 + i * 20.0, 12.0, 24.0, 1))
    u10 = _make_comp("U10", 1000.0, 750.0, qfn_pads, footprint_name="QFN-40")

    r_bot = _make_comp(
        "R99",
        1040.0,
        790.0,
        [
            _make_pad("R99", "1", "AUX_1", 1024.0, 790.0, 22.0, 24.0, 2),
            _make_pad("R99", "2", "AUX_2", 1056.0, 790.0, 22.0, 24.0, 2),
        ],
        layer_id=2,
        footprint_name="R0402",
    )
    pcb = _make_6l_pcb({"U10": u10, "R99": r_bot})
    res = pcb_router.synthesize_post_route_fanout_and_pours(
        pcb,
        include_plane_fanout=True,
        include_perimeter_stitch=False,
        include_interior_stitch=False,
        include_pours=False,
    )
    ep_vias = [v for v in res["fanout_vias"] if abs(v.x - 1000.0) <= 80.0 and abs(v.y - 750.0) <= 80.0]
    assert len(ep_vias) >= 4, f"Expected dynamic MxN QFN thermal via array (>=4 vias), got {len(ep_vias)}"
    p4_chk = pcb_placer.check_ordinary_smd_pad_via_p4(
        r_bot, r_bot.x, r_bot.y, r_bot.angle, r_bot.layer_id, res["fanout_vias"], min_smd_via_dam_mil=5.5
    )
    assert p4_chk["ok"], f"QFN EP via array violated P4 on opposite-side R99: {p4_chk}"


def test_v66_bga_fanout_lpddr5_byte_lane_unification_and_interface_groups() -> None:
    """LPDDR5 RDQS/WCK/DMI match their exact byte-lane regex, and TYPEC/USB3 classify cleanly."""
    assert bga_fanout._DDR_B0_RE.search("DDR_CH0_WCK0_P") is not None
    assert bga_fanout._DDR_B0_RE.search("DDR_CH0_RDQS0_N") is not None
    assert bga_fanout._DDR_B0_RE.search("DDR_CH0_DMI0_A") is not None
    assert bga_fanout._DDR_B1_RE.search("DDR_CH0_WCK1_P") is not None
    assert bga_fanout._DDR_B1_RE.search("DDR_CH0_RDQS1_N") is not None
    assert bga_fanout._DDR_B1_RE.search("DDR_CH0_DMI1_B") is not None
    assert bga_fanout.classify_bga_bus_group("TYPEC0_SBU1") == "TYPEC0"
    assert bga_fanout.classify_bga_bus_group("USB30_TXP") == "USB30"


def test_v66_river_bus_with_series_resistor_and_branch_atomic_commit_and_rollback() -> None:
    """Mixed BGA bus + series resistor + shunt branch commits atomically (0 opens, P4=0), and rolls back cleanly on block."""
    u1_pads: list[PcbPad] = []
    u2_pads: list[PcbPad] = []
    vias_pre: list[PcbVia] = []
    for i in range(8):
        y = 620.0 + i * 32.0
        u1_pads.append(_make_pad("U1", f"A{i+1}", f"EMMC_D{i}", 1120.0, y, 12.0, 12.0, 1))
        u2_pads.append(_make_pad("U2", f"B{i+1}", f"EMMC_D{i}", 680.0, y, 11.0, 11.0, 1))
        vias_pre.append(PcbVia(f"v_u1_{i}", f"EMMC_D{i}", 1120.0, y, 8.0, 14.0, locked=True))
        vias_pre.append(PcbVia(f"v_u2_{i}", f"EMMC_D{i}", 680.0, y, 5.91, 11.81, locked=True))
    u1_pads.append(_make_pad("U1", "A9", "EMMC_CMD", 1120.0, 880.0, 12.0, 12.0, 1))
    u2_pads.append(_make_pad("U2", "B9", "EMMC_CMD", 680.0, 880.0, 11.0, 11.0, 1))
    vias_pre.append(PcbVia("v_u1_cmd", "EMMC_CMD", 1120.0, 880.0, 8.0, 14.0, locked=True))
    vias_pre.append(PcbVia("v_u2_cmd", "EMMC_CMD", 680.0, 880.0, 5.91, 11.81, locked=True))
    u1_pads.append(_make_pad("U1", "A10", "$4N967", 1120.0, 915.0, 12.0, 12.0, 1))
    u2_pads.append(_make_pad("U2", "B10", "EMMC_CLK", 680.0, 915.0, 11.0, 11.0, 1))
    vias_pre.append(PcbVia("v_u1_clk", "$4N967", 1120.0, 915.0, 8.0, 14.0, locked=True))
    vias_pre.append(PcbVia("v_u2_clk", "EMMC_CLK", 680.0, 915.0, 5.91, 11.81, locked=True))
    for i in range(10):
        u1_pads.append(_make_pad("U1", f"G{i}", "GND", 1220.0 + i * 16.0, 750.0, 12.0, 12.0, 1))
        u2_pads.append(_make_pad("U2", f"G{i}", "GND", 560.0 - i * 16.0, 750.0, 11.0, 11.0, 1))

    r46 = _make_comp(
        "R46",
        900.0,
        915.0,
        [
            _make_pad("R46", "1", "$4N967", 914.0, 915.0, 14.0, 14.0, 1),
            _make_pad("R46", "2", "EMMC_CLK", 886.0, 915.0, 14.0, 14.0, 1),
        ],
        value="22R",
        footprint_name="R0201",
    )
    r120 = _make_comp(
        "R120",
        900.0,
        560.0,
        [
            _make_pad("R120", "1", "VCC_1V8", 886.0, 560.0, 14.0, 14.0, 1),
            _make_pad("R120", "2", "EMMC_D0", 914.0, 560.0, 14.0, 14.0, 1),
        ],
        value="10k",
        footprint_name="R0201",
    )
    u1 = _make_comp("U1", 1200.0, 750.0, u1_pads, footprint_name="BGA_HOST")
    u2 = _make_comp("U2", 600.0, 750.0, u2_pads, footprint_name="BGA_EMMC")
    pcb = _make_6l_pcb({"U1": u1, "U2": u2, "R46": r46, "R120": r120}, vias=vias_pre)

    disc = interface_topology.discover_interface_topologies(pcb)
    assert disc["groups"], "Expected synthetic eMMC group"
    res = river_router.route_master_bus_rivers(
        pcb,
        auto_discover=False,
        interface_groups=disc["groups"],
        fab_clearance_mil=3.5,
        allow_partial_commit=False,
        strict_validation=True,
        total_timeout_s=30.0,
    )
    assert res["groups_complete"] == 1, f"Expected atomic full group commit, got {res['rivers']}"
    routed_nets = {t.net for t in res["tracks"]}
    for exp_net in (*[f"EMMC_D{i}" for i in range(8)], "EMMC_CMD", "$4N967", "EMMC_CLK"):
        assert exp_net in routed_nets, f"Missing routed net {exp_net}"
    all_vias = list(vias_pre) + list(res["vias"])
    for r_chk in (r46, r120):
        p4_r = pcb_placer.check_ordinary_smd_pad_via_p4(
            r_chk, r_chk.x, r_chk.y, r_chk.angle, r_chk.layer_id, all_vias, min_smd_via_dam_mil=5.5
        )
        assert p4_r["ok"], f"Router dropped P4-violating via near {r_chk.designator}: {p4_r}"

    # Negative case: wall-off the entire board with a solid mechanical cutout across x=780..820
    pcb_blocked = _make_6l_pcb({"U1": u1, "U2": u2, "R46": r46, "R120": r120}, vias=vias_pre)
    pcb_blocked.cutouts = [(780.0, 0.0, 820.0, 1500.0)]
    res_blk = river_router.route_master_bus_rivers(
        pcb_blocked,
        auto_discover=False,
        interface_groups=disc["groups"],
        fab_clearance_mil=3.5,
        allow_partial_commit=False,
        strict_validation=True,
        total_timeout_s=15.0,
    )
    assert res_blk["groups_complete"] == 0
    assert len(res_blk["tracks"]) == 0, f"Atomic rollback leaked {len(res_blk['tracks'])} tracks!"
    assert len(res_blk["vias"]) == 0, f"Atomic rollback leaked {len(res_blk['vias'])} vias!"
