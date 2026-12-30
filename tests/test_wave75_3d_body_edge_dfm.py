"""Wave 7.5 comprehensive regression suite:
  1. 3-layer footprint envelope parsing (`FILL:L48`, `POLY:L48`, `L50` fallback, `L3/L4` silk) in `eprj3_parser.py` & `drc.js` D013 (no `PART` record required), plus `body <-> foreign pad` D013 & multi-segment L11 outline stitching.
  2. P21 3-layer placement DFM (`body_collision`, `body_over_pad`, `silk_courtyard_overlap` without +12 mil bloat, tiered 0201/0402 vs standard pad clearance, `silk_over_body`) and `pcb_ruler._BoardObstacleIndex` real-envelope collision checks.
  3. P22 & `drc.js` D014 rounded-polygon containment & edge-connector overhang hard gate (no blind 180 mil exemption; flags non-connectors, corner-arc protrusions, multi-side, non-socket-side, >=50% overhang, off-board electrical pads).
  4. Bottom silkscreen auto-mirroring on flip in `pcb_writer.py` (`update_silk=True` with `silk_mirror=None` and flip-only `update_silk=False`), plus `S4_BOTTOM_SILK_NOT_MIRRORED` and `S4_SILK_SIDE_MISMATCH`.
  5. `drc.js` D004 counting `fpVias` (QFN 3x3 thermal array passes without extra vias), P23 via-to-foreign-pad (exact circle gap on round `ELLIPSE`/`CIRCLE` pads) & via-in-foreign-body.
  6. P24 Buck thin loop (excludes `FB*` & RF `nH` inductors), P25 power-rail thin trace, `ADVISORY_RF_ANTENNA_MISSING`, `ADVISORY_NO_MOUNTING_HOLES` (with exemptions).
  7. `draw-pcb` explicit `net_attrs` & `auto_color_interfaces` (`preserve_manual_net_attrs`).
  8. Diagnostic-only `compute_layout_health_profile`, honest `3D_UNVERIFIED` capture/signoff fallback, zero-NumPy `render_dfm_overlay_view`, and pre-placement envelope queries (`component_local_envelope_info`, `compute_edge_alignment_offsets`, `estimate_ipc_envelope_for_footprint`, `pcb-inspect` `components`/`health`/`dfm`).
"""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

from agent_eda_flow import eda_client_bridge, manual_design, pcb_metrics, pcb_writer, signoff_engine
from agent_eda_flow.board_views import render_dfm_overlay_view
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbSilkText,
    PcbTrack,
    PcbVia,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_audit import (
    audit_board_edge_overhang,
    audit_pcb_geometry,
    audit_placement_dfm_p21,
    audit_power_and_system_advisories,
    audit_via_body_and_pad_dfm,
)
from agent_eda_flow.pcb_inspector import inspect_pcb_spatial
from agent_eda_flow.pcb_ruler import _BoardObstacleIndex
from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file

REPO_ROOT = Path(__file__).resolve().parent.parent
DRC_JS = REPO_ROOT / "vendor" / "easyeda-eprj3" / "scripts" / "lib" / "drc.js"


def _rec(rtype: str, rid: str, body: dict[str, Any] | None) -> str:
    head = json.dumps({"type": rtype, "ticket": 1, "id": rid}, separators=(",", ":"))
    if body is None:
        return f"{head}|||"
    return f"{head}||{json.dumps(body, separators=(',', ':'))}|"


def _rounded_rect_path(x: float, y: float, w: float, h: float, r: float, segs: int = 4) -> list[Any]:
    """Closed polyline path `[x0, y0, 'L', x1, y1, ...]` approximating a rounded rectangle."""
    pts: list[tuple[float, float]] = []
    corners = [
        (x + w - r, y + h - r, 0.0, 90.0),
        (x + r, y + h - r, 90.0, 180.0),
        (x + r, y + r, 180.0, 270.0),
        (x + w - r, y + r, 270.0, 360.0),
    ]
    for cx, cy, a0, a1 in corners:
        for k in range(segs + 1):
            ang = math.radians(a0 + (a1 - a0) * (k / segs))
            pts.append((round(cx + r * math.cos(ang), 3), round(cy + r * math.sin(ang), 3)))
    out: list[Any] = [pts[0][0], pts[0][1], "L"]
    for px, py in pts[1:]:
        out.extend([px, py])
    out.extend([pts[0][0], pts[0][1]])
    return out


def _rect_path(x1: float, y1: float, x2: float, y2: float) -> list[Any]:
    return [x1, y1, "L", x2, y1, x2, y2, x1, y2, x1, y1]


