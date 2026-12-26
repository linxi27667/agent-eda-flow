"""v6.6 Stage 1 regression tests: footprint inheritance, Gerber G4 arc quantization,
unified routing return contracts, schematic rail-comb/flag-collision closure, and audit boundaries.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from agent_eda_flow import (
    audit,
    carbon_decomposer,
    copper_geometry,
    eprj3_parser,
    gerber_ir,
    hs_router,
    pcb_router,
    river_router,
    sch_topology_layout,
)
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad


# ---------------------------------------------------------------------------
# 1. eprj3_parser: DEVICE.META.attributes.Footprint inheritance + NET case canon
# ---------------------------------------------------------------------------
def test_eprj3_parser_inherits_device_footprint_and_canonicalizes_net_case(tmp_path: Path) -> None:
    fp_uuid = "fp_inherited_001"
    dev_uuid = "dev_inherited_001"
    epcb = "\n".join([
        json.dumps({"type": "DOCHEAD", "ticket": 1}) + "||" + json.dumps({"docType": "FOOTPRINT", "uuid": fp_uuid, "client": "test"}) + "|",
        json.dumps({"type": "META", "ticket": 2}) + "||" + json.dumps({"title": "FPC-2P-INHERITED"}) + "|",
        json.dumps({"type": "PAD", "ticket": 3, "id": "e1"}) + "||" + json.dumps({
            "layerId": 1, "num": "1", "centerX": 0, "centerY": 0,
            "defaultPad": {"padType": "RECT", "width": 20, "height": 40},
        }) + "|",
        json.dumps({"type": "PAD", "ticket": 4, "id": "e2"}) + "||" + json.dumps({
            "layerId": 1, "num": "2", "centerX": 40, "centerY": 0,
            "defaultPad": {"padType": "RECT", "width": 20, "height": 40},
        }) + "|",
        json.dumps({"type": "DOCHEAD", "ticket": 5}) + "||" + json.dumps({"docType": "DEVICE", "uuid": dev_uuid, "client": "test"}) + "|",
        json.dumps({"type": "META", "ticket": 6}) + "||" + json.dumps({
            "title": "FPC_CONN", "attributes": {"Footprint": fp_uuid, "Manufacturer Part": "FPC-2P"}
        }) + "|",
        json.dumps({"type": "DOCHEAD", "ticket": 7}) + "||" + json.dumps({"docType": "PCB", "uuid": "pcb_1", "client": "test"}) + "|",
        json.dumps({"type": "META", "ticket": 8}) + "||" + json.dumps({"title": "PCB1"}) + "|",
        json.dumps({"type": "NET", "ticket": 9, "id": '["NET","VCC_3V3_MIPI1"]'}) + "||" + json.dumps({}) + "|",
        json.dumps({"type": "NET", "ticket": 10, "id": '["NET","SIG_A"]'}) + "||" + json.dumps({}) + "|",
        json.dumps({"type": "COMPONENT", "ticket": 11, "id": "c1"}) + "||" + json.dumps({"x": 100, "y": 100, "angle": 0, "layerId": 1}) + "|",
        json.dumps({"type": "ATTR", "ticket": 12, "id": "a1"}) + "||" + json.dumps({"parentId": "c1", "key": "Designator", "value": "FPC7"}) + "|",
        # Notice: NO instance-level Footprint attribute — must inherit from DEVICE.META.attributes.Footprint!
        json.dumps({"type": "ATTR", "ticket": 13, "id": "a2"}) + "||" + json.dumps({"parentId": "c1", "key": "Device", "value": dev_uuid}) + "|",
        # Mixed-case PAD_NET must normalize to unique declared NET casing `VCC_3V3_MIPI1`
        json.dumps({"type": "PAD_NET", "ticket": 14, "id": '["PAD_NET","c1","1","e1"]'}) + "||" + json.dumps({"padNet": "VCC_3V3_mipi1"}) + "|",
        json.dumps({"type": "PAD_NET", "ticket": 15, "id": '["PAD_NET","c1","2","e2"]'}) + "||" + json.dumps({"padNet": "SIG_A"}) + "|",
        # Negative control: component with unknown device and no footprint has 0 pads safely
        json.dumps({"type": "COMPONENT", "ticket": 16, "id": "c2"}) + "||" + json.dumps({"x": 300, "y": 100, "angle": 0, "layerId": 1}) + "|",
        json.dumps({"type": "ATTR", "ticket": 17, "id": "a3"}) + "||" + json.dumps({"parentId": "c2", "key": "Designator", "value": "M1"}) + "|",
    ])
    pcb_file = tmp_path / "test.epcb2"
    pcb_file.write_text(epcb, encoding="utf-8")
    docs = eprj3_parser.load_project_docs(pcb_file)
    pcb = eprj3_parser.parse_pcb_from_docs(docs)

    assert "FPC7" in pcb.components
    fpc7 = pcb.components["FPC7"]
    assert len(fpc7.pads) == 2
    assert fpc7.footprint_name == "FPC-2P-INHERITED"
    pad_nets = {p.num: p.net for p in fpc7.pads}
    assert pad_nets == {"1": "VCC_3V3_MIPI1", "2": "SIG_A"}
    assert "M1" in pcb.components
    assert len(pcb.components["M1"].pads) == 0


# ---------------------------------------------------------------------------
# 2. gerber_ir: EasyEDA V4.1.128 G4/G5 rotated circular arc quantization (2.06q)
# ---------------------------------------------------------------------------
def test_gerber_ir_accepts_rs274x_grid_quantized_arc_and_rejects_broken_arc() -> None:
    # Anonymized minimal reproduction of EasyEDA Pro V4.1.128 %FSLAX45Y45*% rotated quarter-arcs
    # where independent rounding of start, end, and (I, J) yields mismatch = 20.57 nm (2.057 * quantum).
    valid_g4 = "\n".join([
        "%FSLAX45Y45*%",
        "%MOMM*%",
        "%ADD10C,0.0762*%",
        "G75*",
        "%LPD*%",
        "G36*",
        "G01X8000000Y2000000D02*",
        "G01X9500000Y2000000D01*",
        "G01X9500000Y3000000D01*",
        "G01X8000000Y3000000D01*",
        "G01X8000000Y2000000D01*",
        "G37*",
        "%LPC*%",
        "G36*",
        "G01X8946418Y2506673D02*",
        "G03X8887033Y2487044I-26624J-19099D01*",
        "G03X8849406Y2437081I-11003J-30864D01*",
        "G03X8908792Y2456711I26624J19099D01*",
        "G03X8946418Y2506673I11003J30864D01*",
        "G37*",
        "M02*",
    ])
    layer = gerber_ir.parse_rs274x_gerber(valid_g4, 18, "Gerber_InnerLayer4.G4")
    assert layer.gaps == set()
    assert layer.errors == set()
    assert layer.arc_error_nm >= 271
    imgs = copper_geometry.prepare({18: layer}, [], sag=250)
    assert 18 in imgs
    assert len(imgs[18].shapes) == 2

    # Negative control: genuinely broken arc (mismatch = 5000 nm >> 3 * quantum) MUST still fail closed!
    broken_arc = valid_g4.replace(
        "G03X8946418Y2506673I11003J30864D01*",
        "G03X8946418Y2506673I11503J30864D01*",
    )
    bad_layer = gerber_ir.parse_rs274x_gerber(broken_arc, 18, "Broken.G4")
    assert "FAB_INVALID_ARC" in bad_layer.errors


# ---------------------------------------------------------------------------
# 3. Unified routing & planning return-field contracts
# ---------------------------------------------------------------------------
def _make_mini_board() -> ParsedPcb:
    c1 = PcbComponent(
        comp_id="c1", designator="U1", layer_id=1, x=200.0, y=300.0, angle=0.0,
        footprint_name="TEST", mpn="TEST", lcsc="", value="TEST", add_into_bom=True,
        pads=[
            PcbPad("1", "e1", "DP_P", 1, 200.0, 290.0, 12.0, 12.0),
            PcbPad("2", "e2", "DP_N", 1, 200.0, 310.0, 12.0, 12.0),
            PcbPad("3", "e3", "SIG_0", 1, 200.0, 350.0, 12.0, 12.0),
        ],
        bbox=(180.0, 270.0, 220.0, 370.0),
    )
    c2 = PcbComponent(
        comp_id="c2", designator="U2", layer_id=1, x=600.0, y=300.0, angle=0.0,
        footprint_name="TEST", mpn="TEST", lcsc="", value="TEST", add_into_bom=True,
        pads=[
            PcbPad("1", "e4", "DP_P", 1, 600.0, 290.0, 12.0, 12.0),
            PcbPad("2", "e5", "DP_N", 1, 600.0, 310.0, 12.0, 12.0),
            PcbPad("3", "e6", "SIG_0", 1, 600.0, 350.0, 12.0, 12.0),
        ],
        bbox=(580.0, 270.0, 620.0, 370.0),
    )
    return ParsedPcb(
        uuid="pcb_contract_test",
        title="ContractBoard",
        layers={1: {"layerId": 1, "use": True}, 2: {"layerId": 2, "use": True}},
        nets={"DP_P", "DP_N", "SIG_0"},
        board_outline=[(0.0, 0.0), (800.0, 0.0), (800.0, 600.0), (0.0, 600.0), (0.0, 0.0)],
        board_bbox=(0.0, 0.0, 800.0, 600.0),
        cutouts=[],
        components={"U1": c1, "U2": c2},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_unified_routing_and_planning_return_contracts() -> None:
    pcb = _make_mini_board()

    # 1) route_coupled_diff_pairs contract
    dp_res = hs_router.route_coupled_diff_pairs(
        pcb,
        [hs_router.DiffPairSpec(pos_net="DP_P", neg_net="DP_N", width_mil=5.0, gap_mil=5.0, layers=(1, 2))],
        fab_clearance_mil=5.0,
        fab_min_track_mil=5.0,
    )
    for k in ("ok", "tracks", "vias", "routed_nets", "routed_count", "routed_pairs", "total_pairs", "unrouted_pairs", "pairs"):
        assert k in dp_res, f"Missing contract key {k} in route_coupled_diff_pairs"
    assert dp_res["total_pairs"] == 1
    assert dp_res["routed_pairs"] == 1
    assert dp_res["routed_count"] == 2
    assert dp_res["ok"] is True

    # 2) route_pcb_builtin contract
    rt_res = pcb_router.route_pcb_builtin(pcb, grid_mil=15.0, max_passes=2, rescue_seconds=3.0, run_diff_tuning=False)
    for k in (
        "ok", "connections_total", "connections_routed", "routed_count", "unrouted_count",
        "routed_nets", "routed_nets_count", "unrouted_nets", "unrouted_nets_count",
        "unrouted", "tracks", "vias",
    ):
        assert k in rt_res, f"Missing contract key {k} in route_pcb_builtin"
    assert rt_res["routed_count"] == rt_res["connections_routed"]
    assert rt_res["unrouted_count"] == len(rt_res["unrouted"])
    assert rt_res["routed_nets_count"] == len(rt_res["routed_nets"])
    assert rt_res["unrouted_nets_count"] == len(rt_res["unrouted_nets"])

    # 3) plan_multilayer_bus_corridors & route_master_bus_rivers contract
    plan_res = river_router.plan_multilayer_bus_corridors(
        pcb,
        [river_router.MasterBusRiverSpec(name="MINI_BUS", nets=("DP_P", "DP_N", "SIG_0"), layer_id=1)],
    )
    for k in ("ok", "groups_total", "groups_passed", "groups_failed", "insufficient_capacity_groups", "plans", "conflicts", "reserved_corridors"):
        assert k in plan_res, f"Missing contract key {k} in plan_multilayer_bus_corridors"
    assert plan_res["groups_total"] == plan_res["groups_passed"] + plan_res["groups_failed"]

    riv_res = river_router.route_master_bus_rivers(pcb, explicit_rivers=[], auto_discover=False)
    for k in ("ok", "tracks", "vias", "routed_nets", "routed_count", "groups_total", "groups_complete", "groups_failed", "rivers", "validation_errors"):
        assert k in riv_res, f"Missing contract key {k} in route_master_bus_rivers"
    assert riv_res["routed_count"] == len(riv_res["routed_nets"])


# ---------------------------------------------------------------------------
# 4. Schematic Phase A2 compact multi-rail vertical comb (eliminates P14 comb)
#    + multi-row decoupling bank flag spacing
# ---------------------------------------------------------------------------
def test_multi_rail_power_unit_comb_stays_tight_without_long_comb() -> None:
    # Simulate a 315-ball LPDDR5-style power unit with 3 stacked positive rails (12 pins each = 36 pins on right edge)
    pins = []
    y = 100.0
    for rail in ("VDD2H_DDR_S3", "VDDQ_DDR_CKE_S3", "VCC_1V8_S3"):
        for k in range(12):
            pins.append({"num": f"{rail}_{k}", "net": rail, "sheetAt": [300.0, y], "rotation": 180})
            y += 10.0
    geom_parts = [{
        "ref": "U_MEM_PWR",
        "sheet": 1,
        "place": [200.0, 280.0, 0],
        "bbox": {"x1": -80.0, "y1": -200.0, "x2": 80.0, "y2": 200.0},
        "pins": pins,
    }]
    powers = {"VDD2H_DDR_S3": "up", "VDDQ_DDR_CKE_S3": "up", "VCC_1V8_S3": "up"}
    wires, flags, _ports, _frames, _meta = sch_topology_layout.route_datasheet_schematic_wires(
        geom_parts,
        [{"title": "DDR_PWR", "sheet": 1, "parts": ["U_MEM_PWR"]}],
        powers,
        is_power_up_fn=lambda n: n in powers,
        is_gnd_down_fn=lambda n: n == "GND",
    )
    assert {f["net"] for f in flags} == set(powers)
    # Power flags must have ample 2D separation >= 55 mil (no G_SCH9 crowding)
    pts = [f["at"] for f in flags]
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            assert math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]) >= 55.0, flags
    # Count long horizontal wires (> 100 mil): must be at most 3 single tap wires, NEVER 24+ pin comb wires!
    long_h_wires = []
    for w in wires:
        pts_w = w.get("points") or []
        for a, b in zip(pts_w, pts_w[1:], strict=False):
            if abs(a[1] - b[1]) < 0.1 and abs(b[0] - a[0]) > 100.0:
                long_h_wires.append((w["net"], a, b))
    assert len(long_h_wires) <= 3, f"Expected <= 3 tap wires, got {len(long_h_wires)} long comb wires!"


def test_decoupling_bank_two_rows_flag_spacing_exceeds_g_sch9() -> None:
    parts = {}
    for i in range(1, 11):
        rail = "VDD_RAIL_A" if i <= 6 else "VDD_RAIL_B"
        parts[f"C{i}"] = {"ref_prefix": "C", "pins": {"1": rail, "2": "GND"}}
    res = carbon_decomposer._detect_decoupling_bank(parts)
    assert res is not None
    placed, topo = res
    row0_y = placed["C1"][1]
    row1_y = placed["C7"][1]
    # Vertical row spacing >= 145 mil guarantees Row-0 GND flag and Row-1 VDD flag stay >= 30 mil apart!
    assert abs(row0_y - row1_y) >= 145.0


# ---------------------------------------------------------------------------
# 5. audit.py commercial prefixes & clean-room GAP-02 boundary
# ---------------------------------------------------------------------------
def test_audit_accepts_commercial_prefixes_and_gap02_while_staying_strict() -> None:
    for ok_des in ("FPC1", "RJ2", "USB6", "CARD1", "AUDIO1", "MIC1", "DC1", "M4", "HDMI1"):
        assert audit.VALID_PREFIX_RE.match(ok_des) is not None
    for bad_des in ("ZZ1", "FOO9", "U?", "123", ""):
        assert audit.VALID_PREFIX_RE.match(bad_des) is None

    enet = {
        "components": {
            "c1": {
                "props": {"Designator": "FPC1", "Manufacturer Part": "FPC-10P", "Supplier Part": "C123456", "FootprintName": "FPC", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"net": "SIG_X", "name": "1"}, "2": {"net": "GND", "name": "2"}},
            },
            "c2": {
                "props": {"Designator": "U143", "Manufacturer Part": "UNSPECIFIED_IN_CLEAN_INPUT", "Supplier Part": "UNSPECIFIED_IN_CLEAN_INPUT", "FootprintName": "BGA315", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"net": "SIG_X", "name": "1"}, "2": {"net": "GND", "name": "2"}},
            },
            "c3": {
                "props": {"Designator": "H2", "Manufacturer Part": "HDR-2P", "Supplier Part": "", "FootprintName": "HDR", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"net": "SIG_X", "name": "1"}, "2": {"net": "GND", "name": "2"}},
            },
        }
    }
    # Without allow_missing_lcsc_refs, H2 with empty LCSC MUST still be an error!
    r_strict = audit.audit_enet_data(enet)
    assert any(e["gate"] == "G3_MISSING_LCSC" and e["item"] == "H2" for e in r_strict["errors"])
    assert not any(e["gate"] == "G3_MISSING_LCSC" and e["item"] == "U143" for e in r_strict["errors"])
    # With explicit allow_missing_lcsc_refs={"H2"}, passes cleanly with warning recorded!
    r_allow = audit.audit_enet_data(enet, allow_missing_lcsc_refs={"H2"})
    assert r_allow["passed"] is True
    assert any(w["gate"] == "G3_UNSPECIFIED_LCSC_GAP" and w["item"] == "H2" for w in r_allow["warnings"])
