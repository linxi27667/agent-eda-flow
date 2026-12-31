"""Unit tests for Wave 7.8 Module 3: return corridor, IPC-2221 current budget, and Kelvin sense."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from shapely.geometry import MultiPolygon, box

from agent_eda_flow.corridor_power_audit import (
    NM_PER_MIL,
    audit_artwork_return_corridor,
    audit_branch_current_budget,
    audit_kelvin_sense,
    ipc2221_width_mil,
    mil_to_mm,
    mm_to_mil,
    trace_resistance_ohm,
)
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbTrack, PcbVia


def _make_pcb(
    *,
    layers: dict[int, dict[str, str]] | None = None,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
    footprint_vias: list[PcbVia] | None = None,
    components: dict[str, PcbComponent] | None = None,
    board_bbox: tuple[float, float, float, float] = (0.0, 0.0, 2000.0, 1000.0),
) -> ParsedPcb:
    layer_map = layers or {
        1: {"name": "Top"},
        15: {"name": "Inner1"},
        16: {"name": "Inner2"},
        17: {"name": "Inner3"},
        18: {"name": "Inner4"},
        2: {"name": "Bottom"},
    }
    return ParsedPcb(
        title="w78_test",
        uuid="test-uuid",
        board_bbox=board_bbox,
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=layer_map,
        nets=set(),
        components=components or {},
        tracks=tracks or [],
        vias=vias or [],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
        footprint_vias=footprint_vias or [],
    )


def test_no_forbidden_router_imports():
    mod_path = Path(__file__).resolve().parents[1] / "src" / "agent_eda_flow" / "corridor_power_audit.py"
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    banned = {"heapq", "dijkstra", "astar", "bfs", "lee"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.lower().split(".")[0] not in banned
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.lower().split(".")[0] not in banned
    assert "heapq" not in source.lower()


def test_unit_conversion_helpers():
    assert mm_to_mil(25.4) == pytest.approx(1000.0)
    assert mil_to_mm(1000.0) == pytest.approx(25.4)
    assert mm_to_mil(mil_to_mm(123.45)) == pytest.approx(123.45)


def test_return_corridor_clean_plane_and_nm_auto_conversion():
    pcb = _make_pcb(
        tracks=[
            PcbTrack("t1", "USB_DP", 1, 200.0, 500.0, 1200.0, 500.0, 8.0),
        ]
    )
    # Real copper_geometry output is integer nanometers.
    plane_nm = box(0, 0, round(2000.0 * NM_PER_MIL), round(1000.0 * NM_PER_MIL))
    res = audit_artwork_return_corridor(pcb, {15: plane_nm}, {"USB_DP"})
    assert res["ok"] is True
    assert res["checked_segments"] == 1
    assert res["centreline_void_count"] == 0
    assert res["edge_overhang_count"] == 0
    assert res["missing_return_via_count"] == 0
    assert res["findings"] == []


def test_return_corridor_centreline_void_across_split_plane():
    pcb = _make_pcb(
        tracks=[
            PcbTrack("t1", "CLK", 1, 200.0, 500.0, 1200.0, 500.0, 8.0),
        ]
    )
    split_plane = MultiPolygon([box(0.0, 0.0, 650.0, 1000.0), box(700.0, 0.0, 2000.0, 1000.0)])
    res = audit_artwork_return_corridor(pcb, {15: split_plane}, {"CLK"})
    assert res["ok"] is False
    assert res["centreline_void_count"] == 1
    assert res["edge_overhang_count"] == 0
    assert res["findings"][0]["code"] == "centreline_void"
    assert res["findings"][0]["uncovered_mil"] == pytest.approx(50.0, abs=0.1)


def test_return_corridor_dual_ref_plane_tolerates_single_split():
    # Stripline on layer 16 (L3) explicitly backed by both L2 (15) and L5 (18).
    pcb = _make_pcb(
        tracks=[PcbTrack("t1", "DDR_CLK", 16, 200.0, 500.0, 1200.0, 500.0, 6.0)]
    )
    split_l2 = MultiPolygon([box(0.0, 0.0, 650.0, 1000.0), box(700.0, 0.0, 2000.0, 1000.0)])
    solid_l5 = box(0.0, 0.0, 2000.0, 1000.0)
    res_ok = audit_artwork_return_corridor(
        pcb,
        {15: split_l2, 18: solid_l5},
        {"DDR_CLK"},
        layer_ref_map={16: [15, 18]},
    )
    assert res_ok["ok"] is True
    assert res_ok["centreline_void_count"] == 0

    # If BOTH reference planes share the split, centreline_void triggers.
    res_fail = audit_artwork_return_corridor(
        pcb,
        {15: split_l2, 18: split_l2},
        {"DDR_CLK"},
        layer_ref_map={16: [15, 18]},
    )
    assert res_fail["ok"] is False
    assert res_fail["centreline_void_count"] == 1


def test_return_corridor_edge_overhang_shortfall():
    # 10 mil trace centered at y=10 (edges y=5 and y=15) over plane y>=0 => overhang = 5 mil < 20 mil.
    pcb = _make_pcb(
        tracks=[PcbTrack("t1", "RF_50", 1, 200.0, 10.0, 1200.0, 10.0, 10.0)]
    )
    plane = box(0.0, 0.0, 2000.0, 1000.0)
    res = audit_artwork_return_corridor(pcb, {15: plane}, {"RF_50"}, min_edge_overhang_factor=2.0)
    assert res["ok"] is False
    assert res["centreline_void_count"] == 0
    assert res["edge_overhang_count"] == 1
    f = res["findings"][0]
    assert f["code"] == "edge_overhang_shortfall"
    assert f["overhang_mil"] == pytest.approx(5.0, abs=0.1)
    assert f["required_overhang_mil"] == pytest.approx(20.0, abs=0.1)

    # Moving trace inward to y=25 gives exact 20 mil overhang => pass.
    pcb_ok = _make_pcb(
        tracks=[PcbTrack("t1", "RF_50", 1, 200.0, 25.0, 1200.0, 25.0, 10.0)]
    )
    res_ok = audit_artwork_return_corridor(pcb_ok, {15: plane}, {"RF_50"}, min_edge_overhang_factor=2.0)
    assert res_ok["ok"] is True


def test_return_corridor_via_dedup_conflict_and_missing_return():
    plane = box(0.0, 0.0, 2000.0, 1000.0)
    pcb = _make_pcb(
        tracks=[
            PcbTrack("t1", "HS_SIG", 1, 100.0, 500.0, 500.0, 500.0, 6.0),
            PcbTrack("t2", "HS_SIG", 2, 500.0, 500.0, 900.0, 500.0, 6.0),
            PcbTrack("t3", "HS_BAD", 1, 100.0, 200.0, 1000.0, 200.0, 6.0),
            PcbTrack("t4", "HS_BAD", 2, 1000.0, 200.0, 1500.0, 200.0, 6.0),
        ],
        vias=[
            PcbVia("v_hs1", "HS_SIG", 500.0, 500.0, 8.0, 16.0),
            PcbVia("v_g1", "GND", 520.0, 500.0, 8.0, 16.0),
            PcbVia("v_g1_dup", "GND", 520.0, 500.0, 8.0, 16.0),
            PcbVia("v_hs2", "HS_BAD", 1000.0, 200.0, 8.0, 16.0),
            # Conflicting net at same XY must NOT count as a valid GND witness.
            PcbVia("v_c1", "GND", 1015.0, 200.0, 8.0, 16.0),
            PcbVia("v_c2", "3V3", 1015.0, 200.0, 8.0, 16.0),
            # Far GND via beyond 26 mil limit.
            PcbVia("v_far", "GND", 1040.0, 200.0, 8.0, 16.0),
        ],
        footprint_vias=[
            PcbVia("fv_g1", "GND", 520.0, 500.0, 8.0, 16.0),
        ],
    )
    res = audit_artwork_return_corridor(
        pcb,
        {15: plane, 18: plane},
        {"HS_SIG", "HS_BAD"},
        return_via_max_mil=26.0,
    )
    assert res["ok"] is False
    assert res["checked_vias"] == 2
    assert res["missing_return_via_count"] == 1
    assert res["duplicate_ground_vias_collapsed"] == 2
    assert len(res["omitted_conflicting_sites"]) == 1
    assert res["omitted_conflicting_sites"][0]["reason"] == "conflicting_nets"
    f = res["findings"][0]
    assert f["code"] == "missing_return_via"
    assert f["net"] == "HS_BAD"
    assert f["nearest_return_via_mil"] == pytest.approx(40.0, abs=0.1)


def test_ipc2221_and_trace_resistance_textbook_sanity():
    # Classic IPC-2221 rule of thumb: 1 A, 10 C rise, 1 oz copper => ~12 mil outer, ~31 mil inner.
    w_outer = ipc2221_width_mil(1.0, rise_c=10.0, copper_oz=1.0, outer=True)
    w_inner = ipc2221_width_mil(1.0, rise_c=10.0, copper_oz=1.0, outer=False)
    assert 11.5 <= w_outer <= 12.5
    assert 30.0 <= w_inner <= 32.0
    assert ipc2221_width_mil(0.0) == 0.0

    # 1 inch (1000 mil), 10 mil wide, 1 oz (34.79 um) copper at 20 C => ~49.55 mOhm.
    r_20 = trace_resistance_ohm(1000.0, 10.0, copper_oz=1.0, temp_c=20.0)
    r_45 = trace_resistance_ohm(1000.0, 10.0, copper_oz=1.0, temp_c=45.0)
    assert r_20 == pytest.approx(0.04955, rel=0.01)
    assert r_45 == pytest.approx(r_20 * (1.0 + 0.00393 * 25.0), rel=1e-6)
    assert trace_resistance_ohm(0.0, 10.0) == 0.0


def test_branch_current_budget_pass_fail_ir_and_via():
    pcb = _make_pcb(
        tracks=[
            PcbTrack("p1", "VIN_5A", 1, 0.0, 0.0, 500.0, 0.0, 100.0),
            PcbTrack("p2", "THIN_3A", 1, 0.0, 100.0, 500.0, 100.0, 4.0),
            PcbTrack("p3", "DROP_2A", 1, 0.0, 200.0, 4000.0, 200.0, 30.0),
            PcbTrack("p4", "VIA_1P5A", 1, 0.0, 300.0, 400.0, 300.0, 30.0),
        ],
        vias=[
            PcbVia("v1", "VIN_5A", 500.0, 0.0, 8.0, 16.0),
            PcbVia("v2", "VIN_5A", 525.0, 0.0, 8.0, 16.0),
            PcbVia("v3", "VIN_5A", 550.0, 0.0, 8.0, 16.0),
            PcbVia("v4", "VIN_5A", 575.0, 0.0, 8.0, 16.0),
            PcbVia("v5", "VIN_5A", 600.0, 0.0, 8.0, 16.0),
            PcbVia("v6", "VIA_1P5A", 400.0, 300.0, 8.0, 16.0),
        ],
    )
    res = audit_branch_current_budget(
        pcb,
        [
            {"name": "Main5A", "net": "VIN_5A", "rms_a": 5.0, "rise_c": 20.0, "max_drop_mv": 50.0},
            {"name": "Thin3A", "net": "THIN_3A", "rms_a": 3.0, "rise_c": 20.0},
            {"name": "Drop2A", "net": "DROP_2A", "rms_a": 2.0, "rise_c": 20.0, "max_drop_mv": 50.0},
            {"name": "ViaAdvisory", "net": "VIA_1P5A", "rms_a": 1.5, "rise_c": 20.0},
        ],
    )
    assert res["ok"] is False
    assert res["fail_count"] == 2
    assert res["review_count"] == 1
    by_name = {b["name"]: b for b in res["branches"]}

    assert by_name["Main5A"]["status"] == "ok"
    assert by_name["Main5A"]["via_count"] == 5
    assert by_name["Main5A"]["per_via_a"] == pytest.approx(1.0)

    assert by_name["Thin3A"]["status"] == "fail"
    assert "trace_width_shortfall" in by_name["Thin3A"]["issues"]
    assert by_name["Thin3A"]["min_measured_width_mil"] == pytest.approx(4.0)
    assert by_name["Thin3A"]["required_width_mil"] > 30.0

    assert by_name["Drop2A"]["status"] == "fail"
    assert "ir_drop_exceeded" in by_name["Drop2A"]["issues"]
    assert by_name["Drop2A"]["estimated_drop_mv"] > 50.0

    assert by_name["ViaAdvisory"]["status"] == "review"
    assert "via_current_advisory" in by_name["ViaAdvisory"]["issues"]
    assert by_name["ViaAdvisory"]["per_via_a"] == pytest.approx(1.5)


def test_kelvin_sense_clean_hijack_and_asymmetry():
    r_shunt = PcbComponent(
        comp_id="c1",
        designator="R1",
        layer_id=1,
        x=200.0,
        y=500.0,
        angle=0.0,
        pads=[
            PcbPad("1", "p1", "SHUNT_P", 1, 150.0, 500.0, 40.0, 40.0),
            PcbPad("2", "p2", "SHUNT_N", 1, 250.0, 500.0, 40.0, 40.0),
        ],
    )
    pcb = _make_pcb(
        components={"R1": r_shunt},
        tracks=[
            # Clean symmetric 6 mil Kelvin pair leaving shunt pads northward; power enters from south.
            PcbTrack("kp1", "SHUNT_P", 1, 150.0, 500.0, 150.0, 700.0, 6.0),
            PcbTrack("kn1", "SHUNT_N", 1, 250.0, 500.0, 250.0, 700.0, 6.0),
            PcbTrack("pwr1", "VBUS_IN", 1, 150.0, 200.0, 150.0, 500.0, 30.0),
            # Hijacked Kelvin pair: pos touches wide power trunk outside shunt pad, neg is 14 mil wide.
            PcbTrack("hp1", "HIJ_P", 1, 500.0, 300.0, 700.0, 300.0, 6.0),
            PcbTrack("hpwr", "PWR_24V", 1, 600.0, 100.0, 600.0, 500.0, 24.0),
            PcbTrack("hn1", "HIJ_N", 1, 500.0, 350.0, 700.0, 350.0, 14.0),
            # Asymmetric pair (100 mil vs 200 mil).
            PcbTrack("ap1", "ASYM_P", 1, 900.0, 500.0, 1000.0, 500.0, 6.0),
            PcbTrack("an1", "ASYM_N", 1, 900.0, 540.0, 1100.0, 540.0, 6.0),
        ],
    )
    res = audit_kelvin_sense(
        pcb,
        [
            {
                "name": "CleanShunt",
                "pos_net": "SHUNT_P",
                "neg_net": "SHUNT_N",
                "shunt_ref": "R1",
                "pos_pin": "1",
                "neg_pin": "2",
            },
            {
                "name": "HijackedShunt",
                "pos_net": "HIJ_P",
                "neg_net": "HIJ_N",
                "shunt_ref": None,
                "pos_pin": None,
                "neg_pin": None,
            },
            {
                "name": "AsymShunt",
                "pos_net": "ASYM_P",
                "neg_net": "ASYM_N",
                "shunt_ref": None,
                "pos_pin": None,
                "neg_pin": None,
            },
        ],
    )
    assert res["ok"] is False
    assert res["fail_count"] == 1
    assert res["review_count"] == 1
    by_name = {p["name"]: p for p in res["pairs"]}

    assert by_name["CleanShunt"]["status"] == "ok"
    assert by_name["CleanShunt"]["length_delta_mil"] == pytest.approx(0.0)

    assert by_name["HijackedShunt"]["status"] == "fail"
    assert "wide_trunk_hijack" in by_name["HijackedShunt"]["issues"]

    assert by_name["AsymShunt"]["status"] == "review"
    assert "length_asymmetry" in by_name["AsymShunt"]["issues"]
    assert by_name["AsymShunt"]["length_delta_mil"] == pytest.approx(100.0)


def test_return_corridor_conflicting_drill_and_missing_ref_layer():
    plane = box(0.0, 0.0, 2000.0, 1000.0)
    # 4-layer stack [1, 15, 16, 2] with plane only on 15 (L2); layer 2 (Bottom) has no adjacent plane.
    pcb = _make_pcb(
        layers={1: {"name": "Top"}, 15: {"name": "L2"}, 16: {"name": "L3"}, 2: {"name": "Bot"}},
        tracks=[
            PcbTrack("t_bot", "CLK_BOT", 2, 100.0, 500.0, 600.0, 500.0, 6.0),
            PcbTrack("t1", "CLK_OK", 1, 500.0, 500.0, 900.0, 500.0, 6.0),
            PcbTrack("t2", "CLK_OK", 16, 500.0, 500.0, 900.0, 500.0, 6.0),
        ],
        vias=[
            PcbVia("v_sig", "CLK_OK", 500.0, 500.0, 8.0, 16.0),
            PcbVia("v_d1", "GND", 510.0, 500.0, 8.0, 16.0),
            PcbVia("v_d2", "GND", 510.0, 500.0, 12.0, 20.0),
        ],
    )
    res = audit_artwork_return_corridor(pcb, {15: plane}, {"CLK_BOT", "CLK_OK"})
    assert res["ok"] is False
    assert res["centreline_void_count"] == 1
    assert res["missing_return_via_count"] == 1
    assert len(res["omitted_conflicting_sites"]) == 1
    assert res["omitted_conflicting_sites"][0]["reason"] == "conflicting_drills"


def test_branch_inner_copper_peak_drop_and_via_limits():
    pcb = _make_pcb(
        tracks=[
            PcbTrack("in1", "INNER_1A", 15, 0.0, 0.0, 500.0, 0.0, 20.0),
            PcbTrack("pk1", "PEAK_RAIL", 1, 0.0, 100.0, 1000.0, 100.0, 20.0),
            PcbTrack("vm1", "VIA_MIN", 1, 0.0, 200.0, 200.0, 200.0, 40.0),
        ],
        vias=[
            PcbVia("vm_v1", "VIA_MIN", 200.0, 200.0, 8.0, 16.0),
        ],
    )
    res = audit_branch_current_budget(
        pcb,
        [
            {"name": "Inner05oz", "net": "INNER_1A", "rms_a": 1.0, "rise_c": 10.0},
            {"name": "PeakDrop", "net": "PEAK_RAIL", "rms_a": 1.0, "peak_a": 4.0, "max_drop_mv": 50.0},
            {"name": "ViaMin", "net": "VIA_MIN", "rms_a": 1.5, "via_count_min": 2, "max_per_via_a": 1.0},
        ],
        copper_oz_outer=1.0,
        copper_oz_inner=0.5,
    )
    assert res["ok"] is False
    assert res["fail_count"] == 3
    by_name = {b["name"]: b for b in res["branches"]}
    assert "trace_width_shortfall" in by_name["Inner05oz"]["issues"]
    assert "ir_drop_exceeded" in by_name["PeakDrop"]["issues"]
    assert "via_count_shortfall" in by_name["ViaMin"]["issues"]
    assert "via_current_exceeded" in by_name["ViaMin"]["issues"]


def test_kelvin_missing_pad_excessive_vias_and_single_fb():
    r_shunt = PcbComponent(
        comp_id="c1",
        designator="R2",
        layer_id=1,
        x=200.0,
        y=500.0,
        angle=0.0,
        pads=[
            PcbPad("1", "p1", "S_P", 1, 150.0, 500.0, 30.0, 30.0),
            PcbPad("2", "p2", "S_N", 1, 250.0, 500.0, 30.0, 30.0),
        ],
    )
    pcb = _make_pcb(
        components={"R2": r_shunt},
        tracks=[
            # S_P starts 100 mil away from R2.1 => missing_pad_connection.
            PcbTrack("sp", "S_P", 1, 150.0, 620.0, 150.0, 820.0, 6.0),
            PcbTrack("sn", "S_N", 1, 250.0, 500.0, 250.0, 700.0, 6.0),
            # Single-net Buck FB with 3 transition vias => review.
            PcbTrack("fb", "BUCK_FB", 1, 500.0, 200.0, 700.0, 200.0, 6.0),
        ],
        vias=[
            PcbVia("fv1", "BUCK_FB", 500.0, 200.0, 8.0, 16.0),
            PcbVia("fv2", "BUCK_FB", 600.0, 200.0, 8.0, 16.0),
            PcbVia("fv3", "BUCK_FB", 700.0, 200.0, 8.0, 16.0),
        ],
    )
    res = audit_kelvin_sense(
        pcb,
        [
            {"name": "MissPad", "pos_net": "S_P", "neg_net": "S_N", "shunt_ref": "R2", "pos_pin": "R2.1", "neg_pin": "2"},
            {"name": "BuckFB", "pos_net": "BUCK_FB", "neg_net": "", "shunt_ref": None, "pos_pin": None, "neg_pin": None},
        ],
    )
    assert res["ok"] is False
    assert res["fail_count"] == 1
    assert res["review_count"] == 1
    by_name = {p["name"]: p for p in res["pairs"]}
    assert "missing_pad_connection" in by_name["MissPad"]["issues"]
    assert by_name["BuckFB"]["status"] == "review"
    assert "excessive_vias" in by_name["BuckFB"]["issues"]
