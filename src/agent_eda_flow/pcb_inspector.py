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
import html
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    RawDoc,
    active_copper_layers,
    inset_board_polygon,
    load_project_docs,
    parse_path_points,
    parse_pcb_from_docs,
    point_in_polygon,
    points_bbox,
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
            if (v.net or "").strip().upper() == (pr.net or "").strip().upper():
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
                if p.layer_id != 12 or (p.net or "").strip().upper() == (pr.net or "").strip().upper():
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


detect_pour_boundary_pinch_risks = audit_pour_boundary_via_clearance


def _is_full_board_pour(pr: PourSpec, pcb: ParsedPcb, *, edge_tol_mil: float = 35.0) -> bool:
    """Return True iff `pr` is a full-board background pour (no interior split-plane boundary edges)."""
    pts = list(pr.polygon)
    if len(pts) < 3:
        return True
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw = max(1.0, bx2 - bx1)
    bh = max(1.0, by2 - by1)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if pr.force_rect and (max(xs) - min(xs)) >= 0.90 * bw and (max(ys) - min(ys)) >= 0.90 * bh:
        return True
    n = len(pts)
    for i in range(n):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % n]
        on_outer = (
            (abs(ax - bx1) <= edge_tol_mil and abs(bx - bx1) <= edge_tol_mil)
            or (abs(ax - bx2) <= edge_tol_mil and abs(bx - bx2) <= edge_tol_mil)
            or (abs(ay - by1) <= edge_tol_mil and abs(by - by1) <= edge_tol_mil)
            or (abs(ay - by2) <= edge_tol_mil and abs(by - by2) <= edge_tol_mil)
        )
        if not on_outer:
            return False
    return True


def _poly_has_self_intersection(pts: list[tuple[float, float]]) -> bool:
    n = len(pts)
    if n < 4:
        return False
    for i in range(n):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            cx, cy = pts[j]
            dx, dy = pts[(j + 1) % n]
            if _seg_intersects_seg(ax, ay, bx, by, cx, cy, dx, dy) is not None:
                return True
    return False


