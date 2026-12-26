"""v6.2 Layout, Power Decoupling & BGA Fanout Joint Search Acceptance Suite.

100% self-contained deterministic offline tests (zero private paths or external binary dependencies):
  1. Verified Layer-48 entity body outline enforcement (`_exact_comp_bbox` + U4 shrunk-footprint
     7.26x7.26 vs 11.50x13.00 mm collision detection against C176/R40/X4 + atomic crystal-cluster repair);
  2. Reproducible BGA belly legacy preemption replay (`replay_bga_belly_preemption_conflict` with
     7+5.5-1=11.5 mil comparator) + D006 `via_occupancy` separation (`committed_vias` / `predicted_vias` /
     `unselected_vias`) + strict ordinary-SMD P4 tombstone/foreign-via/hole/assembly counterexamples;
  3. D006 frozen `portals_by_net` / `portals_list_by_net` backward-compatible 3-tuple contract PLUS
     complete metadata (`x`, `y`, `layer_id`, `exit_edge`, `order_index`, `bus_group`, `bga_ref`,
     `ball_num`, `is_diff_leg`, `diff_mate`);
  4. Joint coexistence of `VDD_GPU_S0`, `VDD_CPU_BIG0_S0`, and `EMMC` with congestion-feedback-driven
     engineering changes (`release_via_pocket`, `move_part`, `rotate_part` 0->270 deg, `swap_package`),
     quantitative before/after deltas, rollback records, and independent `pcb_audit` P4=0 verification.
"""

from __future__ import annotations

import math
from typing import Any

from agent_eda_flow.bga_fanout import (
    BgaPortalEntry,
    plan_bga_bus_escape_portals,
    plan_bga_power_decoupling_and_escape,
    synthesize_bga_fanout,
)
from agent_eda_flow.board_plan import BoardPlan, Fabrication, Source
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbTrack,
    PcbVia,
    RawDoc,
)
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_placer import (
    _exact_comp_bbox,
    auto_place_pcb,
    check_legacy_bga_ball_preemption,
    check_ordinary_smd_pad_via_p4,
    detect_and_repair_body_outline_collisions,
    replay_bga_belly_preemption_conflict,
    search_joint_layout_fanout_candidates,
)

MM_TO_MIL = 1.0 / 0.0254
PITCH_065_MIL = 0.65 * MM_TO_MIL
PITCH_050_MIL = 0.50 * MM_TO_MIL


def _layers_12l() -> dict[int, dict[str, Any]]:
    names = {
        1: "TopLayer",
        2: "BottomLayer",
        15: "Inner1_GND",
        16: "Inner2_S1",
        17: "Inner3_S2",
        18: "Inner4_PWR",
        19: "Inner5_S3",
        20: "Inner6_GND",
        21: "Inner7_S4",
        22: "Inner8_PWR",
        23: "Inner9_S5",
        24: "Inner10_GND",
    }
    return {lid: {"layerId": lid, "layerName": nm, "use": True} for lid, nm in names.items()}


def _mk_two_pin_smd(
    ref: str,
    cx: float,
    cy: float,
    net1: str,
    net2: str,
    *,
    layer_id: int = 1,
    angle: float = 0.0,
    pkg: str = "C0402",
    value: str = "100nF",
) -> PcbComponent:
    if "0201" in pkg:
        span, pw, ph, bw, bh = 10.5, 11.8, 13.8, 36.0, 20.0
    elif "0603" in pkg:
        span, pw, ph, bw, bh = 27.6, 31.5, 35.4, 109.4, 55.9
    elif "0805" in pkg:
        span, pw, ph, bw, bh = 38.0, 44.0, 52.0, 140.0, 72.0
    else:
        span, pw, ph, bw, bh = 16.5, 19.7, 21.3, 68.8, 39.3
    rad = math.radians(angle)
    ca, sa = math.cos(rad), math.sin(rad)
    dx1, dy1 = -span * ca, -span * sa
    dx2, dy2 = span * ca, span * sa
    rot90 = int(round(abs(angle))) % 180 == 90
    epw, eph = (ph, pw) if rot90 else (pw, ph)
    ebw, ebh = (bh, bw) if rot90 else (bw, bh)
    pads = [
        PcbPad("1", f"{ref}_1", net1, layer_id, round(cx + dx1, 3), round(cy + dy1, 3), epw, eph),
        PcbPad("2", f"{ref}_2", net2, layer_id, round(cx + dx2, 3), round(cy + dy2, 3), epw, eph),
    ]
    return PcbComponent(
        comp_id=f"c_{ref}",
        designator=ref,
        layer_id=layer_id,
        x=round(cx, 3),
        y=round(cy, 3),
        angle=angle,
        footprint_name=pkg,
        mpn=value,
        value=value,
        pads=pads,
        bbox=(cx - 0.5 * ebw, cy - 0.5 * ebh, cx + 0.5 * ebw, cy + 0.5 * ebh),
    )


def _mk_l48_doc(fp_uuid: str, title: str, w_mm: float, h_mm: float) -> RawDoc:
    hw = 0.5 * w_mm * MM_TO_MIL
    hh = 0.5 * h_mm * MM_TO_MIL
    return RawDoc(
        doc_type="FOOTPRINT",
        uuid=fp_uuid,
        client="test",
        records={
            "META": (1, "META", {"title": title}),
            "c0": (2, "CANVAS", {"originX": 0.0, "originY": 0.0}),
            "l48": (3, "POLY", {"layerId": 48, "path": [[-hw, -hh, "L", hw, -hh, hw, hh, -hw, hh, -hw, -hh]]}),
        },
    )


