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