def _clean_polygon_vertices(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    raw = list(pts[:-1]) if (len(pts) >= 2 and pts[0] == pts[-1]) else list(pts)
    dedup: list[tuple[float, float]] = []
    for px, py in raw:
        rp = (round(float(px), 2), round(float(py), 2))
        if not dedup or math.hypot(rp[0] - dedup[-1][0], rp[1] - dedup[-1][1]) >= 0.25:
            dedup.append(rp)
    if len(dedup) >= 2 and math.hypot(dedup[0][0] - dedup[-1][0], dedup[0][1] - dedup[-1][1]) < 0.25:
        dedup.pop()
    return dedup


def _count_pinches_pure(
    poly: list[tuple[float, float]],
    foreign_objs: list[tuple[float, float, float]],
    min_clearance_mil: float,
    *,
    board_bbox: tuple[float, float, float, float] | None = None,
) -> list[tuple[float, float, float, float]]:
    if len(poly) < 3:
        return []
    n = len(poly)
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    px1, py1, px2, py2 = min(xs), min(ys), max(xs), max(ys)
    edges: list[tuple[float, float, float, float]] = []
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        if board_bbox is not None:
            bx1, by1, bx2, by2 = board_bbox
            if (
                (abs(ax - bx1) <= 35.0 and abs(bx - bx1) <= 35.0)
                or (abs(ax - bx2) <= 35.0 and abs(bx - bx2) <= 35.0)
                or (abs(ay - by1) <= 35.0 and abs(by - by1) <= 35.0)
                or (abs(ay - by2) <= 35.0 and abs(by - by2) <= 35.0)
            ):
                continue
        edges.append((ax, ay, bx, by))
    if not edges:
        return []
    hits: list[tuple[float, float, float, float]] = []
    for fx, fy, fr in foreign_objs:
        lim = fr + min_clearance_mil
        if not (px1 - lim <= fx <= px2 + lim and py1 - lim <= fy <= py2 + lim):
            continue
        if point_in_polygon(fx, fy, poly):
            continue
        md = min(_seg_pt_dist(fx, fy, ax, ay, bx, by) for ax, ay, bx, by in edges)
        if md < lim:
            hits.append((fx, fy, fr, md))
    return hits


def _depinch_polygon_pure(
    poly_in: list[tuple[float, float]],
    foreign_objs: list[tuple[float, float, float]],
    same_pts: list[tuple[float, float]],
    other_same_pts: list[tuple[float, float]],
    board_bbox: tuple[float, float, float, float],
    *,
    min_clearance_mil: float = 12.0,
    relief_margin_mil: float = 15.0,
) -> tuple[list[tuple[float, float]], int, int]:
    """Pure-Python fallback de-pincher for rectangular & arbitrary inner split-pour polygons."""
    cur = _clean_polygon_vertices(poly_in)
    if len(cur) < 3:
        return cur, 0, 0
    bx1, by1, bx2, by2 = board_bbox
    clip_x1, clip_y1, clip_x2, clip_y2 = bx1 + 15.0, by1 + 15.0, bx2 - 15.0, by2 - 15.0
    notches = 0
    encloses = 0

    def _owns_same(cand: list[tuple[float, float]]) -> bool:
        return all(point_in_polygon(sx, sy, cand, eps=1.0) for sx, sy in same_pts)

    def _avoids_other(cand: list[tuple[float, float]]) -> bool:
        return not any(point_in_polygon(ox, oy, cand, eps=-0.5) for ox, oy in other_same_pts)

    def _in_board(cand: list[tuple[float, float]]) -> bool:
        return all(clip_x1 <= px <= clip_x2 and clip_y1 <= py <= clip_y2 for px, py in cand)

    # Pass A: If axis-aligned 4-vertex rectangle, try clean whole-edge retraction / enclosure first
    if len(cur) == 4:
        xs = sorted({p[0] for p in cur})
        ys = sorted({p[1] for p in cur})
        if len(xs) == 2 and len(ys) == 2:
            rx1, rx2 = xs[0], xs[1]
            ry1, ry2 = ys[0], ys[1]
            for _ in range(6):
                rect_poly = [(rx1, ry1), (rx2, ry1), (rx2, ry2), (rx1, ry2)]
                pinched = _count_pinches_pure(rect_poly, foreign_objs, min_clearance_mil, board_bbox=board_bbox)
                if not pinched:
                    return rect_poly, notches, encloses
                fx0, fy0, fr0, _md0 = pinched[0]
                cur_cnt = len(pinched)
                retract_pad = fr0 + relief_margin_mil + 1.0
                enclose_pad = max(4.0, fr0 + 4.0)
                cands: list[tuple[str, float, float, float, float]] = []
                if fy0 <= ry1 + fr0 + min_clearance_mil:
                    cands.append(("retract", rx1, min(ry2 - 20.0, fy0 + retract_pad), rx2, ry2))
                    cands.append(("enclose", rx1, max(clip_y1, fy0 - enclose_pad), rx2, ry2))
                if fy0 >= ry2 - fr0 - min_clearance_mil:
                    cands.append(("retract", rx1, ry1, rx2, max(ry1 + 20.0, fy0 - retract_pad)))
                    cands.append(("enclose", rx1, ry1, rx2, min(clip_y2, fy0 + enclose_pad)))
                if fx0 <= rx1 + fr0 + min_clearance_mil:
                    cands.append(("retract", min(rx2 - 20.0, fx0 + retract_pad), ry1, rx2, ry2))
                    cands.append(("enclose", max(clip_x1, fx0 - enclose_pad), ry1, rx2, ry2))
                if fx0 >= rx2 - fr0 - min_clearance_mil:
                    cands.append(("retract", rx1, ry1, max(rx1 + 20.0, fx0 - retract_pad), ry2))
                    cands.append(("enclose", rx1, ry1, min(clip_x2, fx0 + enclose_pad), ry2))
                best_choice = None
                best_cnt = cur_cnt
                for kind, cx1, cy1, cx2, cy2 in cands:
                    if cx2 - cx1 < 18.0 or cy2 - cy1 < 18.0:
                        continue
                    cp = [(round(cx1, 2), round(cy1, 2)), (round(cx2, 2), round(cy1, 2)), (round(cx2, 2), round(cy2, 2)), (round(cx1, 2), round(cy2, 2))]
                    if not _owns_same(cp) or (kind == "enclose" and not _avoids_other(cp)):
                        continue
                    cc = len(_count_pinches_pure(cp, foreign_objs, min_clearance_mil, board_bbox=board_bbox))
                    if cc < best_cnt:
                        best_cnt = cc
                        best_choice = (kind, cx1, cy1, cx2, cy2)
                if best_choice is None:
                    break
                kind, rx1, ry1, rx2, ry2 = best_choice
                if kind == "retract":
                    notches += 1
                else:
                    encloses += 1
            cur = [(round(rx1, 2), round(ry1, 2)), (round(rx2, 2), round(ry1, 2)), (round(rx2, 2), round(ry2, 2)), (round(rx1, 2), round(ry2, 2))]

    # Pass B: General per-via local trapezoidal notch (inward priority, local outward tab fallback)
    for _pass in range(12):
        pinched = _count_pinches_pure(cur, foreign_objs, min_clearance_mil, board_bbox=board_bbox)
        if not pinched:
            break
        improved = False
        cur_cnt = len(pinched)
        for fx, fy, fr, md in pinched[:24]:
            n = len(cur)
            best_edge = min(
                range(n),
                key=lambda i: _seg_pt_dist(fx, fy, cur[i][0], cur[i][1], cur[(i + 1) % n][0], cur[(i + 1) % n][1]),
            )
            ax, ay = cur[best_edge]
            bx, by = cur[(best_edge + 1) % n]
            ex, ey = bx - ax, by - ay
            elen = math.hypot(ex, ey)
            if elen < 4.0:
                continue
            tx, ty = ex / elen, ey / elen
            proj = max(0.0, min(elen, (fx - ax) * tx + (fy - ay) * ty))
            qx, qy = ax + proj * tx, ay + proj * ty
            # Unit normal pointing from polygon edge toward the outside foreign via
            nx, ny = fx - qx, fy - qy
            nlen = math.hypot(nx, ny)
            if nlen < 1e-6:
                nx, ny = -ty, tx
                if point_in_polygon(qx + nx * 2.0, qy + ny * 2.0, cur):
                    nx, ny = -nx, -ny
            else:
                nx, ny = nx / nlen, ny / nlen
            in_x, in_y = -nx, -ny

            half_span = fr + relief_margin_mil + 2.0
            in_depth = max(2.0, (fr + relief_margin_mil + 1.5) - md)
            out_depth = md + 4.5
            s1 = max(1.0, proj - half_span)
            s2 = min(elen - 1.0, proj + half_span)
            if s2 - s1 < 3.0:
                continue
            p_s1 = (round(ax + s1 * tx, 2), round(ay + s1 * ty, 2))
            p_s2 = (round(ax + s2 * tx, 2), round(ay + s2 * ty, 2))

            tried = [
                ("notch", in_depth, in_x, in_y),
                ("notch", max(1.5, (fr + min_clearance_mil + 1.2) - md), in_x, in_y),
                ("enclose", out_depth, nx, ny),
            ]
            for kind, depth, dx_n, dy_n in tried:
                cham = min(4.0, (s2 - s1) * 0.25)
                p_in1 = (round(ax + (s1 + cham) * tx + depth * dx_n, 2), round(ay + (s1 + cham) * ty + depth * dy_n, 2))
                p_in2 = (round(ax + (s2 - cham) * tx + depth * dx_n, 2), round(ay + (s2 - cham) * ty + depth * dy_n, 2))
                cand = _clean_polygon_vertices(cur[: best_edge + 1] + [p_s1, p_in1, p_in2, p_s2] + cur[best_edge + 1 :])
                if len(cand) < 3 or _poly_has_self_intersection(cand):
                    continue
                if not _in_board(cand) or not _owns_same(cand):
                    continue
                if kind == "enclose" and not _avoids_other(cand):
                    continue
                cc = len(_count_pinches_pure(cand, foreign_objs, min_clearance_mil, board_bbox=board_bbox))
                if cc < cur_cnt:
                    cur = cand
                    cur_cnt = cc
                    if kind == "notch":
                        notches += 1
                    else:
                        encloses += 1
                    improved = True
                    break
            if improved:
                break
        if not improved:
            break
    return cur, notches, encloses


def depinch_split_pour_polygons(
    pcb: ParsedPcb,
    pours: Sequence[PourSpec],
    *,
    min_clearance_mil: float = 12.0,
    relief_margin_mil: float = 15.0,
    _force_pure_fallback: bool = False,
) -> tuple[list[PourSpec], dict[str, Any]]:
    """Auto-relief custom inner split-pour polygons (`layer_id >= 15`) around nearby outside foreign vias/THT pads.

    In EasyEDA Pro V4, copper pours only carve anti-pads around foreign vias/THT pads whose centers lie
    INSIDE the pour boundary. Any foreign via sitting strictly OUTSIDE within `via_r + min_clearance_mil`
    causes boundary pinch slivers or clearance errors.

    Uses Shapely when available (with a clean pure-Python fallback when absent):
      - Prioritizes smooth inward relief notches (`buffer(via_r + relief_margin_mil)` subtracted from pour);
      - Falls back to tight local capsule enclosure ONLY when inward carving would uncover a protected
        same-net pad/via or sever a bridge connecting same-net pads (protecting adjacent split pours);
      - Simplifies topology cleanly while preserving 100% same-net coverage and polygon validity.
    """
    pours_list = list(pours)
    eff_min_clr = max(0.5, float(min_clearance_mil))
    eff_relief = max(eff_min_clr, float(relief_margin_mil))

    use_shapely = False
    if not _force_pure_fallback:
        try:
            from shapely.geometry import LineString, MultiPoint, Point, Polygon
            from shapely.ops import nearest_points, unary_union
            from shapely.prepared import prep

            use_shapely = True
        except ImportError:
            use_shapely = False

    all_vias = [*pcb.vias, *pcb.footprint_vias]
    all_tht = [p for c in pcb.components.values() for p in c.pads if p.layer_id == 12]
    all_pads = [p for c in pcb.components.values() for p in c.pads]

    # Identify eligible custom inner split pours (`layer_id >= 15`, non-full-board polygons)
    eligible_indices: list[int] = [
        idx
        for idx, pr in enumerate(pours_list)
        if int(pr.layer_id) >= 15 and len(pr.polygon) >= 3 and not _is_full_board_pour(pr, pcb)
    ]

    if not eligible_indices:
        return pours_list, {
            "engine": "shapely" if use_shapely else "pure_python",
            "min_clearance_mil": eff_min_clr,
            "relief_margin_mil": eff_relief,
            "pours_checked": 0,
            "pours_modified": 0,
            "pinches_before": 0,
            "pinches_after": 0,
            "notches_applied": 0,
            "encloses_applied": 0,
            "same_net_points_total": 0,
            "same_net_points_preserved": 0,
            "per_pour": [],
        }

    # Pre-collect protected same-net pads & vias for every eligible split pour
    same_pts_by_idx: dict[int, list[tuple[float, float]]] = {}
    if use_shapely:
        board_safe_poly = inset_board_polygon(pcb.board_outline, 15.0, bbox=pcb.board_bbox)
        board_safe = Polygon(board_safe_poly).buffer(0)
        if board_safe.geom_type == "MultiPolygon":
            board_safe = max(board_safe.geoms, key=lambda g: g.area)
        for idx in eligible_indices:
            pr = pours_list[idx]
            net_u = (pr.net or "").strip().upper()
            g0 = Polygon(pr.polygon).buffer(0)
            if g0.geom_type == "MultiPolygon":
                g0 = max(g0.geoms, key=lambda g: g.area)
            pg0 = prep(g0.buffer(1.0)) if not g0.is_empty else None
            pts: list[tuple[float, float]] = []
            if pg0 is not None and net_u:
                for p in all_pads:
                    if (p.net or "").strip().upper() == net_u and pg0.covers(Point(p.x, p.y)):
                        pts.append((p.x, p.y))
                for v in all_vias:
                    if (v.net or "").strip().upper() == net_u and pg0.covers(Point(v.x, v.y)):
                        pts.append((v.x, v.y))
            same_pts_by_idx[idx] = pts
    else:
        for idx in eligible_indices:
            pr = pours_list[idx]
            net_u = (pr.net or "").strip().upper()
            pts = []
            if net_u:
                for p in all_pads:
                    if (p.net or "").strip().upper() == net_u and point_in_polygon(p.x, p.y, pr.polygon, eps=1.0):
                        pts.append((p.x, p.y))
                for v in all_vias:
                    if (v.net or "").strip().upper() == net_u and point_in_polygon(v.x, v.y, pr.polygon, eps=1.0):
                        pts.append((v.x, v.y))
            same_pts_by_idx[idx] = pts

    updated_pours = list(pours_list)
    total_before = 0
    total_after = 0
    total_notches = 0
    total_encloses = 0
    total_same = 0
    total_preserved = 0
    pours_modified = 0
    per_pour_stats: list[dict[str, Any]] = []

    quad_segs = 4
    inscribe_k = 1.0 / math.cos(math.pi / (4.0 * quad_segs))

    for idx in eligible_indices:
        pr = pours_list[idx]
        net_u = (pr.net or "").strip().upper()
        same_pts = same_pts_by_idx[idx]
        other_same = [
            pt
            for oidx in eligible_indices
            if oidx != idx and int(pours_list[oidx].layer_id) == int(pr.layer_id)
            for pt in same_pts_by_idx[oidx]
        ]
        foreign_objs: list[tuple[float, float, float]] = [
            (v.x, v.y, v.via_d * 0.5)
            for v in all_vias
            if (v.net or "").strip().upper() != net_u
        ] + [
            (p.x, p.y, max(p.width, p.height) * 0.5)
            for p in all_tht
            if (p.net or "").strip().upper() != net_u
        ]

        if use_shapely:
            cur = Polygon(pr.polygon).buffer(0)
            if cur.geom_type == "MultiPolygon":
                cur = max(cur.geoms, key=lambda g: g.area)
            if cur.is_empty or cur.geom_type != "Polygon":
                continue
            same_mp = MultiPoint(same_pts) if same_pts else None
            other_mp = MultiPoint(other_same) if other_same else None

            def _valid_single(g: Any, _same_mp: Any = same_mp) -> Any:
                if g is None or g.is_empty:
                    return None
                if g.geom_type == "MultiPolygon":
                    g = max(g.geoms, key=lambda x: x.area)
                if g.geom_type != "Polygon" or g.is_empty:
                    return None
                if g.interiors:
                    g = Polygon(g.exterior.coords).buffer(0)
                    if g.geom_type == "MultiPolygon":
                        g = max(g.geoms, key=lambda x: x.area)
                    if g.geom_type != "Polygon" or g.is_empty:
                        return None
                if _same_mp is not None and not g.buffer(0.5).covers(_same_mp):
                    return None
                return g

            def _find_pinches_shapely(g: Any, clr: float, _foreign: list[tuple[float, float, float]] = foreign_objs) -> list[tuple[float, float, float, float]]:
                gbx1, gby1, gbx2, gby2 = g.bounds
                pg = prep(g)
                ext = g.exterior
                hits: list[tuple[float, float, float, float]] = []
                for fx, fy, fr in _foreign:
                    lim = fr + clr
                    if not (gbx1 - lim <= fx <= gbx2 + lim and gby1 - lim <= fy <= gby2 + lim):
                        continue
                    pt = Point(fx, fy)
                    if pg.contains(pt):
                        continue
                    d = ext.distance(pt)
                    if d < lim:
                        hits.append((fx, fy, fr, d))
                return hits

            p_before = len(_find_pinches_shapely(cur, eff_min_clr))
            notched = 0
            enclosed = 0
            enclosed_guard_pts: list[tuple[float, float]] = []

            if p_before > 0:
                for _it in range(12):
                    pinched = _find_pinches_shapely(cur, eff_min_clr)
                    if not pinched:
                        break
                    protected_pts = same_pts + enclosed_guard_pts
                    carve_items: list[tuple[float, float, float, float, float]] = []
                    enclose_items: list[tuple[float, float, float, float]] = []
                    for fx, fy, fr, d in pinched:
                        d_prot = min((math.hypot(fx - sx, fy - sy) for sx, sy in protected_pts), default=9999.0)
                        target_r = (fr + eff_relief + 0.5) * inscribe_k
                        min_r = (fr + eff_min_clr + 0.5) * inscribe_k
                        if d_prot >= target_r + 1.5:
                            carve_items.append((fx, fy, fr, d, target_r))
                        elif d_prot >= min_r + 1.0:
                            carve_items.append((fx, fy, fr, d, d_prot - 1.0))
                        else:
                            enclose_items.append((fx, fy, fr, d))

                    changed = False
                    if carve_items:
                        shapes = [Point(fx, fy).buffer(r, quad_segs=quad_segs) for fx, fy, _fr, _d, r in carve_items]
                        cand = _valid_single(cur.difference(unary_union(shapes)).buffer(0))
                        if cand is not None:
                            cur = cand
                            notched += len(carve_items)
                            changed = True
                        else:
                            for fx, fy, fr, d, r in carve_items:
                                c2 = _valid_single(cur.difference(Point(fx, fy).buffer(r, quad_segs=quad_segs)).buffer(0))
                                if c2 is not None:
                                    cur = c2
                                    notched += 1
                                    changed = True
                                else:
                                    r_small = (fr + eff_min_clr + 0.5) * inscribe_k
                                    c3 = (
                                        _valid_single(cur.difference(Point(fx, fy).buffer(r_small, quad_segs=quad_segs)).buffer(0))
                                        if r_small < r - 0.5
                                        else None
                                    )
                                    if c3 is not None:
                                        cur = c3
                                        notched += 1
                                        changed = True
                                    else:
                                        enclose_items.append((fx, fy, fr, d))

                    if enclose_items:
                        enc_shapes = []
                        for fx, fy, _fr, _d in enclose_items:
                            pt = Point(fx, fy)
                            p_edge, _ = nearest_points(cur, pt)
                            seg = LineString([(p_edge.x, p_edge.y), (fx, fy)]) if p_edge.distance(pt) > 0.05 else pt
                            sh = seg.buffer(3.5, quad_segs=quad_segs).intersection(board_safe)
                            if other_mp is not None and sh.intersects(other_mp):
                                sh = seg.buffer(2.0, quad_segs=quad_segs).intersection(board_safe)
                                if sh.intersects(other_mp):
                                    continue
                            enc_shapes.append(sh)
                            enclosed_guard_pts.append((fx, fy))
                        if enc_shapes:
                            cand_e = _valid_single(cur.union(unary_union(enc_shapes)).intersection(board_safe).buffer(0))
                            if cand_e is not None:
                                cur = cand_e
                                enclosed += len(enc_shapes)
                                changed = True

                    if not changed:
                        break

                # Pinch-safe topology-preserving simplification
                base_p = len(_find_pinches_shapely(cur, eff_min_clr))
                for tol in (1.0, 0.5, 0.25):
                    s_cand = _valid_single(cur.simplify(tol, preserve_topology=True))
                    if s_cand is not None and len(_find_pinches_shapely(s_cand, eff_min_clr)) <= base_p:
                        cur = s_cand
                        break

            new_poly = _clean_polygon_vertices(list(cur.exterior.coords)[:-1])
            if len(new_poly) >= 3 and not Polygon(new_poly).is_valid:
                repaired = Polygon(new_poly).buffer(0)
                if repaired.geom_type == "MultiPolygon":
                    repaired = max(repaired.geoms, key=lambda g: g.area)
                if repaired.geom_type == "Polygon" and not repaired.is_empty:
                    new_poly = _clean_polygon_vertices(list(repaired.exterior.coords)[:-1])
            p_after = len(_find_pinches_shapely(Polygon(new_poly).buffer(0), eff_min_clr)) if len(new_poly) >= 3 else p_before
        else:
            p_before = len(_count_pinches_pure(list(pr.polygon), foreign_objs, eff_min_clr, board_bbox=pcb.board_bbox))
            if p_before > 0:
                new_poly, notched, enclosed = _depinch_polygon_pure(
                    list(pr.polygon),
                    foreign_objs,
                    same_pts,
                    other_same,
                    pcb.board_bbox,
                    min_clearance_mil=eff_min_clr,
                    relief_margin_mil=eff_relief,
                )
            else:
                new_poly, notched, enclosed = list(pr.polygon), 0, 0
            p_after = len(_count_pinches_pure(new_poly, foreign_objs, eff_min_clr, board_bbox=pcb.board_bbox))

        preserved = sum(1 for sx, sy in same_pts if point_in_polygon(sx, sy, new_poly, eps=1.0))
        modified = (notched > 0 or enclosed > 0) and len(new_poly) >= 3 and preserved == len(same_pts)
        if modified:
            updated_pours[idx] = PourSpec(
                net=pr.net,
                layer_id=pr.layer_id,
                polygon=new_poly,
                name=pr.name,
                order=pr.order,
                fineness=pr.fineness,
                keep_island=pr.keep_island,
                force_rect=False,
            )
            pours_modified += 1
        else:
            p_after = p_before
            preserved = len(same_pts)

        total_before += p_before
        total_after += p_after
        total_notches += notched
        total_encloses += enclosed
        total_same += len(same_pts)
        total_preserved += preserved
        per_pour_stats.append(
            {
                "name": pr.name,
                "net": pr.net,
                "layer_id": int(pr.layer_id),
                "vertices_before": len(pr.polygon),
                "vertices_after": len(updated_pours[idx].polygon),
                "pinches_before": p_before,
                "pinches_after": p_after,
                "notches": notched,
                "encloses": enclosed,
                "same_net_points": len(same_pts),
                "same_net_preserved": preserved,
                "modified": modified,
            }
        )

    return updated_pours, {
        "engine": "shapely" if use_shapely else "pure_python",
        "min_clearance_mil": eff_min_clr,
        "relief_margin_mil": eff_relief,
        "pours_checked": len(eligible_indices),
        "pours_modified": pours_modified,
        "pinches_before": total_before,
        "pinches_after": total_after,
        "notches_applied": total_notches,
        "encloses_applied": total_encloses,
        "same_net_points_total": total_same,
        "same_net_points_preserved": total_preserved,
        "per_pour": per_pour_stats,
    }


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
    if adjacent_signal_layers is None:
        from .master_rules import get_master_profile

        prof = get_master_profile(len(cu_layers))
        gnd_ref_set = set(prof.gnd_reference_layers)
        # Physical stack order: Top(1), Inner1..InnerN(15..46 sorted), Bottom(2)
        inner_sorted = sorted(lid for lid in cu_layers if 15 <= lid <= 46)
        stack_order = [1, *inner_sorted, 2]
        adj: set[int] = set()
        for idx_l, lid in enumerate(stack_order):
            if lid not in power_lids:
                continue
            for nb_idx in (idx_l - 1, idx_l + 1):
                if 0 <= nb_idx < len(stack_order):
                    nb = stack_order[nb_idx]
                    if nb not in power_lids and nb not in gnd_ref_set:
                        adj.add(nb)
        if not adj:
            is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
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


def _convex_hull_2d(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Andrew's monotone-chain 2D convex hull in CCW order."""
    uniq = sorted({(round(p[0], 3), round(p[1], 3)) for p in pts})
    if len(uniq) <= 2:
        return uniq

    def _cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in uniq:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(uniq):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _poly_area(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    acc = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return abs(acc) * 0.5


def _padded_hull_polygon(
    pts: list[tuple[float, float]],
    margin: float,
    clip_bbox: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    """Expand a point cloud into an octilinear-padded convex hull clipped to board inset."""
    cx1, cy1, cx2, cy2 = clip_bbox
    d_diag = margin * 0.7071
    expanded: list[tuple[float, float]] = []
    for px, py in pts:
        for ox, oy in (
            (margin, 0.0), (-margin, 0.0), (0.0, margin), (0.0, -margin),
            (d_diag, d_diag), (-d_diag, d_diag), (d_diag, -d_diag), (-d_diag, -d_diag),
        ):
            expanded.append(
                (
                    round(min(cx2, max(cx1, px + ox)), 2),
                    round(min(cy2, max(cy1, py + oy)), 2),
                )
            )
    return _convex_hull_2d(expanded)


def _de_pinch_island_rect(
    pcb: ParsedPcb,
    net: str,
    sx1: float,
    sy1: float,
    sx2: float,
    sy2: float,
    own_pts: list[tuple[float, float]],
    clip_bbox: tuple[float, float, float, float],
    chamfer: float = 25.0,
    clearance_mil: float = 12.0,
) -> tuple[list[tuple[float, float]], list[dict[str, Any]]]:
    """Adjust chamfered-rect island edges so foreign vias/THT pads never sit in EasyEDA's `<12 mil` outside pinch band."""
    cx1, cy1, cx2, cy2 = clip_bbox
    foreign_objs: list[tuple[float, float, float, str]] = []
    for v in (*pcb.vias, *pcb.footprint_vias):
        if v.net != net:
            foreign_objs.append((v.x, v.y, v.via_d / 2.0, v.net or ""))
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.layer_id == 12 and p.net != net:
                foreign_objs.append((p.x, p.y, max(p.width, p.height) / 2.0, p.net or ""))

    def _pinch_count(poly: list[tuple[float, float]]) -> int:
        n_p = len(poly)
        cnt = 0
        for fx, fy, fr, _fn in foreign_objs:
            if point_in_polygon(fx, fy, poly):
                continue
            md = min(_seg_pt_dist(fx, fy, poly[k][0], poly[k][1], poly[(k + 1) % n_p][0], poly[(k + 1) % n_p][1]) for k in range(n_p))
            if md < fr + clearance_mil:
                cnt += 1
        return cnt

    def _owns_all(poly: list[tuple[float, float]]) -> bool:
        return all(point_in_polygon(ox, oy, poly, eps=4.0) for ox, oy in own_pts)

    x1, y1, x2, y2 = sx1, sy1, sx2, sy2
    adjustments: list[dict[str, Any]] = []
    for _pass in range(4):
        poly = _chamfered_rect(x1, y1, x2, y2, chamfer=chamfer)
        n_p = len(poly)
        pinched: list[tuple[float, float, float, float, str]] = []
        for fx, fy, fr, fnet in foreign_objs:
            if point_in_polygon(fx, fy, poly):
                continue
            md = min(_seg_pt_dist(fx, fy, poly[k][0], poly[k][1], poly[(k + 1) % n_p][0], poly[(k + 1) % n_p][1]) for k in range(n_p))
            if md < fr + clearance_mil:
                pinched.append((fx, fy, fr, md, fnet))
        if not pinched:
            break
        cur_cnt = len(pinched)
        # Try expanding or retracting the nearest edge to either cleanly enclose the foreign via (native anti-pad)
        # or cleanly push the edge > 12 mil outside it, accepting whichever strictly reduces total pinch count!
        best_box: tuple[float, float, float, float] | None = None
        best_cnt = cur_cnt
        best_note = ""
        fx0, fy0, fr0, _md0, fnet0 = pinched[0]
        enclose_pad = fr0 + 8.0
        retract_pad = fr0 + clearance_mil + 2.5
        edge_cands: list[tuple[str, float, float, float, float]] = []
        if fy0 <= y1 + fr0 + clearance_mil:
            edge_cands.append(("expand_south", x1, max(cy1, fy0 - enclose_pad), x2, y2))
            edge_cands.append(("retract_south", x1, min(y2 - 60.0, fy0 + retract_pad), x2, y2))
        if fy0 >= y2 - fr0 - clearance_mil:
            edge_cands.append(("expand_north", x1, y1, x2, min(cy2, fy0 + enclose_pad)))
            edge_cands.append(("retract_north", x1, y1, x2, max(y1 + 60.0, fy0 - retract_pad)))
        if fx0 <= x1 + fr0 + clearance_mil:
            edge_cands.append(("expand_west", max(cx1, fx0 - enclose_pad), y1, x2, y2))
            edge_cands.append(("retract_west", min(x2 - 60.0, fx0 + retract_pad), y1, x2, y2))
        if fx0 >= x2 - fr0 - clearance_mil:
            edge_cands.append(("expand_east", x1, y1, min(cx2, fx0 + enclose_pad), y2))
            edge_cands.append(("retract_east", x1, y1, max(x1 + 60.0, fx0 - retract_pad), y2))

        for label, bx1c, by1c, bx2c, by2c in edge_cands:
            if bx2c - bx1c < 50.0 or by2c - by1c < 50.0:
                continue
            cand_poly = _chamfered_rect(bx1c, by1c, bx2c, by2c, chamfer=chamfer)
            if not _owns_all(cand_poly):
                continue
            cc = _pinch_count(cand_poly)
            if cc < best_cnt:
                best_cnt = cc
                best_box = (bx1c, by1c, bx2c, by2c)
                best_note = f"{label} for {fnet0}@({fx0:.1f},{fy0:.1f})"
        if best_box is None:
            break
        x1, y1, x2, y2 = best_box
        adjustments.append({"net": net, "action": best_note, "pinches_after": best_cnt})
    return _chamfered_rect(x1, y1, x2, y2, chamfer=chamfer), adjustments


_PWR_LAYER_NAME_RE = re.compile(r"(?:^|[^A-Z])(?:PWR|POWER|VCC|VDD)(?:[^A-Z]|$)", re.IGNORECASE)
_GND_LAYER_NAME_RE = re.compile(r"(?:^|[^A-Z])(?:GND|GROUND|VSS)(?:[^A-Z]|$)", re.IGNORECASE)


def _resolve_power_layer_ids(pcb: ParsedPcb, cu_layers: list[int] | None = None) -> list[int]:
    """Derive actual inner power plane layer IDs dynamically from `pcb.pours`, `pcb.layers`, or `MasterLayerProfile`."""
    from .master_rules import get_master_profile

    cu = list(cu_layers) if cu_layers is not None else active_copper_layers(pcb)
    cu_set = set(cu)
    inner_cu = sorted(lid for lid in cu if 15 <= lid <= 46)

    # 1. Explicit non-GND power pours/fills already placed on inner layers take highest precedence
    pwr_pour_stats: dict[int, list[float]] = {}
    for pr in (*pcb.pours, *getattr(pcb, "fills", ())):
        lid = int(pr.layer_id)
        if not (15 <= lid <= 46):
            continue
        pnet = (pr.net or "").strip()
        if not pnet or _GND_NET_RE.match(pnet):
            continue
        if not _is_power_plane_candidate(pnet):
            continue
        bx1, by1, bx2, by2 = pr.bbox
        area = max(0.0, (bx2 - bx1) * (by2 - by1))
        st = pwr_pour_stats.setdefault(lid, [0.0, 0.0])
        st[0] += 1.0
        st[1] += area
    if pwr_pour_stats:
        return [
            lid
            for lid, _ in sorted(
                pwr_pour_stats.items(),
                key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]),
            )
        ]

    # 2. Declared inner layer names in `pcb.layers` (e.g. `Inner4_PWR`, `L5_POWER`, `PWR05`)
    named_pwr: list[int] = []
    for lid in inner_cu:
        lname = str((pcb.layers.get(lid) or {}).get("layerName") or "").strip()
        if lname and _PWR_LAYER_NAME_RE.search(lname) and not _GND_LAYER_NAME_RE.search(lname):
            named_pwr.append(lid)
    if named_pwr:
        return named_pwr

    # 3. Stackup-aware MasterLayerProfile default (4L->[16], 6L->[17], 8L->[18], 10L->[19], 12L->[18,19])
    prof = get_master_profile(len(cu))
    prof_pwr = [lid for lid in prof.power_plane_layers if lid in cu_set]
    if prof_pwr:
        return prof_pwr

    if 17 in cu_set and len(cu) >= 6:
        return [17]
    if 16 in cu_set:
        return [16]
    return [2]


def _resolve_agnd_layer_id(pcb: ParsedPcb, cu_layers: list[int] | None = None) -> int:
    """Resolve the preferred inner GND reference layer ID for an optional isolated AGND island."""
    from .master_rules import get_master_profile

    cu = list(cu_layers) if cu_layers is not None else active_copper_layers(pcb)
    cu_set = set(cu)
    for pr in pcb.pours:
        if 15 <= int(pr.layer_id) <= 46 and (pr.net or "").strip().upper() == "AGND":
            return int(pr.layer_id)
    prof = get_master_profile(len(cu))
    inner_gnd = [lid for lid in prof.gnd_reference_layers if 15 <= lid <= 46 and lid in cu_set]
    if inner_gnd:
        return inner_gnd[-1]
    return 18 if 18 in cu_set else (15 if 15 in cu_set else 2)


def plan_split_power_planes(
    pcb: ParsedPcb,
    *,
    power_layer_id: int | None = None,
    min_pads: int = 6,
    island_margin_mil: float = 55.0,
    max_secondary_area_ratio: float = 0.35,
    include_agnd_island: bool = False,
    agnd_layer_id: int | None = None,
    explicit_secondary_nets: list[str] | None = None,
    fineness: int = 3,
    edge_inset_mil: float = 20.0,
) -> dict[str, Any]:
    """Synthesize multi-rail partitioned power-plane `PourSpec`s using EasyEDA Pro V4 `POUR.order` priority.

    The dominant main power rail fills the background (`order = N+2`, clean board-clipped contour),
    while localized secondary power domains (`VBUS_5V`, `AVCC_5V_AUD`, `VDDA_3V3_AUD`, `1V8`, `24V`, etc.)
    receive tight local convex-hull or chamfered high-priority (`order = 0..N-1`) copper islands sorted
    smallest-area-first so secondary rails NEVER blindly blanket the primary power rail with an oversized
    bounding box, and island boundaries auto-avoid `< 12 mil` foreign-via half-edge DRC pinch traps.
    """
    cu_layers = active_copper_layers(pcb)
    resolved_power_lids = _resolve_power_layer_ids(pcb, cu_layers)
    if power_layer_id is None:
        power_layer_id = resolved_power_lids[0]
    elif power_layer_id not in resolved_power_lids:
        resolved_power_lids = [power_layer_id, *resolved_power_lids]

    bx1, by1, bx2, by2 = pcb.board_bbox
    board_area = max(1.0, (bx2 - bx1) * (by2 - by1))
    clip_x1, clip_y1 = bx1 + edge_inset_mil, by1 + edge_inset_mil
    clip_x2, clip_y2 = bx2 - edge_inset_mil, by2 - edge_inset_mil
    clip_bbox = (clip_x1, clip_y1, clip_x2, clip_y2)
    full_poly = inset_board_polygon(pcb.board_outline, edge_inset_mil, bbox=pcb.board_bbox)

    # Gather pads per power/ground rail + routed track lengths per rail
    rail_pads: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for pad in comp.pads:
            if pad.net:
                rail_pads[pad.net].append((pad.x, pad.y))
    tracks_per_net: dict[str, int] = collections.Counter(t.net for t in pcb.tracks if t.net)

    explicit_set = {n.strip().upper() for n in (explicit_secondary_nets or ()) if n.strip()}
    candidates: list[dict[str, Any]] = []
    for net, pts in rail_pads.items():
        if not (_is_power_plane_candidate(net) or net.upper() in explicit_set):
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        rx1, ry1 = max(clip_x1, min(xs) - island_margin_mil), max(clip_y1, min(ys) - island_margin_mil)
        rx2, ry2 = min(clip_x2, max(xs) + island_margin_mil), min(clip_y2, max(ys) + island_margin_mil)
        rect_area = max(1.0, (rx2 - rx1) * (ry2 - ry1))
        hull_poly = _padded_hull_polygon(pts, island_margin_mil, clip_bbox) if len(pts) >= 3 else []
        hull_area = _poly_area(hull_poly) if len(hull_poly) >= 3 else rect_area
        use_hull = len(hull_poly) >= 3 and hull_area < 0.78 * rect_area
        eff_area = hull_area if use_hull else rect_area
        area_ratio = eff_area / board_area
        candidates.append(
            {
                "net": net,
                "pad_count": len(pts),
                "bbox_mil": (round(rx1, 2), round(ry1, 2), round(rx2, 2), round(ry2, 2)),
                "rect_area_ratio": round(rect_area / board_area, 3),
                "hull_poly": hull_poly if use_hull else None,
                "area_sq_mil": round(eff_area, 1),
                "area_ratio": round(area_ratio, 3),
                "pts": pts,
            }
        )

    candidates.sort(key=lambda c: (-c["pad_count"], -c["area_ratio"], c["net"]))
    if not candidates:
        return {
            "power_layer_id": power_layer_id,
            "power_layer_ids": resolved_power_lids,
            "primary_net": None,
            "secondary_nets": [],
            "pours": [],
            "seam_crossings": [],
            "summary": "No power rails detected for power plane partitioning.",
        }

    primary = candidates[0]
    primary_pts = list(primary["pts"])
    secondaries: list[dict[str, Any]] = []
    skipped_rails: list[dict[str, Any]] = []
    for cand in candidates[1:]:
        is_explicit = cand["net"].upper() in explicit_set
        if not is_explicit and cand["pad_count"] < min_pads:
            skipped_rails.append({"net": cand["net"], "pad_count": cand["pad_count"], "reason": f"pad_count < {min_pads} (better routed as wide trace)"})
            continue
        # Prevent a sprawling secondary rail bbox from blindly blanketing the primary power plane!
        if not is_explicit and cand["area_ratio"] > max_secondary_area_ratio:
            tr_cnt = tracks_per_net.get(cand["net"], 0)
            skipped_rails.append(
                {
                    "net": cand["net"],
                    "pad_count": cand["pad_count"],
                    "area_ratio": cand["area_ratio"],
                    "routed_tracks": tr_cnt,
                    "reason": (
                        f"spans {cand['area_ratio'] * 100:.1f}% > {max_secondary_area_ratio * 100:.0f}% of board "
                        "(avoiding blind rectangle blanking over primary plane; route as wide trace or pass explicit custom polygon)"
                    ),
                }
            )
            continue
        # Also block ANY auto secondary polygon that blankets >= 1 primary rail pad (unless explicit):
        # when the primary power rail is connected by local plane-fanout vias (skip_poured_power_nets=True),
        # even a single primary pad covered by a higher-priority secondary island (order < primary.order)
        # loses access to the primary power plane and triggers a native EasyEDA Connection Error!
        if not is_explicit and primary_pts:
            test_poly = (
                cand["hull_poly"]
                if cand["hull_poly"] is not None
                else _chamfered_rect(*cand["bbox_mil"], chamfer=25.0)
            )
            blanketed = sum(1 for px, py in primary_pts if point_in_polygon(px, py, test_poly))
            if blanketed >= 1:
                skipped_rails.append(
                    {
                        "net": cand["net"],
                        "pad_count": cand["pad_count"],
                        "area_ratio": cand["area_ratio"],
                        "primary_pads_blanketed": blanketed,
                        "reason": (
                            f"polygon would blanket {blanketed}/{len(primary_pts)} primary '{primary['net']}' pad(s) "
                            "(skipped to prevent primary power plane Connection Errors)"
                        ),
                    }
                )
                continue
        secondaries.append(cand)

    # Sort secondary islands smallest-area-first so smaller clean islands get lower `order` (higher priority)
    # and carve cleanly out of wider overlapping neighbors via EasyEDA Pro V4 native POUR.order!
    secondaries.sort(key=lambda c: (c["area_sq_mil"], -c["pad_count"], c["net"]))

    pours: list[PourSpec] = []
    island_reports: list[dict[str, Any]] = []
    boundary_adjustments: list[dict[str, Any]] = []
    for idx_s, sec in enumerate(secondaries):
        sx1, sy1, sx2, sy2 = sec["bbox_mil"]
        if sec["hull_poly"] is not None:
            poly_s = list(sec["hull_poly"])
            shape_kind = "local_convex_hull"
        else:
            poly_s, adj_s = _de_pinch_island_rect(
                pcb, sec["net"], sx1, sy1, sx2, sy2, sec["pts"], clip_bbox, chamfer=25.0, clearance_mil=12.0
            )
            boundary_adjustments.extend(adj_s)
            shape_kind = "chamfered_rect_depinched" if adj_s else "chamfered_rect"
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
                "shape": shape_kind,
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

    # Optional isolated AGND island on an inner ground plane (derived dynamically from stackup/pours)
    agnd_island_info = None
    if include_agnd_island and "AGND" in rail_pads and len(rail_pads["AGND"]) >= 8:
        ag_lid = agnd_layer_id if agnd_layer_id is not None else _resolve_agnd_layer_id(pcb, cu_layers)
        apts = rail_pads["AGND"]
        ax1 = max(clip_x1, min(p[0] for p in apts) - island_margin_mil)
        ay1 = max(clip_y1, min(p[1] for p in apts) - island_margin_mil)
        ax2 = min(clip_x2, max(p[0] for p in apts) + island_margin_mil)
        ay2 = min(clip_y2, max(p[1] for p in apts) + island_margin_mil)
        apoly, adj_ag = _de_pinch_island_rect(
            pcb, "AGND", ax1, ay1, ax2, ay2, apts, clip_bbox, chamfer=30.0, clearance_mil=12.0
        )
        boundary_adjustments.extend(adj_ag)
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

    pours, depinch_rep = depinch_split_pour_polygons(
        pcb,
        pours,
        min_clearance_mil=12.0,
        relief_margin_mil=15.0,
    )
    if depinch_rep["pours_modified"] > 0:
        poly_by_name = {pr.name: pr.polygon for pr in pours}
        for irep in island_reports:
            if irep.get("role") == "secondary_island" and irep["name"] in poly_by_name:
                irep["polygon_mm"] = [
                    [round(px * MIL_TO_MM, 2), round(py * MIL_TO_MM, 2)]
                    for px, py in poly_by_name[irep["name"]]
                ]
        if agnd_island_info is not None and agnd_island_info["name"] in poly_by_name:
            agnd_island_info["polygon_mm"] = [
                [round(px * MIL_TO_MM, 2), round(py * MIL_TO_MM, 2)]
                for px, py in poly_by_name[agnd_island_info["name"]]
            ]

    seam_crossings = audit_split_plane_seam_crossings(pcb, [pr for pr in pours if pr.layer_id == power_layer_id])
    boundary_pinch_risks = audit_pour_boundary_via_clearance(pcb, pours, clearance_mil=12.0)
    return {
        "power_layer_id": power_layer_id,
        "power_layer_ids": resolved_power_lids,
        "primary_net": primary["net"],
        "secondary_nets": [s["net"] for s in secondaries],
        "islands": island_reports,
        "skipped_trace_rails": skipped_rails,
        "agnd_island": agnd_island_info,
        "seam_crossings": seam_crossings,
        "seam_crossing_count": len(seam_crossings),
        "boundary_adjustments": boundary_adjustments,
        "boundary_pinch_risks": boundary_pinch_risks[:25],
        "boundary_pinch_risk_count": len(boundary_pinch_risks),
        "pours": pours,
    }


def _min_pad_pitch_mm(comp: Any) -> float | None:
    """Compute minimum center-to-center pad pitch (mm) among distinct pads on a component."""
    pads = getattr(comp, "pads", None) or ()
    n = len(pads)
    if n < 2:
        return None
    best = float("inf")
    cap = min(n, 64)
    for i in range(cap):
        pi = pads[i]
        for j in range(i + 1, cap):
            pj = pads[j]
            d = math.hypot(pi.x - pj.x, pi.y - pj.y)
            if d > 1.0 and d < best:
                best = d
    return round(best * MIL_TO_MM, 3) if best < float("inf") else None


def render_congestion_svg(pcb: ParsedPcb, report: dict[str, Any]) -> str:
    """Render dark-canvas PCB pre-route congestion X-ray heatmap SVG (moats, intruders & hotspot cells)."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw = max(bx2 - bx1, 400.0)
    bh = max(by2 - by1, 300.0)
    margin = max(bw, bh) * 0.08
    vx1, vy1 = bx1 - margin, by1 - margin
    vw, vh = bw + 2.0 * margin, bh + 2.0 * margin

    canvas_w = 1280
    header_h = 74
    footer_h = 52
    board_h = max(480, min(920, int(canvas_w * (vh / vw))))
    scale = min((canvas_w - 80.0) / vw, (board_h - 60.0) / vh)
    ox = (canvas_w - vw * scale) / 2.0
    oy = (board_h - vh * scale) / 2.0
    total_h = header_h + board_h + footer_h

    def tx(x: float) -> float:
        return ox + (x - vx1) * scale

    def ty(y: float) -> float:
        return oy + (vy1 + vh - y) * scale

    score = report.get("congestion_score", 0)
    verdict = report.get("routable_verdict", "READY")
    v_col = "#10B981" if verdict == "READY" else ("#F59E0B" if verdict == "CONGESTED" else "#EF4444")

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{total_h}" viewBox="0 0 {canvas_w} {total_h}">',
        '<rect width="100%" height="100%" fill="#091016"/>',
        f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#111C26"/>',
        f'<text x="24" y="30" fill="#F8FAFC" font-family="Segoe UI, Microsoft YaHei, sans-serif" font-size="18" font-weight="bold">'
        f'Pre-Route Congestion X-Ray — {html.escape(pcb.title)}</text>',
        f'<text x="24" y="54" fill="#94A3B8" font-family="Consolas, monospace" font-size="13">'
        f'Score: {score}/100  |  Fine-Pitch ICs: {len(report.get("fine_pitch_ics") or [])}  |  '
        f'Moat Intruders: {len(report.get("moat_intruders") or [])}  |  '
        f'Hotspots: {len(report.get("hotspots") or [])}</text>',
        f'<rect x="{canvas_w - 172}" y="18" width="148" height="36" rx="8" fill="{v_col}" fill-opacity="0.18" stroke="{v_col}" stroke-width="1.5"/>',
        f'<text x="{canvas_w - 98}" y="41" text-anchor="middle" fill="{v_col}" font-family="Consolas, monospace" font-size="13" font-weight="bold">{html.escape(verdict)}</text>',
        f'<g transform="translate(0, {header_h})">',
    ]

    if len(pcb.board_outline) >= 3:
        pts_str = " ".join(f"{tx(px):.1f},{ty(py):.1f}" for px, py in pcb.board_outline)
        svg.append(f'<polygon points="{pts_str}" fill="#0D1917" stroke="#475569" stroke-width="2"/>')
    else:
        svg.append(
            f'<rect x="{tx(bx1):.1f}" y="{ty(by2):.1f}" width="{bw * scale:.1f}" height="{bh * scale:.1f}" fill="#0D1917" stroke="#475569" stroke-width="2"/>'
        )

    # Heatmap cells
    cell_mil = float(report.get("cell_mm", 2.5)) / MIL_TO_MM
    for hs in report.get("hotspots") or []:
        hx1 = hs["x_mm"] / MIL_TO_MM - cell_mil / 2.0
        hy1 = hs["y_mm"] / MIL_TO_MM - cell_mil / 2.0
        col = "#EF4444" if hs["severity"] == "HIGH" else "#F59E0B"
        op = "0.34" if hs["severity"] == "HIGH" else "0.20"
        svg.append(
            f'<rect x="{tx(hx1):.1f}" y="{ty(hy1 + cell_mil):.1f}" width="{max(6.0, cell_mil * scale):.1f}" '
            f'height="{max(6.0, cell_mil * scale):.1f}" fill="{col}" fill-opacity="{op}" stroke="{col}" stroke-opacity="0.55" stroke-width="0.8"/>'
        )

    # Fine-pitch escape moats
    moat_mil = float(report.get("moat_mm", 1.8)) / MIL_TO_MM
    for ic in report.get("fine_pitch_ics") or []:
        comp = pcb.components.get(ic["ref"])
        if comp is None:
            continue
        mx1, my1, mx2, my2 = comp.bbox[0] - moat_mil, comp.bbox[1] - moat_mil, comp.bbox[2] + moat_mil, comp.bbox[3] + moat_mil
        svg.append(
            f'<rect x="{tx(mx1):.1f}" y="{ty(my2):.1f}" width="{max(4.0, (mx2 - mx1) * scale):.1f}" '
            f'height="{max(4.0, (my2 - my1) * scale):.1f}" fill="none" stroke="#38BDF8" stroke-width="1.3" stroke-dasharray="5,3"/>'
        )

    intruder_refs = {it["ref"] for it in (report.get("moat_intruders") or [])}
    fine_refs = {ic["ref"] for ic in (report.get("fine_pitch_ics") or [])}
    for des, comp in pcb.components.items():
        cx1, cy1, cx2, cy2 = comp.bbox
        if des in intruder_refs:
            col, fop, sw = "#EF4444", "0.26", "1.8"
        elif des in fine_refs:
            col, fop, sw = "#38BDF8", "0.18", "1.6"
        else:
            col, fop, sw = "#64748B", "0.08", "0.9"
        svg.append(
            f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(3.0, (cx2 - cx1) * scale):.1f}" '
            f'height="{max(3.0, (cy2 - cy1) * scale):.1f}" fill="{col}" fill-opacity="{fop}" stroke="{col}" stroke-width="{sw}"/>'
        )
        if des in (intruder_refs | fine_refs):
            svg.append(
                f'<text x="{tx(comp.x):.1f}" y="{ty(comp.y) + 3:.1f}" text-anchor="middle" fill="#F8FAFC" '
                f'font-family="Consolas, monospace" font-size="10" font-weight="bold">{html.escape(des)}</text>'
            )

    # Push vectors for intruders
    for it in report.get("moat_intruders") or []:
        comp = pcb.components.get(it["ref"])
        if comp is None:
            continue
        dx_mil = float(it["push_vector_mm"][0]) / MIL_TO_MM
        dy_mil = float(it["push_vector_mm"][1]) / MIL_TO_MM
        svg.append(
            f'<line x1="{tx(comp.x):.1f}" y1="{ty(comp.y):.1f}" x2="{tx(comp.x + dx_mil):.1f}" y2="{ty(comp.y + dy_mil):.1f}" '
            f'stroke="#FDE047" stroke-width="2.0" stroke-linecap="round"/>'
        )

    svg.append("</g>")
    fy0 = header_h + board_h
    svg.append(f'<rect x="0" y="{fy0}" width="{canvas_w}" height="{footer_h}" fill="#0F172A"/>')
    svg.append(
        f'<text x="24" y="{fy0 + 31}" fill="#E2E8F0" font-family="Consolas, monospace" font-size="12.5">'
        f'[CYAN DASH] Fine-Pitch Escape Moat ({report.get("moat_mm", 1.8)}mm)   '
        f'[RED BOX] Moat Intruder   [YELLOW LINE] Decongestion Push Vector   '
        f'[RED/AMBER GRID] Demand Hotspot</text>'
    )
    svg.append("</svg>")
    return "\n".join(svg)


def analyze_pcb_congestion(
    pcb: ParsedPcb,
    *,
    moat_mm: float = 1.8,
    cell_mm: float = 2.5,
    svg_out: Path | None = None,
) -> dict[str, Any]:
    """Pre-route PCB congestion X-ray: fine-pitch escape moats, intruder push vectors & 2D hotspot grid."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    moat_mil = max(0.5, float(moat_mm)) / MIL_TO_MM
    cell_mil = max(1.0, float(cell_mm)) / MIL_TO_MM

    # 1. Identify fine-pitch / high-pin-count ICs and their net sets
    fine_pitch_ics: list[dict[str, Any]] = []
    ic_nets: dict[str, set[str]] = {}
    for des, comp in sorted(pcb.components.items()):
        if len(comp.pads) < 12:
            continue
        pitch = _min_pad_pitch_mm(comp)
        if pitch is None or pitch > 0.65:
            continue
        nets = {p.net for p in comp.pads if p.net and not _GND_NET_RE.match(p.net)}
        ic_nets[des] = nets
        fine_pitch_ics.append(
            {
                "ref": des,
                "pad_count": len(comp.pads),
                "min_pitch_mm": pitch,
                "ultra_fine": pitch <= 0.50,
                "side": "bottom" if comp.layer_id == 2 else "top",
                "x_mm": round(comp.x * MIL_TO_MM, 2),
                "y_mm": round(comp.y * MIL_TO_MM, 2),
            }
        )

    # 2. Detect moat intruders (non-decoupling neighbors choking fine-pitch IC escape corridors)
    moat_intruders: list[dict[str, Any]] = []
    for ic in fine_pitch_ics:
        ic_ref = ic["ref"]
        ic_comp = pcb.components[ic_ref]
        ix1, iy1, ix2, iy2 = ic_comp.bbox
        mx1, my1, mx2, my2 = ix1 - moat_mil, iy1 - moat_mil, ix2 + moat_mil, iy2 + moat_mil
        for des, comp in sorted(pcb.components.items()):
            if des == ic_ref or comp.layer_id != ic_comp.layer_id:
                continue
            cx1, cy1, cx2, cy2 = comp.bbox
            if cx2 < mx1 or cx1 > mx2 or cy2 < my1 or cy1 > my2:
                continue
            # Allow true decoupling capacitors sharing a power rail or GND + one IC signal pin
            comp_nets = {p.net for p in comp.pads if p.net}
            is_decap = (
                des.upper().startswith("C")
                and len(comp.pads) == 2
                and any(_GND_NET_RE.match(n) for n in comp_nets)
                and any(_is_power_plane_candidate(n) for n in comp_nets)
                and bool(comp_nets & ic_nets.get(ic_ref, set()))
            )
            if is_decap:
                continue
            # Compute edge-to-edge clearance (negative if overlapping)
            gap_x = max(ix1 - cx2, cx1 - ix2, 0.0)
            gap_y = max(iy1 - cy2, cy1 - iy2, 0.0)
            clr_mil = math.hypot(gap_x, gap_y)
            if clr_mil >= moat_mil:
                continue
            # Radial outward push vector so part leaves the escape moat with 0.35mm safety margin
            vx = comp.x - ic_comp.x
            vy = comp.y - ic_comp.y
            vlen = math.hypot(vx, vy)
            if vlen < 1.0:
                vx, vy, vlen = 1.0, 0.0, 1.0
            need_mil = (moat_mil - clr_mil) + (0.35 / MIL_TO_MM)
            px_mm = round((vx / vlen) * need_mil * MIL_TO_MM, 2)
            py_mm = round((vy / vlen) * need_mil * MIL_TO_MM, 2)
            action = (
                "rotate_or_shift_header"
                if (des.upper().startswith(("CN", "J", "H", "P")) and len(comp.pads) >= 6)
                else "shift_out_of_moat"
            )
            moat_intruders.append(
                {
                    "ref": des,
                    "blocked_ic": ic_ref,
                    "clearance_mm": round(clr_mil * MIL_TO_MM, 2),
                    "push_vector_mm": [px_mm, py_mm],
                    "suggested_action": action,
                    "x_mm": round(comp.x * MIL_TO_MM, 2),
                    "y_mm": round(comp.y * MIL_TO_MM, 2),
                }
            )

    # 3. 2D grid pad-density + multi-pin net HPWL crossing demand heatmap
    nx = max(1, min(60, int(math.ceil((bx2 - bx1) / cell_mil))))
    ny = max(1, min(60, int(math.ceil((by2 - by1) / cell_mil))))
    eff_cw = max(1.0, (bx2 - bx1) / nx)
    eff_ch = max(1.0, (by2 - by1) / ny)
    grid: list[list[float]] = [[0.0] * nx for _ in range(ny)]

    net_pts: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            ci = min(nx - 1, max(0, int((p.x - bx1) / eff_cw)))
            ri = min(ny - 1, max(0, int((p.y - by1) / eff_ch)))
            grid[ri][ci] += 1.0
            if p.net and not _GND_NET_RE.match(p.net):
                net_pts[p.net].append((p.x, p.y))

    for net, pts in net_pts.items():
        if len(pts) < 2 or len(pts) > 40:
            continue
        xs = [q[0] for q in pts]
        ys = [q[1] for q in pts]
        c0 = min(nx - 1, max(0, int((min(xs) - bx1) / eff_cw)))
        c1 = min(nx - 1, max(0, int((max(xs) - bx1) / eff_cw)))
        r0 = min(ny - 1, max(0, int((min(ys) - by1) / eff_ch)))
        r1 = min(ny - 1, max(0, int((max(ys) - by1) / eff_ch)))
        span = max(1, (c1 - c0 + 1) * (r1 - r0 + 1))
        if span > 120:
            continue
        w = (1.5 if _is_power_plane_candidate(net) else 1.0) * (len(pts) - 1) / math.sqrt(span)
        for ri in range(r0, r1 + 1):
            for ci in range(c0, c1 + 1):
                grid[ri][ci] += w

    hotspots: list[dict[str, Any]] = []
    for ri in range(ny):
        for ci in range(nx):
            val = grid[ri][ci]
            if val < 10.0:
                continue
            sev = "HIGH" if val >= 18.0 else "MEDIUM"
            cx = bx1 + (ci + 0.5) * eff_cw
            cy = by1 + (ri + 0.5) * eff_ch
            hotspots.append(
                {
                    "x_mm": round(cx * MIL_TO_MM, 2),
                    "y_mm": round(cy * MIL_TO_MM, 2),
                    "demand": round(val, 1),
                    "severity": sev,
                }
            )
    hotspots.sort(key=lambda h: -h["demand"])
    high_hotspots = sum(1 for h in hotspots if h["severity"] == "HIGH")
    high_risk_count = len(moat_intruders) + high_hotspots
    penalty = len(moat_intruders) * 9.0 + high_hotspots * 5.0 + max(0, len(hotspots) - high_hotspots) * 1.2
    congestion_score = max(0, min(100, int(round(100.0 - penalty))))
    verdict = "READY" if (not moat_intruders and high_hotspots <= 1) else ("SEVERE" if high_risk_count >= 5 else "CONGESTED")

    report: dict[str, Any] = {
        "view": "congestion",
        "pcb_title": pcb.title,
        "board_mm": [round((bx2 - bx1) * MIL_TO_MM, 2), round((by2 - by1) * MIL_TO_MM, 2)],
        "moat_mm": round(float(moat_mm), 2),
        "cell_mm": round(float(cell_mm), 2),
        "congestion_score": congestion_score,
        "routable_verdict": verdict,
        "high_risk_count": high_risk_count,
        "fine_pitch_ics": fine_pitch_ics,
        "moat_intruders": moat_intruders,
        "hotspots": hotspots[:40],
        "svg_path": None,
    }
    if svg_out is not None:
        svg_out.parent.mkdir(parents=True, exist_ok=True)
        svg_out.write_text(render_congestion_svg(pcb, report), encoding="utf-8")
        report["svg_path"] = str(svg_out.resolve())
    return report


def inspect_pcb_spatial(
    pcb: ParsedPcb,
    *,
    view: str = "summary",
    net_filter: str | None = None,
    side_filter: str | None = None,
    rect_mm: tuple[float, float, float, float] | None = None,
    include_split_preview: bool = True,
    svg_out: Path | None = None,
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
        power_lids = _resolve_power_layer_ids(pcb, cu_layers)
        out: dict[str, Any] = {
            "view": "power",
            "board_mm": [bw_mm, bh_mm],
            "copper_layers": cu_layers,
            "power_layer_id": power_lids[0],
            "power_layer_ids": power_lids,
            "rails": rails_out,
        }
        if include_split_preview:
            sp = plan_split_power_planes(pcb)
            out["suggested_split_power_plan"] = {
                "power_layer_id": sp.get("power_layer_id"),
                "power_layer_ids": sp.get("power_layer_ids", power_lids),
                "primary_net": sp.get("primary_net"),
                "secondary_nets": sp.get("secondary_nets", []),
                "islands": sp.get("islands", []),
                "skipped_trace_rails": sp.get("skipped_trace_rails", []),
                "seam_crossing_count": sp.get("seam_crossing_count", 0),
                "seam_crossings_sample": (sp.get("seam_crossings") or [])[:10],
            }
        return out

    if v == "health":
        from .pcb_metrics import compute_layout_health_profile

        return {"view": "health", "board_mm": [bw_mm, bh_mm], **compute_layout_health_profile(pcb)}

    if v == "dfm":
        from .board_views import render_dfm_overlay_view
        from .pcb_audit import audit_pcb_geometry

        rep = audit_pcb_geometry(pcb)
        out_dfm: dict[str, Any] = {
            "view": "dfm",
            "board_mm": [bw_mm, bh_mm],
            "passed": rep["passed"],
            "p21": rep["summary"].get("placement_dfm_p21"),
            "p22": rep["summary"].get("board_edge_overhang_p22"),
            "p23": rep["summary"].get("via_body_pad_dfm_p23"),
            "power_and_advisories": rep["summary"].get("power_and_advisories"),
            "layout_health_profile": rep["summary"].get("layout_health_profile"),
        }
        if svg_out is not None:
            ov = render_dfm_overlay_view(pcb, Path(svg_out).with_suffix(""), audit_report=rep, formats=("svg", "png"))
            out_dfm["overlay"] = ov
        return out_dfm

    if v == "components":
        from .pcb_metrics import component_local_envelope_info, compute_edge_alignment_offsets

        sf = (side_filter or "").strip().lower()
        comps_out = []
        for des, comp in sorted(pcb.components.items()):
            side = "bottom" if comp.layer_id == 2 else "top"
            if sf and sf not in {side, str(comp.layer_id)}:
                continue
            cx1, cy1, cx2, cy2 = comp.bbox
            env = component_local_envelope_info(comp)
            ealign = compute_edge_alignment_offsets(comp)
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
                    **env,
                    "edge_alignment": ealign,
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
        from .pcb_metrics import audit_pcb_timing_and_diff_pairs

        return audit_pcb_timing_and_diff_pairs(pcb)

    if v == "aesthetics":
        from .master_rules import score_master_taishan_aesthetics
        from .pcb_metrics import audit_pcb_routing_aesthetics

        aes = _refine_aesthetics_for_bga_and_meanders(pcb, audit_pcb_routing_aesthetics(pcb))
        aes["master_taishan_score"] = score_master_taishan_aesthetics(pcb)
        return aes

    if v == "congestion":
        return analyze_pcb_congestion(pcb, svg_out=svg_out)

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
    from .master_rules import score_master_taishan_aesthetics
    from .pcb_metrics import compute_layout_health_profile

    trk_by_layer = dict(collections.Counter(t.layer_id for t in pcb.tracks))
    isl = analyze_poured_islands_and_stitching(pcb)
    sp = plan_split_power_planes(pcb)
    mt_score = score_master_taishan_aesthetics(pcb)
    health = compute_layout_health_profile(pcb)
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
        "layout_health_profile": health,
        "power_plane_split_opportunity": {
            "power_layer_id": sp.get("power_layer_id"),
            "power_layer_ids": sp.get("power_layer_ids", []),
            "primary_net": sp.get("primary_net"),
            "secondary_nets": sp.get("secondary_nets", []),
            "seam_crossing_count": sp.get("seam_crossing_count", 0),
        },
        "master_taishan_score": {
            "tier": mt_score["tier"],
            "score": mt_score["score"],
            "grade": mt_score["grade"],
            "single_inner_layer_pct": mt_score["metrics"]["single_inner_layer_pct"],
            "avg_vias_per_sig_net": mt_score["metrics"]["avg_vias_per_sig_net"],
            "octilinear_45deg_pct": mt_score["metrics"]["octilinear_45deg_pct"],
            "bus_parallelism_pct": mt_score["metrics"]["bus_parallelism_pct"],
            "reference_plane_purity_pct": mt_score["metrics"]["reference_plane_purity_pct"],
            "via_standardization_pct": mt_score["metrics"]["via_standardization_pct"],
            "micro_jitter_pct": mt_score["metrics"]["micro_jitter_pct"],
            "gaps": mt_score["gaps"],
        },
    }


def _is_octilinear_seg_deg(
    x1: float, y1: float, x2: float, y2: float, tol_deg: float = 2.5
) -> bool:
    dx, dy = x2 - x1, y2 - y1
    if dx == 0.0 and dy == 0.0:
        return True
    ang = abs(math.degrees(math.atan2(dy, dx))) % 180.0
    return any(abs(ang - t) <= tol_deg for t in (0.0, 45.0, 90.0, 135.0, 180.0))


def _count_length_tuning_meander_segments(pcb: ParsedPcb) -> int:
    """Identify short (<10 mil) octilinear segments belonging to intentional tuning meanders."""
    short_indices_by_net_layer: dict[tuple[str, int], list[int]] = collections.defaultdict(list)
    by_net_layer: dict[tuple[str, int], list[tuple[int, Any, float]]] = collections.defaultdict(list)
    for idx, tr in enumerate(pcb.tracks):
        sl = math.hypot(tr.x2 - tr.x1, tr.y2 - tr.y1)
        key = (tr.net or "", int(tr.layer_id))
        by_net_layer[key].append((idx, tr, sl))
        if sl < 10.0 and _is_octilinear_seg_deg(tr.x1, tr.y1, tr.x2, tr.y2, tol_deg=2.5):
            short_indices_by_net_layer[key].append(idx)

    def _pt_key(x: float, y: float) -> tuple[int, int]:
        return (int(round(x * 2.0)), int(round(y * 2.0)))

    meander_ids: set[int] = set()
    for key, short_list in short_indices_by_net_layer.items():
        if not key[0] or len(short_list) < 2:
            continue
        items = by_net_layer[key]
        # Endpoint adjacency over ALL octilinear segments on this (net, layer)
        ep_map: dict[tuple[int, int], list[tuple[int, Any, float, tuple[int, int]]]] = collections.defaultdict(list)
        for idx, tr, sl in items:
            if not _is_octilinear_seg_deg(tr.x1, tr.y1, tr.x2, tr.y2, tol_deg=2.5):
                continue
            k1, k2 = _pt_key(tr.x1, tr.y1), _pt_key(tr.x2, tr.y2)
            ep_map[k1].append((idx, tr, sl, k2))
            ep_map[k2].append((idx, tr, sl, k1))

        # 1) Connected runs of >= 3 short (<10 mil) octilinear segments
        short_set = set(short_list)
        visited: set[int] = set()
        for s_idx in short_list:
            if s_idx in visited:
                continue
            comp: set[int] = set()
            stack = [s_idx]
            while stack:
                cur = stack.pop()
                if cur in comp:
                    continue
                comp.add(cur)
                tr_c = pcb.tracks[cur]
                for ek in (_pt_key(tr_c.x1, tr_c.y1), _pt_key(tr_c.x2, tr_c.y2)):
                    for n_idx, _, _, _ in ep_map.get(ek, ()):
                        if n_idx in short_set and n_idx not in comp:
                            stack.append(n_idx)
            visited |= comp
            if len(comp) >= 3:
                meander_ids |= comp

        # 2) Hairpin / trombone U-bend caps: short (<10 mil) bridge between two antiparallel legs
        cap_candidates: set[int] = set()
        for s_idx in short_list:
            tr_s = pcb.tracks[s_idx]
            sl_s = math.hypot(tr_s.x2 - tr_s.x1, tr_s.y2 - tr_s.y1)
            if sl_s < 0.5:
                continue
            ux, uy = (tr_s.x2 - tr_s.x1) / sl_s, (tr_s.y2 - tr_s.y1) / sl_s
            k1, k2 = _pt_key(tr_s.x1, tr_s.y1), _pt_key(tr_s.x2, tr_s.y2)
            legs1 = [e for e in ep_map.get(k1, ()) if e[0] != s_idx and e[2] >= 6.0]
            legs2 = [e for e in ep_map.get(k2, ()) if e[0] != s_idx and e[2] >= 6.0]
            is_cap = False
            for _, t1, l1, _ in legs1:
                # Vector pointing INTO leg1 away from k1
                if _pt_key(t1.x1, t1.y1) == k1:
                    v1x, v1y = (t1.x2 - t1.x1) / l1, (t1.y2 - t1.y1) / l1
                else:
                    v1x, v1y = (t1.x1 - t1.x2) / l1, (t1.y1 - t1.y2) / l1
                if abs(v1x * ux + v1y * uy) > 0.75:
                    continue
                for _, t2, l2, _ in legs2:
                    if _pt_key(t2.x1, t2.y1) == k2:
                        v2x, v2y = (t2.x2 - t2.x1) / l2, (t2.y2 - t2.y1) / l2
                    else:
                        v2x, v2y = (t2.x1 - t2.x2) / l2, (t2.y1 - t2.y2) / l2
                    # Both legs leave the cap in the SAME parallel direction (hairpin U-turn!)
                    if (v1x * v2x + v1y * v2y) >= 0.90 and abs(v2x * ux + v2y * uy) <= 0.75:
                        is_cap = True
                        break
                if is_cap:
                    break
            if is_cap:
                cap_candidates.add(s_idx)
        if len(cap_candidates) >= 2:
            meander_ids |= cap_candidates

    return len(meander_ids)


def _scaled_single_layer_target_pct(n_copper_layers: int, bga_max_pin_count: int) -> float:
    """Scale single-layer track share benchmark gracefully for 8L/10L/12L and dense BGA boards."""
    if n_copper_layers <= 4:
        return 68.0
    if n_copper_layers == 6:
        return 54.0 if bga_max_pin_count >= 144 else 48.0
    if n_copper_layers == 8:
        return 58.0 if bga_max_pin_count >= 144 else 55.0
    if n_copper_layers == 10:
        return 60.0 if bga_max_pin_count >= 144 else 57.0
    return 62.0 if bga_max_pin_count >= 144 else 58.0


def _refine_aesthetics_for_bga_and_meanders(pcb: ParsedPcb, raw: dict[str, Any]) -> dict[str, Any]:
    """Post-process aesthetics metrics to exclude length-tuning meanders and scale 8L-12L BGA targets (`PP16`)."""
    cu_layers = active_copper_layers(pcb)
    n_cu = len(cu_layers)
    bga_max_pins = max(
        (
            len(c.pads)
            for c in pcb.components.values()
            if "BGA" in (c.footprint_name or "").upper()
            or "BGA" in (c.mpn or "").upper()
            or len(c.pads) >= 144
        ),
        default=0,
    )
    target_layer_pct = _scaled_single_layer_target_pct(n_cu, bga_max_pins)
    excluded_meanders = _count_length_tuning_meander_segments(pcb)

    if excluded_meanders == 0 and (
        (n_cu == 4 and target_layer_pct == 68.0)
        or (n_cu == 6 and target_layer_pct == 48.0)
        or n_cu < 4
    ):
        return raw

    out = dict(raw)
    tot_t = max(1, int(raw.get("tracks_total") or len(pcb.tracks)))
    old_jitter = int(raw.get("micro_jitter_tracks") or 0)
    old_jitter_pct = float(raw.get("micro_jitter_pct") or 0.0)
    new_jitter = max(0, old_jitter - excluded_meanders)
    new_jitter_pct = round(100.0 * new_jitter / tot_t, 1)

    max_layer_pct = float(raw.get("max_single_layer_pct") or 0.0)
    old_score = float(raw.get("aesthetics_score") or 0.0)

    old_layer_pen = (
        min(18.0, (max_layer_pct - 48.0) * 0.9)
        if (n_cu >= 6 and max_layer_pct > 48.0)
        else (min(15.0, (max_layer_pct - 68.0) * 0.8) if (n_cu == 4 and max_layer_pct > 68.0) else 0.0)
    )
    new_layer_pen = (
        min(18.0, (max_layer_pct - target_layer_pct) * 0.9)
        if (n_cu >= 6 and max_layer_pct > target_layer_pct)
        else (min(15.0, (max_layer_pct - target_layer_pct) * 0.8) if (n_cu == 4 and max_layer_pct > target_layer_pct) else 0.0)
    )
    old_jitter_pen = min(10.0, (old_jitter_pct - 18.0) * 0.5) if old_jitter_pct > 18.0 else 0.0
    new_jitter_pen = min(10.0, (new_jitter_pct - 18.0) * 0.5) if new_jitter_pct > 18.0 else 0.0

    new_score = round(
        max(0.0, min(100.0, old_score + (old_layer_pen - new_layer_pen) + (old_jitter_pen - new_jitter_pen))),
        1,
    )

    out["aesthetics_score"] = new_score
    out["micro_jitter_tracks"] = new_jitter
    out["micro_jitter_pct"] = new_jitter_pct
    out["excluded_meander_tracks"] = excluded_meanders
    out["layer_balance_target_pct"] = target_layer_pct
    out["board_layers"] = n_cu
    out["bga_max_pin_count"] = bga_max_pins

    recs = list(raw.get("recommendations") or [])
    if max_layer_pct <= target_layer_pct:
        recs = [r for r in recs if "rebalance load off BottomLayer" not in r]
    if new_jitter_pct <= 22.0:
        recs = [r for r in recs if "straighten sub-10mil micro-jogs" not in r]
    out["recommendations"] = recs

    bench = dict(raw.get("benchmark_reference") or {})
    bench["scaled_target"] = {
        "layers": n_cu,
        "bga_max_pin_count": bga_max_pins,
        "max_single_layer_pct": f"<= {target_layer_pct:.1f}%",
        "excluded_meander_tracks": excluded_meanders,
    }
    out["benchmark_reference"] = bench
    return out


def extract_layer48_body_outlines_from_docs(
    docs: Sequence[RawDoc],
    pcb_title: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Extract true EasyEDA Pro Layer 48 (Component Shape / body outline) bboxes per placed designator.

    Strictly reads ONLY `layerId == 48` primitives from each component's bound `FOOTPRINT` document.
    Never substitutes copper pad bounding boxes or silkscreen (`layerId == 3`) as entity body outlines!
    """
    fp_l48_by_uuid: dict[str, dict[str, Any]] = {}
    fp_l48_by_title: dict[str, dict[str, Any]] = {}

    for d in docs:
        if d.doc_type != "FOOTPRINT":
            continue
        meta_rec = d.records.get("META")
        title = str(meta_rec[2].get("title") or "") if meta_rec else ""
        origin_x = 0.0
        origin_y = 0.0
        l48_pts: list[tuple[float, float]] = []
        l48_prim_count = 0

        for _rid, (_seq, rtype, body) in d.records.items():
            if rtype == "CANVAS":
                origin_x = float(body.get("originX") or 0.0)
                origin_y = float(body.get("originY") or 0.0)
                continue
            lid = int(body.get("layerId") or 0) if body.get("layerId") is not None else 0
            if lid != 48:
                continue
            pts_here: list[tuple[float, float]] = []
            if "path" in body and body.get("path") is not None:
                pts_here.extend(parse_path_points(body.get("path")))
            elif rtype == "LINE" and all(k in body for k in ("startX", "startY", "endX", "endY")):
                pts_here.extend(
                    [
                        (float(body["startX"]), float(body["startY"])),
                        (float(body["endX"]), float(body["endY"])),
                    ]
                )
            elif rtype == "RECT" and all(k in body for k in ("x", "y", "width", "height")):
                rx, ry = float(body["x"]), float(body["y"])
                rw, rh = float(body["width"]), float(body["height"])
                pts_here.extend([(rx, ry), (rx + rw, ry + rh)])
            elif rtype == "CIRCLE" and "centerX" in body and "centerY" in body:
                ccx, ccy = float(body["centerX"]), float(body["centerY"])
                rr = float(body.get("radius") or (float(body.get("diameter") or 0.0) * 0.5))
                if rr > 0.0:
                    pts_here.extend([(ccx - rr, ccy - rr), (ccx + rr, ccy + rr)])
            if pts_here:
                l48_prim_count += 1
                l48_pts.extend(pts_here)

        if origin_x != 0.0 or origin_y != 0.0:
            l48_pts = [(px - origin_x, py - origin_y) for px, py in l48_pts]

        if l48_pts:
            bb_mil = points_bbox(l48_pts)
            entry = {
                "footprint_uuid": d.uuid,
                "footprint_name": title,
                "has_layer48": True,
                "layer48_primitives": l48_prim_count,
                "local_bbox_mil": bb_mil,
                "local_bbox_mm": tuple(round(v * MIL_TO_MM, 4) for v in bb_mil),
                "width_mm": round((bb_mil[2] - bb_mil[0]) * MIL_TO_MM, 3),
                "height_mm": round((bb_mil[3] - bb_mil[1]) * MIL_TO_MM, 3),
                "source": "layer_48",
            }
        else:
            entry = {
                "footprint_uuid": d.uuid,
                "footprint_name": title,
                "has_layer48": False,
                "layer48_primitives": 0,
                "local_bbox_mil": None,
                "local_bbox_mm": None,
                "width_mm": None,
                "height_mm": None,
                "source": "MISSING_LAYER_48",
            }
        fp_l48_by_uuid[d.uuid] = entry
        if title and title not in fp_l48_by_title:
            fp_l48_by_title[title] = entry

    pcb_docs = [d for d in docs if d.doc_type == "PCB"]
    selected: RawDoc | None = None
    if pcb_title:
        for d in pcb_docs:
            meta = d.records.get("META")
            if meta and str(meta[2].get("title") or "") == pcb_title:
                selected = d
                break
    if selected is None and pcb_docs:
        selected = pcb_docs[0]

    out: dict[str, dict[str, Any]] = {}
    if selected is not None:
        comp_ids: set[str] = set()
        comp_attrs: dict[str, dict[str, str]] = collections.defaultdict(dict)
        for rid, (_seq, rtype, body) in selected.records.items():
            if rtype == "COMPONENT":
                comp_ids.add(rid)
            elif rtype == "ATTR":
                pid = str(body.get("parentId") or "")
                k = str(body.get("key") or "")
                if pid and k:
                    comp_attrs[pid][k] = str(body.get("value") or "")
        for cid in comp_ids:
            ca = comp_attrs.get(cid, {})
            des = ca.get("Designator", "").strip() or cid
            fp_uuid = ca.get("Footprint", "").strip()
            info = fp_l48_by_uuid.get(fp_uuid)
            if info is not None:
                out[des] = dict(info)
    # Also retain footprint-title fallback keys prefixed by `fp::`
    for fp_title, info in fp_l48_by_title.items():
        out.setdefault(f"fp::{fp_title}", dict(info))
    return out


def _normalize_outline_spec_mm(spec: Any, default_source: str = "reference") -> dict[str, Any] | None:
    if spec is None:
        return None
    if isinstance(spec, (tuple, list)):
        if len(spec) == 2:
            w, h = float(spec[0]), float(spec[1])
            return {
                "width_mm": round(w, 3),
                "height_mm": round(h, 3),
                "local_bbox_mm": (-w * 0.5, -h * 0.5, w * 0.5, h * 0.5),
                "source": default_source,
                "expected_pad_count": None,
            }
        if len(spec) == 4:
            x1, y1, x2, y2 = (float(v) for v in spec)
            return {
                "width_mm": round(x2 - x1, 3),
                "height_mm": round(y2 - y1, 3),
                "local_bbox_mm": (x1, y1, x2, y2),
                "source": default_source,
                "expected_pad_count": None,
            }
        return None
    if isinstance(spec, dict):
        src = str(spec.get("source") or default_source)
        exp_pads = spec.get("pad_count") if spec.get("pad_count") is not None else spec.get("expected_pad_count")
        if spec.get("local_bbox_mm") is not None and len(spec["local_bbox_mm"]) == 4:
            x1, y1, x2, y2 = (float(v) for v in spec["local_bbox_mm"])
            return {
                "width_mm": round(x2 - x1, 3),
                "height_mm": round(y2 - y1, 3),
                "local_bbox_mm": (x1, y1, x2, y2),
                "source": src,
                "expected_pad_count": int(exp_pads) if exp_pads is not None else None,
            }
        if spec.get("bbox_mm") is not None and len(spec["bbox_mm"]) == 4:
            x1, y1, x2, y2 = (float(v) for v in spec["bbox_mm"])
            return {
                "width_mm": round(x2 - x1, 3),
                "height_mm": round(y2 - y1, 3),
                "local_bbox_mm": (x1, y1, x2, y2),
                "source": src,
                "expected_pad_count": int(exp_pads) if exp_pads is not None else None,
            }
        w_val = spec.get("width_mm", spec.get("w_mm", spec.get("x_mm")))
        h_val = spec.get("height_mm", spec.get("h_mm", spec.get("y_mm")))
        if w_val is not None and h_val is not None:
            w, h = float(w_val), float(h_val)
            return {
                "width_mm": round(w, 3),
                "height_mm": round(h, 3),
                "local_bbox_mm": (-w * 0.5, -h * 0.5, w * 0.5, h * 0.5),
                "source": src,
                "expected_pad_count": int(exp_pads) if exp_pads is not None else None,
            }
    return None


def _world_to_comp_local_mm(comp: PcbComponent, wx_mil: float, wy_mil: float) -> tuple[float, float]:
    """Transform a board-space mil coordinate into `comp`'s local mm coordinate frame (undoing angle & Bottom mirror)."""
    dx_mm = (wx_mil - comp.x) * MIL_TO_MM
    dy_mm = (wy_mil - comp.y) * MIL_TO_MM
    rad = math.radians(-comp.angle)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    lx = dx_mm * cos_a - dy_mm * sin_a
    ly = dx_mm * sin_a + dy_mm * cos_a
    if comp.layer_id == 2:
        ly = -ly
    return lx, ly


def audit_footprint_body_discrepancies(
    pcb: ParsedPcb,
    reference_outlines: dict[str, Any],
    *,
    docs: Sequence[RawDoc] | None = None,
    project_dir: Path | str | None = None,
    actual_body_outlines: dict[str, Any] | None = None,
    tolerance_mm: float = 0.25,
    clearance_mm: float = 0.0,
) -> dict[str, Any]:
    """Audit placed components' true Layer 48 entity body outlines against mechanical reference specifications.

    - Strictly compares true Layer 48 body outlines (`docs` / `project_dir` / `actual_body_outlines`) against
      `reference_outlines` (keyed by designator, footprint name, or MPN).
    - NEVER substitutes pad bounding boxes when Layer 48 body geometry is missing — reports `status="UNVERIFIED"`
      and `body_source="MISSING_LAYER_48"` instead.
    - Projects the reference mechanical outline at each component's real board placement `(x, y, angle, layer_id)`
      to detect same-side neighbor assembly interferences (component centers & pad intrusions with relative mm offsets).
    """
    loaded_docs = list(docs) if docs is not None else (load_project_docs(Path(project_dir)) if project_dir is not None else [])
    l48_map = extract_layer48_body_outlines_from_docs(loaded_docs) if loaded_docs else {}
    explicit_actual = dict(actual_body_outlines or {})

    items: list[dict[str, Any]] = []
    discrepancy_count = 0
    shrunk_count = 0
    unverified_count = 0
    collision_comp_count = 0
    total_neighbor_collisions = 0

    for ref, comp in sorted(pcb.components.items()):
        # Look up reference mechanical outline by designator, footprint_name, or MPN
        ref_raw = None
        matched_key = ""
        for cand_k in (ref, comp.footprint_name, comp.mpn):
            if cand_k and cand_k in reference_outlines:
                ref_raw = reference_outlines[cand_k]
                matched_key = cand_k
                break
        if ref_raw is None:
            continue

        ref_norm = _normalize_outline_spec_mm(ref_raw, default_source=f"reference_outlines[{matched_key}]")
        if ref_norm is None:
            continue

        ref_w = ref_norm["width_mm"]
        ref_h = ref_norm["height_mm"]
        rx1, ry1, rx2, ry2 = ref_norm["local_bbox_mm"]

        # Resolve TRUE Layer 48 actual body outline (NEVER falling back to pad bbox!)
        act_norm: dict[str, Any] | None = None
        body_source = "MISSING_LAYER_48"

        for act_k in (ref, comp.footprint_name):
            if act_k and act_k in explicit_actual:
                act_val = explicit_actual[act_k]
                if act_val is None:
                    act_norm = None
                    body_source = "MISSING_LAYER_48"
                else:
                    act_norm = _normalize_outline_spec_mm(act_val, default_source="layer_48")
                    body_source = act_norm["source"] if act_norm else "MISSING_LAYER_48"
                break
        else:
            l48_hit = l48_map.get(ref) or (l48_map.get(f"fp::{comp.footprint_name}") if comp.footprint_name else None)
            if l48_hit is not None and l48_hit.get("has_layer48"):
                act_norm = _normalize_outline_spec_mm(l48_hit, default_source="layer_48")
                body_source = "layer_48"
            elif (comp_l48 := getattr(comp, "layer48_bbox", None)) is not None:
                act_norm = _normalize_outline_spec_mm(comp_l48, default_source="layer_48")
                body_source = "layer_48"

        # Diagnostic pad bbox only (explicitly never used as entity body!)
        pad_bbox_diag_mm: list[float] | None = None
        if comp.pads:
            pad_pts = [
                pt
                for p in comp.pads
                for pt in (
                    (p.x - p.width * 0.5, p.y - p.height * 0.5),
                    (p.x + p.width * 0.5, p.y + p.height * 0.5),
                )
            ]
            pbb = points_bbox(pad_pts)
            pad_bbox_diag_mm = [round((pbb[2] - pbb[0]) * MIL_TO_MM, 3), round((pbb[3] - pbb[1]) * MIL_TO_MM, 3)]

        if act_norm is None:
            actual_w: float | None = None
            actual_h: float | None = None
            dw_mm: float | None = None
            dh_mm: float | None = None
            area_ratio: float | None = None
            discrepancy_type = "MISSING_LAYER_48"
            status = "UNVERIFIED"
            unverified_count += 1
        else:
            actual_w = act_norm["width_mm"]
            actual_h = act_norm["height_mm"]
            dw_mm = round(actual_w - ref_w, 3)
            dh_mm = round(actual_h - ref_h, 3)
            area_ratio = round((actual_w * actual_h) / max(1e-9, ref_w * ref_h), 4)
            if abs(dw_mm) <= tolerance_mm and abs(dh_mm) <= tolerance_mm:
                discrepancy_type = "MATCH"
                status = "PASS"
            elif abs(actual_w - ref_h) <= tolerance_mm and abs(actual_h - ref_w) <= tolerance_mm:
                discrepancy_type = "ROTATED_90_BODY"
                status = "DISCREPANCY"
                discrepancy_count += 1
            elif actual_w < ref_w - tolerance_mm or actual_h < ref_h - tolerance_mm:
                discrepancy_type = "SHRUNK_BODY"
                status = "DISCREPANCY"
                discrepancy_count += 1
                shrunk_count += 1
            else:
                discrepancy_type = "OVERSIZED_BODY"
                status = "DISCREPANCY"
                discrepancy_count += 1

        # Project true reference body at component's real placement to detect same-side neighbor collisions
        ex1, ey1 = rx1 - clearance_mm, ry1 - clearance_mm
        ex2, ey2 = rx2 + clearance_mm, ry2 + clearance_mm

        def _pt_in_ref(
            lx: float,
            ly: float,
            _x1: float = ex1,
            _y1: float = ey1,
            _x2: float = ex2,
            _y2: float = ey2,
        ) -> bool:
            return _x1 <= lx <= _x2 and _y1 <= ly <= _y2

        neighbor_collisions: list[dict[str, Any]] = []
        for other_ref, other in sorted(pcb.components.items()):
            if other_ref == ref or other.layer_id != comp.layer_id:
                continue
            ocx, ocy = _world_to_comp_local_mm(comp, other.x, other.y)
            center_inside = _pt_in_ref(ocx, ocy)

            colliding_pads: list[dict[str, Any]] = []
            for p in other.pads:
                if p.layer_id not in {comp.layer_id, 12}:
                    continue
                plx, ply = _world_to_comp_local_mm(comp, p.x, p.y)
                pad_center_in = _pt_in_ref(plx, ply)
                pad_corner_in = False
                if not pad_center_in:
                    hw, hh = p.width * 0.5, p.height * 0.5
                    for cx_p, cy_p in (
                        (p.x - hw, p.y - hh),
                        (p.x + hw, p.y - hh),
                        (p.x + hw, p.y + hh),
                        (p.x - hw, p.y + hh),
                    ):
                        clx, cly = _world_to_comp_local_mm(comp, cx_p, cy_p)
                        if _pt_in_ref(clx, cly):
                            pad_corner_in = True
                            break
                if pad_center_in or pad_corner_in:
                    colliding_pads.append(
                        {
                            "pad": p.num,
                            "rel_mm": [round(plx, 3), round(ply, 3)],
                            "center_inside": pad_center_in,
                        }
                    )

            if center_inside or colliding_pads:
                kinds: list[str] = []
                if center_inside:
                    kinds.append("component_center_inside_ref_body")
                if any(cp["center_inside"] for cp in colliding_pads):
                    kinds.append("pad_center_inside_ref_body")
                elif colliding_pads:
                    kinds.append("pad_copper_overlaps_ref_body")
                neighbor_collisions.append(
                    {
                        "neighbor_ref": other_ref,
                        "neighbor_footprint": other.footprint_name,
                        "layer_id": other.layer_id,
                        "center_rel_mm": [round(ocx, 3), round(ocy, 3)],
                        "center_inside_ref_body": center_inside,
                        "colliding_pads": colliding_pads,
                        "collision_kinds": kinds,
                    }
                )

        if neighbor_collisions:
            collision_comp_count += 1
            total_neighbor_collisions += len(neighbor_collisions)
            if status == "PASS":
                status = "ASSEMBLY_COLLISION"

        pad_count_mismatch = (
            ref_norm["expected_pad_count"] is not None and len(comp.pads) != ref_norm["expected_pad_count"]
        )
        items.append(
            {
                "designator": ref,
                "footprint_name": comp.footprint_name,
                "mpn": comp.mpn,
                "layer_id": comp.layer_id,
                "angle": comp.angle,
                "status": status,
                "discrepancy_type": discrepancy_type,
                "body_source": body_source,
                "reference_source": ref_norm["source"],
                "actual_width_mm": actual_w,
                "actual_height_mm": actual_h,
                "reference_width_mm": ref_w,
                "reference_height_mm": ref_h,
                "delta_width_mm": dw_mm,
                "delta_height_mm": dh_mm,
                "area_ratio": area_ratio,
                "pad_count": len(comp.pads),
                "expected_pad_count": ref_norm["expected_pad_count"],
                "pad_count_mismatch": pad_count_mismatch,
                "pad_bbox_mm_not_used_as_body": pad_bbox_diag_mm,
                "neighbor_collisions": neighbor_collisions,
                "colliding_neighbor_refs": [nc["neighbor_ref"] for nc in neighbor_collisions],
            }
        )

    return {
        "ok": (
            discrepancy_count == 0
            and unverified_count == 0
            and total_neighbor_collisions == 0
            and all(not it["pad_count_mismatch"] for it in items)
        ),
        "audited_count": len(items),
        "discrepancy_count": discrepancy_count,
        "shrunk_count": shrunk_count,
        "unverified_count": unverified_count,
        "collision_component_count": collision_comp_count,
        "total_neighbor_collisions": total_neighbor_collisions,
        "items": items,
    }


def _is_power_or_gnd_signal_net(net: str) -> bool:
    u = (net or "").strip().upper()
    if not u or u in {"NC", "N/C", "DNC"}:
        return True
    if _GND_NET_RE.match(u) or u.endswith("_GND") or u.startswith("GND_") or u in {"PGND", "AGND", "DGND", "VSS"}:
        return True
    return _is_power_plane_candidate(u)


def _is_series_pass_through_component(comp: PcbComponent, *, allow_series_caps: bool = False) -> bool:
    """Return True if `comp` is a 2-pin series passive (resistor, bead, inductor, 0Ω jumper, optional AC cap)."""
    net_pads = [p for p in comp.pads if (p.net or "").strip() and (p.net or "").strip().upper() != "NC"]
    distinct_nets = {p.net.strip() for p in net_pads}
    if len(comp.pads) != 2 or len(distinct_nets) != 2:
        return False
    m_pref = re.match(r"^([A-Za-z]+)", (comp.designator or "").strip())
    pref = m_pref.group(1).upper() if m_pref else ""
    if pref in {"R", "RN", "FB", "L", "JP", "F"}:
        return True
    if allow_series_caps and pref == "C":
        return True
    val_u = f"{comp.value} {comp.mpn}".upper()
    if pref in {"J", "SJ"} and ("0R" in val_u or "0Ω" in val_u or "JUMPER" in val_u):
        return True
    return False


def _seg_to_rect_dist_insp(
    x1: float, y1: float, x2: float, y2: float,
    rx1: float, ry1: float, rx2: float, ry2: float,
) -> float:
    if (rx1 <= x1 <= rx2 and ry1 <= y1 <= ry2) or (rx1 <= x2 <= rx2 and ry1 <= y2 <= ry2):
        return 0.0
    edges = (
        (rx1, ry1, rx2, ry1),
        (rx2, ry1, rx2, ry2),
        (rx2, ry2, rx1, ry2),
        (rx1, ry2, rx1, ry1),
    )
    best = math.inf
    for ex1, ey1, ex2, ey2 in edges:
        if _seg_intersects_seg(x1, y1, x2, y2, ex1, ey1, ex2, ey2):
            return 0.0
        best = min(
            best,
            _seg_pt_dist(ex1, ey1, x1, y1, x2, y2),
            _seg_pt_dist(ex2, ey2, x1, y1, x2, y2),
            _seg_pt_dist(x1, y1, ex1, ey1, ex2, ey2),
            _seg_pt_dist(x2, y2, ex1, ey1, ex2, ey2),
        )
    return best


def _pt_to_rect_dist_insp(px: float, py: float, rx1: float, ry1: float, rx2: float, ry2: float) -> float:
    dx = max(rx1 - px, 0.0, px - rx2)
    dy = max(ry1 - py, 0.0, py - ry2)
    return math.hypot(dx, dy)


def _net_pad_connectivity_components(
    pcb: ParsedPcb,
    net: str,
    tracks: Sequence[Any],
    vias: Sequence[Any],
) -> tuple[dict[tuple[str, str], int], float, int]:
    """Compute union-find connected component IDs for every `(ref, pad.num)` endpoint on physical copper `net`.

    Returns `(endpoint_component_map, total_net_copper_length_mil, track_count)`.
    """
    ep_list: list[tuple[str, PcbPad]] = [
        (ref, p) for ref, c in pcb.components.items() for p in c.pads if p.net == net
    ]
    nt = [t for t in tracks if t.net == net]
    nv = [v for v in vias if v.net == net] + [fv for fv in pcb.footprint_vias if fv.net == net]
    npours = [pr for pr in (*pcb.pours, *pcb.fills) if pr.net == net and len(pr.polygon) >= 3]
    tot_len_mil = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in nt)

    n_ep = len(ep_list)
    if n_ep == 0:
        return {}, tot_len_mil, len(nt)

    t_off = n_ep
    v_off = t_off + len(nt)
    p_off = v_off + len(nv)
    par = list(range(p_off + len(npours)))

    def _f(a: int) -> int:
        while par[a] != a:
            par[a] = par[par[a]]
            a = par[a]
        return a

    def _u(a: int, b: int) -> None:
        ra, rb = _f(a), _f(b)
        if ra != rb:
            par[ra] = rb

    t_bboxes = [(min(t.x1, t.x2), min(t.y1, t.y2), max(t.x1, t.x2), max(t.y1, t.y2)) for t in nt]
    for i, ta in enumerate(nt):
        ax1, ay1, ax2, ay2 = t_bboxes[i]
        for j in range(i + 1, len(nt)):
            tb = nt[j]
            if tb.layer_id != ta.layer_id:
                continue
            tol = max(2.0, 0.5 * (ta.width + tb.width) + 0.5)
            bx1, by1, bx2, by2 = t_bboxes[j]
            if ax2 + tol < bx1 or bx2 + tol < ax1 or ay2 + tol < by1 or by2 + tol < ay1:
                continue
            if _seg_intersects_seg(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2) or min(
                _seg_pt_dist(ta.x1, ta.y1, tb.x1, tb.y1, tb.x2, tb.y2),
                _seg_pt_dist(ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2),
                _seg_pt_dist(tb.x1, tb.y1, ta.x1, ta.y1, ta.x2, ta.y2),
                _seg_pt_dist(tb.x2, tb.y2, ta.x1, ta.y1, ta.x2, ta.y2),
            ) <= tol:
                _u(t_off + i, t_off + j)

        for vi, vv in enumerate(nv):
            tol_v = max(2.0, vv.via_d * 0.5 + ta.width * 0.5 + 0.5)
            if vv.x < ax1 - tol_v or vv.x > ax2 + tol_v or vv.y < ay1 - tol_v or vv.y > ay2 + tol_v:
                continue
            if _seg_pt_dist(vv.x, vv.y, ta.x1, ta.y1, ta.x2, ta.y2) <= tol_v:
                _u(t_off + i, v_off + vi)

        for pi, (_ref_p, pp) in enumerate(ep_list):
            if pp.layer_id not in {ta.layer_id, 12}:
                continue
            tol_p = max(1.5, ta.width * 0.5 + 1.0)
            px1, py1 = pp.x - pp.width * 0.5, pp.y - pp.height * 0.5
            px2, py2 = pp.x + pp.width * 0.5, pp.y + pp.height * 0.5
            if ax2 + tol_p < px1 or px2 + tol_p < ax1 or ay2 + tol_p < py1 or py2 + tol_p < ay1:
                continue
            if _seg_to_rect_dist_insp(ta.x1, ta.y1, ta.x2, ta.y2, px1, py1, px2, py2) <= tol_p:
                _u(pi, t_off + i)

    for pi, (_ref_p, pp) in enumerate(ep_list):
        px1, py1 = pp.x - pp.width * 0.5, pp.y - pp.height * 0.5
        px2, py2 = pp.x + pp.width * 0.5, pp.y + pp.height * 0.5
        for vi, vv in enumerate(nv):
            if _pt_to_rect_dist_insp(vv.x, vv.y, px1, py1, px2, py2) <= vv.via_d * 0.5 + 1.5:
                _u(pi, v_off + vi)

    for qi, pr in enumerate(npours):
        pr_lid = int(pr.layer_id)
        for pi, (_ref_p, pp) in enumerate(ep_list):
            if pp.layer_id in {pr_lid, 12} and point_in_polygon(pp.x, pp.y, pr.polygon, eps=max(pp.width, pp.height) * 0.5 + 2.0):
                _u(pi, p_off + qi)
        for vi, vv in enumerate(nv):
            if point_in_polygon(vv.x, vv.y, pr.polygon, eps=vv.via_d * 0.5 + 2.0):
                _u(v_off + vi, p_off + qi)
        for ti, ta in enumerate(nt):
            if ta.layer_id == pr_lid and (
                point_in_polygon(ta.x1, ta.y1, pr.polygon, eps=ta.width * 0.5 + 1.0)
                or point_in_polygon(ta.x2, ta.y2, pr.polygon, eps=ta.width * 0.5 + 1.0)
            ):
                _u(t_off + ti, p_off + qi)

    comp_map = {(ref_p, pp.num): _f(pi) for pi, (ref_p, pp) in enumerate(ep_list)}
    return comp_map, tot_len_mil, len(nt)


def reconstruct_series_signal_paths(
    pcb: ParsedPcb,
    root_ref: str,
    target_ref: str | None = None,
    *,
    root_nets: Sequence[str] | set[str] | None = None,
    expected_signals: Sequence[str] | None = None,
    tracks: Sequence[Any] | None = None,
    vias: Sequence[Any] | None = None,
    max_hops: int = 3,
    allow_series_caps: bool = False,
) -> dict[str, Any]:
    """Reconstruct logical signal paths from physical pad endpoints across 2-pin series passives (resistors/beads/0Ω).

    - Keeps every physical copper net strictly separate (never merges two sides of a series resistor such as
      `EMMC_CLKOUT` and `$17N20` into one copper net!).
    - Independently verifies copper connectivity and length on each physical net segment AND discovers side
      branches hanging off intermediate nets (such as `R29 -> $13N43 -> SW3.1` on `EMMC_CLKOUT`).
    - Outputs three-column reconciliation (`planned_members`, `recognized_members`, `connected_members`) and exact diffs.
    """
    if root_ref not in pcb.components:
        raise KeyError(f"Root component '{root_ref}' not found in PCB")
    if target_ref is not None and target_ref not in pcb.components:
        raise KeyError(f"Target component '{target_ref}' not found in PCB")

    use_tracks = list(tracks) if tracks is not None else list(pcb.tracks)
    use_vias = list(vias) if vias is not None else list(pcb.vias)

    # Build net -> [(ref, pad)] index
    net_endpoints: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    series_comps: dict[str, tuple[PcbPad, PcbPad]] = {}
    for ref, comp in pcb.components.items():
        for p in comp.pads:
            pn = (p.net or "").strip()
            if pn and pn.upper() != "NC":
                net_endpoints[pn].append((ref, p))
        if _is_series_pass_through_component(comp, allow_series_caps=allow_series_caps):
            series_comps[ref] = (comp.pads[0], comp.pads[1])

    conn_cache: dict[str, tuple[dict[tuple[str, str], int], float, int]] = {}

    def _segment_info(net_name: str, ep_a: tuple[str, str], ep_b: tuple[str, str]) -> dict[str, Any]:
        if net_name not in conn_cache:
            conn_cache[net_name] = _net_pad_connectivity_components(pcb, net_name, use_tracks, use_vias)
        cmap, len_mil, t_cnt = conn_cache[net_name]
        ca = cmap.get(ep_a)
        cb = cmap.get(ep_b)
        connected = (ca is not None) and (cb is not None) and (ca == cb)
        return {
            "net": net_name,
            "from_endpoint": f"{ep_a[0]}.{ep_a[1]}",
            "to_endpoint": f"{ep_b[0]}.{ep_b[1]}",
            "connected": connected,
            "track_count": t_cnt,
            "length_mil": round(len_mil, 2),
            "length_mm": round(len_mil * MIL_TO_MM, 3),
        }

    root_comp = pcb.components[root_ref]
    root_net_filter = {str(n).strip() for n in root_nets} if root_nets is not None else None

    # Gather candidate starting pads on root_ref
    start_pads: list[PcbPad] = []
    for p in root_comp.pads:
        pn = (p.net or "").strip()
        if not pn or pn.upper() == "NC":
            continue
        if root_net_filter is not None:
            if pn not in root_net_filter:
                continue
        elif _is_power_or_gnd_signal_net(pn):
            continue
        start_pads.append(p)

    # DFS traversal from each start pad across 2-pin series elements without repeating nets or components
    raw_paths: list[dict[str, Any]] = []
    seen_path_keys: set[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = set()

    def _explore(
        start_pad: PcbPad,
        cur_ep: tuple[str, str],
        cur_net: str,
        visited_nets: tuple[str, ...],
        visited_series: tuple[dict[str, Any], ...],
        segments: tuple[dict[str, Any], ...],
        hops_left: int,
    ) -> None:
        for peer_ref, peer_pad in net_endpoints.get(cur_net, []):
            if (peer_ref, peer_pad.num) == cur_ep:
                continue
            if peer_ref == root_ref:
                continue
            seg = _segment_info(cur_net, cur_ep, (peer_ref, peer_pad.num))
            next_segments = (*segments, seg)

            if peer_ref in series_comps and peer_ref != target_ref and hops_left > 0:
                pa, pb = series_comps[peer_ref]
                other_pad = pb if pa.num == peer_pad.num else pa
                other_net = (other_pad.net or "").strip()
                if other_net and other_net not in visited_nets:
                    s_comp = pcb.components[peer_ref]
                    s_rec = {
                        "ref": peer_ref,
                        "in_pad": peer_pad.num,
                        "out_pad": other_pad.num,
                        "in_net": cur_net,
                        "out_net": other_net,
                        "value": s_comp.value,
                        "mpn": s_comp.mpn,
                        "footprint": s_comp.footprint_name,
                    }
                    if _is_power_or_gnd_signal_net(other_net):
                        # Pull-up / pull-down / termination branch to power or GND
                        pkey = (start_pad.num, f"{peer_ref}.{other_pad.num}", (*visited_nets, other_net), tuple(s["ref"] for s in (*visited_series, s_rec)))
                        if pkey not in seen_path_keys:
                            seen_path_keys.add(pkey)
                            raw_paths.append(
                                {
                                    "root_endpoint": f"{root_ref}.{start_pad.num}",
                                    "target_endpoint": f"{peer_ref}.{other_pad.num}",
                                    "target_ref": peer_ref,
                                    "root_net": start_pad.net.strip(),
                                    "terminal_net": other_net,
                                    "nets": list((*visited_nets, other_net)),
                                    "series_components": list((*visited_series, s_rec)),
                                    "segments": list(next_segments),
                                    "is_power_termination": True,
                                }
                            )
                    else:
                        _explore(
                            start_pad,
                            (peer_ref, other_pad.num),
                            other_net,
                            (*visited_nets, other_net),
                            (*visited_series, s_rec),
                            next_segments,
                            hops_left - 1,
                        )
                continue

            # Reached a non-series endpoint (or explicit target_ref or hop limit)
            pkey = (start_pad.num, f"{peer_ref}.{peer_pad.num}", visited_nets, tuple(s["ref"] for s in visited_series))
            if pkey not in seen_path_keys:
                seen_path_keys.add(pkey)
                raw_paths.append(
                    {
                        "root_endpoint": f"{root_ref}.{start_pad.num}",
                        "target_endpoint": f"{peer_ref}.{peer_pad.num}",
                        "target_ref": peer_ref,
                        "root_net": start_pad.net.strip(),
                        "terminal_net": cur_net,
                        "nets": list(visited_nets),
                        "series_components": list(visited_series),
                        "segments": list(next_segments),
                        "is_power_termination": False,
                    }
                )

    for sp in start_pads:
        _explore(sp, (root_ref, sp.num), sp.net.strip(), (sp.net.strip(),), (), (), max_hops)

    # Separate primary paths vs side branches
    primary_raw: list[dict[str, Any]] = []
    branch_pool: list[dict[str, Any]] = []
    for rp in raw_paths:
        if target_ref is not None:
            if rp["target_ref"] == target_ref and not rp["is_power_termination"]:
                primary_raw.append(rp)
            else:
                branch_pool.append(rp)
        else:
            if rp["is_power_termination"]:
                branch_pool.append(rp)
            else:
                primary_raw.append(rp)

    def _format_notation(rp: dict[str, Any]) -> str:
        parts = [rp["root_endpoint"]]
        for idx_s, seg in enumerate(rp["segments"]):
            parts.append(f"--[{seg['net']}]-->")
            if idx_s < len(rp["series_components"]):
                sc = rp["series_components"][idx_s]
                parts.append(f"{sc['ref']}({sc['in_pad']}->{sc['out_pad']})")
            else:
                parts.append(rp["target_endpoint"])
        if rp.get("is_power_termination"):
            parts.append(f"==[{rp['terminal_net']}]")
        return " ".join(parts)

    # Attach branches sharing a physical net / root endpoint to each primary path
    final_paths: list[dict[str, Any]] = []
    attached_branch_ids: set[int] = set()
    for rp in sorted(primary_raw, key=lambda x: (x["root_net"], x["target_endpoint"])):
        rp_net_set = set(rp["nets"])
        rp_series_refs = {s["ref"] for s in rp["series_components"]}
        my_branches: list[dict[str, Any]] = []
        for bi, br in enumerate(branch_pool):
            if br["root_endpoint"] != rp["root_endpoint"]:
                continue
            shared_nets = [n for n in br["nets"] if n in rp_net_set]
            if not shared_nets:
                continue
            # Exclude branches identical to the main path's series chain
            br_series_refs = [s["ref"] for s in br["series_components"]]
            if br["target_endpoint"] == rp["target_endpoint"] and br["nets"] == rp["nets"]:
                continue
            attached_branch_ids.add(bi)
            via_comp = next((r for r in br_series_refs if r not in rp_series_refs), br["target_ref"])
            br_kind = "power_termination_branch" if br["is_power_termination"] else "series_branch"
            my_branches.append(
                {
                    "branch_from_net": shared_nets[-1],
                    "via_component": via_comp,
                    "branch_kind": br_kind,
                    "nets": list(br["nets"]),
                    "series_components": list(br["series_components"]),
                    "segments": list(br["segments"]),
                    "terminal_ref": br["target_ref"],
                    "terminal_endpoint": br["target_endpoint"],
                    "terminal_net": br["terminal_net"],
                    "all_segments_connected": all(s["connected"] for s in br["segments"]),
                    "total_copper_length_mm": round(sum(s["length_mm"] for s in br["segments"]), 3),
                    "path_notation": _format_notation(br),
                }
            )
        all_conn = bool(rp["segments"]) and all(s["connected"] for s in rp["segments"])
        final_paths.append(
            {
                "signal": rp["root_net"],
                "root_endpoint": rp["root_endpoint"],
                "target_endpoint": rp["target_endpoint"],
                "target_ref": rp["target_ref"],
                "root_net": rp["root_net"],
                "terminal_net": rp["terminal_net"],
                "is_series_bridged": bool(rp["series_components"]),
                "nets": list(rp["nets"]),
                "series_components": list(rp["series_components"]),
                "segments": list(rp["segments"]),
                "branches": my_branches,
                "all_segments_connected": all_conn,
                "total_copper_length_mm": round(sum(s["length_mm"] for s in rp["segments"]), 3),
                "path_notation": _format_notation(rp),
            }
        )

    recognized_members = sorted({p["signal"] for p in final_paths})
    connected_members = sorted({p["signal"] for p in final_paths if p["all_segments_connected"]})
    if expected_signals is not None:
        planned_members = sorted({str(s).strip() for s in expected_signals if str(s).strip()})
        planned_source = "explicit"
    else:
        planned_members = list(recognized_members)
        planned_source = "derived_from_endpoints"

    p_set = set(planned_members)
    r_set = set(recognized_members)
    c_set = set(connected_members)
    diffs = {
        "planned_minus_recognized": sorted(p_set - r_set),
        "recognized_minus_planned": sorted(r_set - p_set),
        "recognized_minus_connected": sorted(r_set - c_set),
        "planned_minus_connected": sorted(p_set - c_set),
    }

    return {
        "ok": not diffs["planned_minus_recognized"] and not diffs["recognized_minus_connected"] and not diffs["planned_minus_connected"],
        "root_ref": root_ref,
        "target_ref": target_ref,
        "planned_source": planned_source,
        "path_count": len(final_paths),
        "series_bridged_count": sum(1 for p in final_paths if p["is_series_bridged"]),
        "planned_members": planned_members,
        "recognized_members": recognized_members,
        "connected_members": connected_members,
        "diffs": diffs,
        "reconciliation": {
            "planned_members": planned_members,
            "recognized_members": recognized_members,
            "connected_members": connected_members,
            **diffs,
        },
        "paths": final_paths,
        "all_branches": [b for p in final_paths for b in p["branches"]],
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
    svg_out: Path | None = None,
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
        svg_out=svg_out,
    )
    res["ok"] = True
    return res
