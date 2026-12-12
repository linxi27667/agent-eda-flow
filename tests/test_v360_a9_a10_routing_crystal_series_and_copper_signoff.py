"""v3.6 Clean-room tests for A5-01, A7-04/05, A9-01..08, and A10 polygon-pad / footprint-hole /
locked-route / crystal-series / MIPI-skew / series-path / copper-cutout / reference-void signoff.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbRegion,
    PcbTrack,
    PcbVia,
    parse_container_text,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_macros import synthesize_carbon_board_plan
from agent_eda_flow.pcb_placer import synthesize_an2867_crystal_tracks
from agent_eda_flow.pcb_router import (
    _centered_launch_conflicts,
    _synthesize_ultra_fine_sunburst_escapes,
    run_pcb_route_file,
)
from agent_eda_flow.pcb_writer import PcbPatch, TrackSpec, write_pcb_patch
from agent_eda_flow.signoff_engine import (
    compute_series_bus_paths,
    plan_ground_stitch_vias,
    run_production_signoff,
)
from agent_eda_flow.specctra_dsn import export_pcb_to_dsn, import_ses_to_project, parse_ses_routes


def _mk_comp(
    des: str,
    mpn: str,
    x: float,
    y: float,
    pads_spec: list[tuple[str, float, float, str, float, float]],
    *,
    layer_id: int = 1,
) -> PcbComponent:
    pads = [
        PcbPad(pn, f"{des}_{pn}", net, layer_id, x + dx, y + dy, pw, ph)
        for pn, dx, dy, net, pw, ph in pads_spec
    ]
    xs = [p.x - p.width / 2.0 for p in pads] + [p.x + p.width / 2.0 for p in pads]
    ys = [p.y - p.height / 2.0 for p in pads] + [p.y + p.height / 2.0 for p in pads]
    return PcbComponent(des, des, layer_id, x, y, 0.0, mpn, mpn, "", mpn, True, pads, (min(xs), min(ys), max(xs), max(ys)))


def test_v360_eprj3_polygon_pad_and_footprint_holes_parsing(tmp_path: Path) -> None:
    """POLYGON pads keep exact copper dimensions; footprint-level L12 NPTH FILL slots populate footprint_holes & DSN keepouts."""
    fp_uuid = "fp_typec_test_001"
    pcb_uuid = "pcb_typec_test_001"
    lines = [
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "FOOTPRINT", "uuid": fp_uuid, "client": "test"}) + "|",
        json.dumps({"type": "PAD", "id": "p1", "ticket": 1}) + "||" + json.dumps({
            "num": "A1B12",
            "layerId": 1,
            "centerX": 0.0,
            "centerY": 0.0,
            "defaultPad": {
                "padType": "POLYGON",
                "path": [-25.6, -11.8, "L", 25.6, -11.8, 25.6, 11.8, -25.6, 11.8],
            },
        }) + "|",
        json.dumps({"type": "FILL", "id": "h1", "ticket": 1}) + "||" + json.dumps({
            "layerId": 12,
            "netName": "",
            "path": ["CIRCLE", 100.0, 0.0, 15.0],
        }) + "|",
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "PCB", "uuid": pcb_uuid, "client": "test"}) + "|",
        json.dumps({"type": "META", "id": "META", "ticket": 1}) + "||" + json.dumps({"title": "PCB1"}) + "|",
        json.dumps({"type": "LAYER", "id": "LAYER", "ticket": 1}) + "||" + json.dumps({
            "layers": {"1": {"name": "TopLayer"}, "2": {"name": "BottomLayer"}, "15": {"name": "Inner1"}, "16": {"name": "Inner2"}},
        }) + "|",
        json.dumps({"type": "POLY", "id": "out1", "ticket": 1}) + "||" + json.dumps({
            "layerId": 11,
            "path": [0, 0, "L", 1000, 0, 1000, 1000, 0, 1000, 0, 0],
        }) + "|",
        json.dumps({"type": "COMPONENT", "id": "c1", "ticket": 1}) + "||" + json.dumps({
            "x": 500.0,
            "y": 500.0,
            "angle": 0.0,
            "layerId": 1,
        }) + "|",
        json.dumps({"type": "ATTR", "id": "a1", "ticket": 1}) + "||" + json.dumps({"parentId": "c1", "key": "Designator", "value": "CN1"}) + "|",
        json.dumps({"type": "ATTR", "id": "a2", "ticket": 1}) + "||" + json.dumps({"parentId": "c1", "key": "Footprint", "value": fp_uuid}) + "|",
        json.dumps({"type": "ATTR", "id": "a3", "ticket": 1}) + "||" + json.dumps({"parentId": "c1", "key": "Manufacturer Part", "value": "TYPE-C-16P"}) + "|",
        json.dumps({"type": "PAD_NET", "id": json.dumps(["PAD_NET", "c1", "A1B12", "p1"]), "ticket": 1}) + "||" + json.dumps({"padNet": "GND"}) + "|",
    ]
    docs = parse_container_text("\n".join(lines))
    pcb = parse_pcb_from_docs(docs)
    assert "CN1" in pcb.components
    pad = pcb.components["CN1"].pads[0]
    assert abs(pad.width - 51.2) < 0.2 and abs(pad.height - 23.6) < 0.2
    assert len(pcb.footprint_holes) == 1
    hx1, hy1, hx2, hy2 = pcb.footprint_holes[0]
    assert abs(0.5 * (hx1 + hx2) - 600.0) < 0.5 and abs(0.5 * (hy1 + hy2) - 500.0) < 0.5

    # DSN exporter must emit a footprint-hole keepout polygon; ground stitch must stay clear of the hole
    dsn_path = tmp_path / "typec.dsn"
    export_pcb_to_dsn(pcb, dsn_path)
    dsn_text = dsn_path.read_text(encoding="utf-8")
    assert "fphole_0_1" in dsn_text and "fphole_0_2" in dsn_text
    stitch = plan_ground_stitch_vias(pcb, perimeter_pitch_mil=120.0)
    for sv in stitch["vias"]:
        dx = max(0.0, hx1 - sv.x, sv.x - hx2)
        dy = max(0.0, hy1 - sv.y, sv.y - hy2)
        assert (dx * dx + dy * dy) ** 0.5 >= 12.1 + 12.0


def test_v360_a5_carbon_board_plan_and_a9_crystal_series_preroute(tmp_path: Path) -> None:
    """A5-01 & A9-01: 0.35 mm QFN-104 BoardPlan emits launch-feasible net rules; AN2867 crystal pre-route is pitch-adaptive & series-aware."""
    # Build 0.35 mm pitch (13.78 mil center-center, 7.5 mil wide -> 6.28 mil gap) QFN-104 U1 perimeter + U2 QFN-32 with series L3
    u1_pads: list[tuple[str, float, float, str, float, float]] = [("105", 0.0, 0.0, "GND", 140.0, 140.0)]
    pitch = 13.78
    for i in range(26):
        off = (i - 12.5) * pitch
        net_b = "CSI_CLKN" if i == 10 else ("CSI_CLKP" if i == 11 else (f"P4_B{i}" if i % 4 else "VDD_3V3"))
        net_r = "USB1_DM" if i == 10 else ("USB1_DP" if i == 11 else (f"P4_R{i}" if i % 5 else "GND"))
        net_t = "SDIO_CLK" if i == 12 else (f"P4_T{i}" if i % 5 else "VDD_3V3")
        net_l = "P4_XTAL_P" if i == 12 else ("P4_XTAL_N" if i == 13 else (f"P4_L{i}" if i % 5 else "GND"))
        u1_pads.append((str(i + 1), off, -220.0, net_b, 7.5, 34.0))
        u1_pads.append((str(27 + i), 220.0, off, net_r, 34.0, 7.5))
        u1_pads.append((str(53 + i), off, 220.0, net_t, 7.5, 34.0))
        u1_pads.append((str(79 + i), -220.0, off, net_l, 34.0, 7.5))

    comps = {
        "U1": _mk_comp("U1", "ESP32-P4NRW32", 1800.0, 1400.0, u1_pads),
        # Inline AN2867 Pi-Sandwich left of U1 (caps closer to U1 than X1)
        "C1": _mk_comp("C1", "18pF", 1460.0, 1393.0, [("1", 18.0, 0.0, "P4_XTAL_P", 22.0, 22.0), ("2", -18.0, 0.0, "GND", 22.0, 22.0)]),
        "C2": _mk_comp("C2", "18pF", 1460.0, 1455.0, [("1", 18.0, 0.0, "P4_XTAL_N", 22.0, 22.0), ("2", -18.0, 0.0, "GND", 22.0, 22.0)]),
        "X1": _mk_comp("X1", "40MHz", 1320.0, 1424.0, [
            ("1", 40.0, -30.0, "P4_XTAL_P", 32.0, 28.0), ("2", -40.0, -30.0, "GND", 32.0, 28.0),
            ("3", 40.0, 30.0, "P4_XTAL_N", 32.0, 28.0), ("4", -40.0, 30.0, "GND", 32.0, 28.0),
        ]),
        "U2": _mk_comp("U2", "ESP32-C6FH4", 3100.0, 1800.0, [
            ("1", 0.0, 110.0, "C6_ANT", 10.0, 34.0),
            ("2", -110.0, 0.0, "VDD_3V3", 34.0, 10.0),
            ("24", -110.0, 40.0, "SDIO_CLK", 34.0, 10.0),
            ("30", 110.0, 20.0, "C6_XTAL_N", 34.0, 10.0),
            ("31", 110.0, -20.0, "C6_XTAL_P_IC", 34.0, 10.0),
            ("33", 0.0, 0.0, "GND", 110.0, 110.0),
        ]),
        "L3": _mk_comp("L3", "24nH", 3280.0, 1780.0, [("1", -18.0, 0.0, "C6_XTAL_P_IC", 22.0, 22.0), ("2", 18.0, 0.0, "C6_XTAL_P_X", 22.0, 22.0)]),
        "C3": _mk_comp("C3", "18pF", 3360.0, 1780.0, [("1", -18.0, 0.0, "C6_XTAL_P_X", 22.0, 22.0), ("2", 18.0, 0.0, "GND", 22.0, 22.0)]),
        "C4": _mk_comp("C4", "18pF", 3360.0, 1835.0, [("1", -18.0, 0.0, "C6_XTAL_N", 22.0, 22.0), ("2", 18.0, 0.0, "GND", 22.0, 22.0)]),
        "X2": _mk_comp("X2", "40MHz", 3520.0, 1808.0, [
            ("1", -40.0, -28.0, "C6_XTAL_P_X", 32.0, 28.0), ("2", 40.0, -28.0, "GND", 32.0, 28.0),
            ("3", -40.0, 28.0, "C6_XTAL_N", 32.0, 28.0), ("4", 40.0, 28.0, "GND", 32.0, 28.0),
        ]),
        "ANT1": _mk_comp("ANT1", "2.4GHz_ANT", 3100.0, 2200.0, [("1", 0.0, -30.0, "C6_ANT", 28.0, 28.0), ("2", 60.0, -30.0, "GND", 28.0, 28.0)]),
        "CN3": _mk_comp("CN3", "FPC-15P", 1800.0, 700.0, [("1", -20.0, 0.0, "CSI_CLKN", 12.0, 32.0), ("2", 20.0, 0.0, "CSI_CLKP", 12.0, 32.0)]),
        "CN1": _mk_comp("CN1", "TYPE-C-16P", 2600.0, 1400.0, [("A6", 0.0, -15.0, "USB1_DP", 12.0, 32.0), ("A7", 0.0, 15.0, "USB1_DM", 12.0, 32.0)]),
    }
    pcb = ParsedPcb(
        "PCB1", "u_plan", (0.0, 0.0, 4200.0, 2800.0),
        [(0.0, 0.0), (4200.0, 0.0), (4200.0, 2800.0), (0.0, 2800.0)],
        [], {1: {}, 2: {}, 15: {}, 16: {}},
        {p.net for c in comps.values() for p in c.pads if p.net},
        comps, [], [], [], [], 0, [],
    )

    plan_dict = synthesize_carbon_board_plan(pcb)
    bp_file = tmp_path / "board-plan.json"
    bp_file.write_text(json.dumps(plan_dict), encoding="utf-8")
    plan = load_board_plan(bp_file)
    assert plan.fabrication.min_track_mil == 5.0
    assert plan.fabrication.copper_clearance_mil == 4.6
    rules_by_name = {r.name: r for r in plan.nets}
    assert "C6_ANT" in rules_by_name and rules_by_name["C6_ANT"].layers == (1,) and rules_by_name["C6_ANT"].min_width_mil >= 13.0
    assert "P4_XTAL_P" in rules_by_name and rules_by_name["P4_XTAL_P"].layers == (1,)
    assert "C6_XTAL_P_IC" in rules_by_name and "C6_XTAL_P_X" in rules_by_name
    assert "CSI_CLKP" in rules_by_name and "USB1_DP" in rules_by_name and "SDIO_CLK" in rules_by_name
    assert _centered_launch_conflicts(pcb, plan) == []

    # Pitch-adaptive & series-aware crystal pre-router must trace all 5 crystal nets on L1 locked=True
    xtracks = synthesize_an2867_crystal_tracks(pcb, width_mil=10.0, min_clearance_mil=6.0)
    xnets = {t.net for t in xtracks}
    assert {"P4_XTAL_P", "P4_XTAL_N", "C6_XTAL_P_IC", "C6_XTAL_P_X", "C6_XTAL_N"} <= xnets
    assert all(t.layer_id == 1 and t.locked for t in xtracks)
    assert all(t.width <= 6.5 for t in xtracks if t.net in {"P4_XTAL_P", "P4_XTAL_N"})

    # 45-deg sunburst fanout on 0.35 mm QFN-104 U1 separates signals and VDD_3V3 power stems with 0 collisions,
    # and 4-layer DSN exports free-direction outer layers + zero-keepout protected power stems.
    sun_sig, sun_pwr = _synthesize_ultra_fine_sunburst_escapes(
        pcb, pre_tracks=xtracks, primary_4l_pwr="VDD_3V3", board_plan=plan
    )
    assert len(sun_sig) >= 40 and len(sun_pwr) >= 8
    assert all(t.width >= 5.0 and t.locked for t in sun_sig)
    assert all(pp.net == "VDD_3V3" and len(segs) >= 1 for pp, segs, _tip, _nrm in sun_pwr)
    p0_pad, p0_segs, _, _ = sun_pwr[0]
    sun_dsn = tmp_path / "sunburst_4l.dsn"
    export_pcb_to_dsn(
        pcb,
        sun_dsn,
        skip_plane_nets_on_4layer=True,
        board_plan=plan,
        protected_tracks=xtracks + sun_sig,
        extra_stitch_anchors=[("__PWR_SUN_0", p0_pad.x, p0_pad.y, 0.0, [(p0_pad.x, p0_pad.y)])],
        initial_wiring_tracks=[
            TrackSpec("__PWR_SUN_0", sg.layer_id, sg.x1, sg.y1, sg.x2, sg.y2, sg.width, True) for sg in p0_segs
        ],
        locked_wiring_nets={"__PWR_SUN_0"},
    )
    sun_txt = sun_dsn.read_text(encoding="utf-8")
    assert "(direction horizontal)" not in sun_txt and "(direction vertical)" not in sun_txt
    assert "__PWR_SUN_0" in sun_txt and "(type protect)" in sun_txt
    assert "panchor_ps_0" not in sun_txt


def test_v360_a9_03_to_08_and_a7_04_05_production_signoff_mutations() -> None:
    """Single-mutation verification of MIPI_INTRA_SKEW, PATH_INCOMPLETE, RETURN_MISSING, RF_VIA, CLOCK_VIA, COPPER_CUTOUT, REFERENCE_VOID."""
    comps = {
        "U1": _mk_comp("U1", "ESP32-P4NRW32", 1000.0, 1000.0, [
            ("1", 80.0, 20.0, "P4_XTAL_P", 20.0, 20.0),
            ("2", 80.0, -20.0, "P4_XTAL_N", 20.0, 20.0),
            ("3", 80.0, 80.0, "CSI_CLKP", 20.0, 20.0),
            ("4", 80.0, 120.0, "CSI_CLKN", 20.0, 20.0),
            ("5", 80.0, 180.0, "SDIO_CLK_P4", 20.0, 20.0),
            ("6", -80.0, 0.0, "C6_ANT", 20.0, 20.0),
            ("7", 0.0, 0.0, "GND", 60.0, 60.0),
        ]),
        "X1": _mk_comp("X1", "40MHz", 1300.0, 1000.0, [
            ("1", -30.0, 20.0, "P4_XTAL_P", 24.0, 24.0), ("2", 30.0, 20.0, "GND", 24.0, 24.0),
            ("3", -30.0, -20.0, "P4_XTAL_N", 24.0, 24.0), ("4", 30.0, -20.0, "GND", 24.0, 24.0),
        ]),
        "C1": _mk_comp("C1", "18pF", 1180.0, 1020.0, [("1", -15.0, 0.0, "P4_XTAL_P", 18.0, 18.0), ("2", 15.0, 0.0, "GND", 18.0, 18.0)]),
        "C2": _mk_comp("C2", "18pF", 1180.0, 980.0, [("1", -15.0, 0.0, "P4_XTAL_N", 18.0, 18.0), ("2", 15.0, 0.0, "GND", 18.0, 18.0)]),
        "R23": _mk_comp("R23", "22R", 1250.0, 1180.0, [("1", -20.0, 0.0, "SDIO_CLK_P4", 18.0, 18.0), ("2", 20.0, 0.0, "SDIO_CLK", 18.0, 18.0)]),
        "U2": _mk_comp("U2", "ESP32-C6FH4", 1600.0, 1180.0, [("24", -40.0, 0.0, "SDIO_CLK", 20.0, 20.0), ("33", 0.0, 0.0, "GND", 60.0, 60.0)]),
        "ANT1": _mk_comp("ANT1", "ANT", 600.0, 1000.0, [("1", 20.0, 0.0, "C6_ANT", 24.0, 24.0), ("2", -20.0, 0.0, "GND", 24.0, 24.0)]),
    }
    tracks = [
        PcbTrack("t1", "P4_XTAL_P", 1, 1080.0, 1020.0, 1270.0, 1020.0, 6.0, locked=True),
        PcbTrack("t2", "P4_XTAL_N", 1, 1080.0, 980.0, 1270.0, 980.0, 6.0, locked=True),
        PcbTrack("t3", "CSI_CLKP", 1, 1080.0, 1080.0, 1580.0, 1080.0, 6.0),
        PcbTrack("t4", "CSI_CLKN", 1, 1080.0, 1120.0, 1580.0, 1120.0, 6.0),
        PcbTrack("t5", "SDIO_CLK_P4", 1, 1080.0, 1180.0, 1230.0, 1180.0, 6.0),
        PcbTrack("t6", "SDIO_CLK", 1, 1270.0, 1180.0, 1560.0, 1180.0, 6.0),
        PcbTrack("t7", "C6_ANT", 1, 920.0, 1000.0, 620.0, 1000.0, 13.3),
    ]
    vias = [
        PcbVia("v1", "GND", 1000.0, 1000.0, 12.1, 24.2),
        PcbVia("v2", "GND", 1600.0, 1180.0, 12.1, 24.2),
    ]
    pours = [
        PcbPour("pr1", "GND", 15, "L2_GND", (30.0, 30.0, 1970.0, 1970.0), [(30.0, 30.0), (1970.0, 30.0), (1970.0, 1970.0), (30.0, 1970.0)]),
    ]
    base_pcb = ParsedPcb(
        "PCB1", "u_s", (0.0, 0.0, 2000.0, 2000.0),
        [(0.0, 0.0), (2000.0, 0.0), (2000.0, 2000.0), (0.0, 2000.0)],
        [], {1: {}, 2: {}, 15: {}, 16: {}},
        {p.net for c in comps.values() for p in c.pads if p.net},
        comps, tracks, vias, [], pours, 0, [],
    )
    ok_rep = run_production_signoff(base_pcb)
    assert ok_rep["passed"] is True and ok_rep["summary"]["error_count"] == 0, ok_rep["findings"]
    sbp = compute_series_bus_paths(base_pcb)
    assert len(sbp) == 1 and sbp[0]["series_part"] == "R23" and sbp[0]["incomplete"] is False

    # A9-03: MIPI_INTRA_SKEW
    b_skew = copy.deepcopy(base_pcb)
    b_skew.tracks[2].x2 += 35.0
    r_skew = run_production_signoff(b_skew)
    assert r_skew["passed"] is False and any(f.get("code") == "MIPI_INTRA_SKEW" for f in r_skew["findings"])

    # A9-04: PATH_INCOMPLETE
    b_inc = copy.deepcopy(base_pcb)
    b_inc.tracks = [t for t in b_inc.tracks if t.net != "SDIO_CLK"]
    r_inc = run_production_signoff(b_inc)
    assert r_inc["passed"] is False and any(f.get("code") == "PATH_INCOMPLETE" for f in r_inc["findings"])

    # A9-05: RETURN_MISSING (HS via > 160 mil from nearest GND via)
    b_ret = copy.deepcopy(base_pcb)
    b_ret.vias.append(PcbVia("v_hs", "SDIO_CLK", 1300.0, 1400.0, 12.1, 24.2))
    r_ret = run_production_signoff(b_ret)
    assert any(f.get("code") == "RETURN_MISSING" for f in r_ret["findings"])

    # A9-07: RF_VIA
    b_rf = copy.deepcopy(base_pcb)
    b_rf.vias.append(PcbVia("v_rf", "C6_ANT", 760.0, 1000.0, 12.1, 24.2))
    r_rf = run_production_signoff(b_rf)
    assert r_rf["passed"] is False and any(f.get("code") == "RF_VIA" for f in r_rf["findings"])

    # A7-04: CLOCK_VIA
    b_ck = copy.deepcopy(base_pcb)
    b_ck.vias.append(PcbVia("v_ck", "P4_XTAL_P", 1150.0, 1020.0, 12.1, 24.2))
    r_ck = run_production_signoff(b_ck)
    assert r_ck["passed"] is False and any(f.get("code") == "CLOCK_VIA" for f in r_ck["findings"])

    # A9-08: COPPER_CUTOUT
    b_cut = copy.deepcopy(base_pcb)
    b_cut.cutouts = [(1300.0, 1060.0, 1360.0, 1100.0)]
    r_cut = run_production_signoff(b_cut)
    assert r_cut["passed"] is False and any(f.get("code") == "COPPER_CUTOUT" for f in r_cut["findings"])

    # A7-05: REFERENCE_VOID (L15 plane keepout crossing under L1 CSI_CLKP)
    b_rv = copy.deepcopy(base_pcb)
    b_rv.regions = [
        PcbRegion("r_l15", 15, ["COPPER", "PLANE"], (1260.0, 1050.0, 1340.0, 1110.0),
                  [(1260.0, 1050.0), (1340.0, 1050.0), (1340.0, 1110.0), (1260.0, 1110.0)], "SPLIT_L15")
    ]
    r_rv = run_production_signoff(b_rv)
    assert r_rv["passed"] is False and any(f.get("code") == "REFERENCE_VOID" for f in r_rv["findings"])


def test_v360_a9_06_import_ses_locked_route_guard_and_micro_snap(tmp_path: Path) -> None:
    """A9-06: parse_ses_routes snaps <= 0.05 mil micro-gaps; import_ses_to_project rejects altered locked routes."""
    ses_micro = tmp_path / "micro.ses"
    ses_micro.write_text(
        '(session "micro"\n'
        '  (routes\n'
        '    (resolution mil 1000)\n'
        '    (network_out\n'
        '      (net "SD1_CLK"\n'
        '        (wire (path TopLayer 5000 100000 200000 300000 200000))\n'
        '        (wire (path TopLayer 5000 300020 200010 500000 200010))\n'
        '      )\n'
        '    )\n'
        '  )\n'
        ')\n',
        encoding="utf-8",
    )
    parsed = parse_ses_routes(ses_micro)
    assert len(parsed["tracks"]) == 2
    assert (parsed["tracks"][0].x2, parsed["tracks"][0].y2) == (parsed["tracks"][1].x1, parsed["tracks"][1].y1)

    # Create minimal .eprj3 with a locked crystal track
    proj_dir = tmp_path / "locked_proj"
    proj_dir.mkdir()
    epcb = proj_dir / "PCB1.epcb2"
    pcb_lines = [
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "PCB", "uuid": "pcb_lk_1", "client": "test"}) + "|",
        json.dumps({"type": "META", "id": "META", "ticket": 1}) + "||" + json.dumps({"title": "PCB1"}) + "|",
        json.dumps({"type": "LAYER", "id": "LAYER", "ticket": 1}) + "||" + json.dumps({
            "layers": {"1": {"name": "TopLayer"}, "2": {"name": "BottomLayer"}, "15": {"name": "Inner1"}, "16": {"name": "Inner2"}},
        }) + "|",
        json.dumps({"type": "POLY", "id": "out1", "ticket": 1}) + "||" + json.dumps({
            "layerId": 11, "path": ["L", 0, 0, 1000, 0, 1000, 1000, 0, 1000, 0, 0],
        }) + "|",
    ]
    epcb.write_text("\n".join(pcb_lines) + "\n", encoding="utf-8")
    write_pcb_patch(
        proj_dir,
        PcbPatch(tracks=[TrackSpec("P4_XTAL_P", 1, 100.0, 100.0, 200.0, 100.0, 6.0, locked=True)]),
        target_pcb_uuid="pcb_lk_1",
    )

    # Mutated SES altering locked P4_XTAL_P -> must reject with LOCKED_ROUTE_CHANGED
    ses_bad = tmp_path / "bad.ses"
    ses_bad.write_text(
        '(session "bad"\n'
        '  (routes (resolution mil 1000)\n'
        '    (network_out (net "P4_XTAL_P" (wire (path TopLayer 6000 100000 100000 250000 150000))))\n'
        '  )\n'
        ')\n',
        encoding="utf-8",
    )
    res_bad = import_ses_to_project(proj_dir, ses_bad)
    assert res_bad["ok"] is False and res_bad["code"] == "LOCKED_ROUTE_CHANGED"
    assert "P4_XTAL_P" in res_bad["altered_locked_nets"]

    # Clean SES leaving locked P4_XTAL_P untouched and adding unlocked SIG1 -> must pass
    ses_ok = tmp_path / "ok.ses"
    ses_ok.write_text(
        '(session "ok"\n'
        '  (routes (resolution mil 1000)\n'
        '    (network_out\n'
        '      (net "P4_XTAL_P" (wire (path TopLayer 6000 100000 100000 200000 100000)))\n'
        '      (net "SIG1" (wire (path TopLayer 6000 300000 300000 400000 300000)))\n'
        '    )\n'
        '  )\n'
        ')\n',
        encoding="utf-8",
    )
    res_ok = import_ses_to_project(proj_dir, ses_ok)
    assert res_ok["ok"] is True and res_ok["locked_tracks_preserved"] == 1


def test_v360_a9_02_route_requires_board_plan_on_datasheet_profile(tmp_path: Path, monkeypatch) -> None:
    """A9-02: run_pcb_route_file refuses datasheet-profile projects when board_plan is omitted."""
    import agent_eda_flow.quality_gate as qg

    proj = tmp_path / "ds_proj"
    proj.mkdir()
    monkeypatch.setattr(qg, "audit_project_quality", lambda _p: {"ok": True, "profile": "datasheet-mcu"})
    monkeypatch.setattr(qg, "audit_project_electrical_rules", lambda _p: {"ok": True})
    res = run_pcb_route_file(proj, board_plan=None)
    assert res["ok"] is False
    assert res["code"] == "PLAN_REQUIRED"
    assert res["stage"] == "board-plan"
