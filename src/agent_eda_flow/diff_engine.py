"""Hardware Git PR Revision Diff & Red/Green Visual PCB Overlay Engine (`agent-eda diff`).

Inspired by `INTI-CMNB/KiBot` & `yaqwsx/KiKit` revision diffing, purpose-built for EasyEDA Pro
(`.eprj3` folders and `.epro2` archives):
  1. Netlist & BOM Diff: added/removed components, changed Value/MPN/LCSC/Footprint, and pin-net rewires;
  2. Physical PCB Diff: moved/rotated components (`>= 5 mil` or `>= 1 deg`), added/removed copper tracks,
     and added/removed vias;
  3. Red/Green Visual Overlay SVG: unchanged copper in muted slate (`#334155`), removed copper/vias in
     bright red (`#EF4444`), added copper/vias in bright green (`#10B981`), and moved components in amber (`#FACC15`).
"""

from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbTrack,
    PcbVia,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)


def _index_enet_by_des(enet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    by_des: dict[str, dict[str, Any]] = {}
    for _cid, comp in (enet.get("components") or {}).items():
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        if not des:
            continue
        pins: dict[str, str] = {}
        for pno, pinfo in (comp.get("pinInfoMap") or {}).items():
            net = str(pinfo.get("net") or "").strip()
            if net:
                pins[str(pno)] = net
        by_des[des] = {
            "value": str(props.get("Value") or "").strip(),
            "mpn": str(props.get("Manufacturer Part") or "").strip(),
            "lcsc": str(props.get("Supplier Part") or "").strip(),
            "footprint": str(props.get("FootprintName") or "").strip(),
            "pins": pins,
        }
    return by_des


def _track_key(t: PcbTrack) -> tuple[int, str, int, int, int, int, int]:
    p1 = (round(t.x1), round(t.y1))
    p2 = (round(t.x2), round(t.y2))
    if p2 < p1:
        p1, p2 = p2, p1
    return (t.layer_id, t.net, p1[0], p1[1], p2[0], p2[1], round(t.width))


def _via_key(v: PcbVia) -> tuple[str, int, int, int, int]:
    return (v.net, round(v.x), round(v.y), round(v.via_d), round(v.hole_d))


def render_pcb_diff_svg(
    old_pcb: ParsedPcb,
    new_pcb: ParsedPcb,
    removed_tracks: list[PcbTrack],
    added_tracks: list[PcbTrack],
    unchanged_tracks: list[PcbTrack],
    removed_vias: list[PcbVia],
    added_vias: list[PcbVia],
    moved_refs: set[str],
    added_refs: set[str],
    removed_refs: set[str],
) -> str:
    """Render a Red/Green hardware PR diff overlay SVG."""
    bx1 = min(old_pcb.board_bbox[0], new_pcb.board_bbox[0])
    by1 = min(old_pcb.board_bbox[1], new_pcb.board_bbox[1])
    bx2 = max(old_pcb.board_bbox[2], new_pcb.board_bbox[2])
    by2 = max(old_pcb.board_bbox[3], new_pcb.board_bbox[3])
    bw = max(bx2 - bx1, 400.0)
    bh = max(by2 - by1, 300.0)
    margin = max(bw, bh) * 0.06
    vx1, vy1 = bx1 - margin, by1 - margin
    vw, vh = bw + 2 * margin, bh + 2 * margin

    canvas_w = 1280
    header_h = 72
    footer_h = 54
    board_h = max(480, min(960, int(canvas_w * (vh / vw))))
    scale = min((canvas_w - 80) / vw, (board_h - 60) / vh)
    ox = (canvas_w - vw * scale) / 2.0
    oy = (board_h - vh * scale) / 2.0
    total_h = header_h + board_h + footer_h

    def tx(x: float) -> float:
        return ox + (x - vx1) * scale

    def ty(y: float) -> float:
        return oy + (vy1 + vh - y) * scale

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{total_h}" viewBox="0 0 {canvas_w} {total_h}">',
        '<rect width="100%" height="100%" fill="#091016"/>',
        f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#111C26"/>',
        f'<text x="24" y="28" fill="#F8FAFC" font-family="Segoe UI, sans-serif" font-size="18" font-weight="bold">'
        f'agent-eda-flow Hardware Revision Diff — {html.escape(old_pcb.title)} → {html.escape(new_pcb.title)}</text>',
        f'<text x="24" y="52" fill="#94A3B8" font-family="Consolas, monospace" font-size="13">'
        f'+{len(added_refs)} / -{len(removed_refs)} / ~{len(moved_refs)} Parts | '
        f'+{len(added_tracks)} / -{len(removed_tracks)} Tracks | '
        f'+{len(added_vias)} / -{len(removed_vias)} Vias</text>',
        f'<g transform="translate(0, {header_h})">',
    ]

    if len(new_pcb.board_outline) >= 3:
        pts_str = " ".join(f"{tx(px):.1f},{ty(py):.1f}" for px, py in new_pcb.board_outline)
        svg.append(f'<polygon points="{pts_str}" fill="#0E1B18" stroke="#475569" stroke-width="2"/>')
    else:
        svg.append(
            f'<rect x="{tx(bx1):.1f}" y="{ty(by2):.1f}" width="{bw * scale:.1f}" height="{bh * scale:.1f}" fill="#0E1B18" stroke="#475569" stroke-width="2"/>'
        )

    # 1. Unchanged tracks in muted slate
    for t in unchanged_tracks:
        sw = max(0.7, min(3.5, t.width * scale))
        svg.append(
            f'<line x1="{tx(t.x1):.1f}" y1="{ty(t.y1):.1f}" x2="{tx(t.x2):.1f}" y2="{ty(t.y2):.1f}" '
            f'stroke="#334155" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="0.55"/>'
        )

    # 2. Removed tracks in bright Red (#EF4444)
    for t in removed_tracks:
        sw = max(1.4, min(5.0, t.width * scale))
        svg.append(
            f'<line x1="{tx(t.x1):.1f}" y1="{ty(t.y1):.1f}" x2="{tx(t.x2):.1f}" y2="{ty(t.y2):.1f}" '
            f'stroke="#EF4444" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="0.88"/>'
        )

    # 3. Added tracks in bright Green (#10B981)
    for t in added_tracks:
        sw = max(1.4, min(5.0, t.width * scale))
        svg.append(
            f'<line x1="{tx(t.x1):.1f}" y1="{ty(t.y1):.1f}" x2="{tx(t.x2):.1f}" y2="{ty(t.y2):.1f}" '
            f'stroke="#10B981" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="0.92"/>'
        )

    # 4. Removed / Added vias
    for v in removed_vias:
        vr = max(2.2, (v.via_d / 2.0) * scale)
        svg.append(f'<circle cx="{tx(v.x):.1f}" cy="{ty(v.y):.1f}" r="{vr:.1f}" fill="none" stroke="#EF4444" stroke-width="1.8"/>')
    for v in added_vias:
        vr = max(2.2, (v.via_d / 2.0) * scale)
        svg.append(f'<circle cx="{tx(v.x):.1f}" cy="{ty(v.y):.1f}" r="{vr:.1f}" fill="#10B981" fill-opacity="0.9"/>')

    # 5. Component boxes (Removed=Red dashed, Added=Green, Moved=Amber, Unchanged=subtle)
    for des, comp in old_pcb.components.items():
        if des in removed_refs:
            cx1, cy1, cx2, cy2 = comp.bbox
            svg.append(
                f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(3.0, (cx2 - cx1) * scale):.1f}" '
                f'height="{max(3.0, (cy2 - cy1) * scale):.1f}" fill="#EF4444" fill-opacity="0.16" stroke="#EF4444" stroke-width="1.6" stroke-dasharray="3,2"/>'
            )

    for des, comp in new_pcb.components.items():
        cx1, cy1, cx2, cy2 = comp.bbox
        if des in added_refs:
            col, sw, fop = "#10B981", "1.8", "0.18"
        elif des in moved_refs:
            col, sw, fop = "#FACC15", "1.8", "0.14"
        else:
            col, sw, fop = "#475569", "0.7", "0.0"
        svg.append(
            f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(2.5, (cx2 - cx1) * scale):.1f}" '
            f'height="{max(2.5, (cy2 - cy1) * scale):.1f}" fill="{col}" fill-opacity="{fop}" stroke="{col}" stroke-width="{sw}"/>'
        )
        if des in (added_refs | moved_refs):
            svg.append(
                f'<text x="{tx(comp.x):.1f}" y="{ty(comp.y) + 3:.1f}" text-anchor="middle" fill="{col}" '
                f'font-family="Consolas, monospace" font-size="10" font-weight="bold">{html.escape(des)}</text>'
            )

    svg.append("</g>")
    fy0 = header_h + board_h
    svg.append(f'<rect x="0" y="{fy0}" width="{canvas_w}" height="{footer_h}" fill="#0F172A"/>')
    svg.append(
        f'<text x="24" y="{fy0 + 32}" fill="#E2E8F0" font-family="Consolas, monospace" font-size="13">'
        f'Legend: [GREEN #10B981] Added Copper/Vias/Parts   [RED #EF4444] Removed Copper/Vias/Parts   '
        f'[AMBER #FACC15] Moved/Rotated Parts   [SLATE] Unchanged</text>'
    )
    svg.append("</svg>")
    return "\n".join(svg)


