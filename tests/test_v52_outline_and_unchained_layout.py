"""v5.2 Track A verification tests: freeform commercial board outlines, cutouts,
footprint Slot Region parsing, flush edge-connector overhang, unchained high-density
commercial placement (nearest-pin passive satellites, inline ESD midpoint, multi-inductor
PMIC banks, dual-side BGA belly + VIPPO avoidance, twin-crystal auto-stagger + 4-angle
rotation, compact auto-sizing, surgical keepouts), and O(N) spatial-grid speed.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import pytest

from agent_eda_flow.board_plan import (
    OUTLINE_PRESETS,
    load_board_plan,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    load_project_docs,
    parse_container_text,
    parse_pcb_from_docs,
    point_in_polygon,
)
from agent_eda_flow.pcb_macros import (
    estimate_compact_board_size_mil,
    score_pcb_layout,
)
from agent_eda_flow.pcb_placer import (
    auto_place_pcb,
    run_pcb_place_file,
    synthesize_emc_keepouts_and_slots,
)
from agent_eda_flow.pcb_writer import (
    CutoutSlotSpec,
    PcbPatch,
    apply_pcb_patch_dict,
    write_pcb_patch,
)

MM_TO_MIL = 1.0 / 0.0254


def _rec(rtype: str, rid: str, body: dict) -> str:
    return json.dumps({"type": rtype, "id": rid, "ticket": 1}) + "||" + json.dumps(body) + "|"


def _write_minimal_pcb_epcb2(
    path: Path,
    *,
    width_mil: float = 3000.0,
    height_mil: float = 2000.0,
    extra_records: list[str] | None = None,
    extra_docs: list[str] | None = None,
    layer_ids: tuple[int, ...] = (1, 2, 15, 16),
) -> Path:
    layer_names = {1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2", 17: "Inner3", 18: "Inner4"}
    lines: list[str] = []
    if extra_docs:
        lines.extend(extra_docs)
    lines.extend(
        [
            _rec("DOCHEAD", "", {"docType": "PCB", "uuid": "pcb_v52"}),
            _rec("META", "meta1", {"title": "PCB1"}),
            *(
                _rec("LAYER", f"lay_{lid}", {"layerId": lid, "name": layer_names.get(lid, f"L{lid}"), "use": True})
                for lid in layer_ids
            ),
            _rec(
                "POLY",
                "out_orig",
                {
                    "layerId": 11,
                    "polyType": "BOARD_OUTLINE",
                    "path": [0, 0, "L", width_mil, 0, width_mil, height_mil, 0, height_mil, 0, 0],
                },
            ),
        ]
    )
    if extra_records:
        lines.extend(extra_records)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _mk_pcb(
    *,
    uuid: str,
    title: str = "PCB1",
    board_outline: list[tuple[float, float]],
    board_bbox: tuple[float, float, float, float],
    layers: dict[int, dict | str],
    components: dict[str, PcbComponent],
    cutouts: list[tuple[float, float, float, float]] | None = None,
    footprint_holes: list[tuple[float, float, float, float]] | None = None,
) -> ParsedPcb:
    norm_layers = {k: (v if isinstance(v, dict) else {"layerId": k, "name": v, "use": True}) for k, v in layers.items()}
    nets = sorted({p.net for c in components.values() for p in c.pads if p.net})
    return ParsedPcb(
        title=title,
        uuid=uuid,
        board_bbox=board_bbox,
        board_outline=list(board_outline),
        cutouts=list(cutouts or []),
        layers=norm_layers,
        nets=nets,
        components=dict(components),
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
        footprint_holes=list(footprint_holes or []),
    )


def _base_fab() -> dict:
    return {
        "min_track_mil": 4.0,
        "copper_clearance_mil": 4.0,
        "edge_clearance_mil": 12.0,
        "min_drill_mil": 8.0,
        "min_hole_gap_mil": 10.0,
        "min_annular_ring_mil": 3.0,
    }


def _mk_comp(
    des: str,
    mpn: str,
    x: float,
    y: float,
    pads_spec: list[tuple[str, float, float, str, float, float, float]],
    *,
    footprint_name: str = "",
    value: str = "",
    layer_id: int = 1,
    angle: float = 0.0,
    half_box: tuple[float, float] = (30.0, 30.0),
) -> PcbComponent:
    pads = [
        PcbPad(pn, f"{des}_{pn}", net, 12 if hd > 0.1 else layer_id, x + dx, y + dy, pw, ph, hole_d=hd)
        for pn, dx, dy, net, pw, ph, hd in pads_spec
    ]
    if pads:
        xs = [p.x - p.width / 2.0 for p in pads] + [p.x + p.width / 2.0 for p in pads]
        ys = [p.y - p.height / 2.0 for p in pads] + [p.y + p.height / 2.0 for p in pads]
        bbox = (min(xs), min(ys), max(xs), max(ys))
    else:
        bbox = (x - half_box[0], y - half_box[1], x + half_box[0], y + half_box[1])
    return PcbComponent(
        comp_id=f"c_{des}",
        designator=des,
        layer_id=layer_id,
        x=x,
        y=y,
        angle=angle,
        footprint_name=footprint_name or mpn,
        mpn=mpn,
        lcsc="",
        value=value or mpn,
        add_into_bom=True,
        pads=pads,
        bbox=bbox,
    )


def _mk_2pin(
    des: str,
    net1: str,
    net2: str,
    x: float,
    y: float,
    *,
    mpn: str = "0402",
    footprint_name: str = "C0402",
    value: str = "100nF",
    span: float = 36.0,
    pw: float = 20.0,
    ph: float = 22.0,
    layer_id: int = 1,
) -> PcbComponent:
    return _mk_comp(
        des,
        mpn,
        x,
        y,
        [
            ("1", -span / 2.0, 0.0, net1, pw, ph, 0.0),
            ("2", span / 2.0, 0.0, net2, pw, ph, 0.0),
        ],
        footprint_name=footprint_name,
        value=value,
        layer_id=layer_id,
    )


def _apply_placements_to_pcb(pcb: ParsedPcb, placements: dict) -> ParsedPcb:
    """Return an updated ParsedPcb copy with placements applied for scoring & geometry checks."""
    new_comps: dict[str, PcbComponent] = {}
    for des, comp in pcb.components.items():
        upd = placements.get(des)
        if upd is None:
            new_comps[des] = comp
            continue
        nx, ny, nang, nlid = float(upd.x), float(upd.y), float(upd.angle), int(upd.layer_id)
        d_rad = math.radians(nang - comp.angle)
        cos_a, sin_a = math.cos(d_rad), math.sin(d_rad)
        rot90 = int(round(abs(nang - comp.angle))) % 180 == 90
        new_pads: list[PcbPad] = []
        for p in comp.pads:
            dx, dy = p.x - comp.x, p.y - comp.y
            rx = dx * cos_a - dy * sin_a
            ry = dx * sin_a + dy * cos_a
            pw = p.height if rot90 else p.width
            ph = p.width if rot90 else p.height
            plid = 12 if p.layer_id == 12 else nlid
            new_pads.append(PcbPad(p.num, p.elem_id, p.net, plid, nx + rx, ny + ry, pw, ph, hole_d=p.hole_d, hole_w=p.hole_w, hole_h=p.hole_h))
        if new_pads:
            xs = [p.x - p.width / 2.0 for p in new_pads] + [p.x + p.width / 2.0 for p in new_pads]
            ys = [p.y - p.height / 2.0 for p in new_pads] + [p.y + p.height / 2.0 for p in new_pads]
            nbbox = (min(xs), min(ys), max(xs), max(ys))
        else:
            bw = (comp.bbox[2] - comp.bbox[0]) / 2.0
            bh = (comp.bbox[3] - comp.bbox[1]) / 2.0
            if rot90:
                bw, bh = bh, bw
            nbbox = (nx - bw, ny - bh, nx + bw, ny + bh)
        new_comps[des] = PcbComponent(
            comp_id=comp.comp_id,
            designator=comp.designator,
            layer_id=nlid,
            x=nx,
            y=ny,
            angle=nang,
            footprint_name=comp.footprint_name,
            mpn=comp.mpn,
            lcsc=comp.lcsc,
            value=comp.value,
            add_into_bom=comp.add_into_bom,
            pads=new_pads,
            bbox=nbbox,
        )
    return ParsedPcb(
        uuid=pcb.uuid,
        title=pcb.title,
        board_outline=list(pcb.board_outline),
        board_bbox=pcb.board_bbox,
        layers=dict(pcb.layers),
        nets=list(pcb.nets),
        components=new_comps,
        tracks=list(pcb.tracks),
        vias=list(pcb.vias),
        pours=list(pcb.pours),
        poured_count=pcb.poured_count,
        silk_texts=list(pcb.silk_texts),
        regions=list(pcb.regions),
        cutouts=list(pcb.cutouts),
        footprint_holes=list(pcb.footprint_holes),
        cutout_polygons=list(pcb.cutout_polygons),
        footprint_hole_polygons=list(pcb.footprint_hole_polygons),
    )


def _polygon_area_cm2(pts: list[tuple[float, float]]) -> float:
    ring = list(pts[:-1]) if (len(pts) >= 2 and pts[0] == pts[-1]) else list(pts)
    if len(ring) < 3:
        return 0.0
    a = 0.0
    for i in range(len(ring)):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % len(ring)]
        a += x1 * y2 - x2 * y1
    return abs(a) * 0.5 * (0.00254 ** 2)


# ---------------------------------------------------------------------------
# 1. Freeform Commercial Outlines, Filleted Polygons & Form-Factor Presets
# ---------------------------------------------------------------------------


def test_freeform_l_notch_filleted_outline_write_parse_roundtrip(tmp_path: Path) -> None:
    proj = _write_minimal_pcb_epcb2(tmp_path / "l_notch.epcb2")
    plan_file = tmp_path / "board-plan.json"
    # L-shaped board (100x80 mm outer bbox with a 40x30 mm top-right notch cut out) + per-vertex fillets
    plan_data = {
        "schema": "agent-eda-flow/board-plan/v1",
        "stackup": "JLC04161H-7628",
        "fabrication": _base_fab(),
        "outline_polygon_mm": [
            [0, 0, 3.0],
            [100, 0, 3.0],
            [100, 50, 2.0],
            [60, 50, 2.5],  # concave inner reflex fillet!
            [60, 80, 3.0],
            [0, 80, 3.0],
        ],
        "outer_layer_gnd_pour": "pruned",
        "density_mode": "commercial",
        "edge_overhang_allow": True,
    }
    plan_file.write_text(json.dumps(plan_data, indent=2), encoding="utf-8")
    bp = load_board_plan(plan_file)

    assert bp.outer_layer_gnd_pour == "pruned"
    assert bp.density_mode == "commercial"
    assert bp.edge_overhang_allow is True
    assert len(bp.outline_vertices_mil) == 6
    assert any(v[2] > 0.0 for v in bp.outline_vertices_mil)

    out_proj = tmp_path / "l_notch_out.epcb2"
    patch = PcbPatch(
        board_outline_polygon=list(bp.board_outline_mil),
        board_outline_vertices=list(bp.outline_vertices_mil),
    )
    write_pcb_patch(proj, patch, out_path=out_proj)

    # Verify raw V4 POLY record has ARC commands including a negative (CW) reflex fillet
    raw_text = out_proj.read_text(encoding="utf-8")
    assert '"ARC"' in raw_text
    assert '"BOARD_OUTLINE"' in raw_text

    parsed = parse_pcb_from_docs(load_project_docs(out_proj))
    assert not parsed.board_outline_unsupported
    bx1, by1, bx2, by2 = parsed.board_bbox
    assert bx1 == pytest.approx(0.0, abs=3.0)
    assert by1 == pytest.approx(0.0, abs=3.0)
    assert bx2 == pytest.approx(100.0 * MM_TO_MIL, abs=5.0)
    assert by2 == pytest.approx(80.0 * MM_TO_MIL, abs=5.0)

    # True L-shape containment: inside lower-right wing & left wing, OUTSIDE top-right notch!
    assert point_in_polygon(30.0 * MM_TO_MIL, 40.0 * MM_TO_MIL, parsed.board_outline) is True
    assert point_in_polygon(85.0 * MM_TO_MIL, 25.0 * MM_TO_MIL, parsed.board_outline) is True
    assert point_in_polygon(80.0 * MM_TO_MIL, 65.0 * MM_TO_MIL, parsed.board_outline) is False

    # True area: 100*80 - 40*30 = 68.0 cm^2 minus small corner fillets (~67.5 cm^2), well below 80 cm^2 bbox
    area_cm2 = _polygon_area_cm2(parsed.board_outline)
    assert 65.0 <= area_cm2 <= 69.0


@pytest.mark.parametrize(
    ("preset_name", "exp_w_mm", "exp_h_mm", "exp_area_min_cm2", "exp_area_max_cm2"),
    [
        ("taishanpi_4m", 116.0, 82.0, 93.0, 96.0),
        ("rpi_standard", 85.0, 56.0, 46.5, 48.0),
        ("cm4_carrier", 100.0, 80.0, 78.5, 80.5),
        ("credit_card", 85.6, 54.0, 45.0, 46.6),
        ("m2_2280", 22.0, 80.0, 16.5, 17.7),
        ("round_45mm", 45.0, 45.0, 15.2, 16.2),
        ("l_notch_demo", 100.0, 80.0, 68.0, 71.5),
    ],
)
def test_all_outline_presets_roundtrip(
    tmp_path: Path,
    preset_name: str,
    exp_w_mm: float,
    exp_h_mm: float,
    exp_area_min_cm2: float,
    exp_area_max_cm2: float,
) -> None:
    assert preset_name in OUTLINE_PRESETS
    proj = _write_minimal_pcb_epcb2(tmp_path / f"{preset_name}.epcb2")
    plan_file = tmp_path / f"{preset_name}_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC04161H-7628",
                "fabrication": _base_fab(),
                "outline_preset": preset_name,
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    assert bp.outline_preset == preset_name
    out_proj = tmp_path / f"{preset_name}_out.epcb2"
    apply_pcb_patch_dict(proj, {"outline_preset": preset_name}, out_path=out_proj)

    parsed = parse_pcb_from_docs(load_project_docs(out_proj))
    assert not parsed.board_outline_unsupported
    bx1, by1, bx2, by2 = parsed.board_bbox
    assert (bx2 - bx1) / MM_TO_MIL == pytest.approx(exp_w_mm, abs=0.4)
    assert (by2 - by1) / MM_TO_MIL == pytest.approx(exp_h_mm, abs=0.4)
    area_cm2 = _polygon_area_cm2(parsed.board_outline)
    assert exp_area_min_cm2 <= area_cm2 <= exp_area_max_cm2

    if preset_name == "round_45mm":
        # Corner of bounding square MUST be outside the circular board!
        assert point_in_polygon(2.0 * MM_TO_MIL, 2.0 * MM_TO_MIL, parsed.board_outline) is False
        assert point_in_polygon(22.5 * MM_TO_MIL, 22.5 * MM_TO_MIL, parsed.board_outline) is True
    elif preset_name == "m2_2280":
        # Center of top semicircular mounting notch (11 mm, 79.5 mm) is outside!
        assert point_in_polygon(11.0 * MM_TO_MIL, 79.5 * MM_TO_MIL, parsed.board_outline) is False
        assert point_in_polygon(11.0 * MM_TO_MIL, 40.0 * MM_TO_MIL, parsed.board_outline) is True


# ---------------------------------------------------------------------------
# 2. Internal Cutouts & clear_existing_cutouts (Zynq P1-9)
# ---------------------------------------------------------------------------


def test_internal_cutouts_roundtrip_and_clear_existing_v4_fill_cutouts(tmp_path: Path) -> None:
    # Seed project with a pre-existing locked, non-HV_SLOT_ V4 FILL layer-12 cutout (reproduces Zynq P1-9!)
    stale_cutout_rec = _rec(
        "FILL",
        "legacy_board_slot_99",
        {
            "layerId": 12,
            "fillStyle": "SOLID",
            "locked": True,
            "path": [[200, 200, "L", 400, 200, 400, 350, 200, 350, 200, 200]],
        },
    )
    proj = _write_minimal_pcb_epcb2(tmp_path / "cutouts.epcb2", extra_records=[stale_cutout_rec])
    before = parse_pcb_from_docs(load_project_docs(proj))
    assert len(before.cutouts) == 1

    # 1. BoardPlan parses rect, stadium slot, circle, and polygon cutouts
    plan_file = tmp_path / "cutout_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC04161H-7628",
                "fabrication": _base_fab(),
                "cutouts_mm": [
                    {"name": "RECT_WIN", "rect_mm": [10, 10, 22, 18]},
                    {"name": "MILL_SLOT", "x1": 30, "y1": 15, "x2": 45, "y2": 15, "width": 2.0},
                    {"name": "ROUND_PORT", "cx": 55, "cy": 25, "radius": 4.0},
                    {"name": "HEX_WIN", "polygon_mm": [[25, 35], [35, 35], [38, 40], [35, 45], [25, 45], [22, 40]]},
                ],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    assert len(bp.cutouts) == 4
    assert [c.shape for c in bp.cutouts] == ["rect", "slot", "circle", "polygon"]

    # 2. apply_pcb_patch_dict clears the legacy locked FILL L12 cutout and writes new cutouts cleanly
    out_proj = tmp_path / "cutouts_out.epcb2"
    res = apply_pcb_patch_dict(
        proj,
        {
            "clear_existing_cutouts": True,
            "cutouts_mm": [
                {"name": "SLOT_A", "rect_mm": [15, 10, 25, 14]},
                {"name": "HOLE_B", "cx": 45, "cy": 25, "radius": 3.5},
                {"name": "STADIUM_C", "x1": 12, "y1": 35, "x2": 28, "y2": 35, "width": 2.2},
            ],
        },
        out_path=out_proj,
    )
    assert res["ok"] is True
    assert res["applied"]["added_cutouts"] == 3

    # Verify V4 schema compliance (`fillStyle: "SOLID"`, NOT `fillMode`) and legacy ID removed
    out_text = out_proj.read_text(encoding="utf-8")
    assert "legacy_board_slot_99" not in out_text
    assert '"fillStyle":"SOLID"' in out_text.replace(" ", "")
    assert '"fillMode"' not in out_text

    after = parse_pcb_from_docs(load_project_docs(out_proj))
    assert len(after.cutouts) == 3
    assert len(after.cutout_polygons) == 3
    # Verify legacy box (200,200,400,350) is gone
    assert all(not (abs(b[0] - 200.0) < 5.0 and abs(b[1] - 200.0) < 5.0) for b in after.cutouts)


# ---------------------------------------------------------------------------
# 3. Footprint Slot Region & Mechanical Hole Parsing (RK3588 P1-7, Zynq P0-5)
# ---------------------------------------------------------------------------


def test_footprint_slot_region_and_npth_parsing() -> None:
    # Footprint doc containing:
    #   - FILL layer 12 with TWO parallel subpaths + netName="GND" (USB-C / RJ45 shield slot!)
    #   - SLOTREGION primitive
    #   - REGION with regionType="SLOT"
    #   - HOLE primitive
    #   - Unplated NPTH PAD (plated=false, holeType="SLOT")
    fp_lines = [
        _rec("DOCHEAD", "", {"docType": "FOOTPRINT", "uuid": "fp_usbc"}),
        _rec("META", "fp_meta", {"title": "USB-C-16P-SLOTTED"}),
        _rec(
            "PAD",
            "pad_vbus",
            {"num": "1", "layerId": 1, "centerX": -60, "centerY": 40, "defaultPad": {"width": 20, "height": 40}},
        ),
        _rec(
            "FILL",
            "fp_fill_slots",
            {
                "layerId": 12,
                "netName": "GND",
                "fillStyle": "SOLID",
                "path": [
                    [-120, -30, "L", -100, -30, -100, 30, -120, 30, -120, -30],
                    [100, -30, "L", 120, -30, 120, 30, 100, 30, 100, -30],
                ],
            },
        ),
        _rec(
            "SLOTREGION",
            "fp_slotreg",
            {"layerId": 12, "path": [[-40, -90, "L", 40, -90, 40, -70, -40, -70, -40, -90]]},
        ),
        _rec(
            "REGION",
            "fp_reg_slot",
            {"layerId": 12, "regionType": "SLOT", "path": [[-30, 70, "L", 30, 70, 30, 90, -30, 90, -30, 70]]},
        ),
        _rec("HOLE", "fp_hole_npth", {"centerX": 0, "centerY": 0, "diameter": 40}),
        _rec(
            "PAD",
            "fp_npth_slot",
            {
                "num": "",
                "layerId": 12,
                "centerX": 0,
                "centerY": -40,
                "plated": False,
                "hole": {"holeType": "SLOT", "width": 70, "height": 24},
                "defaultPad": {"width": 70, "height": 24},
            },
        ),
    ]
    pcb_lines = [
        _rec("DOCHEAD", "", {"docType": "PCB", "uuid": "pcb_fp_slots"}),
        _rec("META", "meta1", {"title": "PCB1"}),
        _rec("LAYER", "lay1", {"layerId": 1, "name": "Top", "use": True}),
        _rec("LAYER", "lay2", {"layerId": 2, "name": "Bottom", "use": True}),
        _rec("POLY", "out1", {"layerId": 11, "path": [0, 0, "L", 2000, 0, 2000, 1500, 0, 1500, 0, 0]}),
        _rec("COMPONENT", "comp_j1", {"layerId": 1, "x": 1000, "y": 500, "angle": 90}),
        _rec("ATTR", "a_j1_des", {"parentId": "comp_j1", "key": "Designator", "value": "J1"}),
        _rec("ATTR", "a_j1_fp", {"parentId": "comp_j1", "key": "Footprint", "value": "fp_usbc"}),
        _rec("ATTR", "a_j1_mpn", {"parentId": "comp_j1", "key": "Manufacturer Part", "value": "TYPE-C-16P"}),
    ]
    docs = parse_container_text("\n".join(fp_lines + pcb_lines))
    pcb = parse_pcb_from_docs(docs)

    # 2 FILL subpaths + 1 SLOTREGION + 1 REGION + 1 HOLE + 1 NPTH PAD = 6 footprint holes!
    assert len(pcb.footprint_holes) == 6
    assert len(pcb.footprint_hole_polygons) == 6
    # Must NOT pollute board-level `pcb.cutouts` (which tracks HV / board-level slots)
    assert pcb.cutouts == []

    # Verify 90-degree rotation was applied to the two FILL subpaths:
    # Local x = +-110 becomes world y = 500 +- 110 (i.e. ~390 and ~610) around x = 1000!
    centers = [((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0) for b in pcb.footprint_holes]
    assert any(abs(cx - 1000.0) < 5.0 and abs(cy - 390.0) < 5.0 for cx, cy in centers)
    assert any(abs(cx - 1000.0) < 5.0 and abs(cy - 610.0) < 5.0 for cx, cy in centers)


# ---------------------------------------------------------------------------
# 4. Unshackled score_pcb_layout: Flush Edge Overhang & Polygon Containment
# ---------------------------------------------------------------------------


def test_score_pcb_layout_flush_edge_overhang_and_polygon_notch(tmp_path: Path) -> None:
    # L-shaped board: (0,0)-(3000,0)-(3000,1800)-(1800,1800)-(1800,2800)-(0,2800)
    l_poly = [(0.0, 0.0), (3000.0, 0.0), (3000.0, 1800.0), (1800.0, 1800.0), (1800.0, 2800.0), (0.0, 2800.0)]

    # Flush edge-launch connectors overhanging outer & inner-step edges by 70-130 mil (<= 180 mil)
    j_usbc = _mk_comp("J1", "USB-C-16P", 40.0, 1200.0, [("1", 20, -40, "USB_DP", 18, 18, 0), ("2", 20, 40, "USB_DM", 18, 18, 0)], half_box=(120, 150))
    j_usbc.bbox = (-80.0, 1050.0, 160.0, 1350.0)  # overhangs left edge x=0 by 80 mil!

    j_hdmi = _mk_comp("J2", "HDMI-A-19P", 900.0, 2750.0, [("1", -30, -40, "HDMI_D0P", 16, 16, 0), ("2", 30, -40, "HDMI_D0N", 16, 16, 0)])
    j_hdmi.bbox = (720.0, 2600.0, 1080.0, 2900.0)  # overhangs top edge y=2800 by 100 mil!

    j_step_tf = _mk_comp("J3", "TF-CARD-PUSH", 2400.0, 1740.0, [("1", -30, -40, "SD_D0", 16, 16, 0), ("2", 30, -40, "SD_CLK", 16, 16, 0)])
    j_step_tf.bbox = (2240.0, 1600.0, 2560.0, 1880.0)  # overhangs L-shape inner step y=1800 by 80 mil!

    sw_side = _mk_comp("SW1", "SIDE-TACT-SW", 2960.0, 700.0, [("1", -20, -25, "KEY_RST", 18, 18, 0), ("2", -20, 25, "GND", 18, 18, 0)])
    sw_side.bbox = (2880.0, 620.0, 3090.0, 780.0)  # overhangs right edge x=3000 by 90 mil!

    u_soc = _mk_comp(
        "U1",
        "SOC_BGA",
        1000.0,
        1100.0,
        [
            ("1", -250, 100, "USB_DP", 18, 18, 0),
            ("2", -250, 140, "USB_DM", 18, 18, 0),
            ("3", 0, 250, "HDMI_D0P", 18, 18, 0),
            ("4", 40, 250, "HDMI_D0N", 18, 18, 0),
            ("5", 250, 80, "SD_D0", 18, 18, 0),
            ("6", 250, 120, "SD_CLK", 18, 18, 0),
            ("7", 250, -100, "KEY_RST", 18, 18, 0),
            ("8", -250, -200, "VDD_3V3", 18, 18, 0),
            ("9", -210, -200, "GND", 18, 18, 0),
        ],
    )
    c_dec = _mk_2pin("C1", "VDD_3V3", "GND", 700.0, 860.0)

    pcb_ok = _mk_pcb(
        uuid="p1",
        title="PCB1",
        board_outline=l_poly,
        board_bbox=(0.0, 0.0, 3000.0, 2800.0),
        layers={1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2"},
        components={c.designator: c for c in (j_usbc, j_hdmi, j_step_tf, sw_side, u_soc, c_dec)},
    )
    sc_ok = score_pcb_layout(pcb_ok, edge_overhang_allow=True)
    offboard_codes = [i for i in sc_ok["findings"] if i["code"] == "L_OFFBOARD"]
    not_on_edge_codes = [i for i in sc_ok["findings"] if i["code"] == "L_CONN_NOT_ON_EDGE"]
    assert offboard_codes == []
    assert not_on_edge_codes == []
    assert sc_ok["hard_blocked"] is False
    assert sc_ok["commercial_metrics"]["edge_flush_overhang_connectors"] == 4
    assert set(sc_ok["commercial_metrics"]["edge_flush_overhang_refs"]) == {"J1", "J2", "J3", "SW1"}
    # Polygon area: (3000*2800 - 1200*1000) * 0.00254^2 = 7.2M * 6.4516e-6 = 46.45 cm^2
    assert sc_ok["commercial_metrics"]["board_area_cm2"] == pytest.approx(46.45, abs=0.2)

    # Now add: (a) an IC inside the L-notch (inside rectangular bbox, OUTSIDE polygon!), (b) an offboard IC, (c) a detached connector (>180 mil overhang)
    u_in_notch = _mk_comp("U2", "FLASH_SOIC8", 2400.0, 2300.0, [("1", -30, 0, "VDD_3V3", 16, 16, 0), ("2", 30, 0, "GND", 16, 16, 0)])
    u_off_edge = _mk_comp("U3", "LDO_SOT23", 10.0, 300.0, [("1", -50, 0, "VDD_3V3", 16, 16, 0), ("2", 50, 0, "GND", 16, 16, 0)])
    j_detached = _mk_comp("J4", "USB-A-FAR", -160.0, 600.0, [("1", 10, 0, "GND", 18, 18, 0)])
    j_detached.bbox = (-260.0, 520.0, -40.0, 680.0)  # completely detached > 180 mil outside left edge!

    pcb_bad = _mk_pcb(
        uuid="p2",
        title="PCB1",
        board_outline=l_poly,
        board_bbox=(0.0, 0.0, 3000.0, 2800.0),
        layers={1: "Top", 2: "Bottom"},
        components={**pcb_ok.components, "U2": u_in_notch, "U3": u_off_edge, "J4": j_detached},
    )
    sc_bad = score_pcb_layout(pcb_bad, edge_overhang_allow=True)
    off_refs = {ref for f in sc_bad["findings"] if f["code"] == "L_OFFBOARD" for ref in f.get("items", [])}
    assert {"U2", "U3", "J4"}.issubset(off_refs)
    assert not ({"J1", "J2", "J3", "SW1"} & off_refs)
    assert sc_bad["hard_blocked"] is True

    # When edge_overhang_allow=False, overhanging connectors ARE flagged as L_OFFBOARD
    sc_strict = score_pcb_layout(pcb_ok, edge_overhang_allow=False)
    strict_off = {ref for f in sc_strict["findings"] if f["code"] == "L_OFFBOARD" for ref in f.get("items", [])}
    assert {"J1", "J2", "J3", "SW1"}.issubset(strict_off)

    # Also verify BoardPlan.validate_board respects edge_overhang_allow=True vs False for an edge-flush anchor origin
    plan_allow_path = tmp_path / "bp_allow.json"
    plan_allow_path.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC04161H-7628",
                "fabrication": _base_fab(),
                "board_outline_mil": [[x, y] for x, y in l_poly],
                "edge_overhang_allow": True,
                "anchors": [{"ref": "J1", "x": -30.0, "y": 1200.0, "angle": 0.0}],
            }
        ),
        encoding="utf-8",
    )
    bp_allow = load_board_plan(plan_allow_path)
    bp_allow.validate_board(pcb_ok)

    plan_strict_path = tmp_path / "bp_strict.json"
    plan_strict_path.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC04161H-7628",
                "fabrication": _base_fab(),
                "board_outline_mil": [[x, y] for x, y in l_poly],
                "edge_overhang_allow": False,
                "anchors": [{"ref": "J1", "x": -30.0, "y": 1200.0, "angle": 0.0}],
            }
        ),
        encoding="utf-8",
    )
    bp_strict = load_board_plan(plan_strict_path)
    with pytest.raises(ValueError, match="J1"):
        bp_strict.validate_board(pcb_ok)


# ---------------------------------------------------------------------------
# 5. Nearest-Same-Net-Pin Satellite Binding (Kill Passive Orphan Parking Lot)
# ---------------------------------------------------------------------------


def test_nearest_same_net_pin_passive_binding_kills_orphan_parking_lot() -> None:
    # Large BGA (~23.8x23.5 mm = 940x925 mil) with pins distributed across all 4 perimeter edges
    bga_pads: list[tuple[str, float, float, str, float, float, float]] = []
    pidx = 1
    # West edge: VDD_CPU balls + I2C0_SDA/SCL
    for k in range(6):
        bga_pads.append((f"W{pidx}", -450.0, -300.0 + k * 120.0, "VDD_CPU" if k < 4 else (f"I2C0_{'SDA' if k == 4 else 'SCL'}"), 14.0, 14.0, 0.0))
        pidx += 1
    # East edge: VDD_DDR balls + ZQ_CAL
    for k in range(6):
        bga_pads.append((f"E{pidx}", 450.0, -300.0 + k * 120.0, "VDD_DDR" if k < 5 else "DDR_ZQ", 14.0, 14.0, 0.0))
        pidx += 1
    # North edge: VDD_3V3 balls + BOOT0
    for k in range(6):
        bga_pads.append((f"N{pidx}", -300.0 + k * 120.0, 445.0, "VDD_3V3" if k < 5 else "BOOT0", 14.0, 14.0, 0.0))
        pidx += 1
    # South edge: VDD_1V8 balls + GND balls
    for k in range(6):
        bga_pads.append((f"S{pidx}", -300.0 + k * 120.0, -445.0, "VDD_1V8" if k < 4 else "GND", 14.0, 14.0, 0.0))
        pidx += 1
    # Inner GND balls
    for gx in (-150.0, 0.0, 150.0):
        for gy in (-150.0, 0.0, 150.0):
            bga_pads.append((f"G{pidx}", gx, gy, "GND", 14.0, 14.0, 0.0))
            pidx += 1

    u_bga = _mk_comp("U1", "RK3588_BGA", 1600.0, 1300.0, bga_pads, footprint_name="BGA-1088_23.8x23.5mm")
    comps: dict[str, PcbComponent] = {"U1": u_bga}

    # Dump 26 unanchored 2-pin passives in a far-away "orphan parking lot" around (3700, 2400) (> 2,000 mil away!)
    passive_nets = (
        [("C", "VDD_CPU", "GND")] * 6
        + [("C", "VDD_DDR", "GND")] * 6
        + [("C", "VDD_3V3", "GND")] * 5
        + [("C", "VDD_1V8", "GND")] * 4
        + [
            ("R", "I2C0_SDA", "VDD_3V3"),
            ("R", "I2C0_SCL", "VDD_3V3"),
            ("R", "DDR_ZQ", "GND"),
            ("R", "BOOT0", "GND"),
            ("R", "VDD_CPU", "GND"),
        ]
    )
    for idx, (pfx, n1, n2) in enumerate(passive_nets, start=1):
        ref = f"{pfx}{idx}"
        comps[ref] = _mk_2pin(ref, n1, n2, 3600.0 + (idx % 6) * 55.0, 2300.0 + (idx // 6) * 55.0)

    pcb = _mk_pcb(
        uuid="pcb_bga_sat",
        title="PCB1",
        board_outline=[(0.0, 0.0), (4200.0, 0.0), (4200.0, 2800.0), (0.0, 2800.0)],
        board_bbox=(0.0, 0.0, 4200.0, 2800.0),
        layers={1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2"},
        components=comps,
    )

    res_comm = auto_place_pcb(pcb, seed=42, density_mode="commercial")
    pcb_comm = _apply_placements_to_pcb(pcb, res_comm["placements"])
    sc_comm = score_pcb_layout(pcb_comm)
    assert [i for i in sc_comm["findings"] if i["code"] == "L_OVERLAP"] == []
    assert [i for i in sc_comm["findings"] if i["code"] == "L_OFFBOARD"] == []

    # Measure EVERY passive's distance to its exact nearest same-net pin on U1 (no orphan > 550 mil!)
    u1_after = pcb_comm.components["U1"]
    pin_dists_comm: list[float] = []
    for ref, comp in pcb_comm.components.items():
        if ref == "U1":
            continue
        p_nets = {p.net for p in comp.pads if p.net and p.net.upper() != "GND"}
        best_d = min(
            math.hypot(p.x - up.x, p.y - up.y)
            for p in comp.pads
            if p.net in p_nets
            for up in u1_after.pads
            if up.net == p.net
        )
        pin_dists_comm.append(best_d)

    pin_dists_comm.sort()
    median_d = pin_dists_comm[len(pin_dists_comm) // 2]
    max_d = max(pin_dists_comm)
    assert median_d <= 220.0, f"Expected tight commercial median pin distance <= 220 mil, got {median_d:.1f}"
    assert max_d <= 550.0, f"Orphan passive parking lot detected: max pin dist = {max_d:.1f} mil"
    # Verify commercial mode pulls satellites tighter than standard mode
    res_std = auto_place_pcb(pcb, seed=42, density_mode="standard")
    pcb_std = _apply_placements_to_pcb(pcb, res_std["placements"])
    u1_std = pcb_std.components["U1"]
    pin_dists_std = [
        min(
            math.hypot(p.x - up.x, p.y - up.y)
            for p in comp.pads
            if p.net and p.net.upper() != "GND"
            for up in u1_std.pads
            if up.net == p.net
        )
        for ref, comp in pcb_std.components.items()
        if ref != "U1"
    ]
    assert sum(pin_dists_comm) / len(pin_dists_comm) <= sum(pin_dists_std) / len(pin_dists_std) + 15.0


# ---------------------------------------------------------------------------
# 6. Inline ESD Midpoint Placement (S3 P0-6)
# ---------------------------------------------------------------------------


def test_inline_esd_midpoint_placement() -> None:
    j_usb = _mk_comp(
        "J1",
        "USB-C-16P",
        120.0,
        900.0,
        [
            ("1", 40, -30, "USB_DP", 18, 18, 0),
            ("2", 40, 30, "USB_DM", 18, 18, 0),
            ("3", 40, -70, "VBUS_5V", 22, 22, 0),
            ("4", 40, 70, "GND", 22, 22, 0),
        ],
    )
    u_soc = _mk_comp(
        "U1",
        "ESP32_S3",
        1500.0,
        900.0,
        [
            ("1", -120, -30, "USB_DP", 16, 16, 0),
            ("2", -120, 30, "USB_DM", 16, 16, 0),
            ("3", 120, -60, "VDD_3V3", 16, 16, 0),
            ("4", 120, 60, "GND", 16, 16, 0),
            ("5", 0, -120, "GPIO1", 16, 16, 0),
            ("6", 0, 120, "GPIO2", 16, 16, 0),
        ],
    )
    # 6-pin U*-prefixed inline ESD array initially dumped far away in bottom-right corner!
    u_esd = _mk_comp(
        "U_ESD1",
        "USBLC6-2SC6",
        2400.0,
        200.0,
        [
            ("1", -40, -25, "USB_DP", 16, 16, 0),
            ("2", -40, 0, "GND", 16, 16, 0),
            ("3", -40, 25, "USB_DM", 16, 16, 0),
            ("4", 40, 25, "USB_DM", 16, 16, 0),
            ("5", 40, 0, "VBUS_5V", 16, 16, 0),
            ("6", 40, -25, "USB_DP", 16, 16, 0),
        ],
        footprint_name="SOT-23-6",
    )

    pcb = _mk_pcb(
        uuid="pcb_esd",
        title="PCB1",
        board_outline=[(0.0, 0.0), (2600.0, 0.0), (2600.0, 1800.0), (0.0, 1800.0)],
        board_bbox=(0.0, 0.0, 2600.0, 1800.0),
        layers={1: "Top", 2: "Bottom"},
        components={"J1": j_usb, "U1": u_soc, "U_ESD1": u_esd},
    )

    res = auto_place_pcb(pcb, seed=42, density_mode="commercial")
    pcb_after = _apply_placements_to_pcb(pcb, res["placements"])
    sc = score_pcb_layout(pcb_after)
    assert [i for i in sc["findings"] if i["code"] == "L_OVERLAP"] == []

    j1_a = pcb_after.components["J1"]
    u1_a = pcb_after.components["U1"]
    esd_a = pcb_after.components["U_ESD1"]

    # Protected pads midpoint between J1 and U1
    j_pts = [(p.x, p.y) for p in j1_a.pads if p.net in {"USB_DP", "USB_DM"}]
    u_pts = [(p.x, p.y) for p in u1_a.pads if p.net in {"USB_DP", "USB_DM"}]
    j_cx = sum(p[0] for p in j_pts) / len(j_pts)
    j_cy = sum(p[1] for p in j_pts) / len(j_pts)
    u_cx = sum(p[0] for p in u_pts) / len(u_pts)
    u_cy = sum(p[1] for p in u_pts) / len(u_pts)
    mid_x, mid_y = 0.5 * (j_cx + u_cx), 0.5 * (j_cy + u_cy)
    span = math.hypot(u_cx - j_cx, u_cy - j_cy)

    dist_from_mid = math.hypot(esd_a.x - mid_x, esd_a.y - mid_y)
    assert dist_from_mid <= max(220.0, span * 0.35), (
        f"Expected U_ESD1 near midpoint ({mid_x:.0f},{mid_y:.0f}), landed at ({esd_a.x:.0f},{esd_a.y:.0f}), dist={dist_from_mid:.1f}"
    )


# ---------------------------------------------------------------------------
# 7. Multi-Inductor PMIC Bank Binding (<= 350 mil, S2 P1-9)
# ---------------------------------------------------------------------------


def test_multi_inductor_pmic_bank_locks_within_350mil() -> None:
    # 6-channel PMIC with SW1..SW6 distributed on West & East sides
    pmic_pads: list[tuple[str, float, float, str, float, float, float]] = [
        ("1", -150, -100, "PMIC_SW1", 16, 16, 0),
        ("2", -150, 0, "PMIC_SW2", 16, 16, 0),
        ("3", -150, 100, "PMIC_SW3", 16, 16, 0),
        ("4", 150, -100, "PMIC_SW4", 16, 16, 0),
        ("5", 150, 0, "PMIC_SW5", 16, 16, 0),
        ("6", 150, 100, "PMIC_SW6", 16, 16, 0),
        ("7", 0, 150, "VIN_5V", 20, 20, 0),
        ("8", 0, -150, "GND", 20, 20, 0),
    ]
    u_pmic = _mk_comp("U2", "RK806_PMIC", 1600.0, 1200.0, pmic_pads, footprint_name="QFN-68_7x7mm")
    comps: dict[str, PcbComponent] = {"U2": u_pmic}

    # 6 buck power inductors initially scattered ~2000 mil away!
    for ch in range(1, 7):
        l_ref = f"L{ch}"
        comps[l_ref] = _mk_comp(
            l_ref,
            "MWSA0402S-1R0MT",
            3400.0 + (ch % 2) * 200.0,
            200.0 + ch * 200.0,
            [
                ("1", -55, 0, f"PMIC_SW{ch}", 40, 100, 0),
                ("2", 55, 0, f"VDD_BUCK{ch}", 40, 100, 0),
            ],
            footprint_name="IND-SMD_L4.0-W4.0",
        )
        c_ref = f"C_B{ch}"
        comps[c_ref] = _mk_2pin(c_ref, f"VDD_BUCK{ch}", "GND", 3700.0, 200.0 + ch * 120.0)

    pcb = _mk_pcb(
        uuid="pcb_pmic",
        title="PCB1",
        board_outline=[(0.0, 0.0), (4000.0, 0.0), (4000.0, 2400.0), (0.0, 2400.0)],
        board_bbox=(0.0, 0.0, 4000.0, 2400.0),
        layers={1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2"},
        components=comps,
    )

    res = auto_place_pcb(pcb, seed=42, density_mode="commercial")
    pcb_after = _apply_placements_to_pcb(pcb, res["placements"])
    sc = score_pcb_layout(pcb_after)
    assert [i for i in sc["findings"] if i["code"] == "L_OVERLAP"] == []

    pmic_a = pcb_after.components["U2"]
    for ch in range(1, 7):
        sw_net = f"PMIC_SW{ch}"
        ind_a = pcb_after.components[f"L{ch}"]
        sw_p_pmic = next(p for p in pmic_a.pads if p.net == sw_net)
        sw_p_ind = next(p for p in ind_a.pads if p.net == sw_net)
        d_sw = math.hypot(sw_p_ind.x - sw_p_pmic.x, sw_p_ind.y - sw_p_pmic.y)
        assert d_sw <= 350.0, f"L{ch} SW pad drifted {d_sw:.1f} mil (> 350 mil) from U2 {sw_net}!"


# ---------------------------------------------------------------------------
# 8. Smart Dual-Side BGA Belly Packing + VIPPO Drill & Slot Hole Avoidance
# ---------------------------------------------------------------------------


def test_dual_side_bga_belly_packing_avoids_vippo_drills_and_footprint_holes(tmp_path: Path) -> None:
    # 8x8 BGA (800x800 mil, pitch 100 mil) so there are roomy 100x100 mil alley pockets between VIPPO drills!
    bga_pads: list[tuple[str, float, float, str, float, float, float]] = []
    for r in range(8):
        for c in range(8):
            gx = -350.0 + c * 100.0
            gy = -350.0 + r * 100.0
            net = "GND" if (r + c) % 2 == 0 else ("VDD_CORE" if r < 4 else "VDD_IO")
            bga_pads.append((f"B{r}_{c}", gx, gy, net, 16.0, 16.0, 0.0))

    u_bga = _mk_comp("U1", "ZYNQ_BGA", 1400.0, 1100.0, bga_pads, footprint_name="BGA-64_20x20mm")
    comps: dict[str, PcbComponent] = {"U1": u_bga}

    # 12 tiny 0402 BGA decoupling capacitors
    for k in range(1, 13):
        net = "VDD_CORE" if k <= 6 else "VDD_IO"
        comps[f"C{k}"] = _mk_2pin(f"C{k}", net, "GND", 2600.0 + (k % 4) * 50.0, 400.0 + (k // 4) * 50.0, span=28.0, pw=14.0, ph=16.0)

    # Footprint mounting slot directly adjacent to BGA edge (must NEVER be overlapped by Top or Bottom caps!)
    fp_slot_box = (1350.0, 620.0, 1450.0, 740.0)

    plan_file = tmp_path / "vippo_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "fabrication": _base_fab(),
                "bga_vippo": True,
                "density_mode": "commercial",
                "anchors": [{"ref": "U1", "x": 1400.0, "y": 1100.0, "angle": 0.0}],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)

    pcb = _mk_pcb(
        uuid="pcb_vippo",
        title="PCB1",
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2200.0), (0.0, 2200.0)],
        board_bbox=(0.0, 0.0, 3000.0, 2200.0),
        layers={1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2", 17: "Inner3", 18: "Inner4"},
        components=comps,
        footprint_holes=[fp_slot_box],
    )

    res = auto_place_pcb(pcb, seed=42, dual_side=True, density_mode="commercial", board_plan=bp)
    pcb_after = _apply_placements_to_pcb(pcb, res["placements"])
    sc = score_pcb_layout(pcb_after)
    assert [i for i in sc["findings"] if i["code"] == "L_OVERLAP"] == []

    bottom_caps = [c for ref, c in pcb_after.components.items() if ref.startswith("C") and c.layer_id == 2]
    assert len(bottom_caps) >= 4, f"Expected Bottom BGA belly packing to place >=4 caps on Bottom, got {len(bottom_caps)}"

    # VIPPO via drill centers == all BGA pad centers on U1; verify 0 Bottom cap bboxes hit any VIPPO drill!
    u1_a = pcb_after.components["U1"]
    vippo_pts = [(p.x, p.y) for p in u1_a.pads]
    for cap in bottom_caps:
        x0, y0, x1, y1 = cap.bbox
        for vx, vy in vippo_pts:
            # Distance from VIPPO drill center to cap bbox must be >= 6 mil (via drill clearance)
            dx = max(x0 - vx, 0.0, vx - x1)
            dy = max(y0 - vy, 0.0, vy - y1)
            assert math.hypot(dx, dy) >= 5.0, f"Bottom cap {cap.designator} {cap.bbox} hits VIPPO drill ({vx},{vy})!"

    # Verify ZERO components (Top or Bottom) overlap `pcb.footprint_holes`!
    for ref, comp in pcb_after.components.items():
        if ref == "U1":
            continue
        cb = comp.bbox
        ox = min(cb[2], fp_slot_box[2]) - max(cb[0], fp_slot_box[0])
        oy = min(cb[3], fp_slot_box[3]) - max(cb[1], fp_slot_box[1])
        assert ox <= 0.0 or oy <= 0.0, f"{ref} overlapped footprint mounting slot {fp_slot_box}!"


# ---------------------------------------------------------------------------
# 9. Twin-Crystal Auto-Stagger & 4-Angle (0/90/180/270) Rotation Optimization
# ---------------------------------------------------------------------------


def test_twin_crystal_auto_stagger_and_four_angle_rotation() -> None:
    # STM32H7-like MCU with HSE and LSE pins ONLY 79 mil apart on the SAME West edge!
    u_mcu = _mk_comp(
        "U1",
        "STM32H743",
        1500.0,
        1000.0,
        [
            ("1", -240, -100, "OSC_IN", 14, 14, 0),
            ("2", -240, -70, "OSC_OUT", 14, 14, 0),
            ("3", -240, 9, "OSC32_IN", 14, 14, 0),   # only 79 mil above OSC_OUT!
            ("4", -240, 39, "OSC32_OUT", 14, 14, 0),
            ("5", 240, -100, "VDD_3V3", 14, 14, 0),
            ("6", 240, 100, "GND", 14, 14, 0),
            ("7", 0, 240, "NRST", 14, 14, 0),
            ("8", 0, -240, "SWDIO", 14, 14, 0),
        ],
        footprint_name="LQFP-100",
    )

    # 4-pin SMD crystal X1 (HSE) whose default 0 deg puts XI/XO on the WEST (-x) side (away from MCU on the East!)
    # so rotating 180 deg brings XI/XO to the EAST (+x) side directly facing U1's West edge -> shorter Manhattan length!
    x1 = _mk_comp(
        "X1",
        "X3225_25MHz",
        600.0,
        600.0,
        [
            ("1", -45, -35, "OSC_IN", 30, 28, 0),
            ("2", 45, -35, "GND", 30, 28, 0),
            ("3", 45, 35, "OSC_OUT", 30, 28, 0),
            ("4", -45, 35, "GND", 30, 28, 0),
        ],
        footprint_name="OSC-SMD_4P-L3.2-W2.5",
    )
    c1 = _mk_2pin("C1", "OSC_IN", "GND", 400.0, 500.0)
    c2 = _mk_2pin("C2", "OSC_OUT", "GND", 400.0, 600.0)

    # Sibling LSE crystal X2 on the exact same West edge!
    x2 = _mk_comp(
        "X2",
        "X3215_32.768K",
        600.0,
        1400.0,
        [
            ("1", -45, 0, "OSC32_IN", 28, 45, 0),
            ("2", 45, 0, "OSC32_OUT", 28, 45, 0),
        ],
        footprint_name="OSC-SMD_2P-L3.2-W1.5",
    )
    c3 = _mk_2pin("C3", "OSC32_IN", "GND", 400.0, 1300.0)
    c4 = _mk_2pin("C4", "OSC32_OUT", "GND", 400.0, 1400.0)

    pcb = _mk_pcb(
        uuid="pcb_twin_xtal",
        title="PCB1",
        board_outline=[(0.0, 0.0), (2800.0, 0.0), (2800.0, 2000.0), (0.0, 2000.0)],
        board_bbox=(0.0, 0.0, 2800.0, 2000.0),
        layers={1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2"},
        components={c.designator: c for c in (u_mcu, x1, c1, c2, x2, c3, c4)},
    )

    res = auto_place_pcb(pcb, seed=42, density_mode="commercial")
    pcb_after = _apply_placements_to_pcb(pcb, res["placements"])
    sc = score_pcb_layout(pcb_after)

    # Zero overlaps between twin crystal clusters & MCU!
    assert [i for i in sc["findings"] if i["code"] == "L_OVERLAP"] == []
    assert [i for i in sc["findings"] if i["code"] == "L_OFFBOARD"] == []

    # Verify X1 & X2 are both near U1's crystal edge and cleanly staggered laterally without colliding
    x1_a, x2_a = pcb_after.components["X1"], pcb_after.components["X2"]
    u1_a = pcb_after.components["U1"]
    xtal_sep = math.hypot(x1_a.x - x2_a.x, x1_a.y - x2_a.y)
    assert xtal_sep >= 150.0, f"Twin crystals not staggered cleanly: X1=({x1_a.x},{x1_a.y}), X2=({x2_a.x},{x2_a.y}), sep={xtal_sep:.1f}"
    assert math.hypot(x1_a.x - u1_a.x, x1_a.y - u1_a.y) <= 550.0
    assert math.hypot(x2_a.x - u1_a.x, x2_a.y - u1_a.y) <= 550.0

    # Verify X1's chosen angle among {0, 90, 180, 270} achieves near-minimal total XI/XO Manhattan length
    u_in = next(p for p in u1_a.pads if p.net == "OSC_IN")
    u_out = next(p for p in u1_a.pads if p.net == "OSC_OUT")
    x1_in = next(p for p in x1_a.pads if p.net == "OSC_IN")
    x1_out = next(p for p in x1_a.pads if p.net == "OSC_OUT")
    chosen_manh = (abs(x1_in.x - u_in.x) + abs(x1_in.y - u_in.y)) + (abs(x1_out.x - u_out.x) + abs(x1_out.y - u_out.y))

    # Compare against all 4 angles at X1's landed center
    best_possible_manh = float("inf")
    for test_ang in (0.0, 90.0, 180.0, 270.0):
        rad = math.radians(test_ang - x1.angle)
        ca, sa = math.cos(rad), math.sin(rad)
        p_in = next(p for p in x1.pads if p.net == "OSC_IN")
        p_out = next(p for p in x1.pads if p.net == "OSC_OUT")
        xi_x = x1_a.x + (p_in.x - x1.x) * ca - (p_in.y - x1.y) * sa
        xi_y = x1_a.y + (p_in.x - x1.x) * sa + (p_in.y - x1.y) * ca
        xo_x = x1_a.x + (p_out.x - x1.x) * ca - (p_out.y - x1.y) * sa
        xo_y = x1_a.y + (p_out.x - x1.x) * sa + (p_out.y - x1.y) * ca
        m_len = (abs(xi_x - u_in.x) + abs(xi_y - u_in.y)) + (abs(xo_x - u_out.x) + abs(xo_y - u_out.y))
        best_possible_manh = min(best_possible_manh, m_len)
    assert chosen_manh <= best_possible_manh + 30.0


# ---------------------------------------------------------------------------
# 10. Compact Commercial Auto-Sizing & Surgical Keepout Sizing
# ---------------------------------------------------------------------------


def test_commercial_board_autosizing_and_surgical_keepouts() -> None:
    # Build a 24-component board on a bloated 6000x4500 mil canvas
    u1 = _mk_comp(
        "U1",
        "STM32F4",
        1000.0,
        1000.0,
        [(str(i), -160 + (i % 8) * 45, -160 + (i // 8) * 105, f"NET_{i % 6}" if i % 2 else "GND", 14, 14, 0) for i in range(32)],
    )
    comps: dict[str, PcbComponent] = {"U1": u1}
    for k in range(1, 20):
        comps[f"C{k}"] = _mk_2pin(f"C{k}", f"NET_{k % 6}", "GND", 4000.0 + k * 50.0, 3500.0)
    # Non-mounting SMD testpoint, optical fiducial, genuine M3 hole, and M2 hole
    comps["TP1"] = _mk_comp("TP1", "TESTPOINT_1MM", 200.0, 200.0, [("1", 0, 0, "NET_1", 40, 40, 0)], footprint_name="TP_1MM")
    comps["MARK1"] = _mk_comp("MARK1", "Mark-Point-1mm", 300.0, 200.0, [("1", 0, 0, "", 40, 40, 0)], footprint_name="FIDUCIAL_1MM")
    comps["MH1"] = _mk_comp("MH1", "M3_HOLE", 500.0, 200.0, [("1", 0, 0, "GND", 220, 220, 126)], footprint_name="M3_MOUNT")
    comps["M2_1"] = _mk_comp("M2_1", "M2_HOLE", 800.0, 200.0, [("1", 0, 0, "GND", 150, 150, 86.6)], footprint_name="M2_MOUNT")

    pcb = _mk_pcb(
        uuid="pcb_size_ko",
        title="PCB1",
        board_outline=[(0.0, 0.0), (6000.0, 0.0), (6000.0, 4500.0), (0.0, 4500.0)],
        board_bbox=(0.0, 0.0, 6000.0, 4500.0),
        layers={1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2"},
        components=comps,
    )

    # Commercial auto-size must be significantly tighter than standard and never stay at bloated 6000x4500!
    w_std, h_std = estimate_compact_board_size_mil(pcb, density_mode="standard")
    w_com, h_com = estimate_compact_board_size_mil(pcb, density_mode="commercial")
    assert w_com * h_com < w_std * h_std
    assert w_com * h_com < 6000.0 * 4500.0 * 0.20

    res = auto_place_pcb(pcb, seed=42, auto_resize_board=True, density_mode="commercial")
    assert res["board_size_mil"] is not None
    rw, rh = res["board_size_mil"]
    assert rw * rh < 6000.0 * 4500.0 * 0.25

    # Surgical keepouts: NO bloated 290x290 keepout on TP1 or MARK1; M3 gets 290x290; M2 gets smaller surgical box!
    regions, _slots = synthesize_emc_keepouts_and_slots(pcb)
    reg_names = {r.name for r in regions}
    assert not any("TP1" in n for n in reg_names)
    assert not any("MARK1" in n for n in reg_names)
    mh1_l1 = next(r for r in regions if r.name == "M3_BODY_KEEPOUT_L1_MH1")
    m2_l1 = next(r for r in regions if r.name == "M3_BODY_KEEPOUT_L1_M2_1")
    mh1_w = max(p[0] for p in mh1_l1.polygon) - min(p[0] for p in mh1_l1.polygon)
    m2_w = max(p[0] for p in m2_l1.polygon) - min(p[0] for p in m2_l1.polygon)
    assert mh1_w == pytest.approx(290.0, abs=1.0)
    assert 170.0 <= m2_w <= 220.0  # surgical smaller radius for M2!


# ---------------------------------------------------------------------------
# 11. Spatial-Grid O(N) Legalization Performance Benchmark (380 Components)
# ---------------------------------------------------------------------------


def test_spatial_grid_legalization_speed_380_parts() -> None:
    comps: dict[str, PcbComponent] = {}

    # 1 BGA SoC (64 pads) + 1 PMIC + 4 QFN/SOIC ICs + 4 edge connectors + 370 2-pin passives = 380 parts!
    soc_pads = []
    for r in range(8):
        for c in range(8):
            net = f"SIG_{(r * 8 + c) % 24}" if (r + c) % 3 else ("VDD_3V3" if r < 4 else "GND")
            soc_pads.append((f"P{r}_{c}", -280 + c * 80, -280 + r * 80, net, 14, 14, 0))
    comps["U1"] = _mk_comp("U1", "SOC_MAIN", 1800.0, 1400.0, soc_pads, footprint_name="BGA-64")
    comps["U2"] = _mk_comp(
        "U2",
        "PMIC_6CH",
        1000.0,
        1400.0,
        [(str(i), -100 if i < 4 else 100, -90 + (i % 4) * 60, f"SW_{i}" if i < 4 else "VDD_3V3", 14, 14, 0) for i in range(8)],
    )
    for k in range(3, 7):
        comps[f"U{k}"] = _mk_comp(
            f"U{k}",
            f"IC_AUX_{k}",
            1200.0 + k * 250.0,
            600.0,
            [(str(p), -60 if p < 4 else 60, -60 + (p % 4) * 40, f"SIG_{(k * 4 + p) % 24}", 14, 14, 0) for p in range(8)],
        )
    for k in range(1, 5):
        comps[f"J{k}"] = _mk_comp(
            f"J{k}",
            "CONN_EDGE",
            200.0,
            400.0 + k * 400.0,
            [("1", 30, -25, f"SIG_{k}", 20, 20, 0), ("2", 30, 25, "GND", 20, 20, 0)],
        )

    # 370 passives initially piled tightly on top of each other to stress legalization!
    for k in range(1, 371):
        pfx = "C" if k % 2 == 0 else "R"
        n1 = f"SIG_{k % 24}" if k % 3 == 0 else ("VDD_3V3" if k % 3 == 1 else "SW_1")
        comps[f"{pfx}{k}"] = _mk_2pin(
            f"{pfx}{k}",
            n1,
            "GND",
            1800.0 + (k % 10) * 10.0,
            1400.0 + ((k // 10) % 10) * 10.0,
            span=32.0,
            pw=16.0,
            ph=18.0,
        )
    assert len(comps) == 380

    pcb = _mk_pcb(
        uuid="pcb_380",
        title="PCB1",
        board_outline=[(0.0, 0.0), (4200.0, 0.0), (4200.0, 3000.0), (0.0, 3000.0)],
        board_bbox=(0.0, 0.0, 4200.0, 3000.0),
        layers={1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2"},
        components=comps,
    )

    t0 = time.perf_counter()
    res = auto_place_pcb(pcb, seed=42, dual_side=True, density_mode="commercial")
    elapsed = time.perf_counter() - t0

    assert elapsed < 20.0, f"380-part placement took {elapsed:.2f}s (must be < 20s)!"
    pcb_after = _apply_placements_to_pcb(pcb, res["placements"])
    sc = score_pcb_layout(pcb_after)
    assert [i for i in sc["findings"] if i["code"] == "L_OVERLAP"] == []
    assert [i for i in sc["findings"] if i["code"] == "L_OFFBOARD"] == []


# ---------------------------------------------------------------------------
# 12. End-to-End run_pcb_place_file with Freeform Preset + Cutouts + Commercial Mode
# ---------------------------------------------------------------------------


def test_run_pcb_place_file_end_to_end_freeform_outline_cutouts_and_commercial_mode(tmp_path: Path) -> None:
    fp_ic = [
        _rec("DOCHEAD", "", {"docType": "FOOTPRINT", "uuid": "fp_ic8"}),
        _rec("META", "fn_ic", {"title": "SOIC-8"}),
        *(
            _rec(
                "PAD",
                f"p{i}",
                {
                    "num": str(i),
                    "layerId": 1,
                    "centerX": -60 if i <= 4 else 60,
                    "centerY": -75 + ((i - 1) % 4) * 50,
                    "defaultPad": {"width": 24, "height": 18},
                },
            )
            for i in range(1, 9)
        ),
    ]
    fp_cap = [
        _rec("DOCHEAD", "", {"docType": "FOOTPRINT", "uuid": "fp_c0402"}),
        _rec("META", "fn_c", {"title": "C0402"}),
        _rec("PAD", "cp1", {"num": "1", "layerId": 1, "centerX": -18, "centerY": 0, "defaultPad": {"width": 18, "height": 22}}),
        _rec("PAD", "cp2", {"num": "2", "layerId": 1, "centerX": 18, "centerY": 0, "defaultPad": {"width": 18, "height": 22}}),
    ]
    pcb_comps = [
        _rec("COMPONENT", "cu1", {"layerId": 1, "x": 1200, "y": 1200, "angle": 0}),
        _rec("ATTR", "cu1_d", {"parentId": "cu1", "key": "Designator", "value": "U1"}),
        _rec("ATTR", "cu1_f", {"parentId": "cu1", "key": "Footprint", "value": "fp_ic8"}),
        _rec("ATTR", "cu1_m", {"parentId": "cu1", "key": "Manufacturer Part", "value": "MCU_8P"}),
        _rec("PAD_NET", json.dumps(["PAD_NET", "cu1", "1", "p1"]), {"padNet": "VDD_3V3"}),
        _rec("PAD_NET", json.dumps(["PAD_NET", "cu1", "2", "p2"]), {"padNet": "GND"}),
        _rec("COMPONENT", "cc1", {"layerId": 1, "x": 2800, "y": 1500, "angle": 0}),
        _rec("ATTR", "cc1_d", {"parentId": "cc1", "key": "Designator", "value": "C1"}),
        _rec("ATTR", "cc1_f", {"parentId": "cc1", "key": "Footprint", "value": "fp_c0402"}),
        _rec("ATTR", "cc1_m", {"parentId": "cc1", "key": "Manufacturer Part", "value": "100nF"}),
        _rec("PAD_NET", json.dumps(["PAD_NET", "cc1", "1", "cp1"]), {"padNet": "VDD_3V3"}),
        _rec("PAD_NET", json.dumps(["PAD_NET", "cc1", "2", "cp2"]), {"padNet": "GND"}),
    ]
    proj = _write_minimal_pcb_epcb2(tmp_path / "e2e.epcb2", extra_records=pcb_comps, extra_docs=fp_ic + fp_cap)

    plan_file = tmp_path / "e2e_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC04161H-7628",
                "fabrication": _base_fab(),
                "outline_preset": "l_notch_demo",
                "cutouts_mm": [{"name": "CENTER_SLOT", "rect_mm": [20, 20, 26, 24]}],
                "outer_layer_gnd_pour": "pruned",
                "density_mode": "commercial",
                "edge_overhang_allow": True,
                "anchors": [{"ref": "U1", "x": 1400.0, "y": 1400.0, "angle": 0.0}],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    out_proj = tmp_path / "e2e_placed.epcb2"

    res = run_pcb_place_file(proj, out_path=out_proj, board_plan=bp, density_mode="commercial")
    assert res["ok"] is True, res
    assert res["layout_score"]["hard_blocked"] is False

    placed_pcb = parse_pcb_from_docs(load_project_docs(out_proj))
    assert not placed_pcb.board_outline_unsupported
    # L-notch top-right notch is excluded (85 mm, 68 mm)
    assert point_in_polygon(85.0 * MM_TO_MIL, 68.0 * MM_TO_MIL, placed_pcb.board_outline) is False
    # Internal cutout was persisted and parsed back!
    assert len(placed_pcb.cutouts) == 1
    # C1 was pulled tightly beside U1 (away from 2800, 1500)
    u1_a = placed_pcb.components["U1"]
    c1_a = placed_pcb.components["C1"]
    assert math.hypot(c1_a.x - u1_a.x, c1_a.y - u1_a.y) <= 300.0
    # CutoutSlotSpec smoke check
    assert CutoutSlotSpec(polygon=[(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]).locked is True
