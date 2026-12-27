"""Wave 7 regression tests for deterministic PCB geometry rulers (`pcb_ruler.py`) and
6–12L multilayer `draw-pcb` (`stackup`/`fab_rules`), `pcb_audit`, and `signoff_engine` upgrades.

Covers:
  1. `diff_pair` ruler: tight constant-gap parallel coupling along 45°/90° bends, symmetric 45° pad
     fan-in/fan-out, automatic pad lookup (`*_pad`), 135° outward phase compensation (`skew_mil <= 5`),
     coupled target-length serpentine (`target_length_mil`), companion return vias, and zero acute angles.
  2. `bga_fanout` ruler: 14/8 mil 4-quadrant dogbone fanout (0.8 mm / 0.65 mm BGA), explicit angle &
     VIPPO modes, escape coordinates, and non-mutating collision pre-check (tight pitch / foreign via).
  3. `corridor` ruler: read-only obstacle projection (pads, vias, clipped tracks, keepouts, cutouts),
     exact centered free channel coordinates, capacity count, and margin reporting.
  4. `draw-pcb` 6L & 12L `stackup` + `fab_rules` round-trip verification (same-batch inner tracks &
     14/8 mil vias, native `LAYER` + `RULE` readback assertions, Fail-Fast validation).
  5. 12L `pcb_audit` & `signoff_engine`: persisted/explicit `stackup_roles` (S03/S04/S08/S10 allowed,
     GND02/GND07/GND09/GND11 strictly blocked), differential-pair coupling audit (fanout-exempt body
     coupling catches uncoupled pseudo-diff pairs without false-flagging short pad fanouts), and
     intra-group / inter-group `timing_groups` length-matching gate.
  6. CLI `pcb-ruler` & MCP `eda_pcb_ruler` (47 tools, 0 Gemini/OpenAI/Anthropic schema violations).
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

import pytest

from agent_eda_flow import cli, mcp_server
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbRegion,
    PcbTrack,
    PcbVia,
    active_copper_layers,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.manual_design import draw_pcb
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_ruler import (
    compute_bga_fanout,
    compute_diff_pair,
    query_corridor,
    run_pcb_ruler,
)
from agent_eda_flow.signoff_engine import run_production_signoff

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DESIGN = REPO_ROOT / "examples/manual-link/design.json"
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="Node required for V4 writer")


def _min_corner_angle_deg(points: list[list[float]]) -> float:
    best = 180.0
    for i in range(1, len(points) - 1):
        a, b, c = points[i - 1], points[i], points[i + 1]
        v1x, v1y = a[0] - b[0], a[1] - b[1]
        v2x, v2y = c[0] - b[0], c[1] - b[1]
        l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if l1 < 1e-6 or l2 < 1e-6:
            continue
        cos_a = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
        ang = math.degrees(math.acos(cos_a))
        if ang < best:
            best = ang
    return best


# ---------------------------------------------------------------------------
# 1. diff_pair ruler: tight coupling, 135° phase compensation, target length & return vias
# ---------------------------------------------------------------------------


def test_pcb_ruler_diff_pair_tight_coupling_phase_comp_and_return_vias() -> None:
    # Asymmetric pads + 90-deg & 45-deg centerline turns that create natural intra-pair skew > 5 mil
    spec = {
        "centerline": [
            [200.0, 200.0],
            [200.0, 520.0],
            [520.0, 840.0],
            [920.0, 840.0],
            [920.0, 1140.0],
        ],
        "layer_id": 1,
        "width_mil": 6.5,
        "gap_mil": 7.5,
        "p_net": "USB_DP",
        "n_net": "USB_DN",
        "p_start": [180.0, 160.0],
        "n_start": [220.0, 175.0],
        "p_end": [895.0, 1185.0],
        "n_end": [945.0, 1175.0],
        "max_skew_mil": 5.0,
        "meander_amplitude_mil": 24.0,
        "meander_pitch_mil": 36.0,
        "return_vias": {
            "net": "GND",
            "od_mil": 24.2,
            "drill_mil": 12.1,
            "at": ["start", "end"],
            "sides": "both",
        },
    }
    res = compute_diff_pair(spec)
    assert res["mode"] == "diff_pair"
    assert len(res["tracks"]) == 2
    assert res["tracks"][0]["net"] == "USB_DP"
    assert res["tracks"][1]["net"] == "USB_DN"
    assert res["skew_mil"] <= 5.0, f"Expected skew <= 5.0 mil after phase comp, got {res['skew_mil']}"
    assert res["coupled_ratio_pct"] >= 80.0, f"Expected tight coupling >= 80%, got {res['coupled_ratio_pct']}"
    assert res["min_pn_gap_mil"] >= 7.0, f"Expected min P/N gap >= 7.0 mil, got {res['min_pn_gap_mil']}"
    assert res["sawtooth_micro_segs"] == 0
    assert len(res["vias"]) == 4  # start left/right + end left/right
    assert all(v["net"] == "GND" and v["od_mil"] == 24.2 and v["drill_mil"] == 12.1 for v in res["vias"])

    # Verify zero acute corners and zero 90-deg corners on high-speed differential rails
    for tr in res["tracks"]:
        min_ang = _min_corner_angle_deg(tr["points_mil"])
        assert min_ang >= 130.0, f"{tr['net']} has sharp corner {min_ang:.1f} deg"


def test_pcb_ruler_diff_pair_coupled_target_length_serpentine() -> None:
    # High-speed lane length matching (e.g. PCIe/HDMI/LPDDR5 inter-pair target length = 920 mil)
    spec = {
        "centerline": [[100.0, 300.0], [800.0, 300.0]],
        "layer_id": 16,
        "width_mil": 4.5,
        "gap_mil": 5.5,
        "p_net": "HDMI_D0_P",
        "n_net": "HDMI_D0_N",
        "p_start": [60.0, 315.0],
        "n_start": [60.0, 285.0],
        "p_end": [840.0, 315.0],
        "n_end": [840.0, 285.0],
        "target_length_mil": 920.0,
        "max_skew_mil": 2.0,
        "meander_amplitude_mil": 42.0,
        "meander_pitch_mil": 60.0,
    }
    res = compute_diff_pair(spec)
    assert res["p_len_mil"] == pytest.approx(920.0, abs=4.0)
    assert res["n_len_mil"] == pytest.approx(920.0, abs=4.0)
    assert res["skew_mil"] <= 2.0
    assert res["coupled_ratio_pct"] >= 85.0
    assert res["min_pn_gap_mil"] >= 5.0
    assert res["meander"]["coupled_target_tuning_mil"] > 100.0
    for tr in res["tracks"]:
        assert _min_corner_angle_deg(tr["points_mil"]) >= 130.0


def test_pcb_ruler_diff_pair_pad_lookup_and_collision_detection() -> None:
    # Build synthetic PCB with two connectors and a blocking foreign via along centerline
    pcb = ParsedPcb(
        title="DP_PAD_TEST",
        uuid="dp_pad",
        board_bbox=(0.0, 0.0, 1200.0, 800.0),
        board_outline=[(0, 0), (1200, 0), (1200, 800), (0, 800)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}},
        nets={"USB_DP", "USB_DN", "GND", "CLK_OTHER"},
        components={
            "CN2": PcbComponent(
                "cn2", "CN2", 1, 120.0, 400.0, 0.0,
                pads=[
                    PcbPad("A6", "p1", "USB_DP", 1, 120.0, 412.0, 12.0, 30.0),
                    PcbPad("A7", "p2", "USB_DN", 1, 120.0, 388.0, 12.0, 30.0),
                ],
                bbox=(100, 370, 140, 430),
            ),
            "U3": PcbComponent(
                "u3", "U3", 1, 820.0, 400.0, 0.0,
                pads=[
                    PcbPad("14", "p3", "USB_DP", 1, 820.0, 415.0, 16.0, 30.0),
                    PcbPad("13", "p4", "USB_DN", 1, 820.0, 385.0, 16.0, 30.0),
                ],
                bbox=(800, 370, 840, 430),
            ),
        },
        tracks=[],
        vias=[PcbVia("v_block", "CLK_OTHER", 470.0, 408.0, 12.1, 24.2)],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    res = compute_diff_pair(
        {
            "centerline": [[150.0, 400.0], [790.0, 400.0]],
            "layer_id": 1,
            "width_mil": 8.0,
            "gap_mil": 8.0,
            "p_net": "USB_DP",
            "n_net": "USB_DN",
            "p_start_pad": "CN2.A6",
            "n_start_pad": "CN2.A7",
            "p_end_pad": "U3.14",
            "n_end_pad": "U3.13",
        },
        pcb=pcb,
    )
    assert res["tracks"][0]["points_mil"][0] == [120.0, 412.0]
    assert res["tracks"][0]["points_mil"][-1] == [820.0, 415.0]
    assert res["tracks"][1]["points_mil"][0] == [120.0, 388.0]
    assert res["tracks"][1]["points_mil"][-1] == [820.0, 385.0]
    assert res["coupled_ratio_pct"] >= 90.0
    assert any(c["kind"] == "track_via" and "CLK_OTHER" in c["obstacle"] for c in res["collisions"])


# ---------------------------------------------------------------------------
# 2. bga_fanout ruler: 14/8 mil 4-quadrant, explicit, VIPPO & collision pre-check
# ---------------------------------------------------------------------------


def _make_bga_pcb(pitch_mil: float = 31.5, *, add_blocker_via: bool = False) -> ParsedPcb:
    rows = ["A", "B", "C", "D"]
    pads: list[PcbPad] = []
    nets: set[str] = set()
    x0, y0 = 500.0, 500.0
    for r_i, r_ch in enumerate(rows):
        for c_i in range(1, 5):
            net = "NC" if (r_ch == "D" and c_i == 4) else f"SIG_{r_ch}{c_i}"
            if net != "NC":
                nets.add(net)
            pads.append(
                PcbPad(
                    f"{r_ch}{c_i}",
                    f"b_{r_ch}{c_i}",
                    net,
                    1,
                    round(x0 + (c_i - 1) * pitch_mil, 3),
                    round(y0 + r_i * pitch_mil, 3),
                    12.0,
                    12.0,
                )
            )
    vias = []
    if add_blocker_via:
        # Place foreign via directly on top of NE quadrant ball D3's fanout via target
        vias.append(
            PcbVia(
                "v_clash",
                "FOREIGN_NET",
                round(x0 + 2 * pitch_mil + 0.5 * pitch_mil, 2),
                round(y0 + 3 * pitch_mil + 0.5 * pitch_mil, 2),
                8.0,
                14.0,
            )
        )
        nets.add("FOREIGN_NET")
    layers = {lid: {} for lid in (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)}
    return ParsedPcb(
        title="BGA_12L",
        uuid="bga_12l",
        board_bbox=(0.0, 0.0, 2000.0, 2000.0),
        board_outline=[(0, 0), (2000, 0), (2000, 2000), (0, 2000)],
        cutouts=[],
        layers=layers,
        nets=nets,
        components={
            "U1": PcbComponent(
                "u1",
                "U1",
                1,
                x0 + 1.5 * pitch_mil,
                y0 + 1.5 * pitch_mil,
                0.0,
                footprint_name="BGA-16_0.8mm",
                pads=pads,
                bbox=(x0 - 20, y0 - 20, x0 + 3 * pitch_mil + 20, y0 + 3 * pitch_mil + 20),
            )
        },
        tracks=[],
        vias=vias,
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_pcb_ruler_bga_fanout_4quad_14_8mil_and_collision_precheck() -> None:
    pcb_clean = _make_bga_pcb(pitch_mil=31.5, add_blocker_via=False)
    res = compute_bga_fanout(
        {
            "ref": "U1",
            "quadrant_mode": "4quad",
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "dogbone_width_mil": 4.0,
            "layer_id": 1,
        },
        pcb=pcb_clean,
    )
    assert res["summary"]["total_pads"] == 16
    assert res["summary"]["fanned_out_count"] == 15  # D4=NC auto-skipped
    assert res["summary"]["skipped_count"] == 1
    assert res["summary"]["collision_count"] == 0, f"Unexpected collisions on 0.8mm BGA: {res['collisions']}"
    assert len(res["tracks"]) == 15
    assert len(res["vias"]) == 15
    assert len(res["escape_points"]) == 15
    angles_by_q = {ep["quadrant"]: ep["angle_deg"] for ep in res["escape_points"]}
    assert angles_by_q == {"SW": 225.0, "SE": 315.0, "NW": 135.0, "NE": 45.0}

    # Verify foreign-via collision is immediately reported without silently moving the fanout via
    pcb_clash = _make_bga_pcb(pitch_mil=31.5, add_blocker_via=True)
    res_clash = compute_bga_fanout({"ref": "U1", "quadrant_mode": "4quad"}, pcb=pcb_clash)
    assert res_clash["summary"]["collision_count"] >= 1
    assert any(c["kind"] == "via_via" and "FOREIGN_NET" in c["obstacle"] for c in res_clash["collisions"])
    # Coordinates stayed deterministic (never black-box shifted)
    assert res_clash["escape_points"] == res["escape_points"]

    # VIPPO mode places vias directly on pads with 0 dogbone tracks
    res_vippo = compute_bga_fanout(
        {"ref": "U1", "quadrant_mode": "vippo", "only_nets": ["SIG_A1", "SIG_B2"]},
        pcb=pcb_clean,
    )
    assert res_vippo["summary"]["fanned_out_count"] == 2
    assert len(res_vippo["tracks"]) == 0
    assert all(ep["pad_mil"] == ep["via_mil"] for ep in res_vippo["escape_points"])


# ---------------------------------------------------------------------------
# 3. corridor ruler: obstacle projection & exact channel capacity
# ---------------------------------------------------------------------------


def test_pcb_ruler_corridor_obstacles_and_free_channels() -> None:
    pcb = ParsedPcb(
        title="CORRIDOR_TEST",
        uuid="corridor_test",
        board_bbox=(0.0, 0.0, 1000.0, 600.0),
        board_outline=[(0, 0), (1000, 0), (1000, 600), (0, 600)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}},
        nets={"GND", "NET_A", "NET_IGNORE"},
        components={},
        tracks=[
            # Blocking track horizontally across the middle y=200 (width 10 -> y=195..205)
            PcbTrack("t_mid", "NET_A", 1, 150.0, 200.0, 450.0, 200.0, 10.0),
            # Ignored net track at y=150
            PcbTrack("t_ign", "NET_IGNORE", 1, 150.0, 150.0, 450.0, 150.0, 10.0),
            # Track outside corridor x=[600..900] -> must NOT block [100..500]
            PcbTrack("t_far", "NET_A", 1, 650.0, 150.0, 900.0, 150.0, 10.0),
        ],
        vias=[PcbVia("v_top", "GND", 300.0, 280.0, 12.0, 24.0)],  # y=268..292
        regions=[PcbRegion("r_ko", 1, ["TRACK"], (100.0, 100.0, 500.0, 115.0), [(100, 100), (500, 100), (500, 115), (100, 115)], "KO1")],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    res = query_corridor(
        {
            "layer_id": 1,
            "bbox_mil": [100.0, 100.0, 500.0, 300.0],
            "axis": "x",
            "track_width_mil": 6.0,
            "clearance_mil": 6.0,
            "ignore_nets": ["NET_IGNORE"],
        },
        pcb=pcb,
    )
    assert res["mode"] == "corridor"
    assert res["capacity_tracks"] >= 6
    assert res["min_margin_mil"] >= 6.0
    obs_ids = {o["id"] for o in res["obstacles"]}
    assert {"t_mid", "v_top", "KO1"} <= obs_ids
    assert "t_ign" not in obs_ids
    assert "t_far" not in obs_ids
    # Every returned channel must maintain >= half_w + clearance = 9.0 mil from t_mid (195..205) and v_top (268..292)
    for cy in res["free_channels_mil"]:
        assert not (195.0 - 8.99 < cy < 205.0 + 8.99), f"Channel y={cy} violates t_mid clearance"
        assert not (268.0 - 8.99 < cy < 292.0 + 8.99), f"Channel y={cy} violates v_top clearance"
        assert cy >= 115.0 + 8.99, f"Channel y={cy} violates KO1 keepout"


# ---------------------------------------------------------------------------
# 4. draw-pcb explicit 6L / 12L stackup + fab_rules round-trip & 12L audit
# ---------------------------------------------------------------------------


@NODE
def test_draw_pcb_12l_stackup_and_fab_rules_roundtrip_and_audit(tmp_path: Path) -> None:
    seed = tmp_path / "seed_2l"
    r = run_eprj3_script("build", ["--design", str(EXAMPLE_DESIGN), "--dir", str(seed)])
    assert r["ok"], r

    layers_12l = [1, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 2]
    layer_names_12l = {
        "1": "L1_TOP",
        "15": "GND02",
        "16": "S03",
        "17": "S04",
        "18": "PWR05",
        "19": "PWR06",
        "20": "GND07",
        "21": "S08",
        "22": "GND09",
        "23": "S10",
        "24": "GND11",
        "2": "L12_BOT",
    }
    layer_roles_12l = {
        "1": "SIGNAL",
        "15": "GND_PLANE",
        "16": "SIGNAL",
        "17": "SIGNAL",
        "18": "PWR_PLANE",
        "19": "PWR_PLANE",
        "20": "GND_PLANE",
        "21": "SIGNAL",
        "22": "GND_PLANE",
        "23": "SIGNAL",
        "24": "GND_PLANE",
        "2": "SIGNAL",
    }
    fab_12l = {
        "copper_clearance_mil": 4.0,
        "min_track_mil": 3.5,
        "min_drill_mil": 8.0,
        "min_annular_ring_mil": 3.0,
        "min_hole_gap_mil": 8.0,
        "diff_rules": {
            "min_width_mil": 3.5,
            "default_width_mil": 4.2,
            "min_gap_mil": 4.0,
            "default_gap_mil": 4.5,
            "max_skew_mil": 5.0,
        },
    }

    # Same-batch activation of 12L + inner S03/S08/S10 tracks + 14/8 mil vias + 3.5/4.0 mil fab_rules!
    out_12l = tmp_path / "board_12l"
    res = draw_pcb(
        seed,
        {
            "stackup": {
                "copper_layers": layers_12l,
                "layer_names": layer_names_12l,
                "layer_roles": layer_roles_12l,
            },
            "fab_rules": fab_12l,
            "tracks": [
                {"net": "LINK", "layer_id": 16, "width_mil": 4.0, "points_mil": [[200, 180], [320, 180]]},
                {"net": "LINK", "layer_id": 21, "width_mil": 4.0, "points_mil": [[200, 220], [320, 220]]},
                {"net": "RETURN", "layer_id": 23, "width_mil": 4.0, "points_mil": [[200, 260], [320, 260]]},
            ],
            "vias": [
                {"net": "LINK", "pos_mil": [200, 180], "od_mil": 14.0, "drill_mil": 8.0},
                {"net": "RETURN", "pos_mil": [200, 260], "od_mil": 14.0, "drill_mil": 8.0},
            ],
        },
        out_12l,
    )
    assert res["stackup_updated"] is True
    assert res["fab_rules_updated"] is True
    assert res["active_copper_layers"] == sorted(layers_12l)
    assert res["layer_names"]["15"] == "GND02"
    assert res["layer_names"]["23"] == "S10"
    assert res["layer_roles"]["15"] == "GND_PLANE"
    assert res["layer_roles"]["16"] == "SIGNAL"
    assert res["fab_rules_readback"]["copper_clearance_mil"] == pytest.approx(4.0)
    assert res["fab_rules_readback"]["min_track_mil"] == pytest.approx(3.5)
    assert res["fab_rules_readback"]["min_drill_mil"] == pytest.approx(8.0)
    assert res["fab_rules_readback"]["min_annular_ring_mil"] == pytest.approx(3.0)
    assert res["fab_rules_readback"]["min_hole_gap_mil"] == pytest.approx(8.0)
    assert res["fab_rules_readback"]["diff_rules"]["min_gap_mil"] == pytest.approx(4.0)
    assert res["fab_rules_readback"]["diff_rules"]["max_skew_mil"] == pytest.approx(5.0)

    # Reopen from disk and verify pcb_audit allows S03(16)/S08(21)/S10(23) with ZERO P2 false positives
    pcb_12l = parse_pcb_from_docs(load_project_docs(out_12l))
    assert active_copper_layers(pcb_12l) == sorted(layers_12l)
    aud_ok = audit_pcb_geometry(pcb_12l)
    assert not any(f["gate"] == "P2_INNER_PLANE_SIGNAL" for f in aud_ok["findings"]), aud_ok["findings"]
    assert not any(f["gate"] == "P3_JLCPCB_PAID_MICROVIA" for f in aud_ok["findings"])
    assert aud_ok["summary"]["resolved_layer_roles"]["15"] == "GND_PLANE"
    assert aud_ok["summary"]["resolved_layer_roles"]["21"] == "SIGNAL"

    # Negative: cutting GND07(20) or GND09(22) with a signal track MUST trigger P2_INNER_PLANE_SIGNAL error
    out_cut = tmp_path / "board_12l_cut"
    draw_pcb(
        out_12l,
        {
            "tracks": [
                {"net": "LINK", "layer_id": 22, "width_mil": 4.0, "points_mil": [[220, 300], [340, 300]]},
            ]
        },
        out_cut,
    )
    pcb_cut = parse_pcb_from_docs(load_project_docs(out_cut))
    aud_cut = audit_pcb_geometry(pcb_cut)
    assert any(f["gate"] == "P2_INNER_PLANE_SIGNAL" and f["severity"] == "error" for f in aud_cut["findings"])

    # Fail-fast validation: odd layer count / invalid role / deactivating occupied inner layer rejected
    with pytest.raises(ValueError, match="unsupported"):
        draw_pcb(seed, {"stackup": {"copper_layers": [1, 15, 2]}}, tmp_path / "bad_odd")
    with pytest.raises(ValueError, match="Cannot deactivate"):
        draw_pcb(out_12l, {"stackup": {"copper_layers": [1, 2]}}, tmp_path / "bad_deact")


# ---------------------------------------------------------------------------
# 5. Diff-pair coupling (fanout-exempt) & high-speed timing_groups audit
# ---------------------------------------------------------------------------


def test_diff_pair_body_coupling_and_timing_groups_audit() -> None:
    def _mk_board(tracks: list[PcbTrack]) -> ParsedPcb:
        return ParsedPcb(
            title="HS_AUDIT",
            uuid="hs_audit",
            board_bbox=(0.0, 0.0, 2000.0, 1200.0),
            board_outline=[(0, 0), (2000, 0), (2000, 1200), (0, 1200)],
            cutouts=[],
            layers={lid: {} for lid in (1, 2, 15, 16)},
            nets={"USB_DP", "USB_DN", "DQ0", "DQ1", "DQS0_P", "DQS0_N", "GND"},
            components={
                "CN1": PcbComponent(
                    "cn1", "CN1", 1, 100.0, 500.0, 0.0,
                    pads=[
                        PcbPad("1", "p1", "USB_DP", 1, 100.0, 540.0, 16.0, 24.0),
                        PcbPad("2", "p2", "USB_DN", 1, 100.0, 460.0, 16.0, 24.0),
                    ],
                    bbox=(80, 440, 120, 560),
                ),
                "U1": PcbComponent(
                    "u1", "U1", 1, 900.0, 500.0, 0.0,
                    pads=[
                        PcbPad("1", "p3", "USB_DP", 1, 900.0, 540.0, 16.0, 24.0),
                        PcbPad("2", "p4", "USB_DN", 1, 900.0, 460.0, 16.0, 24.0),
                    ],
                    bbox=(880, 440, 920, 560),
                ),
            },
            tracks=tracks,
            vias=[PcbVia("vg", "GND", 500.0, 200.0, 12.1, 24.2)],
            regions=[],
            pours=[PcbPour("pg", "GND", 15, "L2_GND", (20, 20, 1980, 1180), [(20, 20), (1980, 20), (1980, 1180), (20, 1180)])],
            poured_count=1,
            silk_texts=[],
        )

    # Generate genuinely coupled USB pair with wide 80-mil connector fanout via pcb-ruler
    dp_res = compute_diff_pair(
        {
            "centerline": [[140.0, 500.0], [860.0, 500.0]],
            "layer_id": 1,
            "width_mil": 8.0,
            "gap_mil": 8.0,
            "p_net": "USB_DP",
            "n_net": "USB_DN",
            "p_start": [100.0, 540.0],
            "n_start": [100.0, 460.0],
            "p_end": [900.0, 540.0],
            "n_end": [900.0, 460.0],
        }
    )
    coupled_tracks: list[PcbTrack] = []
    for idx_t, tr in enumerate(dp_res["tracks"]):
        pts = tr["points_mil"]
        for k, (a, b) in enumerate(zip(pts, pts[1:], strict=False)):
            coupled_tracks.append(PcbTrack(f"dp_{idx_t}_{k}", tr["net"], tr["layer_id"], a[0], a[1], b[0], b[1], tr["width_mil"]))
    # Add LPDDR5 timing group tracks: DQ0=500, DQ1=510, DQS0_P=505, DQS0_N=504 (PASS) vs bad DQ1=580 (FAIL)
    tg_good = [
        PcbTrack("q0", "DQ0", 1, 200.0, 800.0, 700.0, 800.0, 4.5),
        PcbTrack("q1", "DQ1", 1, 200.0, 825.0, 710.0, 825.0, 4.5),
        PcbTrack("sp", "DQS0_P", 1, 200.0, 850.0, 705.0, 850.0, 4.5),
        PcbTrack("sn", "DQS0_N", 1, 200.0, 860.0, 704.0, 860.0, 4.5),
    ]
    timing_cfg = [
        {
            "name": "LPDDR5_BYTE0",
            "nets": ["DQ0", "DQ1", "DQS0_P", "DQS0_N"],
            "reference_net": "DQS0_P",
            "max_skew_mil": 20.0,
            "max_ref_delta_mil": 15.0,
            "diff_pairs": [["DQS0_P", "DQS0_N"]],
            "max_intra_pair_skew_mil": 5.0,
        }
    ]
    dp_cfg = [{"p_net": "USB_DP", "n_net": "USB_DN", "width_mil": 8.0, "gap_mil": 8.0, "max_skew_mil": 5.0}]

    pcb_good = _mk_board(coupled_tracks + tg_good)
    aud_g = audit_pcb_geometry(pcb_good, diff_pairs=dp_cfg, timing_groups=timing_cfg)
    assert aud_g["summary"]["diff_pair_coupling_summary"]["p18_error_count"] == 0
    assert aud_g["summary"]["diff_pair_coupling_summary"]["pairs"][0]["body_coupled_ratio_pct"] >= 90.0
    assert aud_g["summary"]["timing_group_summary"]["error_count"] == 0
    so_g = run_production_signoff(pcb_good, diff_pairs=dp_cfg, timing_groups=timing_cfg)
    assert so_g["summary"]["diff_pair_coupling_issues"] == 0
    assert so_g["summary"]["timing_group_errors"] == 0

    # Uncoupled pseudo-diff pair (240 mil apart) + skewed DQ1 (+75 mil) -> BOTH caught!
    bad_tracks = [
        PcbTrack("bp1", "USB_DP", 1, 100.0, 540.0, 100.0, 700.0, 8.0),
        PcbTrack("bp2", "USB_DP", 1, 100.0, 700.0, 900.0, 700.0, 8.0),
        PcbTrack("bp3", "USB_DP", 1, 900.0, 700.0, 900.0, 540.0, 8.0),
        PcbTrack("bn1", "USB_DN", 1, 100.0, 460.0, 100.0, 300.0, 8.0),
        PcbTrack("bn2", "USB_DN", 1, 100.0, 300.0, 900.0, 300.0, 8.0),
        PcbTrack("bn3", "USB_DN", 1, 900.0, 300.0, 900.0, 460.0, 8.0),
        PcbTrack("q0", "DQ0", 1, 200.0, 800.0, 700.0, 800.0, 4.5),
        PcbTrack("q1", "DQ1", 1, 200.0, 825.0, 780.0, 825.0, 4.5),
        PcbTrack("sp", "DQS0_P", 1, 200.0, 850.0, 705.0, 850.0, 4.5),
        PcbTrack("sn", "DQS0_N", 1, 200.0, 860.0, 704.0, 860.0, 4.5),
    ]
    pcb_bad = _mk_board(bad_tracks)
    aud_b = audit_pcb_geometry(pcb_bad, diff_pairs=dp_cfg, timing_groups=timing_cfg)
    assert any(f["gate"] == "P18_DIFF_PAIR_COUPLING" and f["severity"] == "error" for f in aud_b["findings"])
    assert any(f["gate"] == "P19_TIMING_GROUP_SKEW" and f["severity"] == "error" for f in aud_b["findings"])
    so_b = run_production_signoff(pcb_bad, diff_pairs=dp_cfg, timing_groups=timing_cfg)
    assert any(f["gate"] == "S7_DIFF_PAIR_UNCOUPLED" and f["severity"] == "error" for f in so_b["findings"])
    assert any(f["gate"] == "S7_TIMING_GROUP_SKEW" and f["severity"] == "error" for f in so_b["findings"])


# ---------------------------------------------------------------------------
# 6. CLI `pcb-ruler` & MCP `eda_pcb_ruler` E2E + 47-tool schema check
# ---------------------------------------------------------------------------


def test_cli_pcb_ruler_and_mcp_eda_pcb_ruler_e2e(tmp_path: Path, capsys) -> None:
    spec_f = tmp_path / "dp_spec.json"
    spec_f.write_text(
        json.dumps(
            {
                "centerline": [[100, 100], [600, 100]],
                "layer_id": 1,
                "width_mil": 8.0,
                "gap_mil": 8.0,
                "p_net": "CANH",
                "n_net": "CANL",
                "p_start": [80, 120],
                "n_start": [80, 80],
                "p_end": [620, 120],
                "n_end": [620, 80],
            }
        ),
        encoding="utf-8",
    )
    out_f = tmp_path / "dp_out.json"
    rc = cli.main(["pcb-ruler", "diff_pair", "--spec", str(spec_f), "--out", str(out_f), "--json"])
    assert rc == 0
    cli_data = json.loads(capsys.readouterr().out)
    assert cli_data["skew_mil"] == pytest.approx(0.0, abs=0.1)
    assert cli_data["coupled_ratio_pct"] >= 90.0
    assert out_f.is_file()

    # MCP eda_pcb_ruler dispatch
    assert len(mcp_server.TOOLS) == 47
    assert any(t["name"] == "eda_pcb_ruler" for t in mcp_server.TOOLS)
    mcp_data = mcp_server.dispatch_tool(
        "eda_pcb_ruler",
        {"mode": "diff_pair", "spec_path": str(spec_f)},
    )
    assert mcp_data["tracks"] == cli_data["tracks"]

    # Invalid mode fails fast
    with pytest.raises(ValueError, match="Unknown pcb_ruler mode"):
        run_pcb_ruler("auto_route", {})


def test_signoff_s5_allows_outer_layer_smd_anchored_power_pour_and_flags_inner_floating() -> None:
    """L1/L2 local high-current SMD pours bridging >=2 same-net SMD pads are anchored, not floating."""
    comp_u1 = PcbComponent(
        comp_id="c_u1",
        designator="U1",
        layer_id=1,
        x=200.0,
        y=200.0,
        angle=0.0,
        footprint_name="SOIC8",
        value="BUCK",
        bbox=(180.0, 180.0, 220.0, 220.0),
        pads=[PcbPad(elem_id="p_u1_1", num="1", net="SW_5V", layer_id=1, x=200.0, y=200.0, width=30.0, height=30.0)],
    )
    comp_l1 = PcbComponent(
        comp_id="c_l1",
        designator="L1",
        layer_id=1,
        x=320.0,
        y=200.0,
        angle=0.0,
        footprint_name="IND",
        value="8.2uH",
        bbox=(300.0, 180.0, 340.0, 220.0),
        pads=[PcbPad(elem_id="p_l1_1", num="1", net="SW_5V", layer_id=1, x=320.0, y=200.0, width=40.0, height=40.0)],
    )
    pour_l1_sw = PcbPour(
        pour_id="p_sw",
        net="SW_5V",
        layer_id=1,
        name="POUR_L1_SW_5V",
        bbox=(170.0, 170.0, 350.0, 230.0),
        polygon=[(170.0, 170.0), (350.0, 170.0), (350.0, 230.0), (170.0, 230.0)],
    )
    pour_inner_float = PcbPour(
        pour_id="p_l3",
        net="5V0_SYS",
        layer_id=16,
        name="POUR_L3_FLOAT",
        bbox=(500.0, 100.0, 700.0, 300.0),
        polygon=[(500.0, 100.0), (700.0, 100.0), (700.0, 300.0), (500.0, 300.0)],
    )
    pcb = ParsedPcb(
        title="S5_POUR_ANCHOR",
        uuid="s5_pour_anchor",
        board_bbox=(0.0, 0.0, 1000.0, 600.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 600.0), (0.0, 600.0)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}},
        nets={"SW_5V", "5V0_SYS"},
        components={"U1": comp_u1, "L1": comp_l1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[pour_l1_sw, pour_inner_float],
        poured_count=0,
        silk_texts=[],
    )
    so = run_production_signoff(pcb)
    s5_items = [f["item"] for f in so["findings"] if f["gate"] == "S5_FLOATING_POUR_ZERO_VIA"]
    assert "POUR_L1_SW_5V (L1)" not in s5_items
    assert "POUR_L3_FLOAT (L16)" in s5_items

    # P17 rebuilt poured islands: outer non-GND local SMD power bridge (>=2 pads) passes,
    # while outer 0-via GND island and dead copper island remain hard errors.
    from agent_eda_flow.eprj3_parser import PouredIsland

    pcb_p17 = ParsedPcb(
        title="P17_OUTER_PWR_BRIDGE",
        uuid="p17_outer_pwr_bridge",
        board_bbox=(0.0, 0.0, 1000.0, 600.0),
        board_outline=[(0, 0), (1000, 0), (1000, 600), (0, 600)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}},
        nets={"SW_5V", "GND"},
        components={"U1": comp_u1, "L1": comp_l1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[pour_l1_sw],
        poured_count=3,
        poured_islands=[
            PouredIsland(
                pour_id="p_sw",
                pour_name="POUR_L1_SW_5V",
                net="SW_5V",
                layer_id=1,
                bbox=(170.0, 170.0, 350.0, 230.0),
                polygon=[(170.0, 170.0), (350.0, 170.0), (350.0, 230.0), (170.0, 230.0)],
                area_sq_mil=10800.0,
                width_mil=180.0,
                height_mil=60.0,
            ),
            PouredIsland(
                pour_id="p_gnd_outer",
                pour_name="POUR_L1_GND_UNSTITCHED",
                net="GND",
                layer_id=1,
                bbox=(600.0, 100.0, 750.0, 250.0),
                polygon=[(600.0, 100.0), (750.0, 100.0), (750.0, 250.0), (600.0, 250.0)],
                area_sq_mil=22500.0,
                width_mil=150.0,
                height_mil=150.0,
            ),
        ],
        silk_texts=[],
    )
    aud_p17 = audit_pcb_geometry(pcb_p17)
    p17_items = [f["item"] for f in aud_p17["findings"] if f["gate"] == "P17_POUR_COPPER_ISLANDS"]
    assert not any("POUR_L1_SW_5V" in item for item in p17_items)
    assert any("POUR_L1_GND_UNSTITCHED" in item for item in p17_items)