def diff_projects(old_path: Path, new_path: Path, svg_out: Path | None = None) -> dict[str, Any]:
    """Compare two `.eprj3` or `.epro2` hardware snapshots (netlist + BOM + PCB layout/routing)."""
    old_enet = extract_enet_from_project(old_path)
    new_enet = extract_enet_from_project(new_path)
    old_by_des = _index_enet_by_des(old_enet)
    new_by_des = _index_enet_by_des(new_enet)

    old_set = set(old_by_des)
    new_set = set(new_by_des)
    added_parts = sorted(new_set - old_set)
    removed_parts = sorted(old_set - new_set)

    changed_props: list[dict[str, Any]] = []
    pin_net_changes: list[dict[str, Any]] = []
    for des in sorted(old_set & new_set):
        o = old_by_des[des]
        n = new_by_des[des]
        prop_diffs: dict[str, list[str]] = {}
        for k in ("value", "mpn", "lcsc", "footprint"):
            if o[k] != n[k]:
                prop_diffs[k] = [o[k], n[k]]
        if prop_diffs:
            changed_props.append({"designator": des, "changes": prop_diffs})
        all_pins = sorted(set(o["pins"]) | set(n["pins"]))
        for pno in all_pins:
            op = o["pins"].get(pno, "")
            np = n["pins"].get(pno, "")
            if op != np:
                pin_net_changes.append({"designator": des, "pin": pno, "old_net": op, "new_net": np})

    pcb_diff: dict[str, Any] | None = None
    old_docs = load_project_docs(old_path)
    new_docs = load_project_docs(new_path)
    has_old_pcb = any(d.doc_type == "PCB" for d in old_docs)
    has_new_pcb = any(d.doc_type == "PCB" for d in new_docs)

    if has_old_pcb and has_new_pcb:
        old_pcb = parse_pcb_from_docs(old_docs)
        new_pcb = parse_pcb_from_docs(new_docs)

        moved_components: list[dict[str, Any]] = []
        moved_refs: set[str] = set()
        for des in sorted(set(old_pcb.components) & set(new_pcb.components)):
            oc = old_pcb.components[des]
            nc = new_pcb.components[des]
            shift_mil = math.hypot(nc.x - oc.x, nc.y - oc.y)
            rot_diff = abs((nc.angle - oc.angle + 180.0) % 360.0 - 180.0)
            if shift_mil >= 5.0 or rot_diff >= 1.0 or oc.layer_id != nc.layer_id:
                moved_refs.add(des)
                moved_components.append(
                    {
                        "designator": des,
                        "shift_mil": round(shift_mil, 1),
                        "old_xy": [round(oc.x, 1), round(oc.y, 1)],
                        "new_xy": [round(nc.x, 1), round(nc.y, 1)],
                        "old_angle": oc.angle,
                        "new_angle": nc.angle,
                    }
                )

        old_tracks_by_k: dict[tuple[Any, ...], list[PcbTrack]] = {}
        for t in old_pcb.tracks:
            old_tracks_by_k.setdefault(_track_key(t), []).append(t)

        added_tracks: list[PcbTrack] = []
        unchanged_tracks: list[PcbTrack] = []
        for t in new_pcb.tracks:
            k = _track_key(t)
            bucket = old_tracks_by_k.get(k)
            if bucket:
                bucket.pop()
                unchanged_tracks.append(t)
            else:
                added_tracks.append(t)
        removed_tracks = [t for rem in old_tracks_by_k.values() for t in rem]

        old_vias_by_k: dict[tuple[Any, ...], list[PcbVia]] = {}
        for v in old_pcb.vias:
            old_vias_by_k.setdefault(_via_key(v), []).append(v)

        added_vias: list[PcbVia] = []
        for v in new_pcb.vias:
            k = _via_key(v)
            bucket = old_vias_by_k.get(k)
            if bucket:
                bucket.pop()
            else:
                added_vias.append(v)
        removed_vias = [v for rem in old_vias_by_k.values() for v in rem]

        changed_nets = sorted({t.net for t in added_tracks + removed_tracks if t.net})
        pcb_diff = {
            "moved_components_count": len(moved_components),
            "added_tracks_count": len(added_tracks),
            "removed_tracks_count": len(removed_tracks),
            "unchanged_tracks_count": len(unchanged_tracks),
            "added_vias_count": len(added_vias),
            "removed_vias_count": len(removed_vias),
            "rerouted_nets": changed_nets[:50],
            "moved_components": moved_components[:80],
        }
        if svg_out is not None:
            svg_out.parent.mkdir(parents=True, exist_ok=True)
            svg_text = render_pcb_diff_svg(
                old_pcb=old_pcb,
                new_pcb=new_pcb,
                removed_tracks=removed_tracks,
                added_tracks=added_tracks,
                unchanged_tracks=unchanged_tracks,
                removed_vias=removed_vias,
                added_vias=added_vias,
                moved_refs=moved_refs,
                added_refs=set(added_parts),
                removed_refs=set(removed_parts),
            )
            svg_out.write_text(svg_text, encoding="utf-8")
            pcb_diff["diff_svg"] = str(svg_out.resolve())

    return {
        "old_path": str(old_path),
        "new_path": str(new_path),
        "netlist_diff": {
            "added_components": added_parts,
            "removed_components": removed_parts,
            "property_changes_count": len(changed_props),
            "pin_net_changes_count": len(pin_net_changes),
            "property_changes": changed_props[:80],
            "pin_net_changes": pin_net_changes[:120],
        },
        "pcb_diff": pcb_diff,
    }
