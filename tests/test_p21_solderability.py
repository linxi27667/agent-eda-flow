"""Unit tests for Wave 7.6.1 P21 solderability, cross-side TH/SMD, and strict cavity exemptions."""

from __future__ import annotations

from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
from agent_eda_flow.pcb_audit import audit_placement_dfm_p21


def _make_pcb(comps: dict[str, PcbComponent]) -> ParsedPcb:
    return ParsedPcb(
        title="TestPcb",
        uuid="test-uuid",
        board_bbox=(0.0, 0.0, 2000.0, 1500.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)],
        cutouts=[],
        layers={},
        nets=[],
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def _rect_pad(
    owner: str,
    num: str,
    net: str,
    cx: float,
    cy: float,
    w: float,
    h: float,
    layer_id: int = 1,
) -> PcbPad:
    return PcbPad(
        num=num,
        elem_id=f"{owner}_{num}",
        net=net,
        layer_id=layer_id,
        x=cx,
        y=cy,
        width=w,
        height=h,
        hole_d=35.0 if layer_id == 12 else 0.0,
        hole_w=0.0,
        hole_h=0.0,
        hole_type="ROUND" if layer_id == 12 else "",
        hole_rel_angle=0.0,
        pad_offset_x=0.0,
        pad_offset_y=0.0,
        plated=True,
        pad_local_w=w,
        pad_local_h=h,
        pad_shape="RECT",
        pad_angle=0.0,
    )


def _comp(
    ref: str,
    fp: str,
    x: float,
    y: float,
    layer_id: int,
    pads: list[PcbPad],
    body_local: tuple[float, float, float, float],
) -> PcbComponent:
    pb = (
        min(p.x - p.width / 2 for p in pads),
        min(p.y - p.height / 2 for p in pads),
        max(p.x + p.width / 2 for p in pads),
        max(p.y + p.height / 2 for p in pads),
    )
    bb = (x + body_local[0], y + body_local[1], x + body_local[2], y + body_local[3])
    return PcbComponent(
        comp_id=ref,
        designator=ref,
        layer_id=layer_id,
        x=x,
        y=y,
        angle=0.0,
        footprint_name=fp,
        mpn="",
        lcsc="",
        value="",
        add_into_bom=True,
        pads=pads,
        bbox=bb,
        pad_bbox=pb,
        body_bbox=bb,
        silk_bbox=bb,
        pad_bbox_local=(pb[0] - x, pb[1] - y, pb[2] - x, pb[3] - y),
        body_bbox_local=body_local,
        silk_bbox_local=body_local,
        body_source="L48",
        silk_source="L3_L4",
    )


def test_same_side_diff_net_pad_overlap_is_hard_error() -> None:
    r1 = _comp("R1", "R0402", 500, 500, 1, [_rect_pad("R1", "1", "NET_A", 485, 500, 22, 24), _rect_pad("R1", "2", "GND", 515, 500, 22, 24)], (-20, -12, 20, 12))
    r2 = _comp("R2", "R0402", 535, 500, 1, [_rect_pad("R2", "1", "NET_B", 520, 500, 22, 24), _rect_pad("R2", "2", "GND", 550, 500, 22, 24)], (-20, -12, 20, 12))
    res = audit_placement_dfm_p21(_make_pcb({"R1": r1, "R2": r2}))
    sc = res["summary"]["solderability_pad_clearance"]
    assert sc["error_count"] >= 1
    assert any(e["kind"] == "pad_overlap" for e in sc["errors"])
    assert res["summary"]["error_count"] >= 1


def test_cross_side_th_vs_opposite_smd_conflict_is_hard_error() -> None:
    j1 = _comp("J1", "USB-C_SMD-TYPE-C-31-M-12_1", 200, 500, 1, [_rect_pad("J1", "14", "GND", 200, 500, 40, 40, layer_id=12)], (-100, -100, 100, 100))
    u6 = _comp("U6", "SOIC-8", 230.86, 500, 2, [_rect_pad("U6", "1", "GND", 230.86, 500, 20, 20, layer_id=2)], (-40, -40, 40, 40))
    res = audit_placement_dfm_p21(_make_pcb({"J1": j1, "U6": u6}))
    sc = res["summary"]["solderability_pad_clearance"]
    assert sc["error_count"] >= 1
    assert any(e["kind"] == "th_opposite_smd_conflict" and e["pads"] == ["J1.14", "U6.1"] for e in sc["errors"])


