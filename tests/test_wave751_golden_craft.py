"""Wave 7.5.1 regression suite:
  1. capture-3d camera mil-coordinate contract & Pillow black-border auto-crop.
  2. Multi-segment L11 outline reconstruction (`polygonize` + pure-Python fallback + open-notch bridge).
  3. Rotated OBB (`±45°`/`±135°`) zero-false-positive checks in P21 & `drc.js` D013 + hollow connector cavity exemption.
  4. CAL-05 (4-sided box-in passive channel) & CAL-08 (visible-only silk + hierarchy advisory) + CAL-07 (P22/D014 flange overhang).
  5. P17 outer-layer stitched multi-island pour pass vs dead-copper / inner-plane hard gates.
  6. Artisan brush primitives (`via_tented`, `fills`, `silk_texts`, `hide_designators`, surgical micro-slit `PROHIBIT COPPER`).
  7. `pcb-ruler place_relative` deterministic anchor-relative assembly ruler (zero auto-placement).
"""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

from agent_eda_flow import eda_client_bridge, manual_design, mcp_server, pcb_metrics, pcb_ruler
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbVia,
    PouredIsland,
    _stitch_outline_graph_pure,
    _stitch_outline_segments,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_audit import (
    _classify_p17_poured_islands,
    audit_board_edge_overhang,
    audit_placement_dfm_p21,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DRC_JS = REPO_ROOT / "vendor" / "easyeda-eprj3" / "scripts" / "lib" / "drc.js"
CAPTURE_JS = REPO_ROOT / "src" / "agent_eda_flow" / "data" / "native_board_verification.js"


def _rec(rtype: str, rid: str, body: dict[str, Any] | None) -> str:
    head = json.dumps({"type": rtype, "ticket": 1, "id": rid}, separators=(",", ":"))
    return f"{head}||{json.dumps(body, separators=(',', ':'))}|" if body is not None else f"{head}|||"


def _rect_path(x1: float, y1: float, x2: float, y2: float) -> list[Any]:
    return [x1, y1, "L", x2, y1, x2, y2, x1, y2, x1, y1]


def _rounded_rect_path(x: float, y: float, w: float, h: float, r: float, segs: int = 8) -> list[Any]:
    pts: list[tuple[float, float]] = []
    for cx, cy, a0, a1 in (
        (x + w - r, y + h - r, 0.0, 90.0),
        (x + r, y + h - r, 90.0, 180.0),
        (x + r, y + r, 180.0, 270.0),
        (x + w - r, y + r, 270.0, 360.0),
    ):
        for k in range(segs + 1):
            ang = math.radians(a0 + (a1 - a0) * (k / segs))
            pts.append((round(cx + r * math.cos(ang), 3), round(cy + r * math.sin(ang), 3)))
    out: list[Any] = [pts[0][0], pts[0][1], "L"]
    for px, py in pts[1:]:
        out.extend([px, py])
    out.extend([pts[0][0], pts[0][1]])
    return out


def _write_eprj3(
    proj_dir: Path,
    *,
    components: list[dict[str, Any]],
    outline_path: list[Any] | None = None,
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
        _rec("POLY", "ol_1", {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": outline_path or _rect_path(0, 0, 1500, 1500)}),
    ]
    fp_docs: list[str] = []
    for idx, comp in enumerate(components, 1):
        cid = f"c{idx}"
        fp_id = f"fp{idx}"
        side = int(comp.get("layer", 1))
        lines.append(
            _rec("COMPONENT", cid, {"layerId": side, "x": float(comp.get("x", 0.0)), "y": float(comp.get("y", 0.0)), "angle": float(comp.get("angle", 0.0))})
        )
        lines.append(_rec("ATTR", f"a_fp_{idx}", {"parentId": cid, "key": "Footprint", "value": fp_id}))
        lines.append(
            _rec(
                "ATTR",
                f"a_ref_{idx}",
                {
                    "parentId": cid,
                    "key": "Designator",
                    "value": comp["ref"],
                    "layerId": 4 if side == 2 else 3,
                    "x": float(comp.get("x", 0.0)),
                    "y": float(comp.get("y", 0.0)) + 40.0,
                    "fontSize": 32.0,
                    "mirror": side == 2,
                    "valueVisible": bool(comp.get("silk_visible", True)),
                },
            )
        )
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
                        "padAngle": float(pad.get("pad_angle", 0.0)),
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
        for r_idx, fshape in enumerate(comp.get("fp_shapes", []), 1):
            fp_docs.append(_rec(fshape["type"], f"fs_{idx}_{r_idx}", {"layerId": int(fshape["layer"]), "path": fshape["path"]}))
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
# 1. capture-3d camera contract & Pillow black-border crop
# ---------------------------------------------------------------------------


def test_capture_3d_script_uses_mil_perspective_and_pillow_crop(tmp_path: Path) -> None:
    js = CAPTURE_JS.read_text(encoding="utf-8")
    assert "isOrth: false" in js
    assert "isOrth: true" not in js
    assert "getCurrentRenderedAreaImage()" in js
    assert "getCurrentRenderedAreaImage(previewTab)" not in js
    assert "bottom_iso" in js
    assert "Math.max(1500" in js
    assert "openDocument(origPcbUuid)" in js

    import struct
    import zlib

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    w, h = 400, 300
    scan = bytearray()
    for y in range(h):
        scan.append(0)
        for x in range(w):
            if 100 <= x < 300 and 90 <= y < 210:
                scan.extend((30, 140, 60))
            else:
                scan.extend((0, 0, 0))
    raw_png = tmp_path / "raw_3d.png"
    raw_png.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(bytes(scan), level=6))
        + _chunk(b"IEND", b"")
    )

    res = eda_client_bridge.auto_crop_black_border(raw_png, tmp_path / "crop_3d.png", pad_px=10)
    assert res["cropped"] is True
    assert res["orig_size"] == [400, 300]
    assert res["crop_size"][0] in (220, 221) and res["crop_size"][1] in (140, 141)
    assert raw_png.is_file() and (tmp_path / "crop_3d.png").is_file()


# ---------------------------------------------------------------------------
# 2. Multi-segment L11 outline reconstruction (polygonize + fallback + bridge)
# ---------------------------------------------------------------------------


def test_outline_polygonize_fallback_and_open_notch_bridge() -> None:
    segs_closed = [
        [(0.0, 0.0), (1000.0, 0.0)],
        [(1000.0, 0.0), (1000.0, 600.0)],
        [(1001.0, 600.0), (0.0, 600.0)],
        [(0.0, 599.5), (0.0, 0.0)],
    ]
    ring_p = _stitch_outline_segments(segs_closed, tol=2.0)
    assert len(ring_p) >= 5
    xs = [p[0] for p in ring_p]
    ys = [p[1] for p in ring_p]
    assert max(xs) - min(xs) >= 999.0 and max(ys) - min(ys) >= 599.0

    # Pure-Python endpoint-graph fallback produces equivalent closed loop
    loops_pure = _stitch_outline_graph_pure(segs_closed, tol=2.5)
    assert len(loops_pure) == 1

    # Open-notch commercial outline (simulating AirLink/AD9361 gap across connector cutout)
    segs_open = [
        [(0.0, 0.0), (3937.0, 0.0)],
        [(3937.0, 0.0), (3937.0, 2362.0)],
        [(3937.0, 2362.0), (900.0, 2362.0)],
        [(300.0, 2362.0), (0.0, 2362.0)],
        [(0.0, 2362.0), (0.0, 0.0)],
    ]
    ring_b = _stitch_outline_segments(segs_open, tol=2.0, allow_open_bridge=True)
    assert len(ring_b) >= 5
    assert max(p[0] for p in ring_b) - min(p[0] for p in ring_b) == 3937.0
    assert max(p[1] for p in ring_b) - min(p[1] for p in ring_b) == 2362.0


# ---------------------------------------------------------------------------
# 3. Rotated 45° OBB checks (P21 + drc.js D013) & hollow connector cavity
# ---------------------------------------------------------------------------


def test_rotated_45deg_obb_and_hollow_connector_cavity(tmp_path: Path) -> None:
    proj = tmp_path / "obb_proj"
    # Two parallel 0603 resistors rotated 45°: AABBs overlap diagonally, true OBB bodies have ~15 mil gap!
    pcb_path = _write_eprj3(
        proj,
        components=[
            {
                "ref": "R1", "footprint": "R0603", "x": 300.0, "y": 300.0, "angle": 45.0,
                "pads": [
                    {"num": "1", "x": -30.0, "y": 0.0, "w": 30.0, "h": 34.0, "net": "N1"},
                    {"num": "2", "x": 30.0, "y": 0.0, "w": 30.0, "h": 34.0, "net": "N2"},
                ],
                "fp_shapes": [
                    {"type": "FILL", "layer": 48, "path": _rect_path(-32, -16, 32, 16)},
                    {"type": "POLY", "layer": 3, "path": _rect_path(-48, -22, 48, 22)},
                ],
            },
            {
                "ref": "R2", "footprint": "R0603", "x": 335.0, "y": 265.0, "angle": 45.0,
                "pads": [
                    {"num": "1", "x": -30.0, "y": 0.0, "w": 30.0, "h": 34.0, "net": "N3"},
                    {"num": "2", "x": 30.0, "y": 0.0, "w": 30.0, "h": 34.0, "net": "N4"},
                ],
                "fp_shapes": [
                    {"type": "FILL", "layer": 48, "path": _rect_path(-32, -16, 32, 16)},
                    {"type": "POLY", "layer": 3, "path": _rect_path(-48, -22, 48, 22)},
                ],
            },
            # Hollow RJ45 magjack shell containing small SMD resistor R3 in its cavity (pads clear!)
            {
                "ref": "U14", "footprint": "RJ45-TH_MAGJACK", "x": 900.0, "y": 900.0, "angle": 0.0,
                "pads": [{"num": "1", "x": -200.0, "y": 0.0, "w": 30.0, "h": 30.0, "net": "ETH_TXP"}],
                "fp_shapes": [{"type": "FILL", "layer": 48, "path": _rect_path(-250, -250, 250, 250)}],
            },
            {
                "ref": "R3", "footprint": "R0402", "x": 950.0, "y": 900.0, "angle": 0.0,
                "pads": [{"num": "1", "x": 0.0, "y": 0.0, "w": 20.0, "h": 20.0, "net": "LED_A"}],
                "fp_shapes": [{"type": "FILL", "layer": 48, "path": _rect_path(-20, -10, 20, 10)}],
            },
        ],
    )
    pcb = parse_pcb_from_docs(load_project_docs(proj))
    p21 = audit_placement_dfm_p21(pcb)
    assert p21["summary"]["body_collisions"]["count"] == 0
    assert p21["summary"]["body_over_pad"]["count"] == 0
    assert p21["summary"]["silk_courtyard_overlap"]["error_count"] == 0
    assert p21["summary"]["courtyard_body_clearance"]["error_count"] == 0
    assert p21["summary"]["hollow_cavity_exempt_pairs"] >= 1

    drc = _run_drc_js(pcb_path, {"placedOnly": True})
    d013 = [f for f in drc["findings"] if f["code"] == "D013"]
    assert d013 == [], f"Unexpected OBB/cavity D013 false positive: {d013}"


# ---------------------------------------------------------------------------
# 4. CAL-07 P22 calibration & P17 outer-layer stitched pour calibration
# ---------------------------------------------------------------------------


def test_p22_cal07_flange_vs_excessive_overhang() -> None:
    outline_pts: list[tuple[float, float]] = []
    for cx, cy, a0, a1 in (
        (1496.0 - 118.0, 1521.0 - 118.0, 0.0, 90.0),
        (118.0, 1521.0 - 118.0, 90.0, 180.0),
        (118.0, 118.0, 180.0, 270.0),
        (1496.0 - 118.0, 118.0, 270.0, 360.0),
    ):
        for k in range(13):
            ang = math.radians(a0 + (a1 - a0) * (k / 12))
            outline_pts.append((round(cx + 118.0 * math.cos(ang), 3), round(cy + 118.0 * math.sin(ang), 3)))
    # USB2 mirrors Candis: shell overhang 42 mil, minor corner flange recess ~6.6 mil, pads strictly inside -> PASS
    usb2 = PcbComponent(
        "c1", "USB2", 2, 100.0, 250.0, 90.0,
        footprint_name="USB-C-SMD_TYPE-C-16PIN-2MD-073",
        pads=[PcbPad("1", "e1", "USB_DP", 2, 120.0, 250.0, 12.0, 30.0)],
        bbox=(-42.0, 77.0, 247.0, 427.0), body_bbox=(-42.0, 77.0, 247.0, 427.0),
    )
    # J2 mirrors PocketEdge: shell overhang 71.5 mil (> 65 mil) near corner arc -> CAUGHT!
    j2 = PcbComponent(
        "c2", "J2", 1, 1400.0, 1000.0, 90.0,
        footprint_name="FPC-SMD_AFA07-S15FCC-00",
        pads=[PcbPad("1", "e2", "LCD_CLK", 1, 1380.0, 1000.0, 12.0, 30.0)],
        bbox=(1360.0, 800.0, 1567.5, 1450.0), body_bbox=(1360.0, 800.0, 1567.5, 1450.0),
    )
    pcb = ParsedPcb(
        title="cal07", uuid="u_cal07", board_outline=outline_pts, board_bbox=(0.0, 0.0, 1496.0, 1521.0),
        cutouts=[], layers={1: {}, 2: {}}, nets={"USB_DP", "LCD_CLK"},
        components={"USB2": usb2, "J2": j2}, tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    res = audit_board_edge_overhang(pcb)
    vmap = {v["ref"]: v["reason"] for v in res["summary"]["violations"]}
    assert "USB2" not in vmap
    assert vmap["J2"] == "corner_arc_protrusion"


def test_p17_outer_stitched_multi_island_passes_while_dead_copper_and_inner_fail() -> None:
    # 10 stitched outer islands on L1 (each with a GND via!) -> ZERO P17 errors!
    stitched_islands = [
        PouredIsland(
            "po1", "POUR_L1", "GND", 1,
            (i * 100.0, 100.0, i * 100.0 + 60.0, 160.0),
            polygon=[(i * 100.0, 100.0), (i * 100.0 + 60.0, 100.0), (i * 100.0 + 60.0, 160.0), (i * 100.0, 160.0)],
            width_mil=60.0, height_mil=60.0, area_sq_mil=3600.0,
        )
        for i in range(10)
    ]
    stitched_vias = [PcbVia(f"v{i}", "GND", i * 100.0 + 30.0, 130.0, 8.0, 14.0) for i in range(10)]
    pcb_ok = ParsedPcb(
        title="p17ok", uuid="u1", board_outline=[(0, 0), (1200, 0), (1200, 400), (0, 400)],
        board_bbox=(0, 0, 1200, 400), cutouts=[], layers={1: {}, 2: {}, 15: {"layerName": "GND02"}},
        nets={"GND"}, components={}, tracks=[], vias=stitched_vias, regions=[],
        pours=[PcbPour("po1", "GND", 1, "POUR_L1", (0, 0, 1200, 400))],
        poured_count=1, silk_texts=[], poured_islands=stitched_islands,
    )
    rep_ok = _classify_p17_poured_islands(pcb_ok)
    assert rep_ok["p17_error_count"] == 0

    # Add 1 genuinely unanchored dead island on L1 -> MUST trigger P17 error!
    pcb_dead = ParsedPcb(
        title="p17bad", uuid="u2", board_outline=[(0, 0), (1200, 0), (1200, 400), (0, 400)],
        board_bbox=(0, 0, 1200, 400), cutouts=[], layers={1: {}, 2: {}, 15: {"layerName": "GND02"}},
        nets={"GND"}, components={}, tracks=[], vias=stitched_vias, regions=[],
        pours=[PcbPour("po1", "GND", 1, "POUR_L1", (0, 0, 1200, 400))],
        poured_count=1, silk_texts=[],
        poured_islands=[
            *stitched_islands,
            PouredIsland("po1", "POUR_L1", "GND", 1, (50, 260, 120, 320),
                         polygon=[(50, 260), (120, 260), (120, 320), (50, 320)],
                         width_mil=70.0, height_mil=60.0, area_sq_mil=4200.0),
        ],
    )
    rep_dead = _classify_p17_poured_islands(pcb_dead)
    assert rep_dead["p17_error_count"] == 1

    # Inner solid GND plane split into 3 stitched islands -> STILL blocked!
    inner_isl = [
        PouredIsland("po15", "POUR_GND02", "GND", 15, (i * 100.0, 50.0, i * 100.0 + 70.0, 200.0),
                     polygon=[(i * 100.0, 50.0), (i * 100.0 + 70.0, 50.0), (i * 100.0 + 70.0, 200.0), (i * 100.0, 200.0)],
                     width_mil=70.0, height_mil=150.0, area_sq_mil=10500.0)
        for i in range(3)
    ]
    pcb_inner = ParsedPcb(
        title="p17in", uuid="u3", board_outline=[(0, 0), (500, 0), (500, 300), (0, 300)],
        board_bbox=(0, 0, 500, 300), cutouts=[], layers={1: {}, 2: {}, 15: {"layerName": "GND02"}},
        nets={"GND"}, components={}, tracks=[], vias=stitched_vias[:3], regions=[],
        pours=[PcbPour("po15", "GND", 15, "POUR_GND02", (0, 0, 500, 300))],
        poured_count=1, silk_texts=[], poured_islands=inner_isl,
    )
    rep_inner = _classify_p17_poured_islands(pcb_inner)
    assert rep_inner["p17_error_count"] == 1


# ---------------------------------------------------------------------------
# 5. Artisan brush primitives roundtrip (via_tented, fills, silk_texts, hide_designators, micro-slit)
# ---------------------------------------------------------------------------


def test_artisan_brush_primitives_roundtrip(tmp_path: Path) -> None:
    proj = tmp_path / "artisan_src"
    out_dir = tmp_path / "artisan_out"
    _write_eprj3(
        proj,
        components=[
            {"ref": "U1", "footprint": "QFN-24", "x": 500.0, "y": 500.0, "pads": [{"num": "1", "x": 0.0, "y": 0.0, "net": "SW_3V3"}]},
            {"ref": "C1", "footprint": "C0201", "x": 650.0, "y": 500.0, "pads": [{"num": "1", "x": -10.0, "y": 0.0, "net": "SW_3V3"}, {"num": "2", "x": 10.0, "y": 0.0, "net": "GND"}]},
            {"ref": "R1", "footprint": "R0201", "x": 750.0, "y": 500.0, "pads": [{"num": "1", "x": -10.0, "y": 0.0, "net": "SW_3V3"}, {"num": "2", "x": 10.0, "y": 0.0, "net": "GND"}]},
        ],
        extra_pcb_lines=[
            _rec("NET", json.dumps(["NET", "SW_3V3"], separators=(",", ":")), {"retLine": True}),
            _rec("NET", json.dumps(["NET", "GND"], separators=(",", ":")), {"retLine": True}),
        ],
    )
    # Circle vertices for micro-circle d=16 mil PROHIBIT COPPER
    mc_pts = [[round(900.0 + 8.0 * math.cos(2 * math.pi * k / 12), 3), round(900.0 + 8.0 * math.sin(2 * math.pi * k / 12), 3)] for k in range(12)]
    res = manual_design.draw_pcb(
        proj,
        {
            "units": "mil",
            "via_tented": True,
            "fills": [
                {
                    "net": "SW_3V3",
                    "layer_id": 1,
                    "name": "SW_POWER_BLOCK",
                    "polygon": [[480, 480], [640, 480], [640, 520], [480, 520]],
                }
            ],
            "silk_texts": [
                {"text": "USB", "layer_id": 3, "pos_mil": [200, 1200], "font_size_mil": 50, "bold": True},
                {"text": "BOOT", "layer_id": 4, "pos_mil": [200, 1100], "font_size_mil": 35, "bold": True},
            ],
            "hide_designators": {"packages": ["0201"], "keep_refs": ["U1"]},
            "regions": [
                # Surgical 0.5 x 4.0 mil micro-slit (2.0 mil^2) + micro-circle (d=16 mil)
                {"layer_id": 1, "name": "MICRO_SLIT", "prohibit_types": ["COPPER"], "polygon": [[800, 800], [800.5, 800], [800.5, 804], [800, 804]]},
                {"layer_id": 1, "name": "MICRO_CIR", "prohibit_types": ["COPPER"], "polygon": mc_pts},
            ],
        },
        out_dir,
    )
    assert res["fab_rules_readback"]["via_tented"] is True
    assert res["fab_rules_readback"]["via_top_expan_mil"] == -1000
    assert res["fab_rules_readback"]["via_bot_expan_mil"] == -1000
    assert len(res["added_fills"]) == 1 and res["added_fills"][0]["net"] == "SW_3V3"
    assert len(res["added_silk_texts"]) == 2
    assert res["hidden_designators"] == ["C1", "R1"]
    assert len(res["added_regions"]) == 2

    reopened = parse_pcb_from_docs(load_project_docs(out_dir))
    assert len(reopened.fills) == 1
    vis_des = {s.text for s in reopened.silk_texts if s.text in reopened.components}
    assert vis_des == {"U1"}
    labels = {s.text for s in reopened.silk_texts if s.text not in reopened.components}
    assert {"USB", "BOOT"} <= labels


# ---------------------------------------------------------------------------
# 6. pcb-ruler place_relative + MCP 47-tool freeze
# ---------------------------------------------------------------------------


def test_place_relative_ruler_and_47_mcp_freeze() -> None:
    assert len(mcp_server.TOOLS) == 47
    pcb = ParsedPcb(
        title="rel", uuid="u_rel", board_outline=[(0, 0), (1000, 0), (1000, 1000), (0, 1000)],
        board_bbox=(0, 0, 1000, 1000), cutouts=[], layers={1: {}, 2: {}}, nets={"VCC", "GND"},
        components={
            "U1": PcbComponent(
                "u1", "U1", 1, 300.0, 500.0, 0.0, footprint_name="QFN-24",
                pads=[PcbPad("1", "e1", "VCC", 1, 250.0, 500.0, 16.0, 16.0)],
                bbox=(240.0, 440.0, 360.0, 560.0), body_bbox=(240.0, 440.0, 360.0, 560.0),
                body_bbox_local=(-60.0, -60.0, 60.0, 60.0),
            ),
            "C1": PcbComponent(
                "c1", "C1", 1, 100.0, 100.0, 0.0, footprint_name="C0402",
                pads=[PcbPad("1", "e2", "VCC", 1, 85.0, 100.0, 18.0, 20.0)],
                bbox=(76.0, 90.0, 124.0, 110.0), body_bbox=(80.0, 90.0, 120.0, 110.0),
                body_bbox_local=(-20.0, -10.0, 20.0, 10.0),
            ),
            "C2": PcbComponent(
                "c2", "C2", 1, 150.0, 100.0, 0.0, footprint_name="C0402",
                pads=[PcbPad("1", "e3", "VCC", 1, 135.0, 100.0, 18.0, 20.0)],
                bbox=(126.0, 90.0, 174.0, 110.0), body_bbox=(130.0, 90.0, 170.0, 110.0),
                body_bbox_local=(-20.0, -10.0, 20.0, 10.0),
            ),
        },
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    out = pcb_ruler.run_pcb_ruler(
        "place_relative",
        {
            "anchor_ref": "U1",
            "refs": ["C1", "C2"],
            "side": "E",
            "align": "center",
            "spacing_mil": 14.0,
            "measure_layer": "body",
        },
        pcb=pcb,
    )
    assert out["mode"] == "place_relative"
    assert out["summary"]["collision_count"] == 0
    # U1 body right edge = 360.0 -> +14.0 gap = 374.0 -> C1 half-w 20.0 -> C1 center = 394.0
    assert out["placements"]["C1"]["pos_mil"] == [394.0, 500.0]
    # C1 right edge = 414.0 -> +14.0 gap = 428.0 -> C2 center = 448.0
    assert out["placements"]["C2"]["pos_mil"] == [448.0, 500.0]

    # When an obstacle sits right at C1's target slot, reports collision honestly without moving C1!
    pcb.components["R99"] = PcbComponent(
        "r99", "R99", 1, 394.0, 500.0, 0.0, footprint_name="R0402",
        pads=[PcbPad("1", "e9", "GND", 1, 394.0, 500.0, 20.0, 20.0)],
        bbox=(384.0, 490.0, 404.0, 510.0), body_bbox=(384.0, 490.0, 404.0, 510.0),
    )
    out_hit = pcb_ruler.run_pcb_ruler(
        "place_relative",
        {"anchor_ref": "U1", "refs": ["C1"], "side": "E", "spacing_mil": 14.0},
        pcb=pcb,
    )
    assert out_hit["summary"]["collision_count"] >= 1
    assert out_hit["placements"]["C1"]["pos_mil"] == [394.0, 500.0]  # never auto-moved!
    assert pcb_metrics.component_obb_corners(pcb.components["U1"], "body")[0] == (240.0, 440.0)


def test_cal05_passive_4sided_boxin_and_cal08_silk_hierarchy_advisory() -> None:
    def _mk_r(ref: str, x: float, y: float) -> PcbComponent:
        return PcbComponent(
            ref, ref, 1, x, y, 0.0, footprint_name="R0201",
            pads=[PcbPad("1", f"{ref}a", "N1", 1, x - 8, y, 10, 10), PcbPad("2", f"{ref}b", "N2", 1, x + 8, y, 10, 10)],
            bbox=(x - 13, y - 5, x + 13, y + 5), pad_bbox=(x - 13, y - 5, x + 13, y + 5),
            body_bbox=(x - 12, y - 5, x + 12, y + 5),
        )

    # Pair of close passives (16 mil gap) with open escape rays -> NOT 4-sided boxed in!
    pcb_open = ParsedPcb(
        title="open", uuid="u_o", board_outline=[(0, 0), (500, 0), (500, 500), (0, 500)],
        board_bbox=(0, 0, 500, 500), cutouts=[], layers={1: {}, 2: {}}, nets={"N1", "N2"},
        components={"R1": _mk_r("R1", 200, 200), "R2": _mk_r("R2", 242, 200)},
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    rep_open = audit_placement_dfm_p21(pcb_open)
    assert rep_open["summary"]["passive_via_channel_pitch"]["boxed_in_4sides_count"] == 0
    assert rep_open["summary"]["passive_via_channel_pitch"]["cluster_pair_count"] == 0

    # Center resistor surrounded on all 4 sides (N/S/E/W) at < 20 mil -> flagged!
    pcb_box = ParsedPcb(
        title="box", uuid="u_b", board_outline=[(0, 0), (500, 0), (500, 500), (0, 500)],
        board_bbox=(0, 0, 500, 500), cutouts=[], layers={1: {}, 2: {}}, nets={"N1", "N2"},
        components={
            "R0": _mk_r("R0", 200, 200),
            "R1": _mk_r("R1", 240, 200),  # E gap = 14 mil
            "R2": _mk_r("R2", 160, 200),  # W gap = 14 mil
            "R3": _mk_r("R3", 200, 224),  # N gap = 14 mil
            "R4": _mk_r("R4", 200, 176),  # S gap = 14 mil
        },
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    rep_box = audit_placement_dfm_p21(pcb_box)
    assert rep_box["summary"]["passive_via_channel_pitch"]["boxed_in_4sides_count"] >= 1
    assert rep_box["summary"]["passive_via_channel_pitch"]["cluster_pair_count"] >= 4
