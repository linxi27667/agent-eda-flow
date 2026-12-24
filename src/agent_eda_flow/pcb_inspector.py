"""AI-First Spatial PCB X-Ray Inspector & Multi-Rail Power Plane Splitter (`v3.19`).

Built to empower strong AI models rather than constrain them:
  1. `inspect_pcb_spatial`: zero-guesswork spatial X-ray over any `.eprj3`/`.epro2`/`.epcb2` PCB
     (power rail pad clusters in mm/mil, net lengths & unrouted pins, component bounding boxes,
     rebuilt `POURED` copper islands, and arbitrary rectangular region obstacle queries).
  2. `plan_split_power_planes`: multi-rail inner power plane (L4 on 6L+, L3 on 4L) and optional
     isolated `AGND` ground island synthesizer using EasyEDA Pro V4's native `POUR.order` priority
     auto-subtraction — plus split-seam high-speed signal crossing audit.
"""

from __future__ import annotations

import collections
import math
import re
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    active_copper_layers,
    inset_board_polygon,
    load_project_docs,
    parse_pcb_from_docs,
    point_in_polygon,
)
from .pcb_writer import PourSpec
from .signoff_engine import HIGH_SPEED_NET_RE, analyze_poured_islands_and_stitching

MIL_TO_MM = 0.0254

_POWER_RAIL_RE = re.compile(
    r"(^|_)(VDD|VCC|VBUS|AVCC|AVDD|DVDD|PVDD|VSYS|VBAT|VIN|VOUT|VREG|3V3|5V|1V8|1V5|1V2|2V8|12V|24V|V3P3|V5P0)",
    re.IGNORECASE,
)
_NON_PLANE_PWR_SUFFIX_RE = re.compile(
    r"(^(ADC|DAC|AUD|MIC|LINE|HP|SPK)_|_(SW|LX|BOOT|BST|FB|ADJ|COMP|EN|PG|PGOOD|SNS|SENSE|DET|MON|RAW|PROT|TVS|FUSE|CHRG|STAT|P|N)$|IN_RAW)",
    re.IGNORECASE,
)
_GND_NET_RE = re.compile(r"^(GND|AGND|PGND|DGND|VSS|GNDA|GNDD|CHASSIS_GND|EARTH)$", re.IGNORECASE)


def _is_power_plane_candidate(net_name: str) -> bool:
    u = (net_name or "").strip().upper()
    if not u or _GND_NET_RE.match(u):
        return False
    if not _POWER_RAIL_RE.search(u):
        return False
    if _NON_PLANE_PWR_SUFFIX_RE.search(u):
        return False
    return True


def _chamfered_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    chamfer: float = 25.0,
) -> list[tuple[float, float]]:
    """Build a clean 45-deg chamfered 8-vertex island polygon (matches official EasyEDA Pro V4 split pours)."""
    w, h = x2 - x1, y2 - y1
    c = round(min(chamfer, w * 0.18, h * 0.18), 2)
    if c < 8.0:
        return [
            (round(x1, 2), round(y1, 2)),
            (round(x2, 2), round(y1, 2)),
            (round(x2, 2), round(y2, 2)),
            (round(x1, 2), round(y2, 2)),
        ]
    return [
        (round(x1 + c, 2), round(y1, 2)),
        (round(x2 - c, 2), round(y1, 2)),
        (round(x2, 2), round(y1 + c, 2)),
        (round(x2, 2), round(y2 - c, 2)),
        (round(x2 - c, 2), round(y2, 2)),
        (round(x1 + c, 2), round(y2, 2)),
        (round(x1, 2), round(y2 - c, 2)),
        (round(x1, 2), round(y1 + c, 2)),
    ]


def _seg_intersects_seg(
    ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float
) -> tuple[float, float] | None:
    """Return intersection point if segments AB and CD properly intersect."""
    r_x, r_y = bx - ax, by - ay
    s_x, s_y = dx - cx, dy - cy
    denom = r_x * s_y - r_y * s_x
    if abs(denom) < 1e-9:
        return None
    qp_x, qp_y = cx - ax, cy - ay
    t = (qp_x * s_y - qp_y * s_x) / denom
    u = (qp_x * r_y - qp_y * r_x) / denom
    if 0.01 < t < 0.99 and 0.01 < u < 0.99:
        return (round(ax + t * r_x, 2), round(ay + t * r_y, 2))
    return None


