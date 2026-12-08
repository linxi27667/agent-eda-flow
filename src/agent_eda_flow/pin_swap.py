"""MCU Four-Edge Zero-Crossing Pin-Swap Optimizer & Firmware Sync (`v0.7.0`).

Eliminates PCB ratsnest tangles BEFORE routing by solving cyclic angular assignment
between swappable MCU perimeter pins and surrounding peripheral destinations:

  1. Protects all non-swappable hardware rails & dedicated pins (`GND/VCC/VDD/VCAP/
     NRST/BOOT/SWD/OSC/XTAL/RF/ANT/USB/ETH`) automatically;
  2. Computes exact geometric ratsnest segment crossings and Manhattan HPWL across
     the four MCU edges (`NORTH / SOUTH / EAST / WEST`);
  3. Evaluates all 4 MCU orientations (`0° / 90° / 180° / 270°`) + exact cyclic angular
     matching on swappable pins to eliminate crossings and minimize wirelength;
  4. Renders a high-contrast side-by-side Before/After Ratsnest SVG (`pin_swap_diff.svg`)
     marking every eliminated crossing, and optionally emits an updated C11 `board_pins.h`.
"""

from __future__ import annotations

import html
import math
import re
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from .handoff import write_handoff_files

FIXED_PIN_NET_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VSSA|VDDA.*|VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|"
    r"VCAP.*|NRST|RESET|BOOT\d*|SWDIO|SWCLK|SWO|JTAG.*|HSE.*|LSE.*|XTAL.*|OSC.*|"
    r"ANT_.*|RF_.*|USB_D[PMN].*|ETH_.*|RMII_.*|NC|DNC|3V3|5V|12V|24V|1V8)$",
    re.IGNORECASE,
)


def _edge_label(dx: float, dy: float) -> str:
    if abs(dx) >= abs(dy):
        return "EAST" if dx >= 0 else "WEST"
    return "NORTH" if dy >= 0 else "SOUTH"


def _ccw(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _segments_properly_cross(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
) -> tuple[float, float] | None:
    """Return intersection point `(ix, iy)` if open segments `(p1,p2)` and `(q1,q2)` strictly cross."""
    # Ignore shared endpoints
    for a in (p1, p2):
        for b in (q1, q2):
            if math.hypot(a[0] - b[0], a[1] - b[1]) < 1.0:
                return None

    d1 = _ccw(q1[0], q1[1], q2[0], q2[1], p1[0], p1[1])
    d2 = _ccw(q1[0], q1[1], q2[0], q2[1], p2[0], p2[1])
    d3 = _ccw(p1[0], p1[1], p2[0], p2[1], q1[0], q1[1])
    d4 = _ccw(p1[0], p1[1], p2[0], p2[1], q2[0], q2[1])

    if ((d1 > 1e-6 and d2 < -1e-6) or (d1 < -1e-6 and d2 > 1e-6)) and (
        (d3 > 1e-6 and d4 < -1e-6) or (d3 < -1e-6 and d4 > 1e-6)
    ):
        denom = (p1[0] - p2[0]) * (q1[1] - q2[1]) - (p1[1] - p2[1]) * (q1[0] - q2[0])
        if abs(denom) < 1e-9:
            return None
        t = ((p1[0] - q1[0]) * (q1[1] - q2[1]) - (p1[1] - q1[1]) * (q1[0] - q2[0])) / denom
        return (p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1]))
    return None