def test_diff_net_solder_bridge_under_3_5_mil_is_hard_error() -> None:
    r1 = _comp("R1", "R0402", 500, 500, 1, [_rect_pad("R1", "1", "SIG_A", 500, 500, 20, 20)], (-10, -10, 10, 10))
    r2 = _comp("R2", "R0402", 522.5, 500, 1, [_rect_pad("R2", "1", "SIG_B", 522.5, 500, 20, 20)], (-10, -10, 10, 10))
    res = audit_placement_dfm_p21(_make_pcb({"R1": r1, "R2": r2}))
    sc = res["summary"]["solderability_pad_clearance"]
    assert any(e["kind"] == "solder_bridge_risk" for e in sc["errors"])


def test_exterior_neighbor_triggers_tall_connector_solder_shadow() -> None:
    j12 = _comp("J12", "RJ45-TH_HR911105A", 350, 600, 1, [_rect_pad("J12", "1", "GND", 200, 600, 30, 30, layer_id=12)], (-250, -200, 250, 200))
    c76 = _comp("C76", "C0402", 613.5, 600, 1, [_rect_pad("C76", "1", "VDD", 613.5, 600, 20, 20, layer_id=1)], (-10, -10, 10, 10))
    res = audit_placement_dfm_p21(_make_pcb({"J12": j12, "C76": c76}))
    sh = res["summary"]["tall_connector_solder_shadow"]
    assert sh["count"] == 1
    assert sh["items"][0]["connector_ref"] == "J12"
    assert sh["items"][0]["neighbor_ref"] == "C76"
    assert res["summary"]["error_count"] == 0

    # Exterior C77 far enough away (>= 8.0 mil) emits no solder-shadow warning
    c77 = _comp("C77", "C0402", 630.0, 600, 1, [_rect_pad("C77", "1", "VDD", 630.0, 600, 20, 20, layer_id=1)], (-10, -10, 10, 10))
    res2 = audit_placement_dfm_p21(_make_pcb({"J12": j12, "C77": c77}))
    assert res2["summary"]["tall_connector_solder_shadow"]["count"] == 0


def test_interior_passive_inside_hollow_cavity_stays_exempt() -> None:
    tf = _comp("J1", "TF-PUSH_SMD", 500, 500, 1, [_rect_pad("J1", "1", "GND", 300, 500, 20, 20, layer_id=1)], (-250, -200, 250, 200))
    r1 = _comp("R1", "R0402", 520, 520, 1, [_rect_pad("R1", "1", "SD_D0", 520, 520, 20, 20, layer_id=1)], (-10, -10, 10, 10))
    res = audit_placement_dfm_p21(_make_pcb({"J1": tf, "R1": r1}))
    assert res["summary"]["hollow_cavity_exempt_pairs"] == 1
    assert res["summary"]["body_collisions"]["count"] == 0
    assert res["summary"]["body_over_pad"]["count"] == 0
    assert res["summary"]["tall_connector_solder_shadow"]["count"] == 0


def test_candis_rf_y_switch_shared_pad_does_not_error() -> None:
    r1 = _comp("R1", "R0201", 500, 500, 1, [_rect_pad("R1", "1", "ANT1", 490, 500, 10, 10), _rect_pad("R1", "2", "RF_COM", 510, 500, 10, 10)], (-15, -6, 15, 6))
    r2 = _comp("R2", "R0201", 520, 500, 1, [_rect_pad("R2", "1", "IPEX", 530, 500, 10, 10), _rect_pad("R2", "2", "RF_COM", 510, 500, 10, 10)], (-15, -6, 15, 6))
    res = audit_placement_dfm_p21(_make_pcb({"R1": r1, "R2": r2}))
    sc = res["summary"]["solderability_pad_clearance"]
    assert sc["error_count"] == 0
    assert sc["warning_count"] == 0