def _seg_pt_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 < 1e-9 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def audit_pour_boundary_via_clearance(
    pcb: ParsedPcb,
    split_pours: list[PourSpec],
    *,
    clearance_mil: float = 9.0,
) -> list[dict[str, Any]]:
    """Detect EasyEDA Pro V4 outside-via boundary-pinch risks on custom split POUR polygons.

    In EasyEDA Pro V4, copper pours only carve anti-pads around foreign-net vias/THT pads whose
    center falls INSIDE the POUR outline. A foreign via sitting strictly OUTSIDE a POUR edge at
    distance `r < dist < r + clearance` can cause a 0.4–4.0 mil native Clearance Error!
    """
    risks: list[dict[str, Any]] = []
    for pr in split_pours:
        if pr.force_rect or len(pr.polygon) < 3:
            continue
        pts = list(pr.polygon)
        n_pts = len(pts)
        for v in (*pcb.vias, *pcb.footprint_vias):
            if v.net == pr.net:
                continue
            if point_in_polygon(v.x, v.y, pts):
                continue
            md = min(_seg_pt_dist(v.x, v.y, pts[k][0], pts[k][1], pts[(k + 1) % n_pts][0], pts[(k + 1) % n_pts][1]) for k in range(n_pts))
            if md < (v.via_d / 2.0 + clearance_mil):
                risks.append(
                    {
                        "pour_name": pr.name,
                        "pour_net": pr.net,
                        "layer_id": pr.layer_id,
                        "object": "via",
                        "object_net": v.net,
                        "x_mm": round(v.x * MIL_TO_MM, 2),
                        "y_mm": round(v.y * MIL_TO_MM, 2),
                        "edge_dist_mil": round(md, 1),
                    }
                )
        for des, comp in pcb.components.items():
            for p in comp.pads:
                if p.layer_id != 12 or p.net == pr.net:
                    continue
                if point_in_polygon(p.x, p.y, pts):
                    continue
                md = min(_seg_pt_dist(p.x, p.y, pts[k][0], pts[k][1], pts[(k + 1) % n_pts][0], pts[(k + 1) % n_pts][1]) for k in range(n_pts))
                if md < (max(p.width, p.height) / 2.0 + clearance_mil):
                    risks.append(
                        {
                            "pour_name": pr.name,
                            "pour_net": pr.net,
                            "layer_id": pr.layer_id,
                            "object": f"tht:{des}.{p.num}",
                            "object_net": p.net,
                            "x_mm": round(p.x * MIL_TO_MM, 2),
                            "y_mm": round(p.y * MIL_TO_MM, 2),
                            "edge_dist_mil": round(md, 1),
                        }
                    )
    return risks