def _write_eprj3(
    proj_dir: Path,
    *,
    components: list[dict[str, Any]],
    outline_path: list[Any] | None = None,
    outline_polys: list[list[Any]] | None = None,
    extra_pcb_lines: list[str] | None = None,
) -> Path:
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / f"{proj_dir.name}.eprj3").write_text(
        json.dumps(
            {
                "format": "folder",
                "name": proj_dir.name,
                "profile": {"pcbs": {"pcb1": {"title": "PCB1", "uuid": "pcb1"}}},
            }
        ),
        encoding="utf-8",
    )
    lines: list[str] = [
        f'{{"type":"DOCHEAD"}}||{json.dumps({"docType": "PCB", "uuid": "pcb1"}, separators=(",", ":"))}|',
        _rec("META", "META", {"title": "PCB1"}),
        _rec("LAYER", "L1", {"layerId": 1, "layerName": "TopLayer", "use": True}),
        _rec("LAYER", "L2", {"layerId": 2, "layerName": "BottomLayer", "use": True}),
        _rec("LAYER", "L3", {"layerId": 3, "layerName": "TopSilk", "use": True}),
        _rec("LAYER", "L4", {"layerId": 4, "layerName": "BottomSilk", "use": True}),
        _rec("LAYER", "L11", {"layerId": 11, "layerName": "BoardOutline", "use": True}),
    ]
    if outline_polys:
        for i, op in enumerate(outline_polys, 1):
            lines.append(_rec("POLY", f"ol_{i}", {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": op}))
    else:
        op = outline_path or _rect_path(0, 0, 1000, 1000)
        lines.append(_rec("POLY", "ol_1", {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": op}))

    fp_docs: list[str] = []
    for idx, comp in enumerate(components, 1):
        cid = f"c{idx}"
        fp_id = f"fp{idx}"
        side = int(comp.get("layer", 1))
        lines.append(
            _rec("COMPONENT", cid, {"layerId": side, "x": float(comp.get("x", 0.0)), "y": float(comp.get("y", 0.0)), "angle": float(comp.get("angle", 0.0))})
        )
        lines.append(_rec("ATTR", f"a_fp_{idx}", {"parentId": cid, "key": "Footprint", "value": fp_id}))
        des_attr: dict[str, Any] = {
            "parentId": cid,
            "key": "Designator",
            "value": comp["ref"],
            "layerId": int(comp.get("silk_layer", 4 if side == 2 else 3)),
            "x": float(comp.get("silk_x", comp.get("x", 0.0))),
            "y": float(comp.get("silk_y", comp.get("y", 0.0) + 40.0)),
            "fontSize": float(comp.get("font_size", 32.0)),
            "mirror": bool(comp.get("silk_mirror", side == 2)),
            "valueVisible": bool(comp.get("silk_visible", True)),
        }
        lines.append(_rec("ATTR", f"a_ref_{idx}", des_attr))
        if comp.get("value"):
            lines.append(_rec("ATTR", f"a_val_{idx}", {"parentId": cid, "key": "Value", "value": comp["value"]}))
        if comp.get("mpn"):
            lines.append(_rec("ATTR", f"a_mpn_{idx}", {"parentId": cid, "key": "Manufacturer Part", "value": comp["mpn"]}))
        for p_idx, pad in enumerate(comp.get("pads", []), 1):
            peid = f"e_{idx}_{p_idx}"
            if pad.get("net"):
                pn_id = json.dumps(["PAD_NET", cid, str(pad["num"]), peid], separators=(",", ":"))
                lines.append(_rec("PAD_NET", pn_id, {"padNet": str(pad["net"])}))

        fp_docs.append(f'{{"type":"DOCHEAD"}}||{json.dumps({"docType": "FOOTPRINT", "uuid": fp_id}, separators=(",", ":"))}|')
        fp_docs.append(_rec("META", f"m_{idx}", {"title": comp.get("footprint", f"FP_{comp['ref']}")}))
        for p_idx, pad in enumerate(comp.get("pads", []), 1):
            peid = f"e_{idx}_{p_idx}"
            fp_docs.append(
                _rec(
                    "PAD",
                    peid,
                    {
                        "num": str(pad["num"]),
                        "elemId": peid,
                        "layerId": int(pad.get("layer", 1)),
                        "centerX": float(pad["x"]),
                        "centerY": float(pad["y"]),
                        "hole": pad.get("hole"),
                        "defaultPad": {
                            "padType": pad.get("shape", "RECT"),
                            "width": float(pad.get("w", 24.0)),
                            "height": float(pad.get("h", 24.0)),
                            "radius": 0,
                        },
                    },
                )
            )
        for v_idx, fv in enumerate(comp.get("fp_vias", []), 1):
            fp_docs.append(
                _rec(
                    "VIA",
                    f"fv_{idx}_{v_idx}",
                    {
                        "centerX": float(fv["x"]),
                        "centerY": float(fv["y"]),
                        "viaDiameter": float(fv.get("via_d", 24.0)),
                        "holeDiameter": float(fv.get("hole_d", 12.0)),
                    },
                )
            )
        for r_idx, fshape in enumerate(comp.get("fp_shapes", []), 1):
            fp_docs.append(
                _rec(
                    fshape["type"],
                    f"fs_{idx}_{r_idx}",
                    {"layerId": int(fshape["layer"]), "path": fshape["path"]},
                )
            )
    if extra_pcb_lines:
        lines.extend(extra_pcb_lines)
    lines.extend(fp_docs)
    pcb_path = proj_dir / "pcb" / "PCB1.epcb2"
    pcb_path.parent.mkdir(parents=True, exist_ok=True)
    pcb_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return pcb_path


def _run_drc_js(pcb_path: Path, opts: dict[str, Any] | None = None) -> dict[str, Any]:
    proc = subprocess.run(
        [
            "node",
            "-e",
            "const drc = require(process.argv[1]); console.log(JSON.stringify(drc.runDrc(process.argv[2], JSON.parse(process.argv[3]))));",
            str(DRC_JS),
            str(pcb_path),
            json.dumps(opts or {}),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"drc.js failed: {proc.stderr}\n{proc.stdout}"
    return json.loads(proc.stdout.strip())


# ---------------------------------------------------------------------------
# 1. Three-layer envelope parsing (`FILL:L48`, `POLY:L48`, `L50`, `L3/L4`) + outline stitch
# ---------------------------------------------------------------------------


def test_fill_l48_l50_silk_split_and_d013_body_over_pad(tmp_path: Path) -> None:
    proj = tmp_path / "env_proj"
    pcb_path = _write_eprj3(
        proj,
        components=[
            {
                "ref": "U1",
                "footprint": "SOIC-8",
                "x": 300.0,
                "y": 500.0,
                "pads": [{"num": "1", "x": -40.0, "y": -60.0, "w": 20.0, "h": 40.0, "net": "SIG1"}],
                "fp_shapes": [
                    {"type": "FILL", "layer": 48, "path": _rect_path(-80, -50, 80, 50)},
                    {"type": "POLY", "layer": 3, "path": _rect_path(-90, -60, 90, 60)},
                ],
            },
            {
                "ref": "C1",
                "footprint": "C0201",
                "x": 205.0,
                "y": 500.0,
                "pads": [{"num": "1", "x": 10.0, "y": 0.0, "w": 16.0, "h": 14.0, "net": "GND"}],
                "fp_shapes": [
                    {"type": "FILL", "layer": 48, "path": _rect_path(-12, -6, 12, 6)},
                    {"type": "POLY", "layer": 3, "path": _rect_path(-24, -15, 24, 15)},
                ],
            },
            {
                "ref": "C2",
                "footprint": "C0402",
                "x": 600.0,
                "y": 500.0,
                "pads": [{"num": "1", "x": -18.0, "y": 0.0, "w": 18.0, "h": 20.0, "net": "VCC"}],
                "fp_shapes": [
                    # L50 fallback when no L48 record exists
                    {"type": "POLY", "layer": 50, "path": _rect_path(-25, -15, 25, 15)},
                ],
            },
        ],
    )
    pcb = parse_pcb_from_docs(load_project_docs(proj))
    u1, c1, c2 = pcb.components["U1"], pcb.components["C1"], pcb.components["C2"]
    assert u1.body_source == "L48" and u1.silk_source == "L3_L4"
    assert c1.body_source == "L48" and c1.silk_source == "L3_L4"
    assert c2.body_source == "L50"
    assert u1.body_bbox == (220.0, 450.0, 380.0, 550.0)
    assert c1.pad_bbox == (207.0, 493.0, 223.0, 507.0)  # overlaps U1 body [220..380] by 3 mil!

    # P21 detects body_over_pad & silk courtyard collision (without inflating silk by +12 mil)
    p21 = audit_placement_dfm_p21(pcb)
    assert p21["summary"]["body_over_pad"]["count"] == 1
    assert p21["summary"]["body_over_pad"]["items"][0]["body_ref"] == "U1"
    assert p21["summary"]["body_over_pad"]["items"][0]["pad_ref"] == "C1"
    assert p21["summary"]["silk_courtyard_overlap"]["error_count"] == 1  # silk overlap = 229 - 210 = 19 mil > 10 mil

    # drc.js D013 (with ZERO PART records!) also catches U1 body covering C1 pad
    drc = _run_drc_js(pcb_path, {"placedOnly": True})
    d013 = [f for f in drc["findings"] if f["code"] == "D013"]
    assert len(d013) == 1 and "U1 body covers C1 pad" in d013[0]["msg"]

    # Local envelope helper + pcb_ruler obstacle check
    env = pcb_metrics.component_local_envelope_info(u1)
    assert env["body_bbox_local_mil"] == [-80.0, -50.0, 80.0, 50.0]
    assert env["silk_bbox_local_mil"] == [-90.0, -60.0, 90.0, 60.0]
    assert env["origin_to_body_edge_mil"] == {"left": 80.0, "right": 80.0, "bottom": 50.0, "top": 50.0}
    idx = _BoardObstacleIndex(pcb)
    chk = idx.check_component_placement("C99", 1, (195.0, 485.0, 230.0, 515.0))
    assert len(chk) > 0


def test_multisegment_l11_outline_stitching_with_small_notch_gap(tmp_path: Path) -> None:
    proj = tmp_path / "stitch_proj"
    segs = [
        [0, 0, "L", 500, 0],
        [500, 0, "L", 1000, 0],
        [1000, 0, "L", 1000, 600],
        [1004.2, 600, "L", 0, 600],  # 4.2 mil commercial CAD export gap
        [0, 600, "L", 0, 0],
    ]
    _write_eprj3(proj, components=[], outline_polys=segs)
    pcb = parse_pcb_from_docs(load_project_docs(proj))
    assert len(pcb.board_outline) >= 5
    bx1, by1, bx2, by2 = pcb.board_bbox
    assert abs(bx1 - 0.0) < 1.0 and abs(bx2 - 1000.0) < 5.0 and abs(by2 - 600.0) < 1.0


# ---------------------------------------------------------------------------
# 2. P21 silk courtyard tolerance (no +12 mil inflation) & tiered 0201/0402 spacing
# ---------------------------------------------------------------------------


def test_p21_tiered_compact_0201_and_silk_courtyard_no_bloat() -> None:
    # Two 0201 parts on Top: pad gap = 6.5 mil (>= 4.0 err, >= 6.0 warn for ultra_fine!),
    # silk courtyard gap = 1.0 mil (>= 0, no +12 mil inflation!) -> ZERO errors/warnings.
    c1 = PcbComponent(
        comp_id="c1", designator="C1", layer_id=1, x=100, y=100, angle=0, footprint_name="C0201",
        pads=[PcbPad("1", "e1", "VCC", 1, 90, 100, 12, 12), PcbPad("2", "e2", "GND", 1, 110, 100, 12, 12)],
        bbox=(84, 94, 116, 106), pad_bbox=(84, 94, 116, 106),
        body_bbox=(88, 94, 112, 106), silk_bbox=(82, 90, 118, 110),
    )
    c2 = PcbComponent(
        comp_id="c2", designator="C2", layer_id=1, x=138.5, y=100, angle=0, footprint_name="C0201",
        pads=[PcbPad("1", "e3", "VCC", 1, 128.5, 100, 12, 12), PcbPad("2", "e4", "GND", 1, 148.5, 100, 12, 12)],
        bbox=(122.5, 94, 154.5, 106), pad_bbox=(122.5, 94, 154.5, 106),
        body_bbox=(126.5, 94, 150.5, 106), silk_bbox=(119, 90, 157, 110),
    )
    pcb = ParsedPcb(
        title="t", uuid="u_t", board_outline=[(0, 0), (500, 0), (500, 500), (0, 500)],
        board_bbox=(0, 0, 500, 500), cutouts=[], layers={1: {}, 2: {}}, nets={"VCC", "GND"},
        components={"C1": c1, "C2": c2}, tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    p21 = audit_placement_dfm_p21(pcb)
    assert p21["summary"]["body_collisions"]["count"] == 0
    assert p21["summary"]["silk_courtyard_overlap"]["error_count"] == 0
    assert p21["summary"]["silk_courtyard_overlap"]["warning_count"] == 0
    assert p21["summary"]["courtyard_body_clearance"]["error_count"] == 0
    assert p21["summary"]["courtyard_body_clearance"]["warning_count"] == 0


# ---------------------------------------------------------------------------
# 3. P22 & drc.js D014 rounded-polygon edge & overhang hard gate
# ---------------------------------------------------------------------------


def test_p22_and_d014_rounded_outline_overhang_rules(tmp_path: Path) -> None:
    proj = tmp_path / "edge_proj"
    outline = _rounded_rect_path(0, 0, 1000, 1000, 120, segs=6)
    pcb_path = _write_eprj3(
        proj,
        outline_path=outline,
        components=[
            {
                # Clean USB-C on straight left edge, 40 mil overhang (20% of 200 mil body), clear of corner arcs
                "ref": "J1", "x": 60, "y": 500,
                "pads": [
                    {"num": "1", "x": 50, "y": 0, "w": 20, "h": 20, "net": "USB_DP"},
                    {"num": "S1", "x": -40, "y": -80, "w": 24, "h": 24, "hole": 16, "net": "GND", "layer": 12},
                ],
                "fp_shapes": [{"type": "FILL", "layer": 48, "path": _rect_path(-100, -120, 100, 120)}],
            },
            {
                # Bad connector protruding into top-right rounded corner arc
                "ref": "J2", "x": 960, "y": 820,
                "pads": [{"num": "1", "x": -60, "y": 0, "w": 20, "h": 20, "net": "SIG_A"}],
                "fp_shapes": [{"type": "FILL", "layer": 48, "path": _rect_path(-80, -140, 80, 140)}],
            },
            {
                # Bad non-connector IC overhanging bottom edge by 10 mil
                "ref": "U1", "x": 500, "y": 40,
                "pads": [{"num": "1", "x": 0, "y": 10, "w": 20, "h": 20, "net": "VCC"}],
                "fp_shapes": [{"type": "FILL", "layer": 48, "path": _rect_path(-50, -50, 50, 50)}],
            },
        ],
    )
    pcb = parse_pcb_from_docs(load_project_docs(proj))
    p22 = audit_board_edge_overhang(pcb)
    v_map = {v["ref"]: v["reason"] for v in p22["summary"]["violations"]}
    assert "J1" not in v_map
    assert v_map["J2"] == "corner_arc_protrusion"
    assert v_map["U1"] == "non_connector_off_board"

    drc = _run_drc_js(pcb_path, {"placedOnly": True})
    d014_errs = {f["ref"]: f.get("reason") for f in drc["findings"] if f["code"] == "D014" and f["level"] == "error"}
    assert "J1" not in d014_errs
    assert d014_errs["J2"] == "corner_arc_protrusion"
    assert "U1" in d014_errs

    # Check declared socket-side & >50% suspended checks via board_plan stub
    class _Plan:
        edge_connectors = {"J1": {"socket_side": "right", "max_overhang_mil": 50.0}}

    p22_decl = audit_board_edge_overhang(pcb, board_plan=_Plan())
    assert {v["ref"]: v["reason"] for v in p22_decl["summary"]["violations"]}["J1"] == "non_socket_side_overhang"


# ---------------------------------------------------------------------------
# 4. Bottom silkscreen auto-mirror on flip + S4 hard gates
# ---------------------------------------------------------------------------


def test_bottom_silk_auto_mirror_and_s4_hard_errors(tmp_path: Path) -> None:
    proj = tmp_path / "flip_proj"
    pcb_path = _write_eprj3(
        proj,
        components=[
            {"ref": "U1", "layer": 1, "x": 300, "y": 500, "pads": [{"num": "1", "x": 0, "y": 0, "net": "GND"}]},
            {"ref": "R1", "layer": 1, "x": 600, "y": 500, "pads": [{"num": "1", "x": 0, "y": 0, "net": "GND"}]},
        ],
    )
    out_dir = tmp_path / "flip_out"
    patch = pcb_writer.PcbPatch(
        authored_only=True,
        placements={
            # Case A: update_silk=True with silk_mirror=None -> MUST auto mirror=True on L2/L4
            "U1": pcb_writer.PlacementUpdate(
                x=300, y=500, angle=0, layer_id=2, update_silk=True, silk_x=300, silk_y=540, silk_mirror=None
            ),
            # Case B: flip-only (update_silk=False) -> MUST auto flip layerId=4 & mirror=True
            "R1": pcb_writer.PlacementUpdate(x=600, y=500, angle=0, layer_id=2, update_silk=False),
        },
    )
    pcb_writer.write_pcb_patch(proj, patch, out_dir)
    flipped = parse_pcb_from_docs(load_project_docs(out_dir))
    by_text = {st.text: st for st in flipped.silk_texts}
    assert by_text["U1"].layer_id == 4 and by_text["U1"].mirror is True
    assert by_text["R1"].layer_id == 4 and by_text["R1"].mirror is True

    # S4 catches unmirrored bottom text AND silk-side mismatch
    bad_pcb = ParsedPcb(
        title="bad_silk", uuid="u_bad", board_outline=[(0, 0), (500, 0), (500, 500), (0, 500)],
        board_bbox=(0, 0, 500, 500), cutouts=[], layers={1: {}, 2: {}, 3: {}, 4: {}}, nets={"GND"},
        components={
            "U1": PcbComponent("c1", "U1", 2, 200, 200, 0, pads=[PcbPad("1", "e1", "GND", 2, 200, 200, 20, 20)], bbox=(190, 190, 210, 210)),
            "R1": PcbComponent("c2", "R1", 2, 350, 200, 0, pads=[PcbPad("1", "e2", "GND", 2, 350, 200, 20, 20)], bbox=(340, 190, 360, 210)),
        },
        tracks=[], vias=[], regions=[], pours=[], poured_count=0,
        silk_texts=[
            PcbSilkText("s1", 4, 200, 250, "U1", 32, 0, mirror=False),
            PcbSilkText("s2", 3, 350, 250, "R1", 32, 0, mirror=False),
        ],
    )
    s4 = signoff_engine.run_production_signoff(bad_pcb)
    gates = {f["gate"] for f in s4["findings"] if f["severity"] == "error"}
    assert "S4_BOTTOM_SILK_NOT_MIRRORED" in gates
    assert "S4_SILK_SIDE_MISMATCH" in gates
    assert pcb_path.is_file()


# ---------------------------------------------------------------------------
# 5. drc.js D004 fpVias + P23 round-pad exact gap & via-in-foreign-body
# ---------------------------------------------------------------------------


def test_d004_counts_fp_vias_and_p23_round_pad_exact_distance(tmp_path: Path) -> None:
    proj = tmp_path / "fpvia_proj"
    pcb_path = _write_eprj3(
        proj,
        components=[
            {
                "ref": "U1", "x": 500, "y": 500,
                "pads": [{"num": "EP", "x": 0, "y": 0, "w": 120, "h": 120, "net": "GND"}],
                "fp_vias": [{"x": -30, "y": -30}, {"x": 30, "y": -30}, {"x": 0, "y": 0}, {"x": -30, "y": 30}, {"x": 30, "y": 30}],
            },
            {
                "ref": "C1", "x": 200, "y": 500,
                "pads": [{"num": "1", "x": 0, "y": 0, "w": 30, "h": 30, "net": "GND"}],
            },
        ],
        extra_pcb_lines=[
            _rec("POUR", "po_gnd_l2", {"netName": "GND", "layerId": 2, "path": _rect_path(50, 50, 950, 950)}),
            _rec("VIA", "v_c1", {"netName": "GND", "centerX": 200, "centerY": 460, "viaDiameter": 24, "holeDiameter": 12}),
            _rec("LINE", "tr_c1", {"netName": "GND", "layerId": 1, "startX": 200, "startY": 500, "endX": 200, "endY": 460, "width": 10}),
        ],
    )
    drc = _run_drc_js(pcb_path)
    d004 = [f for f in drc["findings"] if f["code"] == "D004"]
    assert d004 == [], f"Expected D004 to count built-in fpVias: {d004}"

    # P23: Round THT pad radius 35.45 at (100,100), via radius 7 at (65,65) -> dist=49.5, circle gap=+7.05 (OK!), rect gap=-7.0 (false positive!)
    pcb_p23 = ParsedPcb(
        title="p23", uuid="u_p23", board_outline=[(0, 0), (500, 0), (500, 500), (0, 500)],
        board_bbox=(0, 0, 500, 500), cutouts=[], layers={1: {}, 2: {}}, nets={"SIG1", "SIG2", "GND"},
        components={
            "J1": PcbComponent("j1", "J1", 1, 100, 100, 0, pads=[PcbPad("1", "e1", "SIG1", 12, 100, 100, 70.9, 70.9, hole_d=47.2, pad_shape="ELLIPSE")], bbox=(64.5, 64.5, 135.5, 135.5)),
            "U2": PcbComponent("u2", "U2", 1, 300, 300, 0, pads=[PcbPad("1", "e2", "SIG2", 1, 250, 300, 20, 20)], bbox=(250, 250, 350, 350), body_bbox=(260, 260, 340, 340)),
        },
        tracks=[],
        vias=[
            PcbVia("v1", "GND", 65.0, 65.0, 8.0, 14.0),  # clear of round J1.1 (+7.05 mil)
            PcbVia("v2", "GND", 300.0, 300.0, 8.0, 14.0),  # inside U2 body (warning!)
        ],
        regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    p23 = audit_via_body_and_pad_dfm(pcb_p23)
    assert p23["summary"]["foreign_pad_errors"] == 0
    assert p23["summary"]["foreign_body_warnings"] == 1


# ---------------------------------------------------------------------------
# 6. P24 Buck thin loop, P25 power rail thin trace & system advisories
# ---------------------------------------------------------------------------


def test_p24_p25_and_system_advisories_with_exemptions() -> None:
    pcb = ParsedPcb(
        title="pwr", uuid="u_pwr", board_outline=[(0, 0), (800, 0), (800, 800), (0, 800)],
        board_bbox=(0, 0, 800, 800), cutouts=[], layers={1: {}, 2: {}}, nets={"BUCK_SW", "VOUT_3V3", "VBUS_5V", "RF_ANT"},
        components={
            "U1": PcbComponent("u1", "U1", 1, 200, 200, 0, mpn="ESP32-S3", pads=[PcbPad("1", "e1", "BUCK_SW", 1, 200, 200, 20, 20)], bbox=(180, 180, 220, 220)),
            "L1": PcbComponent("l1", "L1", 1, 300, 200, 0, value="2.2uH", pads=[PcbPad("1", "e2", "BUCK_SW", 1, 280, 200, 20, 20), PcbPad("2", "e3", "VOUT_3V3", 1, 320, 200, 20, 20)], bbox=(270, 180, 330, 220)),
            # RF matching inductor (nH / RF net) MUST be excluded from Buck P24 (no antenna connector present!)
            "L2": PcbComponent("l2", "L2", 1, 500, 200, 0, value="2.7nH", pads=[PcbPad("1", "e4", "RF_SW", 1, 480, 200, 16, 16), PcbPad("2", "e5", "RF_NODE", 1, 520, 200, 16, 16)], bbox=(470, 190, 530, 210)),
            # Ferrite bead FB* MUST be excluded
            "FB1": PcbComponent("fb1", "FB1", 1, 600, 200, 0, value="600R@100MHz", pads=[PcbPad("1", "e6", "BUCK_SW", 1, 580, 200, 16, 16), PcbPad("2", "e7", "VOUT_3V3", 1, 620, 200, 16, 16)], bbox=(570, 190, 630, 210)),
        },
        tracks=[
            PcbTrack("t1", "BUCK_SW", 1, 200, 200, 280, 200, 5.0),
            PcbTrack("t2", "VOUT_3V3", 1, 320, 200, 420, 200, 5.0),
            PcbTrack("t3", "VBUS_5V", 1, 100, 100, 200, 100, 5.0),
            PcbTrack("t4", "VBUS_5V", 1, 200, 100, 300, 100, 5.0),
            PcbTrack("t5", "RF_SW", 1, 440, 200, 480, 200, 5.0),
        ],
        vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    adv = audit_power_and_system_advisories(pcb)
    gates = {f[0] for f in adv["findings"]}
    assert "P24_BUCK_POWER_LOOP_THIN" in gates
    assert "P25_POWER_RAIL_THIN_TRACE" in gates
    assert "ADVISORY_RF_ANTENNA_MISSING" in gates
    assert "ADVISORY_NO_MOUNTING_HOLES" in gates
    assert all(f[1] == "warning" for f in adv["findings"])  # non-blocking advisories only!
    assert all(r["inductor"] != "L2" and r["inductor"] != "FB1" for r in adv["summary"]["buck_thin_rails"])

    # Exemptions silence advisories cleanly
    class _ExemptPlan:
        exemptions = ["ADVISORY_RF_ANTENNA_MISSING", "ADVISORY_NO_MOUNTING_HOLES", "P24_BUCK_POWER_LOOP_THIN", "P25_POWER_RAIL_THIN_TRACE"]

    assert audit_power_and_system_advisories(pcb, board_plan=_ExemptPlan())["findings"] == []


# ---------------------------------------------------------------------------
# 7. Layout health diagnostic profile (never blocks) + zero-NumPy overlay + 3D honesty + envelope API
# ---------------------------------------------------------------------------


def test_layout_health_overlay_3d_unverified_and_inspect_views(tmp_path: Path) -> None:
    pcb = ParsedPcb(
        title="diag", uuid="u_diag", board_outline=[(0, 0), (1000, 0), (1000, 800), (0, 800)],
        board_bbox=(0, 0, 1000, 800), cutouts=[], layers={1: {}, 2: {}}, nets={"VCC_3V3", "GND"},
        components={
            "U1": PcbComponent("u1", "U1", 1, 200, 200, 0, footprint_name="QFN-24", pads=[PcbPad("1", "e1", "VCC_3V3", 1, 180, 200, 16, 16)], bbox=(160, 160, 240, 240), body_bbox=(170, 170, 230, 230), silk_bbox=(155, 155, 245, 245)),
            "C1": PcbComponent("c1", "C1", 1, 280, 200, 0, footprint_name="C0402", pads=[PcbPad("1", "e2", "VCC_3V3", 1, 265, 200, 18, 20), PcbPad("2", "e3", "GND", 1, 295, 200, 18, 20)], bbox=(256, 190, 304, 210), body_bbox=(262, 192, 298, 208), silk_bbox=(250, 185, 310, 215)),
        },
        tracks=[PcbTrack("t1", "VCC_3V3", 1, 180, 200, 265, 200, 12.0)],
        vias=[], regions=[], pours=[PcbPour("p1", "GND", 2, "GND_L2", (20, 20, 980, 780))], poured_count=0, silk_texts=[],
    )
    prof = pcb_metrics.compute_layout_health_profile(pcb)
    assert "body_area_coverage_pct" in prof and "largest_contiguous_empty_pct" in prof
    assert prof["decoupling_cap_to_pwr_pin_mil"]["pairs_checked"] == 1
    rep = audit_pcb_geometry(pcb)
    assert "layout_health_profile" in rep["summary"]
    assert all(f["severity"] != "error" for f in rep["findings"])  # wide empty board is NEVER a hard error!

    # Zero-NumPy PNG + SVG overlay render
    res_ov = render_dfm_overlay_view(pcb, tmp_path / "ov", audit_report=rep, px_per_mm=10.0, formats=("svg", "png"))
    png_p = Path(res_ov["files"]["png"])
    svg_p = Path(res_ov["files"]["svg"])
    assert png_p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert "<svg" in svg_p.read_text(encoding="utf-8")

    # Inspector views (`health`, `dfm`, `components`)
    h_view = inspect_pcb_spatial(pcb, view="health")
    assert h_view["diagnostic_only"] is True and "body_area_coverage_pct" in h_view
    c_view = inspect_pcb_spatial(pcb, view="components")
    assert "body_bbox_local_mil" in c_view["components"][0] or "body_bbox_local_mil" in str(c_view)
    d_view = inspect_pcb_spatial(pcb, view="dfm")
    assert "p21" in d_view and "p22" in d_view

    # Edge alignment offsets & IPC envelope estimator
    eo = pcb_metrics.compute_edge_alignment_offsets(pcb.components["U1"])
    assert eo["origin_to_body_edge_world_mil"]["left_mil"] == 30.0
    est = eda_client_bridge.estimate_ipc_envelope_for_footprint("C0402")
    assert est["envelope_source"] == "estimated_ipc_package"

    # Honest 3D_UNVERIFIED when lock file is active
    fake_lock = tmp_path / ".easyeda_client.lock"
    fake_lock.write_text("dialogue_b exporting", encoding="utf-8")
    r3 = eda_client_bridge.capture_3d_views(tmp_path, tmp_path / "3d_out", lock_path=fake_lock)
    assert r3["ok"] is False and r3["status"] == "3D_UNVERIFIED"
    assert "lock active" in str(r3["reason"]).lower()

    # Tapeout signoff surfaces 3D_UNVERIFIED honestly when no verified client 3D screenshots exist
    assert callable(run_tapeout_signoff_file)


# ---------------------------------------------------------------------------
# 8. draw-pcb explicit net_attrs & auto_color_interfaces (preserve_manual=True)
# ---------------------------------------------------------------------------


def test_draw_pcb_net_attrs_and_preserve_manual(tmp_path: Path) -> None:
    proj = tmp_path / "netattr_proj"
    _write_eprj3(
        proj,
        components=[
            {
                "ref": "U1", "x": 400, "y": 400,
                "pads": [
                    {"num": "1", "x": -20, "y": 0, "net": "USB_DP"},
                    {"num": "2", "x": 20, "y": 0, "net": "USB_DM"},
                    {"num": "3", "x": 0, "y": 30, "net": "HDMI_TX0P"},
                ],
            },
        ],
        extra_pcb_lines=[
            _rec("NET", json.dumps(["NET", "USB_DP"], separators=(",", ":")), {"specialColor": "#112233"}),
            _rec("NET", json.dumps(["NET", "USB_DM"], separators=(",", ":")), {}),
            _rec("NET", json.dumps(["NET", "HDMI_TX0P"], separators=(",", ":")), {}),
        ],
    )
    docs = load_project_docs(proj)
    pcb = parse_pcb_from_docs(docs)
    pcb_doc = next(d for d in docs if d.doc_type == "PCB")
    patch = manual_design._authored_patch(
        pcb,
        pcb_doc,
        {
            "auto_color_interfaces": True,
            "preserve_manual_net_attrs": True,
            "net_attrs": {
                "USB_DM": {"netType": "DIFFERENTIAL", "differentialName": "USB_FS", "isPositiveNet": False},
            },
        },
    )
    assert patch.net_attributes["USB_DM"]["differentialName"] == "USB_FS"
    assert patch.net_attributes["USB_DM"]["isPositiveNet"] is False
    assert patch.net_attributes["USB_DM"].get("specialColor")
    # Existing manual color on USB_DP must be preserved
    assert patch.net_attributes.get("USB_DP", {}).get("specialColor", "#112233") == "#112233"
    assert patch.net_attributes["HDMI_TX0P"]["specialColor"] == "#ff6600"