def _mk_pcb_doc(comp_fp_pairs: list[tuple[str, str, str]]) -> RawDoc:
    recs: dict[str, tuple[int, str, dict[str, Any]]] = {"META": (1, "META", {"title": "PCB1"})}
    seq = 2
    for cid, des, fp_uuid in comp_fp_pairs:
        recs[cid] = (seq, "COMPONENT", {"id": cid})
        recs[f"{cid}_d"] = (seq + 1, "ATTR", {"parentId": cid, "key": "Designator", "value": des})
        recs[f"{cid}_f"] = (seq + 2, "ATTR", {"parentId": cid, "key": "Footprint", "value": fp_uuid})
        seq += 3
    return RawDoc(doc_type="PCB", uuid="pcb-v62", client="test", records=recs)


def _build_soc_and_emmc_board(
    *,
    u4_angle: float = 0.0,
    include_u4_shrunk_collisions: bool = True,
    include_oversized_cap: bool = False,
) -> tuple[ParsedPcb, list[RawDoc], dict[str, Any]]:
    """Build a realistic 12L SoC + eMMC + GPU/CPU_BIG0 PDN test board (zero external files)."""
    u1_cx, u1_cy = 2500.0, 1600.0
    # Build realistic 26x26 0.65mm SoC BGA (analogous to dense SoC PDN core with ample GND return islands)
    rows_u1, cols_u1 = 26, 26
    row_letters = "ABCDEFGHJKLMNPRTUVWXYZabcd"

    # Place EMMC on West edge (cols 0..2, rows 11..14), GPU cluster in NE core, CPU_BIG0 in SW core,
    # MIPI differential pairs on North edge, and NC balls in corners.
    emmc_grid_u1 = {
        (11, 0): "EMMC_CLKOUT",
        (11, 1): "EMMC_D7",
        (11, 2): "EMMC_D2",
        (12, 0): "EMMC_CMD",
        (12, 1): "EMMC_D1",
        (12, 2): "EMMC_D6",
        (13, 0): "EMMC_DATA_STROBE",
        (13, 1): "EMMC_D0",
        (13, 2): "EMMC_D4",
        (14, 0): "EMMC_RSTN",
        (14, 1): "EMMC_D3",
        (14, 2): "EMMC_D5",
    }
    gpu_rcs = {(r, c) for r in range(15, 19) for c in range(14, 18)} - {(15, 14), (18, 17)}  # 14 balls
    cpu_rcs = {(r, c) for r in range(6, 10) for c in range(10, 14)} - {(6, 10), (6, 13), (9, 10), (9, 13)}  # 12 balls
    gnd_guard_rcs = (
        {(r, c) for r in range(12, 22) for c in range(11, 21)} - gpu_rcs
    ) | (
        {(r, c) for r in range(3, 13) for c in range(7, 17)} - cpu_rcs
    )
    mipi_grid_u1 = {
        (24, 10): "MIPI_CSI0_D0P",
        (24, 11): "MIPI_CSI0_D0N",
        (24, 12): "MIPI_CSI0_CLK0P",
        (24, 13): "MIPI_CSI0_CLK0N",
    }

    u1_pads: list[PcbPad] = []
    for r in range(rows_u1):
        for c in range(cols_u1):
            px = round(u1_cx + (c - 0.5 * (cols_u1 - 1)) * PITCH_065_MIL, 3)
            py = round(u1_cy + (r - 0.5 * (rows_u1 - 1)) * PITCH_065_MIL, 3)
            bnum = f"{row_letters[r]}{c + 1}"
            if (r, c) in emmc_grid_u1:
                net = emmc_grid_u1[(r, c)]
            elif (r, c) in gpu_rcs:
                net = "VDD_GPU_S0"
            elif (r, c) in cpu_rcs:
                net = "VDD_CPU_BIG0_S0"
            elif (r, c) in mipi_grid_u1:
                net = mipi_grid_u1[(r, c)]
            elif (r, c) in gnd_guard_rcs:
                net = "GND"
            elif (r in {0, rows_u1 - 1} and c in {0, 1, cols_u1 - 2, cols_u1 - 1}):
                net = "NC"
            elif (r + c) % 4 == 0:
                net = "GND"
            else:
                net = f"SOC_GPIO_{r}_{c}"
            u1_pads.append(PcbPad(bnum, f"u1_{bnum}", net, 1, px, py, 12.0, 12.0))

    u1_hw = 0.5 * rows_u1 * PITCH_065_MIL + 10.0
    u1 = PcbComponent(
        comp_id="c_u1",
        designator="U1",
        layer_id=1,
        x=u1_cx,
        y=u1_cy,
        angle=180.0,
        footprint_name="BGA484_0.65MM",
        mpn="SOC_SYNTH",
        value="SOC_SYNTH",
        pads=u1_pads,
        bbox=(u1_cx - u1_hw, u1_cy - u1_hw, u1_cx + u1_hw, u1_cy + u1_hw),
    )

    # Partner eMMC FBGA-153 (`U4`) at 0.50mm pitch (14x14 grid, mostly NC like JEDEC FBGA-153!)
    # At angle=0, data balls sit on North rows (r=12..13), causing severe crossings against U1 on East;
    # rotating U4 to 270 deg puts data balls directly on the East edge facing U1!
    u4_cx, u4_cy = 1440.0, 1640.0
    u4_fp = "FBGA-153_L13.0-W11.5-P0.50_KLMAG1JETD-B041"
    u4_active_0deg = {
        (13, 3): "EMMC_D0",
        (13, 4): "EMMC_D1",
        (13, 5): "EMMC_D2",
        (12, 2): "EMMC_D3",
        (12, 3): "EMMC_D4",
        (12, 4): "EMMC_D5",
        (12, 5): "EMMC_D6",
        (12, 6): "EMMC_D7",
        (2, 5): "EMMC_CMD",
        (4, 5): "EMMC_RSTN",
        (6, 5): "EMMC_DATA_STROBE",
        (2, 6): "$17N20",  # Series clock net through R40
        (13, 6): "GND",
        (11, 4): "GND",
        (11, 6): "VCC_1V8_S0",
        (5, 5): "GND",
        (7, 5): "GND",
        (8, 5): "VCC_3V3_S0",
    }
    u4_pads: list[PcbPad] = []
    rad4 = math.radians(u4_angle)
    c4, s4 = math.cos(rad4), math.sin(rad4)
    for r in range(14):
        for c in range(14):
            # Depopulate center to match 153-ball FBGA geometry
            if 3 <= r <= 10 and 3 <= c <= 10 and (r, c) not in u4_active_0deg and (r + c) % 2 == 0:
                continue
            lx = (c - 6.5) * PITCH_050_MIL
            ly = (r - 6.5) * PITCH_050_MIL
            wx = round(u4_cx + lx * c4 - ly * s4, 3)
            wy = round(u4_cy + lx * s4 + ly * c4, 3)
            bnum = f"{row_letters[r]}{c + 1}"
            net = u4_active_0deg.get((r, c), "NC")
            u4_pads.append(PcbPad(bnum, f"u4_{bnum}", net, 1, wx, wy, 10.0, 10.0))

    # Intentionally give U4 the SHRUNK 7.258x7.258 mm bbox on the component itself!
    shrunk_half = 0.5 * 7.258 * MM_TO_MIL
    u4 = PcbComponent(
        comp_id="c_u4",
        designator="U4",
        layer_id=1,
        x=u4_cx,
        y=u4_cy,
        angle=u4_angle,
        footprint_name=u4_fp,
        mpn="KLMAG1JETD-B041",
        value="eMMC",
        pads=u4_pads,
        bbox=(u4_cx - shrunk_half, u4_cy - shrunk_half, u4_cx + shrunk_half, u4_cy + shrunk_half),
    )

    comps: dict[str, PcbComponent] = {"U1": u1, "U4": u4}

    # Add GPU & CPU_BIG0 decoupling caps initially parked outside U1's belly (like OLD v5.3 Run 2!)
    gpu_cap_specs = [
        ("C28", 3080.0, 1770.0, "C0402", "100nF"),
        ("C86", 3080.0, 1875.0, "C0402", "100nF"),
        ("C87", 2995.0, 2070.0, "C0402", "100nF"),
        ("C88", 2920.0, 2180.0, "C0402", "100nF"),
        ("C27", 3140.0, 1690.0, "C0603", "22uF"),
    ]
    for cref, cx, cy, pkg, val in gpu_cap_specs:
        comps[cref] = _mk_two_pin_smd(cref, cx, cy, "VDD_GPU_S0", "GND", layer_id=2, pkg=pkg, value=val)

    cpu_cap_specs = [
        ("C75", 2995.0, 1430.0, "C0402", "100nF"),
        ("C76", 2845.0, 1020.0, "C0402", "100nF"),
        ("C77", 3080.0, 1510.0, "C0402", "100nF"),
        ("C61", 2610.0, 960.0, "C0603", "22uF"),
    ]
    for cref, cx, cy, pkg, val in cpu_cap_specs:
        comps[cref] = _mk_two_pin_smd(cref, cx, cy, "VDD_CPU_BIG0_S0", "GND", layer_id=2, pkg=pkg, value=val)

    if include_oversized_cap:
        comps["C_BIG"] = _mk_two_pin_smd("C_BIG", 3180.0, 1430.0, "VDD_CPU_BIG0_S0", "GND", layer_id=2, pkg="C0805", value="47uF")

    # Mechanically locked edge connector J1 (MUST stay immovable!)
    j1_pads = [
        PcbPad("1", "j1_1", "MIPI_CSI0_D0P", 1, 2460.0, 2550.0, 24.0, 40.0),
        PcbPad("2", "j1_2", "MIPI_CSI0_D0N", 1, 2490.0, 2550.0, 24.0, 40.0),
        PcbPad("3", "j1_3", "MIPI_CSI0_CLK0P", 1, 2520.0, 2550.0, 24.0, 40.0),
        PcbPad("4", "j1_4", "MIPI_CSI0_CLK0N", 1, 2550.0, 2550.0, 24.0, 40.0),
    ]
    comps["J1"] = PcbComponent(
        comp_id="c_j1",
        designator="J1",
        layer_id=1,
        x=2505.0,
        y=2550.0,
        angle=0.0,
        footprint_name="FPC_4P",
        mpn="CONN_MIPI",
        value="CONN_MIPI",
        pads=j1_pads,
        bbox=(2420.0, 2510.0, 2590.0, 2590.0),
    )

    if include_u4_shrunk_collisions:
        # Replicate exact shrunk-U4 collisions: C176 (+4.572,+5.334mm), R40 (-1.651,-6.096mm),
        # X4 (+6.223,+2.413mm with pads 2/3 inside 11.5x13.0mm) + C175 + parent PHY U15!
        comps["C176"] = _mk_two_pin_smd(
            "C176",
            u4_cx + 4.572 * MM_TO_MIL,
            u4_cy + 5.334 * MM_TO_MIL,
            "ETH2_XTAL2",
            "GND",
            layer_id=1,
            pkg="C0402",
            value="18pF",
        )
        comps["C175"] = _mk_two_pin_smd(
            "C175",
            u4_cx + 7.90 * MM_TO_MIL,
            u4_cy + 5.334 * MM_TO_MIL,
            "ETH2_XTAL1",
            "GND",
            layer_id=1,
            pkg="C0402",
            value="18pF",
        )
        comps["R40"] = _mk_two_pin_smd(
            "R40",
            u4_cx - 1.651 * MM_TO_MIL,
            u4_cy - 6.096 * MM_TO_MIL,
            "EMMC_CLKOUT",
            "$17N20",
            layer_id=1,
            angle=90.0,
            pkg="R0402",
            value="22R",
        )
        x4_cx = u4_cx + 6.223 * MM_TO_MIL
        x4_cy = u4_cy + 2.413 * MM_TO_MIL
        x4_pads = [
            PcbPad("1", "x4_1", "ETH2_XTAL1", 1, u4_cx + 7.323 * MM_TO_MIL, u4_cy + 3.263 * MM_TO_MIL, 28.0, 24.0),
            PcbPad("2", "x4_2", "GND", 1, u4_cx + 5.123 * MM_TO_MIL, u4_cy + 3.263 * MM_TO_MIL, 28.0, 24.0),
            PcbPad("3", "x4_3", "ETH2_XTAL2", 1, u4_cx + 5.123 * MM_TO_MIL, u4_cy + 1.563 * MM_TO_MIL, 28.0, 24.0),
            PcbPad("4", "x4_4", "GND", 1, u4_cx + 7.323 * MM_TO_MIL, u4_cy + 1.563 * MM_TO_MIL, 28.0, 24.0),
        ]
        comps["X4"] = PcbComponent(
            comp_id="c_x4",
            designator="X4",
            layer_id=1,
            x=round(x4_cx, 3),
            y=round(x4_cy, 3),
            angle=0.0,
            footprint_name="CRYSTAL-SMD_4P-L3.2-W2.5-BL",
            mpn="25MHz",
            value="25MHz",
            pads=x4_pads,
            bbox=(x4_cx - 63.0, x4_cy - 50.0, x4_cx + 63.0, x4_cy + 50.0),
        )
        # Parent Ethernet PHY U15 far enough East/North so X4 cluster has clean relocation room
        u15_cx, u15_cy = 1950.0, 2150.0
        comps["U15"] = PcbComponent(
            comp_id="c_u15",
            designator="U15",
            layer_id=1,
            x=u15_cx,
            y=u15_cy,
            angle=0.0,
            footprint_name="QFN-40",
            mpn="RTL8211F",
            value="RTL8211F",
            pads=[
                PcbPad("1", "u15_1", "ETH2_XTAL1", 1, u15_cx - 80.0, u15_cy - 40.0, 16.0, 16.0),
                PcbPad("2", "u15_2", "ETH2_XTAL2", 1, u15_cx - 80.0, u15_cy - 60.0, 16.0, 16.0),
                PcbPad("3", "u15_3", "GND", 1, u15_cx, u15_cy, 40.0, 40.0),
                PcbPad("4", "u15_4", "VDD_3V3", 1, u15_cx + 80.0, u15_cy, 16.0, 16.0),
                PcbPad("5", "u15_5", "ETH2_MDC", 1, u15_cx + 80.0, u15_cy + 30.0, 16.0, 16.0),
                PcbPad("6", "u15_6", "ETH2_MDIO", 1, u15_cx + 80.0, u15_cy + 60.0, 16.0, 16.0),
            ],
            bbox=(u15_cx - 100.0, u15_cy - 100.0, u15_cx + 100.0, u15_cy + 100.0),
        )

    nets = {p.net for c in comps.values() for p in c.pads if p.net}
    pcb = ParsedPcb(
        title="V62_JOINT_12L",
        uuid="pcb-v62",
        board_bbox=(0.0, 0.0, 4200.0, 2800.0),
        board_outline=[(0.0, 0.0), (4200.0, 0.0), (4200.0, 2800.0), (0.0, 2800.0)],
        cutouts=[],
        layers=_layers_12l(),
        nets=nets,
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    docs = [
        _mk_l48_doc("fp-u4-shrunk", u4_fp, 7.258, 7.258),
        _mk_pcb_doc([("c_u4", "U4", "fp-u4-shrunk")]),
    ]
    verified_outlines = {
        u4_fp: {"width_mm": 11.50, "height_mm": 13.00, "pad_count": len(u4_pads)},
    }
    return pcb, docs, verified_outlines


# ---------------------------------------------------------------------------
# 1. Shrunk Entity Body Detection & Atomic Cluster Collision Repair (U4)
# ---------------------------------------------------------------------------


def test_v62_u4_shrunk_body_collision_detection_and_atomic_repair() -> None:
    pcb, docs, verified_outlines = _build_soc_and_emmc_board(u4_angle=0.0, include_u4_shrunk_collisions=True)
    u4 = pcb.components["U4"]

    # Without verified outline, shrunk bbox is only ~7.26x7.26 mm
    bb_shrunk = _exact_comp_bbox(u4, u4.x, u4.y, 0.0, 1)
    assert abs((bb_shrunk[2] - bb_shrunk[0]) / MM_TO_MIL - 7.258) < 0.05

    # With verified Layer-48 mechanical body (11.50x13.00 mm), _exact_comp_bbox expands accurately
    # and rotates cleanly to 13.00x11.50 mm at 270 degrees!
    hw, hh = 0.5 * 11.50 * MM_TO_MIL, 0.5 * 13.00 * MM_TO_MIL
    bb_0 = _exact_comp_bbox(u4, u4.x, u4.y, 0.0, 1, body_outline_local_mil=(-hw, -hh, hw, hh))
    bb_270 = _exact_comp_bbox(u4, u4.x, u4.y, 270.0, 1, body_outline_local_mil=(-hw, -hh, hw, hh))
    assert abs((bb_0[2] - bb_0[0]) / MM_TO_MIL - 11.50) < 0.05
    assert abs((bb_0[3] - bb_0[1]) / MM_TO_MIL - 13.00) < 0.05
    assert abs((bb_270[2] - bb_270[0]) / MM_TO_MIL - 13.00) < 0.05
    assert abs((bb_270[3] - bb_270[1]) / MM_TO_MIL - 11.50) < 0.05

    # Repair detects all 3 collisions (C176, R40, X4) and relocates X4+C175+C176 atomically + R40
    orig_x4_c176_dx = pcb.components["C176"].x - pcb.components["X4"].x
    orig_x4_c176_dy = pcb.components["C176"].y - pcb.components["X4"].y
    orig_x4_c175_dx = pcb.components["C175"].x - pcb.components["X4"].x
    orig_x4_c175_dy = pcb.components["C175"].y - pcb.components["X4"].y

    rep = detect_and_repair_body_outline_collisions(
        pcb,
        verified_body_outlines=verified_outlines,
        docs=docs,
        locked_refs={"U1", "U4", "J1", "U15"},
        clearance_mil=12.0,
    )
    assert rep["before_collisions"] == 3
    assert set(rep["before_audit"]["items"][0]["colliding_neighbor_refs"]) == {"C176", "R40", "X4"}
    assert rep["ok"] is True
    assert rep["after_collisions"] == 0
    assert {m["ref"] for m in rep["moved_parts"]} == {"C175", "C176", "R40", "X4"}

    # Crystal cluster internal geometry MUST remain 100% rigid/atomic after relocation!
    rp = rep["repaired_pcb"]
    assert abs((rp.components["C176"].x - rp.components["X4"].x) - orig_x4_c176_dx) < 0.05
    assert abs((rp.components["C176"].y - rp.components["X4"].y) - orig_x4_c176_dy) < 0.05
    assert abs((rp.components["C175"].x - rp.components["X4"].x) - orig_x4_c175_dx) < 0.05
    assert abs((rp.components["C175"].y - rp.components["X4"].y) - orig_x4_c175_dy) < 0.05

    # Negative case: if R40 is user-locked, repair must NOT silently move it and must report blocked_moves!
    rep_locked = detect_and_repair_body_outline_collisions(
        pcb,
        verified_body_outlines=verified_outlines,
        docs=docs,
        locked_refs={"U1", "U4", "R40"},
        clearance_mil=12.0,
    )
    assert rep_locked["ok"] is False
    assert any("R40" in bm["group"] for bm in rep_locked["blocked_moves"])
    assert rep_locked["repaired_pcb"].components["R40"].x == pcb.components["R40"].x


# ---------------------------------------------------------------------------
# 2. Legacy Preemption Replay, Via Occupancy Separation & Strict P4 Enforcement
# ---------------------------------------------------------------------------


def test_v62_bga_belly_preemption_replay_via_occupancy_and_strict_p4() -> None:
    target_pcb, _docs, _vo = _build_soc_and_emmc_board(u4_angle=270.0, include_u4_shrunk_collisions=False)
    u1 = target_pcb.components["U1"]

    # Build a source reference board with a shifted U139 center and 20 backside R/C parts inside 23mm window:
    # 18 sit directly under populated ball grid (triggering legacy 11.5 mil preemption) and 2 sit over corner gaps!
    src_cx, src_cy = -5000.0, -3000.0
    dx_s, dy_s = src_cx - u1.x, src_cy - u1.y
    u139_pads = [
        PcbPad(p.num, f"h_{p.num}", p.net, 1, round(p.x + dx_s, 3), round(p.y + dy_s, 3), p.width, p.height)
        for p in u1.pads
    ]
    u139 = PcbComponent(
        "c_u139",
        "U139",
        1,
        src_cx,
        src_cy,
        180.0,
        u1.footprint_name,
        pads=u139_pads,
        bbox=(u1.bbox[0] + dx_s, u1.bbox[1] + dy_s, u1.bbox[2] + dx_s, u1.bbox[3] + dy_s),
    )
    src_comps: dict[str, PcbComponent] = {"U139": u139}
    # 18 dense belly 0201/0402 parts directly under populated balls
    for idx in range(18):
        r_off = (idx // 6 - 1) * 2.0 * PITCH_065_MIL
        c_off = (idx % 6 - 2.5) * 2.0 * PITCH_065_MIL
        pkg = "C0201" if idx < 14 else "C0402"
        src_comps[f"C{idx + 1}"] = _mk_two_pin_smd(
            f"C{idx + 1}",
            src_cx + c_off,
            src_cy + r_off,
            "VDD_GPU_S0" if idx < 9 else "VDD_CPU_BIG0_S0",
            "GND",
            layer_id=2,
            pkg=pkg,
        )
    # 2 resistors sitting outside the 26x26 ball footprint (still inside 23mm window -> pass legacy preemption!)
    outer_edge_off = 0.5 * 26 * PITCH_065_MIL + 45.0
    src_comps["R25"] = _mk_two_pin_smd("R25", src_cx + outer_edge_off, src_cy, "SOC_SIG_A", "GND", layer_id=2, pkg="R0201")
    src_comps["R31"] = _mk_two_pin_smd("R31", src_cx - outer_edge_off, src_cy, "SOC_SIG_B", "GND", layer_id=2, pkg="R0201")

    source_pcb = ParsedPcb(
        title="SRC_REF",
        uuid="src-ref",
        board_bbox=(-7000.0, -5000.0, -3000.0, -1000.0),
        board_outline=[(-7000.0, -5000.0), (-3000.0, -5000.0), (-3000.0, -1000.0), (-7000.0, -1000.0)],
        cutouts=[],
        layers=_layers_12l(),
        nets={"VDD_GPU_S0", "VDD_CPU_BIG0_S0", "GND"},
        components=src_comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    # Synthesize real committed fanout (plus speculative mode check!)
    spec_fan = synthesize_bga_fanout(
        target_pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
        speculative_mode=True,
        candidate_id="spec_trial_1",
        target_bga_refs={"U1"},
    )
    assert len(spec_fan["via_occupancy"]["predicted_vias"]) > 0
    assert len(spec_fan["via_occupancy"]["committed_vias"]) == 0
    assert len(spec_fan["via_occupancy"]["unselected_vias"]) > 0  # NC + Ring-0 outer escapes

    real_fan = synthesize_bga_fanout(
        target_pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
        speculative_mode=False,
        target_bga_refs={"U1"},
    )
    assert len(real_fan["via_occupancy"]["committed_vias"]) > 0
    assert len(real_fan["via_occupancy"]["predicted_vias"]) == 0
    assert any(u["role"] == "nc" for u in real_fan["via_occupancy"]["unselected_vias"])

    # Run replay diagnostic: legacy preemption blocks 18/20, passing only R25 & R31!
    rep = replay_bga_belly_preemption_conflict(
        target_pcb,
        "U1",
        source_pcb,
        "U139",
        window_mm=23.0,
        committed_vias=real_fan["via_occupancy"]["committed_vias"],
        predicted_vias=spec_fan["via_occupancy"]["predicted_vias"],
        unselected_vias=real_fan["via_occupancy"]["unselected_vias"],
    )
    assert rep["candidate_count"] == 20
    assert rep["legacy_preemption"]["threshold_mil"] == 11.5
    assert rep["legacy_preemption"]["blocked_count"] == 18
    assert rep["legacy_preemption"]["passed_refs"] == ["R25", "R31"]
    assert rep["predicted_via_conflicts"]["hard_blocking"] is False
    assert rep["committed_via_conflicts"]["committed_via_count"] == len(real_fan["via_occupancy"]["committed_vias"])
    assert rep["unselected_vias"]["unselected_via_count"] == len(real_fan["via_occupancy"]["unselected_vias"])
    assert rep["unselected_vias"]["unselected_vias_blocked_count"] == 0
    assert rep["p4_ordinary_smd_checks"]["p4_enabled"] is True

    # Direct legacy comparator check
    leg_r25 = check_legacy_bga_ball_preemption(
        src_comps["R25"],
        src_comps["R25"].x - dx_s,
        src_comps["R25"].y - dy_s,
        0.0,
        2,
        [(bp.x, bp.y, bp.net, bp.num) for bp in u1.pads],
    )
    assert leg_r25["blocked"] is False and leg_r25["min_dist_mil"] >= 11.5

    # NEGATIVE P4 COUNTEREXAMPLES (ordinary SMD pad MUST NEVER lose P4 protection!):
    c_test = _mk_two_pin_smd("C900", 1000.0, 1000.0, "VDD_GPU_S0", "GND", layer_id=2, pkg="C0402")
    pad1 = c_test.pads[0]
    # (a) Same-net via directly inside/touching ordinary 0402 pad -> MUST trigger P4_SMD_TOMBSTONE_DAM!
    same_net_bad = check_ordinary_smd_pad_via_p4(
        c_test,
        c_test.x,
        c_test.y,
        0.0,
        2,
        [{"x": pad1.x, "y": pad1.y, "net": "VDD_GPU_S0", "via_d": 14.0, "hole_d": 8.0}],
        min_smd_via_dam_mil=5.5,
    )
    assert same_net_bad["ok"] is False
    assert same_net_bad["p4_enabled"] is True
    assert any(v["rule"] == "P4_SMD_TOMBSTONE_DAM" for v in same_net_bad["violations"])

    # (b) Foreign-net via infringing pad clearance -> MUST trigger FOREIGN_VIA_PAD_CLEARANCE!
    foreign_bad = check_ordinary_smd_pad_via_p4(
        c_test,
        c_test.x,
        c_test.y,
        0.0,
        2,
        [{"x": pad1.x, "y": pad1.y + 12.0, "net": "OTHER_SIG", "via_d": 14.0, "hole_d": 8.0}],
        min_smd_via_dam_mil=5.5,
    )
    assert foreign_bad["ok"] is False
    assert any(v["rule"] == "FOREIGN_VIA_PAD_CLEARANCE" for v in foreign_bad["violations"])

    # (c) Legally spaced via (>= 5.5 mil solder-mask dam from pad edge) -> PASSES!
    legal_via = check_ordinary_smd_pad_via_p4(
        c_test,
        c_test.x,
        c_test.y,
        0.0,
        2,
        [{"x": pad1.x, "y": pad1.y + 25.59, "net": "VDD_GPU_S0", "via_d": 14.0, "hole_d": 8.0}],
        min_smd_via_dam_mil=5.5,
    )
    assert legal_via["ok"] is True
    assert legal_via["min_dam_mil"] >= 7.5

    # Also prove `auto_place_pcb(..., dual_side=True)` places backside caps in belly while honoring P4!
    bp = BoardPlan(
        stackup="JLC12161H-3313",
        fabrication=Fabrication(3.5, 3.5, 16.0, 8.0, 8.0, 3.0, Source("test", "1", "test")),
        anchors=(),
        proximity=(),
        nets=(),
        bga_vippo=True,
    )
    placed = auto_place_pcb(target_pcb, board_plan=bp, dual_side=True, compact=True, iterations=60)
    assert placed["stats"]["bga_via_occupancy"]["p4_ordinary_smd_enforced"] is True
    assert placed["stats"]["bga_via_occupancy"]["unselected_vias_count"] > 0


# ---------------------------------------------------------------------------
# 3. D006 Frozen Portal Contract & Backward Compatibility
# ---------------------------------------------------------------------------


def test_v62_d006_portal_metadata_and_backward_compat() -> None:
    pcb, _docs, _vo = _build_soc_and_emmc_board(u4_angle=270.0, include_u4_shrunk_collisions=False)
    dp_mates = {
        "MIPI_CSI0_D0P": "MIPI_CSI0_D0N",
        "MIPI_CSI0_D0N": "MIPI_CSI0_D0P",
        "MIPI_CSI0_CLK0P": "MIPI_CSI0_CLK0N",
        "MIPI_CSI0_CLK0N": "MIPI_CSI0_CLK0P",
    }
    fan = synthesize_bga_fanout(
        pcb,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
        diff_pair_mates=dp_mates,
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
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
        diff_pair_mates=dp_mates,
    )
    assert pres["ok"] is True
    required_d006_keys = {
        "x",
        "y",
        "layer_id",
        "exit_edge",
        "order_index",
        "bus_group",
        "bga_ref",
        "ball_num",
        "is_diff_leg",
        "diff_mate",
    }
    assert "EMMC_D0" in pres["portals_by_net"]
    emmc_p = pres["portals_by_net"]["EMMC_D0"]
    # 100% legacy 3-tuple compatibility!
    assert isinstance(emmc_p, tuple) and isinstance(emmc_p, BgaPortalEntry)
    assert len(emmc_p) == 3
    lid, px, py = emmc_p
    assert lid == emmc_p.layer_id and px == emmc_p.x and py == emmc_p.y
    # Full D006 structured fields via attribute, dict indexing, .to_dict(), and portal_metadata_by_net!
    meta_d = emmc_p.to_dict()
    assert required_d006_keys <= set(meta_d)
    assert emmc_p["exit_edge"] in {"E", "W", "N", "S"}
    assert emmc_p["bga_ref"] in {"U1", "U4"}
    assert emmc_p["ball_num"] != ""
    assert emmc_p["is_diff_leg"] is False and emmc_p["diff_mate"] is None
    assert pres["portal_metadata_by_net"]["EMMC_D0"] == meta_d

    # Verify differential pair leg metadata on MIPI portals
    mipi_p = pres["portals_by_net"].get("MIPI_CSI0_D0P")
    assert mipi_p is not None
    assert mipi_p.is_diff_leg is True
    assert mipi_p.diff_mate == "MIPI_CSI0_D0N"

    # Verify dual-BGA portals_list_by_net preserves BOTH U1 and U4 with distinct bga_ref on the SAME layer
    dual_emmc_nets = [
        n
        for n, plist in pres["portals_list_by_net"].items()
        if n.startswith("EMMC_") and len(plist) == 2
    ]
    assert len(dual_emmc_nets) >= 6, f"Expected >=6 dual-BGA EMMC portals, got {dual_emmc_nets}"
    for dn in dual_emmc_nets:
        dual_list = pres["portals_list_by_net"][dn]
        assert {e.bga_ref for e in dual_list} == {"U1", "U4"}
        assert len({e.layer_id for e in dual_list}) == 1
        assert all(required_d006_keys <= set(e.to_dict()) for e in dual_list)


# ---------------------------------------------------------------------------
# 4. Joint GPU + CPU_BIG0 + eMMC Coexistence & Congestion-Feedback Search
# ---------------------------------------------------------------------------


def test_v62_gpu_cpu_big0_emmc_joint_search_and_feedback_trace() -> None:
    pcb, docs, verified_outlines = _build_soc_and_emmc_board(u4_angle=0.0, include_u4_shrunk_collisions=True)
    j1_orig = (pcb.components["J1"].x, pcb.components["J1"].y, pcb.components["J1"].angle, pcb.components["J1"].layer_id)

    res = search_joint_layout_fanout_candidates(
        pcb,
        movable_modules=[
            {
                "name": "emmc_storage",
                "role": "storage",
                "primary_ref": "U4",
                "member_refs": ["U4"],
                "allow_orientations": [0.0, 90.0, 180.0, 270.0],
            },
            {
                "name": "eth2_xtal",
                "role": "crystal",
                "primary_ref": "X4",
                "member_refs": ["X4", "C175", "C176"],
                "allow_orientations": [0.0],
            },
            {
                "name": "emmc_clk_res",
                "role": "passive_cluster",
                "primary_ref": "R40",
                "member_refs": ["R40"],
                "allow_orientations": [0.0],
            },
        ],
        trial_orientations=(0.0, 90.0, 180.0, 270.0),
        max_candidates=10,
        power_domains=("VDD_GPU_S0", "VDD_CPU_BIG0_S0"),
        signal_interfaces=("EMMC",),
        verified_body_outlines=verified_outlines,
        docs=docs,
        bga_vippo=True,
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
    )

    assert res["ok"] is True
    # Fixed mechanical connector J1 MUST remain untouched!
    assert "J1" in res["fixed_refs"]
    best_pcb = res["best_pcb"]
    j1_after = (best_pcb.components["J1"].x, best_pcb.components["J1"].y, best_pcb.components["J1"].angle, best_pcb.components["J1"].layer_id)
    assert j1_after == j1_orig

    ba = res["before_after_comparison"]
    before_m = ba["before"]
    after_m = ba["after"]

    # 1. Body collisions eliminated (3 -> 0)
    assert before_m["body_collisions"] == 3
    assert after_m["body_collisions"] == 0

    # 2. GPU & CPU_BIG0 decoupling drastically improved inside BGA belly with 100% P4 compliance!
    assert before_m["belly_decoupling_caps"] == 0
    assert after_m["belly_decoupling_caps"] >= 6
    assert after_m["p4_all_caps_clean"] is True
    assert after_m["worst_power_loop_mm"] < before_m["worst_power_loop_mm"] * 0.35

    dec_rep = res["best_candidate"]["decoupling_report"]
    for dom in ("VDD_GPU_S0", "VDD_CPU_BIG0_S0"):
        d_info = dec_rep["domains"][dom]
        assert d_info["belly_cap_count"] >= 3
        assert d_info["committed_power_vias"] >= 4
        assert d_info["after_min_planar_dist_mm"] <= 1.5
        for cap_a in d_info["assigned_caps"]:
            assert cap_a["p4_ok"] is True
            assert cap_a["p4_min_dam_mil"] >= 5.5
            assert cap_a["served_ball_nums"]
            assert cap_a["gnd_return_via_ball_num"]

    # 3. Congestion feedback truly triggered U4 rotation (0 -> 270 deg), cutting crossings & eliminating non-facing edge!
    assert best_pcb.components["U4"].angle == 270.0
    assert before_m["non_facing_exit_edges"] >= 1
    assert after_m["non_facing_exit_edges"] == 0
    assert after_m["data_crossing_pairs"] < before_m["data_crossing_pairs"]
    assert after_m["flyline_crossing_pairs"] < before_m["flyline_crossing_pairs"]

    # 4. Complete decision trace + explicit rollback records for suboptimal angles (90/180 deg)!
    actions_accepted = [dt["action"] for dt in res["decision_trace"] if dt["accepted"]]
    assert "release_via_pocket" in actions_accepted
    assert "move_part" in actions_accepted
    assert "rotate_part" in actions_accepted
    assert len(res["rollback_records"]) >= 1
    assert any(rb["action"] == "rotate_part" and rb["rolled_back"] is True for rb in res["rollback_records"])

    # 5. Signal balls MUST NEVER be stolen into unselected_vias for decoupling pockets!
    for uv in res["best_candidate"]["via_occupancy"]["unselected_vias"]:
        if uv["reason"] == "shared_via_l1_bridge_released_for_decoupling":
            assert not uv["net"].startswith("EMMC_")

    # 6. Independent real `pcb_audit.audit_pcb_geometry` confirms 0 P4 findings on best_pcb!
    audit_pcb = best_pcb
    audit_pcb.vias = [
        PcbVia(f"v{i}", v.net, v.x, v.y, v.hole_d, v.via_d)
        for i, v in enumerate(res["best_candidate"]["vias"])
    ]
    audit_pcb.tracks = [
        PcbTrack(f"t{i}", t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width)
        for i, t in enumerate(res["best_candidate"]["tracks"])
    ]
    aud = audit_pcb_geometry(audit_pcb, bga_vippo=True)
    p4_findings = [f for f in aud["findings"] if f["gate"].startswith("P4_")]
    assert p4_findings == [], f"Unexpected P4 findings on joint best candidate: {p4_findings}"


def test_v62_package_swap_feedback_when_large_cap_rejected() -> None:
    """When a tight power cluster bounded by signal balls rejects a bulky C0805 cap, feedback recommends
    `swap_package` and a verified C0201 alternative fits legally inside the belly with P4 >= 5.5 mil."""
    # Build compact 10x10 0.65mm BGA with a 2x2 VDD_AUX_S0 cluster tightly surrounded by signal balls
    cx, cy = 1200.0, 1200.0
    pads: list[PcbPad] = []
    for r in range(10):
        for c in range(10):
            px = round(cx + (c - 4.5) * PITCH_065_MIL, 3)
            py = round(cy + (r - 4.5) * PITCH_065_MIL, 3)
            bnum = f"{'ABCDEFGHJK'[r]}{c + 1}"
            if (r, c) in {(4, 4), (4, 5), (5, 4), (5, 5)}:
                net = "VDD_AUX_S0"
            elif (r, c) in {(3, 4), (3, 5), (4, 3), (5, 3), (6, 4), (6, 5), (4, 6), (5, 6)}:
                net = "GND"
            else:
                net = f"SIG_{r}_{c}"
            pads.append(PcbPad(bnum, f"p_{bnum}", net, 1, px, py, 12.0, 12.0))
    hw = 5.0 * PITCH_065_MIL + 10.0
    u1 = PcbComponent("c_u1", "U1", 1, cx, cy, 0.0, "BGA100", pads=pads, bbox=(cx - hw, cy - hw, cx + hw, cy + hw))
    c_big = _mk_two_pin_smd("C1", 1650.0, 1200.0, "VDD_AUX_S0", "GND", layer_id=2, pkg="C0805", value="22uF")
    pcb = ParsedPcb(
        title="PKG_SWAP_12L",
        uuid="pkg-swap",
        board_bbox=(0.0, 0.0, 2400.0, 2400.0),
        board_outline=[(0.0, 0.0), (2400.0, 0.0), (2400.0, 2400.0), (0.0, 2400.0)],
        cutouts=[],
        layers=_layers_12l(),
        nets={p.net for p in pads} | {"VDD_AUX_S0", "GND"},
        components={"U1": u1, "C1": c_big},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    # First run with bulky C0805 -> rejected from belly due to surrounding signal balls, suggests swap_package!
    r_big = plan_bga_power_decoupling_and_escape(
        pcb,
        bga_ref="U1",
        power_domains=("VDD_AUX_S0",),
        bga_vippo=True,
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
    )
    assert r_big["decoupling_report"]["domains"]["VDD_AUX_S0"]["belly_cap_count"] == 0
    assert len(r_big["decoupling_report"]["rejected_candidates"]) == 1
    assert r_big["decoupling_report"]["rejected_candidates"][0]["suggested_action"] == "swap_package"
    assert any(fb["suggested_upstream_action"] == "swap_package" for fb in r_big["congestion_feedback"])

    # Now allow verified C0201 package alternative inside joint search -> swaps package and lands cleanly in belly!
    sr = search_joint_layout_fanout_candidates(
        pcb,
        movable_modules=[],
        power_domains=("VDD_AUX_S0",),
        bga_vippo=True,
        routing_layers=(1, 16, 17, 19, 21, 23, 2),
        plane_layers=(15, 18, 20, 22, 24),
        allow_package_alternatives={
            "C0805": [
                {
                    "footprint_name": "C0201",
                    "pad_width_mil": 11.8,
                    "pad_height_mil": 13.8,
                    "pad_center_offset_mil": 10.5,
                }
            ]
        },
    )
    assert sr["ok"] is True
    assert any(dt["action"] == "swap_package" and dt["accepted"] for dt in sr["decision_trace"])
    assert sr["best_candidate"]["decoupling_report"]["domains"]["VDD_AUX_S0"]["belly_cap_count"] == 1
    assert sr["best_candidate"]["decoupling_report"]["p4_all_caps_clean"] is True