def audit_split_plane_seam_crossings(
    pcb: ParsedPcb,
    split_pours: list[PourSpec],
    *,
    adjacent_signal_layers: tuple[int, ...] | None = None,
) -> list[dict[str, Any]]:
    """Detect high-speed signal tracks on adjacent layers crossing a split power/ground island boundary."""
    if len(split_pours) < 2:
        return []
    power_lids = {int(pr.layer_id) for pr in split_pours}
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    if adjacent_signal_layers is None:
        # On 6L (JLC06161H-3313), L3 (16) sits 4.3 mil from L4 (17); on 4L, L4 (2) sits next to L3 (16).
        adj: set[int] = set()
        if 17 in power_lids and is_6plus:
            adj.add(16)
        if 16 in power_lids and not is_6plus:
            adj.add(2)
        adjacent_signal_layers = tuple(sorted(adj))
    if not adjacent_signal_layers:
        return []

    # Collect interior island boundary edges (ignore full-board background pour edges)
    bx1, by1, bx2, by2 = pcb.board_bbox
    seam_edges: list[tuple[str, int, float, float, float, float]] = []
    for pr in split_pours:
        pts = list(pr.polygon)
        if len(pts) < 3:
            continue
        for i in range(len(pts)):
            ax, ay = pts[i]
            bx, by = pts[(i + 1) % len(pts)]
            # Skip edges lying right on the outer board margin
            on_outer = (
                (abs(ax - bx1) < 40 and abs(bx - bx1) < 40)
                or (abs(ax - bx2) < 40 and abs(bx - bx2) < 40)
                or (abs(ay - by1) < 40 and abs(by - by1) < 40)
                or (abs(ay - by2) < 40 and abs(by - by2) < 40)
            )
            if not on_outer:
                seam_edges.append((pr.name, int(pr.layer_id), ax, ay, bx, by))

    crossings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, int]] = set()
    for tr in pcb.tracks:
        if tr.layer_id not in adjacent_signal_layers:
            continue
        if not tr.net or not HIGH_SPEED_NET_RE.search(tr.net):
            continue
        for pname, plid, sx1, sy1, sx2, sy2 in seam_edges:
            hit = _seg_intersects_seg(tr.x1, tr.y1, tr.x2, tr.y2, sx1, sy1, sx2, sy2)
            if hit is not None:
                key = (tr.net, pname, int(hit[0] // 20), int(hit[1] // 20))
                if key in seen:
                    continue
                seen.add(key)
                crossings.append(
                    {
                        "net": tr.net,
                        "signal_layer_id": tr.layer_id,
                        "plane_layer_id": plid,
                        "island_name": pname,
                        "x_mil": hit[0],
                        "y_mil": hit[1],
                        "x_mm": round(hit[0] * MIL_TO_MM, 2),
                        "y_mm": round(hit[1] * MIL_TO_MM, 2),
                    }
                )
    return crossings


def plan_split_power_planes(
    pcb: ParsedPcb,
    *,
    power_layer_id: int | None = None,
    min_pads: int = 6,
    island_margin_mil: float = 55.0,
    max_secondary_area_ratio: float = 0.68,
    include_agnd_island: bool = False,
    agnd_layer_id: int | None = None,
    explicit_secondary_nets: list[str] | None = None,
    fineness: int = 3,
    edge_inset_mil: float = 20.0,
) -> dict[str, Any]:
    """Synthesize multi-rail partitioned power-plane `PourSpec`s using EasyEDA Pro V4 `POUR.order` priority.

    The dominant main power rail fills the background (`order = 6`, clean 4-corner rect clipped to board
    outline), while localized secondary power domains (`VBUS_5V`, `AVCC_5V_AUD`, `VDDA_3V3_AUD`, `1V8`,
    `24V`, etc.) receive chamfered high-priority (`order = 0..4`) copper islands sorted smallest-area-first
    so EasyEDA Pro V4 natively subtracts higher-priority islands with exact DRC clearance and zero shorts.
    """
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    if power_layer_id is None:
        power_layer_id = 17 if (is_6plus and 17 in cu_layers) else (16 if 16 in cu_layers else 2)

    bx1, by1, bx2, by2 = pcb.board_bbox
    board_area = max(1.0, (bx2 - bx1) * (by2 - by1))
    clip_x1, clip_y1 = bx1 + edge_inset_mil, by1 + edge_inset_mil
    clip_x2, clip_y2 = bx2 - edge_inset_mil, by2 - edge_inset_mil
    full_poly = inset_board_polygon(pcb.board_outline, edge_inset_mil, bbox=pcb.board_bbox)

    # Gather pads per power/ground rail
    rail_pads: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for pad in comp.pads:
            if pad.net:
                rail_pads[pad.net].append((pad.x, pad.y))

    explicit_set = {n.strip().upper() for n in (explicit_secondary_nets or ()) if n.strip()}
    candidates: list[dict[str, Any]] = []
    for net, pts in rail_pads.items():
        if not (_is_power_plane_candidate(net) or net.upper() in explicit_set):
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        rx1, ry1 = max(clip_x1, min(xs) - island_margin_mil), max(clip_y1, min(ys) - island_margin_mil)
        rx2, ry2 = min(clip_x2, max(xs) + island_margin_mil), min(clip_y2, max(ys) + island_margin_mil)
        area_ratio = ((rx2 - rx1) * (ry2 - ry1)) / board_area
        candidates.append(
            {
                "net": net,
                "pad_count": len(pts),
                "bbox_mil": (round(rx1, 2), round(ry1, 2), round(rx2, 2), round(ry2, 2)),
                "area_sq_mil": round((rx2 - rx1) * (ry2 - ry1), 1),
                "area_ratio": round(area_ratio, 3),
                "pts": pts,
            }
        )

    candidates.sort(key=lambda c: (-c["pad_count"], -c["area_ratio"], c["net"]))
    if not candidates:
        return {
            "power_layer_id": power_layer_id,
            "primary_net": None,
            "secondary_nets": [],
            "pours": [],
            "seam_crossings": [],
            "summary": "No power rails detected for power plane partitioning.",
        }

    primary = candidates[0]
    secondaries: list[dict[str, Any]] = []
    skipped_rails: list[dict[str, Any]] = []
    for cand in candidates[1:]:
        is_explicit = cand["net"].upper() in explicit_set
        if not is_explicit and cand["pad_count"] < min_pads:
            skipped_rails.append({"net": cand["net"], "pad_count": cand["pad_count"], "reason": f"pad_count < {min_pads} (better routed as wide trace)"})
            continue
        if not is_explicit and cand["area_ratio"] > max_secondary_area_ratio:
            skipped_rails.append({"net": cand["net"], "pad_count": cand["pad_count"], "area_ratio": cand["area_ratio"], "reason": "spans > 68% of board (overlaps primary plane too broadly; declare explicit custom polygon if needed)"})
            continue
        secondaries.append(cand)

    # Sort secondary islands smallest-area-first so smaller clean islands get lower `order` (higher priority)
    # and carve cleanly out of wider overlapping neighbors via EasyEDA Pro V4 native POUR.order!
    secondaries.sort(key=lambda c: (c["area_sq_mil"], -c["pad_count"], c["net"]))

    pours: list[PourSpec] = []
    island_reports: list[dict[str, Any]] = []
    for idx_s, sec in enumerate(secondaries):
        sx1, sy1, sx2, sy2 = sec["bbox_mil"]
        poly_s = _chamfered_rect(sx1, sy1, sx2, sy2, chamfer=25.0)
        pname = f"POUR_L{power_layer_id}_{sec['net']}"
        pours.append(
            PourSpec(
                net=sec["net"],
                layer_id=power_layer_id,
                polygon=poly_s,
                name=pname,
                order=idx_s,
                fineness=fineness,
                keep_island=False,
                force_rect=False,
            )
        )
        island_reports.append(
            {
                "name": pname,
                "net": sec["net"],
                "layer_id": power_layer_id,
                "role": "secondary_island",
                "order": idx_s,
                "pad_count": sec["pad_count"],
                "area_ratio": sec["area_ratio"],
                "bbox_mm": [round(v * MIL_TO_MM, 2) for v in (sx1, sy1, sx2, sy2)],
                "polygon_mm": [[round(px * MIL_TO_MM, 2), round(py * MIL_TO_MM, 2)] for px, py in poly_s],
            }
        )

    # Background primary power pour fills all remaining space on power_layer_id
    bg_order = len(secondaries) + 2
    bg_name = f"POUR_L{power_layer_id}_{primary['net']}"
    pours.append(
        PourSpec(
            net=primary["net"],
            layer_id=power_layer_id,
            polygon=full_poly,
            name=bg_name,
            order=bg_order,
            fineness=fineness,
            keep_island=False,
            force_rect=True,
        )
    )
    island_reports.append(
        {
            "name": bg_name,
            "net": primary["net"],
            "layer_id": power_layer_id,
            "role": "primary_background",
            "order": bg_order,
            "pad_count": primary["pad_count"],
            "area_ratio": 1.0,
            "bbox_mm": [round(v * MIL_TO_MM, 2) for v in (clip_x1, clip_y1, clip_x2, clip_y2)],
        }
    )

    # Optional isolated AGND island on an inner ground plane (e.g. L5=18 on 6L or L2=15)
    agnd_island_info = None
    if include_agnd_island and "AGND" in rail_pads and len(rail_pads["AGND"]) >= 8:
        ag_lid = agnd_layer_id if agnd_layer_id is not None else (18 if 18 in cu_layers else 15)
        apts = rail_pads["AGND"]
        ax1 = max(clip_x1, min(p[0] for p in apts) - island_margin_mil)
        ay1 = max(clip_y1, min(p[1] for p in apts) - island_margin_mil)
        ax2 = min(clip_x2, max(p[0] for p in apts) + island_margin_mil)
        ay2 = min(clip_y2, max(p[1] for p in apts) + island_margin_mil)
        apoly = _chamfered_rect(ax1, ay1, ax2, ay2, chamfer=30.0)
        aname = f"POUR_L{ag_lid}_AGND"
        pours.append(
            PourSpec(
                net="AGND",
                layer_id=ag_lid,
                polygon=apoly,
                name=aname,
                order=0,
                fineness=fineness,
                keep_island=False,
                force_rect=False,
            )
        )
        agnd_island_info = {
            "name": aname,
            "net": "AGND",
            "layer_id": ag_lid,
            "pad_count": len(apts),
            "bbox_mm": [round(v * MIL_TO_MM, 2) for v in (ax1, ay1, ax2, ay2)],
            "polygon_mm": [[round(px * MIL_TO_MM, 2), round(py * MIL_TO_MM, 2)] for px, py in apoly],
        }

    seam_crossings = audit_split_plane_seam_crossings(pcb, [pr for pr in pours if pr.layer_id == power_layer_id])
    boundary_pinch_risks = audit_pour_boundary_via_clearance(pcb, pours)
    return {
        "power_layer_id": power_layer_id,
        "primary_net": primary["net"],
        "secondary_nets": [s["net"] for s in secondaries],
        "islands": island_reports,
        "skipped_trace_rails": skipped_rails,
        "agnd_island": agnd_island_info,
        "seam_crossings": seam_crossings,
        "seam_crossing_count": len(seam_crossings),
        "boundary_pinch_risks": boundary_pinch_risks[:25],
        "boundary_pinch_risk_count": len(boundary_pinch_risks),
        "pours": pours,
    }


def inspect_pcb_spatial(
    pcb: ParsedPcb,
    *,
    view: str = "summary",
    net_filter: str | None = None,
    side_filter: str | None = None,
    rect_mm: tuple[float, float, float, float] | None = None,
    include_split_preview: bool = True,
) -> dict[str, Any]:
    """Spatial X-ray inspector giving AI Agents complete geometric visibility into any PCB."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    cu_layers = active_copper_layers(pcb)
    bw_mm = round((bx2 - bx1) * MIL_TO_MM, 2)
    bh_mm = round((by2 - by1) * MIL_TO_MM, 2)
    v = (view or "summary").strip().lower()

    if v == "islands":
        rep = analyze_poured_islands_and_stitching(pcb)
        rep["board_mm"] = [bw_mm, bh_mm]
        rep["copper_layers"] = cu_layers
        return rep

    if v == "power":
        rail_pads: dict[str, list[tuple[str, float, float]]] = collections.defaultdict(list)
        for des, comp in pcb.components.items():
            for pad in comp.pads:
                if pad.net and (_is_power_plane_candidate(pad.net) or _GND_NET_RE.match(pad.net)):
                    rail_pads[pad.net].append((des, pad.x, pad.y))
        poured_by_net: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for pr in pcb.pours:
            poured_by_net[pr.net].append(
                {
                    "name": pr.name,
                    "layer_id": pr.layer_id,
                    "bbox_mm": [round(c * MIL_TO_MM, 2) for c in pr.bbox],
                }
            )
        rails_out = []
        for net, items in sorted(rail_pads.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            xs = [it[1] for it in items]
            ys = [it[2] for it in items]
            vias_n = sum(1 for vi in (*pcb.vias, *pcb.footprint_vias) if vi.net == net)
            trks_n = sum(1 for tr in pcb.tracks if tr.net == net)
            rails_out.append(
                {
                    "net": net,
                    "kind": "ground" if _GND_NET_RE.match(net) else "power",
                    "pad_count": len(items),
                    "via_count": vias_n,
                    "track_count": trks_n,
                    "bbox_mm": [round(min(xs) * MIL_TO_MM, 2), round(min(ys) * MIL_TO_MM, 2), round(max(xs) * MIL_TO_MM, 2), round(max(ys) * MIL_TO_MM, 2)],
                    "centroid_mm": [round((sum(xs) / len(xs)) * MIL_TO_MM, 2), round((sum(ys) / len(ys)) * MIL_TO_MM, 2)],
                    "existing_pours": poured_by_net.get(net, []),
                }
            )
        out: dict[str, Any] = {
            "view": "power",
            "board_mm": [bw_mm, bh_mm],
            "copper_layers": cu_layers,
            "rails": rails_out,
        }
        if include_split_preview:
            sp = plan_split_power_planes(pcb)
            out["suggested_split_power_plan"] = {
                "power_layer_id": sp.get("power_layer_id"),
                "primary_net": sp.get("primary_net"),
                "secondary_nets": sp.get("secondary_nets", []),
                "islands": sp.get("islands", []),
                "skipped_trace_rails": sp.get("skipped_trace_rails", []),
                "seam_crossing_count": sp.get("seam_crossing_count", 0),
                "seam_crossings_sample": (sp.get("seam_crossings") or [])[:10],
            }
        return out

    if v == "components":
        sf = (side_filter or "").strip().lower()
        comps_out = []
        for des, comp in sorted(pcb.components.items()):
            side = "bottom" if comp.layer_id == 2 else "top"
            if sf and sf not in {side, str(comp.layer_id)}:
                continue
            cx1, cy1, cx2, cy2 = comp.bbox
            comps_out.append(
                {
                    "ref": des,
                    "side": side,
                    "x_mm": round(comp.x * MIL_TO_MM, 2),
                    "y_mm": round(comp.y * MIL_TO_MM, 2),
                    "w_mm": round((cx2 - cx1) * MIL_TO_MM, 2),
                    "h_mm": round((cy2 - cy1) * MIL_TO_MM, 2),
                    "angle": comp.angle,
                    "value": comp.value,
                    "mpn": comp.mpn,
                    "footprint": comp.footprint_name,
                    "pad_count": len(comp.pads),
                }
            )
        return {
            "view": "components",
            "board_mm": [bw_mm, bh_mm],
            "count": len(comps_out),
            "components": comps_out,
        }

    if v == "nets":
        nf = (net_filter or "").strip().upper()
        pads_by_net: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for des, comp in pcb.components.items():
            for p in comp.pads:
                if not p.net:
                    continue
                if nf and nf not in p.net.upper():
                    continue
                pads_by_net[p.net].append(
                    {"ref": f"{des}.{p.num}", "layer_id": p.layer_id, "x_mm": round(p.x * MIL_TO_MM, 2), "y_mm": round(p.y * MIL_TO_MM, 2)}
                )
        trk_by_net: dict[str, list[Any]] = collections.defaultdict(list)
        for tr in pcb.tracks:
            if tr.net and (not nf or nf in tr.net.upper()):
                trk_by_net[tr.net].append(tr)
        via_by_net: dict[str, int] = collections.Counter(v_i.net for v_i in (*pcb.vias, *pcb.footprint_vias) if v_i.net)

        nets_out = []
        for net, plist in sorted(pads_by_net.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            tlist = trk_by_net.get(net, [])
            total_len_mm = round(sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tlist) * MIL_TO_MM, 2)
            by_lid = dict(collections.Counter(t.layer_id for t in tlist))
            entry: dict[str, Any] = {
                "net": net,
                "pad_count": len(plist),
                "track_count": len(tlist),
                "via_count": via_by_net.get(net, 0),
                "length_mm": total_len_mm,
                "tracks_by_layer": by_lid,
            }
            if nf:
                entry["pads"] = plist
            nets_out.append(entry)
        return {
            "view": "nets",
            "filter": net_filter,
            "count": len(nets_out),
            "nets": nets_out[:120] if not nf else nets_out,
        }

    if v == "timing":
        from .hs_router import audit_pcb_timing_and_diff_pairs

        return audit_pcb_timing_and_diff_pairs(pcb)

    if v == "aesthetics":
        from .hs_router import audit_pcb_routing_aesthetics

        return audit_pcb_routing_aesthetics(pcb)

    if v == "region":
        if rect_mm is None:
            raise ValueError("view='region' requires rect_mm=(x1, y1, x2, y2)")
        rx1, ry1, rx2, ry2 = (c / MIL_TO_MM for c in rect_mm)
        rx1, rx2 = min(rx1, rx2), max(rx1, rx2)
        ry1, ry2 = min(ry1, ry2), max(ry1, ry2)

        comps_in = []
        pads_in = []
        for des, comp in sorted(pcb.components.items()):
            cx1, cy1, cx2, cy2 = comp.bbox
            if not (cx2 < rx1 or cx1 > rx2 or cy2 < ry1 or cy1 > ry2):
                comps_in.append({"ref": des, "side": "bottom" if comp.layer_id == 2 else "top", "x_mm": round(comp.x * MIL_TO_MM, 2), "y_mm": round(comp.y * MIL_TO_MM, 2), "angle": comp.angle})
            for p in comp.pads:
                if rx1 <= p.x <= rx2 and ry1 <= p.y <= ry2:
                    pads_in.append({"ref": f"{des}.{p.num}", "net": p.net, "layer_id": p.layer_id, "x_mm": round(p.x * MIL_TO_MM, 2), "y_mm": round(p.y * MIL_TO_MM, 2)})
        tracks_in = [
            {"id": tr.track_id, "net": tr.net, "layer_id": tr.layer_id, "width_mil": round(tr.width, 2), "p1_mm": [round(tr.x1 * MIL_TO_MM, 2), round(tr.y1 * MIL_TO_MM, 2)], "p2_mm": [round(tr.x2 * MIL_TO_MM, 2), round(tr.y2 * MIL_TO_MM, 2)]}
            for tr in pcb.tracks
            if not (max(tr.x1, tr.x2) < rx1 or min(tr.x1, tr.x2) > rx2 or max(tr.y1, tr.y2) < ry1 or min(tr.y1, tr.y2) > ry2)
        ]
        vias_in = [
            {"id": vi.via_id, "net": vi.net, "x_mm": round(vi.x * MIL_TO_MM, 2), "y_mm": round(vi.y * MIL_TO_MM, 2), "via_d_mil": vi.via_d, "hole_d_mil": vi.hole_d}
            for vi in (*pcb.vias, *pcb.footprint_vias)
            if rx1 <= vi.x <= rx2 and ry1 <= vi.y <= ry2
        ]
        regions_in = [
            {"id": rg.region_id, "name": rg.name, "layer_id": rg.layer_id, "prohibit": rg.prohibit_types}
            for rg in pcb.regions
            if not (rg.bbox[2] < rx1 or rg.bbox[0] > rx2 or rg.bbox[3] < ry1 or rg.bbox[1] > ry2)
        ]
        return {
            "view": "region",
            "rect_mm": [round(c, 2) for c in rect_mm],
            "components": comps_in,
            "pads": pads_in[:80],
            "tracks": tracks_in[:120],
            "vias": vias_in[:120],
            "keepouts": regions_in,
        }

    # Default: concise executive X-ray summary
    trk_by_layer = dict(collections.Counter(t.layer_id for t in pcb.tracks))
    isl = analyze_poured_islands_and_stitching(pcb)
    sp = plan_split_power_planes(pcb)
    return {
        "view": "summary",
        "pcb_title": pcb.title,
        "board_mm": [bw_mm, bh_mm],
        "board_area_cm2": isl["board_area_cm2"],
        "copper_layers": cu_layers,
        "components": {
            "total": len(pcb.components),
            "top": sum(1 for c in pcb.components.values() if c.layer_id == 1),
            "bottom": sum(1 for c in pcb.components.values() if c.layer_id == 2),
        },
        "tracks_total": len(pcb.tracks),
        "tracks_by_layer": trk_by_layer,
        "vias_total": len(pcb.vias),
        "footprint_vias": len(pcb.footprint_vias),
        "pours": [{"name": pr.name, "net": pr.net, "layer_id": pr.layer_id, "fineness": pr.fineness} for pr in pcb.pours],
        "keepouts_count": len(pcb.regions),
        "stitching_and_islands": {
            "gnd_vias_total": isl["gnd_vias_total"],
            "gnd_vias_per_cm2": isl["gnd_vias_per_cm2"],
            "dead_islands_total": isl["dead_islands_total"],
            "unstitched_islands_total": isl["unstitched_islands_total"],
        },
        "power_plane_split_opportunity": {
            "power_layer_id": sp.get("power_layer_id"),
            "primary_net": sp.get("primary_net"),
            "secondary_nets": sp.get("secondary_nets", []),
            "seam_crossing_count": sp.get("seam_crossing_count", 0),
        },
    }


def run_pcb_inspect_file(
    project_path: Path,
    *,
    view: str = "summary",
    pcb_title: str | None = None,
    net_filter: str | None = None,
    side_filter: str | None = None,
    rect_mm: tuple[float, float, float, float] | None = None,
    include_split_preview: bool = True,
) -> dict[str, Any]:
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    res = inspect_pcb_spatial(
        pcb,
        view=view,
        net_filter=net_filter,
        side_filter=side_filter,
        rect_mm=rect_mm,
        include_split_preview=include_split_preview,
    )
    res["ok"] = True
    return res