def _count_crossings(
    edges: list[tuple[tuple[float, float], tuple[float, float]]],
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    n = len(edges)
    for i in range(n):
        for j in range(i + 1, n):
            hit = _segments_properly_cross(edges[i][0], edges[i][1], edges[j][0], edges[j][1])
            if hit is not None:
                pts.append(hit)
    return pts


def _pick_mcu(pcb: ParsedPcb, mcu_des: str | None = None) -> PcbComponent:
    if mcu_des and mcu_des in pcb.components:
        return pcb.components[mcu_des]
    u_comps = [c for d, c in pcb.components.items() if d.upper().startswith("U")]
    pool = u_comps or list(pcb.components.values())
    if not pool:
        raise ValueError("No components found in PCB for pin-swap optimization")
    return max(pool, key=lambda c: (len(c.pads), c.designator))


def _rotate_pt(x: float, y: float, cx: float, cy: float, delta_deg: float) -> tuple[float, float]:
    rad = math.radians(delta_deg)
    dx, dy = x - cx, y - cy
    return (cx + dx * math.cos(rad) - dy * math.sin(rad), cy + dx * math.sin(rad) + dy * math.sin(rad))


def optimize_mcu_pin_swap(
    pcb: ParsedPcb,
    *,
    mcu_des: str | None = None,
    allow_rotation_search: bool = True,
) -> dict[str, Any]:
    """Solve optimal four-edge zero-crossing pin assignment for the target MCU on `pcb`."""
    mcu = _pick_mcu(pcb, mcu_des)
    mx, my = mcu.x, mcu.y

    # Map each non-MCU net to external destination centroids & component refs
    ext_targets: dict[str, list[tuple[float, float, str]]] = {}
    for des, comp in pcb.components.items():
        if des == mcu.designator:
            continue
        for p in comp.pads:
            if p.net:
                ext_targets.setdefault(p.net, []).append((p.x, p.y, des))

    swappable_pads: list[dict[str, Any]] = []
    fixed_pins: list[dict[str, Any]] = []

    for p in mcu.pads:
        net = (p.net or "").strip()
        if not net or FIXED_PIN_NET_RE.match(net) or net not in ext_targets:
            fixed_pins.append({"pin": p.num, "net": net or "NC", "edge": _edge_label(p.x - mx, p.y - my)})
            continue
        pts = ext_targets[net]
        tx = sum(x for x, _, _ in pts) / len(pts)
        ty = sum(y for _, y, _ in pts) / len(pts)
        refs = sorted({r for _, _, r in pts})
        swappable_pads.append(
            {
                "pin": p.num,
                "x": p.x,
                "y": p.y,
                "net": net,
                "tx": tx,
                "ty": ty,
                "refs": refs,
                "edge": _edge_label(p.x - mx, p.y - my),
            }
        )

    if len(swappable_pads) < 2:
        return {
            "ok": True,
            "pcb_title": pcb.title,
            "mcu_designator": mcu.designator,
            "swappable_count": len(swappable_pads),
            "fixed_pins_preserved": len(fixed_pins),
            "recommended_mcu_rotation_delta_deg": 0,
            "before_crossings": 0,
            "after_crossings": 0,
            "crossings_eliminated_pct": 0.0,
            "before_hpwl_mil": 0.0,
            "after_hpwl_mil": 0.0,
            "hpwl_saved_pct": 0.0,
            "swap_table": [],
            "_render_data": None,
        }

    # Baseline metrics before swap
    before_edges = [((sp["x"], sp["y"]), (sp["tx"], sp["ty"])) for sp in swappable_pads]
    before_cross_pts = _count_crossings(before_edges)
    before_hpwl = sum(abs(sp["x"] - sp["tx"]) + abs(sp["y"] - sp["ty"]) for sp in swappable_pads)

    rot_candidates = (0, 90, 180, 270) if allow_rotation_search else (0,)
    best_solution: dict[str, Any] | None = None

    # Sort target nets once by counter-clockwise bearing around MCU centroid
    target_items = [
        {
            "net": sp["net"],
            "tx": sp["tx"],
            "ty": sp["ty"],
            "refs": sp["refs"],
            "theta": math.atan2(sp["ty"] - my, sp["tx"] - mx),
        }
        for sp in swappable_pads
    ]
    target_items.sort(key=lambda t: t["theta"])

    m = len(swappable_pads)
    for rot_deg in rot_candidates:
        rot_pads = []
        for sp in swappable_pads:
            rx, ry = _rotate_pt(sp["x"], sp["y"], mx, my, float(rot_deg))
            rot_pads.append(
                {
                    "pin": sp["pin"],
                    "old_net": sp["net"],
                    "x": rx,
                    "y": ry,
                    "edge": _edge_label(rx - mx, ry - my),
                    "theta": math.atan2(ry - my, rx - mx),
                }
            )
        rot_pads.sort(key=lambda rp: rp["theta"])

        # Try all M cyclic shifts of the sorted target bearings against sorted perimeter pads
        for shift in range(m):
            cand_pairs = []
            cand_edges = []
            cand_hpwl = 0.0
            for idx in range(m):
                rp = rot_pads[idx]
                tgt = target_items[(idx + shift) % m]
                cand_pairs.append((rp, tgt))
                cand_edges.append(((rp["x"], rp["y"]), (tgt["tx"], tgt["ty"])))
                cand_hpwl += abs(rp["x"] - tgt["tx"]) + abs(rp["y"] - tgt["ty"])

            cross_pts = _count_crossings(cand_edges)
            # Small tie-breaker preferring 0-deg rotation when crossings & HPWL are close
            rot_tie = 0.0 if rot_deg == 0 else 15.0
            score = (len(cross_pts), round(cand_hpwl + rot_tie, 2))
            if best_solution is None or score < best_solution["score"]:
                best_solution = {
                    "score": score,
                    "rot_deg": rot_deg,
                    "pairs": cand_pairs,
                    "cross_pts": cross_pts,
                    "hpwl": cand_hpwl,
                }

    assert best_solution is not None
    after_cross_pts = best_solution["cross_pts"]
    after_hpwl = best_solution["hpwl"]
    best_rot = best_solution["rot_deg"]

    swap_table: list[dict[str, Any]] = []
    for rp, tgt in sorted(best_solution["pairs"], key=lambda pair: str(pair[0]["pin"])):
        swap_table.append(
            {
                "pin": rp["pin"],
                "edge": rp["edge"],
                "old_net": rp["old_net"],
                "new_net": tgt["net"],
                "changed": rp["old_net"] != tgt["net"] or best_rot != 0,
                "target_components": tgt["refs"],
                "target_edge": _edge_label(tgt["tx"] - mx, tgt["ty"] - my),
            }
        )

    cross_elim_pct = (
        round((len(before_cross_pts) - len(after_cross_pts)) / len(before_cross_pts) * 100.0, 1)
        if before_cross_pts
        else 0.0
    )
    hpwl_saved_pct = round((before_hpwl - after_hpwl) / before_hpwl * 100.0, 1) if before_hpwl > 0 else 0.0

    return {
        "ok": True,
        "pcb_title": pcb.title,
        "mcu_designator": mcu.designator,
        "swappable_count": m,
        "fixed_pins_preserved": len(fixed_pins),
        "recommended_mcu_rotation_delta_deg": best_rot,
        "before_crossings": len(before_cross_pts),
        "after_crossings": len(after_cross_pts),
        "crossings_eliminated_pct": cross_elim_pct,
        "before_hpwl_mil": round(before_hpwl, 1),
        "after_hpwl_mil": round(after_hpwl, 1),
        "hpwl_saved_pct": hpwl_saved_pct,
        "swaps_required": sum(1 for row in swap_table if row["old_net"] != row["new_net"]),
        "swap_table": swap_table,
        "_render_data": {
            "mcu": mcu,
            "before_swappable": swappable_pads,
            "before_cross_pts": before_cross_pts,
            "after_pairs": best_solution["pairs"],
            "after_cross_pts": after_cross_pts,
        },
    }


def render_pin_swap_svg(pcb: ParsedPcb, result: dict[str, Any]) -> str:
    """Render side-by-side Before vs After MCU Four-Edge Ratsnest SVG highlighting eliminated crossings."""
    rdata = result.get("_render_data")
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw = max(bx2 - bx1, 400.0)
    bh = max(by2 - by1, 300.0)
    margin = max(bw, bh) * 0.08
    vx1, vy1 = bx1 - margin, by1 - margin
    vw, vh = bw + 2 * margin, bh + 2 * margin

    canvas_w = 1440
    header_h = 74
    panel_w = 696
    panel_h = 560
    gap = 16
    total_h = header_h + panel_h + 120

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{total_h}" viewBox="0 0 {canvas_w} {total_h}">',
        '<rect width="100%" height="100%" fill="#091118"/>',
        f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#111C26"/>',
        f'<text x="24" y="30" fill="#F8FAFC" font-family="Segoe UI, sans-serif" font-size="19" font-weight="bold">'
        f'agent-eda-flow MCU Four-Edge Zero-Crossing Pin-Swap — {html.escape(pcb.title)} ({html.escape(result["mcu_designator"])})</text>',
        f'<text x="24" y="54" fill="#94A3B8" font-family="Consolas, monospace" font-size="13">'
        f'Crossings: {result["before_crossings"]} -&gt; {result["after_crossings"]} (-{result["crossings_eliminated_pct"]}%) | '
        f'HPWL: {result["before_hpwl_mil"]} -&gt; {result["after_hpwl_mil"]} mil (-{result["hpwl_saved_pct"]}%) | '
        f'Fixed Rails Preserved: {result["fixed_pins_preserved"]} | Swaps: {result["swaps_required"]}</text>',
    ]

    badge_col = "#10B981" if result["after_crossings"] == 0 else "#F59E0B"
    badge_txt = f"ZERO CROSSINGS ({result['before_crossings']} -> 0)" if result["after_crossings"] == 0 else f"REDUCED ({result['before_crossings']} -> {result['after_crossings']})"
    svg.append(f'<rect x="{canvas_w - 300}" y="18" width="276" height="38" rx="6" fill="{badge_col}" fill-opacity="0.16" stroke="{badge_col}" stroke-width="1.8"/>')
    svg.append(f'<text x="{canvas_w - 162}" y="42" text-anchor="middle" fill="{badge_col}" font-family="Consolas, monospace" font-size="14" font-weight="bold">{html.escape(badge_txt)}</text>')

    scale = min((panel_w - 48) / vw, (panel_h - 68) / vh)
    panels = [
        ("BEFORE PIN-SWAP — Tangled Ratsnest", "#EF4444", 16, header_h + gap, False),
        ("AFTER PIN-SWAP — Four-Edge Zero-Crossing Fanout", "#10B981", 16 + panel_w + gap, header_h + gap, True),
    ]

    for title, accent, px0, py0, is_after in panels:
        ox = px0 + (panel_w - vw * scale) / 2.0
        oy = py0 + 36 + (panel_h - 46 - vh * scale) / 2.0

        def tx(x: float, _ox: float = ox) -> float:
            return _ox + (x - vx1) * scale

        def ty(y: float, _oy: float = oy) -> float:
            return _oy + (vy1 + vh - y) * scale

        svg.append(f'<rect x="{px0}" y="{py0}" width="{panel_w}" height="{panel_h}" rx="8" fill="#0E1720" stroke="#1E293B"/>')
        svg.append(f'<rect x="{px0}" y="{py0}" width="{panel_w}" height="32" rx="8" fill="#132230"/>')
        svg.append(f'<circle cx="{px0 + 16}" cy="{py0 + 16}" r="5" fill="{accent}"/>')
        svg.append(f'<text x="{px0 + 28}" y="{py0 + 21}" fill="#E2E8F0" font-family="Segoe UI, sans-serif" font-size="13" font-weight="bold">{html.escape(title)}</text>')

        # Board & components
        svg.append(f'<rect x="{tx(bx1):.1f}" y="{ty(by2):.1f}" width="{bw * scale:.1f}" height="{bh * scale:.1f}" fill="#10231C" stroke="#34D399" stroke-width="1.5"/>')
        for des, comp in pcb.components.items():
            cx1, cy1, cx2, cy2 = comp.bbox
            is_mcu = des == result["mcu_designator"]
            fill = "#1E293B" if is_mcu else "#16202A"
            stroke = "#38BDF8" if is_mcu else "#64748B"
            svg.append(
                f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(4.0, (cx2 - cx1) * scale):.1f}" height="{max(4.0, (cy2 - cy1) * scale):.1f}" fill="{fill}" stroke="{stroke}" stroke-width="{2.0 if is_mcu else 1.0}"/>'
            )
            svg.append(
                f'<text x="{tx(comp.x):.1f}" y="{ty(comp.y) + 4:.1f}" text-anchor="middle" fill="#F8FAFC" font-family="Consolas, monospace" font-size="{12 if is_mcu else 9.5}" font-weight="bold">{html.escape(des)}</text>'
            )

        if rdata:
            if not is_after:
                for sp in rdata["before_swappable"]:
                    svg.append(
                        f'<line x1="{tx(sp["x"]):.1f}" y1="{ty(sp["y"]):.1f}" x2="{tx(sp["tx"]):.1f}" y2="{ty(sp["ty"]):.1f}" stroke="#F97316" stroke-width="2.0" stroke-opacity="0.82"/>'
                    )
                    svg.append(f'<circle cx="{tx(sp["x"]):.1f}" cy="{ty(sp["y"]):.1f}" r="3.5" fill="#FBBF24"/>')
                for cxp, cyp in rdata["before_cross_pts"]:
                    px, py = tx(cxp), ty(cyp)
                    svg.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="8" fill="#EF4444" fill-opacity="0.25" stroke="#EF4444" stroke-width="1.8"/>')
                    svg.append(f'<line x1="{px - 4:.1f}" y1="{py - 4:.1f}" x2="{px + 4:.1f}" y2="{py + 4:.1f}" stroke="#FF4D4D" stroke-width="2"/>')
                    svg.append(f'<line x1="{px + 4:.1f}" y1="{py - 4:.1f}" x2="{px - 4:.1f}" y2="{py + 4:.1f}" stroke="#FF4D4D" stroke-width="2"/>')
            else:
                for rp, tgt in rdata["after_pairs"]:
                    svg.append(
                        f'<line x1="{tx(rp["x"]):.1f}" y1="{ty(rp["y"]):.1f}" x2="{tx(tgt["tx"]):.1f}" y2="{ty(tgt["ty"]):.1f}" stroke="#22D3EE" stroke-width="2.2" stroke-opacity="0.9"/>'
                    )
                    svg.append(f'<circle cx="{tx(rp["x"]):.1f}" cy="{ty(rp["y"]):.1f}" r="3.5" fill="#34D399"/>')

    # Footer swap summary
    fy = header_h + panel_h + gap * 2
    svg.append(f'<rect x="16" y="{fy}" width="{canvas_w - 32}" height="82" rx="8" fill="#0F1A24" stroke="#1E293B"/>')
    swaps = [r for r in result["swap_table"] if r["old_net"] != r["new_net"]]
    summary_line = ", ".join(f"Pin {r['pin']}({r['edge']}): {r['old_net']} -> {r['new_net']}" for r in swaps[:6])
    svg.append(
        f'<text x="32" y="{fy + 28}" fill="#34D399" font-family="Segoe UI, sans-serif" font-size="13.5" font-weight="bold">'
        f'Optimal Pin-Swap Plan (MCU Rotation Delta: {result["recommended_mcu_rotation_delta_deg"]} deg):</text>'
    )
    svg.append(
        f'<text x="32" y="{fy + 56}" fill="#E2E8F0" font-family="Consolas, monospace" font-size="12">'
        f'{html.escape((summary_line or "Already optimal (0 swaps needed)")[:170])}</text>'
    )
    svg.append("</svg>")
    return "\n".join(svg)


def run_pin_swap_file(
    project_path: Path,
    *,
    mcu_des: str | None = None,
    pcb_title: str | None = None,
    svg_out: Path | None = None,
    handoff_dir: Path | None = None,
    project_name: str = "pinswap_board",
    allow_rotation_search: bool = True,
) -> dict[str, Any]:
    """Run four-edge MCU pin-swap optimization on `.eprj3`/`.epro2`/`.epcb2`, optionally emitting SVG & synced C11 `board_pins.h`."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    res = optimize_mcu_pin_swap(pcb, mcu_des=mcu_des, allow_rotation_search=allow_rotation_search)

    if svg_out is not None:
        svg_out.parent.mkdir(parents=True, exist_ok=True)
        svg_out.write_text(render_pin_swap_svg(pcb, res), encoding="utf-8")
        res["svg_out"] = str(svg_out.resolve())

    if handoff_dir is not None:
        enet = extract_enet_from_project(project_path)
        swap_by_pin = {str(r["pin"]): r["new_net"] for r in res["swap_table"]}
        mcu_id = res["mcu_designator"]
        comps = enet.get("components")
        if isinstance(comps, dict) and mcu_id in comps and isinstance(comps[mcu_id], dict):
            pins_map = comps[mcu_id].get("pins")
            if isinstance(pins_map, dict):
                for pnum, new_net in swap_by_pin.items():
                    if pnum in pins_map:
                        if isinstance(pins_map[pnum], dict):
                            pins_map[pnum]["net"] = new_net
                        else:
                            pins_map[pnum] = new_net
        ho = write_handoff_files(enet, handoff_dir, project_name=project_name, mcu_des=mcu_id)
        res["handoff_files"] = ho["files"]

    res.pop("_render_data", None)
    return res
