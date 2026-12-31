"""Pure-Python EasyEDA Pro V4 Container Parser for `.eprj3` folders and `.epro2` archives.

Implements EasyEDA Pro's eventual-consistency log replay (`(doc_uuid, id)` -> max `ticket` wins,
empty body after `||` = tombstone deletion, `DELETE_DOC.isDelete == true` = deleted document)
and extracts both:
  1. `ParsedPcb`: exact mil-space board outline, layers, components, transformed pads, tracks,
     vias, keepout regions, board cutouts, copper pours, and silkscreen strings;
  2. `extract_enet_from_project`: an `.enet`-compatible component/pin/net dictionary directly
     from `.eprj3` or `.epro2` without opening a browser or exporting manually.
"""

from __future__ import annotations

import json
import math
import re
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class RawDoc:
    doc_type: str
    uuid: str
    client: str
    records: dict[str, tuple[int, str, dict[str, Any]]] = field(default_factory=dict)
    deleted: bool = False


@dataclass
class PcbPad:
    num: str
    elem_id: str
    net: str
    layer_id: int
    x: float
    y: float
    width: float
    height: float
    hole_d: float = 0.0
    hole_w: float = 0.0
    hole_h: float = 0.0
    hole_type: str = "ROUND"
    hole_rel_angle: float = 0.0
    pad_offset_x: float = 0.0
    pad_offset_y: float = 0.0
    plated: bool = True
    pad_local_w: float = 0.0
    pad_local_h: float = 0.0
    pad_shape: str = "RECT"
    pad_angle: float = 0.0


@dataclass
class PcbComponent:
    comp_id: str
    designator: str
    layer_id: int
    x: float
    y: float
    angle: float
    footprint_name: str = ""
    mpn: str = ""
    lcsc: str = ""
    value: str = ""
    add_into_bom: bool = True
    pads: list[PcbPad] = field(default_factory=list)
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    pad_bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    body_bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    silk_bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    pad_bbox_local: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    body_bbox_local: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    silk_bbox_local: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    body_source: str = "pad"
    silk_source: str = "pad"
    body_polygons: list[list[tuple[float, float]]] = field(default_factory=list)
    silk_segments: list[tuple[float, float, float, float]] = field(default_factory=list)
    model_3d: str = ""
    model_3d_title: str = ""
    model_3d_transform: str = ""


@dataclass
class PcbTrack:
    track_id: str
    net: str
    layer_id: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    locked: bool = False


@dataclass
class PcbVia:
    via_id: str
    net: str
    x: float
    y: float
    hole_d: float
    via_d: float
    via_type: str = "NORMAL"
    start_layer_id: int | None = None
    end_layer_id: int | None = None
    unused_inner_layers: tuple[int, ...] = ()
    unsupported_reason: str | None = None
    locked: bool = False


@dataclass
class PcbRegion:
    region_id: str
    layer_id: int
    prohibit_types: list[str]
    bbox: tuple[float, float, float, float]
    polygon: list[tuple[float, float]]
    name: str = ""


@dataclass
class PcbPour:
    pour_id: str
    net: str
    layer_id: int
    name: str
    bbox: tuple[float, float, float, float]
    polygon: list[tuple[float, float]] = field(default_factory=list)
    raw_ring_count: int = 1
    unsupported_tokens: tuple[str, ...] = ()
    fineness: int = 3
    keep_island: bool = False
    order: int = 0


@dataclass
class PouredIsland:
    pour_id: str
    pour_name: str
    net: str
    layer_id: int
    bbox: tuple[float, float, float, float]
    polygon: list[tuple[float, float]] = field(default_factory=list)
    width_mil: float = 0.0
    height_mil: float = 0.0
    area_sq_mil: float = 0.0


@dataclass
class PcbSilkText:
    text_id: str
    layer_id: int
    x: float
    y: float
    text: str
    font_size: float
    angle: float
    mirror: bool
    origin: str = "CENTER_MIDDLE"


@dataclass
class ParsedPcb:
    title: str
    uuid: str
    board_bbox: tuple[float, float, float, float]
    board_outline: list[tuple[float, float]]
    cutouts: list[tuple[float, float, float, float]]
    layers: dict[int, dict[str, Any]]
    nets: set[str]
    components: dict[str, PcbComponent]
    tracks: list[PcbTrack]
    vias: list[PcbVia]
    regions: list[PcbRegion]
    pours: list[PcbPour]
    poured_count: int
    silk_texts: list[PcbSilkText]
    footprint_vias: list[PcbVia] = field(default_factory=list)
    footprint_holes: list[tuple[float, float, float, float]] = field(default_factory=list)
    board_outline_unsupported: tuple[str, ...] = ()
    fills: list[PcbPour] = field(default_factory=list)
    layer_phys: dict[int, dict[str, Any]] = field(default_factory=dict)
    poured_islands: list[PouredIsland] = field(default_factory=list)
    footprint_outline_lines: list[tuple[float, float, float, float]] = field(default_factory=list)
    cutout_polygons: list[list[tuple[float, float]]] = field(default_factory=list)
    footprint_hole_polygons: list[list[tuple[float, float]]] = field(default_factory=list)
    footprint_hole_owners: list[str] = field(default_factory=list)


def is_copper_layer_id(layer_id: int) -> bool:
    """Return True for EasyEDA Pro copper layers: Top (1), Bottom (2), and Inner1..Inner32 (15..46)."""
    return layer_id in {1, 2} or 15 <= layer_id <= 46


def active_copper_layers(pcb: ParsedPcb) -> list[int]:
    """Return sorted active copper layer IDs across declared PCB layers, tracks, and copper pours."""
    cu = {int(lid) for lid in pcb.layers if is_copper_layer_id(int(lid))}
    for tr in pcb.tracks:
        if is_copper_layer_id(int(tr.layer_id)):
            cu.add(int(tr.layer_id))
    for pr in pcb.pours:
        if is_copper_layer_id(int(pr.layer_id)):
            cu.add(int(pr.layer_id))
    return sorted(cu) if cu else [1, 2]


def inspect_path_geometry(path_obj: Any, *, allow_arc: bool = False) -> tuple[int, tuple[str, ...]]:
    """Inspect an EasyEDA Pro path array for multi-ring contours, curve primitives, or malformed tokens."""
    if not isinstance(path_obj, list) or not path_obj:
        return 0, ("EMPTY_OR_MALFORMED_PATH",)

    issues: list[str] = []

    def _inspect_flat(arr: Any) -> None:
        if not isinstance(arr, list) or not arr:
            issues.append("EMPTY_SUBPATH")
            return
        first = arr[0]
        if first == "R":
            if len(arr) < 5 or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) for v in arr[1:5]):
                issues.append("MALFORMED_RECT")
                return
            if float(arr[3]) <= 0.0 or float(arr[4]) <= 0.0:
                issues.append("DEGENERATE_RECT")
            if len(arr) >= 6 and arr[5] not in (None, 0, 0.0):
                if isinstance(arr[5], bool) or not isinstance(arr[5], (int, float)) or not math.isfinite(float(arr[5])):
                    issues.append("MALFORMED_RECT")
            if len(arr) >= 7 and arr[6] not in (None, 0, 0.0):
                if isinstance(arr[6], bool) or not isinstance(arr[6], (int, float)) or not math.isfinite(float(arr[6])) or float(arr[6]) < 0.0:
                    issues.append("MALFORMED_RECT")
            return
        if first == "CIRCLE":
            if (
                len(arr) < 4
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) for v in arr[1:4])
                or float(arr[3]) <= 0.0
            ):
                issues.append("MALFORMED_CIRCLE")
            return
        if isinstance(first, str) and first not in {"L"}:
            issues.append(f"UNSUPPORTED_TOKEN:{first}")
            return
        i = 0
        n = len(arr)
        while i < n:
            tok = arr[i]
            if isinstance(tok, str):
                if tok == "L":
                    i += 1
                    continue
                if tok in {"ARC", "CARC"} and allow_arc:
                    if (
                        i + 3 >= n
                        or any(isinstance(arr[i + k], bool) or not isinstance(arr[i + k], (int, float)) or not math.isfinite(float(arr[i + k])) for k in (1, 2, 3))
                        or not (1.0 <= abs(float(arr[i + 1])) <= 359.0)
                    ):
                        issues.append("MALFORMED_ARC")
                    i += 4
                    continue
                issues.append(f"UNSUPPORTED_TOKEN:{tok}")
                if tok in {"ARC", "CARC"}:
                    i += 4
                elif tok == "C":
                    i += 7
                else:
                    i += 1
                continue
            if isinstance(tok, bool) or not isinstance(tok, (int, float)):
                issues.append("MALFORMED_COORD_PAIR")
                i += 1
                continue
            if i + 1 >= n or isinstance(arr[i + 1], bool) or not isinstance(arr[i + 1], (int, float)):
                issues.append("MALFORMED_COORD_PAIR")
                i += 1
                continue
            if not (math.isfinite(float(tok)) and math.isfinite(float(arr[i + 1]))):
                issues.append("NON_FINITE_COORD")
            i += 2

    if isinstance(path_obj[0], list):
        ring_count = len(path_obj)
        if ring_count > 1:
            issues.append("MULTI_RING")
        for sub in path_obj:
            _inspect_flat(sub)
        return ring_count, tuple(dict.fromkeys(issues))

    _inspect_flat(path_obj)
    return 1, tuple(dict.fromkeys(issues))


def parse_path_subpaths(path_obj: Any) -> list[list[tuple[float, float]]]:
    """Decode an EasyEDA Pro single or complex path into independent point-list subpaths (preserving parallel FILL slots)."""
    if not isinstance(path_obj, list) or not path_obj:
        return []
    if isinstance(path_obj[0], list):
        subpaths: list[list[tuple[float, float]]] = []
        for sub in path_obj:
            pts = parse_path_points(sub)
            if pts:
                subpaths.append(pts)
        return subpaths
    pts = parse_path_points(path_obj)
    return [pts] if pts else []


def parse_path_points(path_obj: Any) -> list[tuple[float, float]]:
    """Decode EasyEDA Pro path arrays (`['R',x,y,w,h,...]`, `['CIRCLE',cx,cy,r]`, `[x0,y0,'L',...]`)."""
    if not isinstance(path_obj, list) or not path_obj:
        return []
    if isinstance(path_obj[0], list):
        pts: list[tuple[float, float]] = []
        for sub in path_obj:
            pts.extend(parse_path_points(sub))
        return pts

    tag = path_obj[0]
    if tag == "R" and len(path_obj) >= 5:
        # EasyEDA Pro PCB rect: ['R', x, y, w, h, rot_deg?, corner_radius?]
        # Anchor (x, y) is local top-left (min-x, max-y), height extends toward -y, rotated CCW by rot_deg around (x, y).
        rx, ry, rw, rh = float(path_obj[1]), float(path_obj[2]), float(path_obj[3]), float(path_obj[4])
        rot_deg = float(path_obj[5]) if len(path_obj) >= 6 and isinstance(path_obj[5], (int, float)) and not isinstance(path_obj[5], bool) else 0.0
        corner_r = float(path_obj[6]) if len(path_obj) >= 7 and isinstance(path_obj[6], (int, float)) and not isinstance(path_obj[6], bool) else 0.0
        corner_r = max(0.0, min(corner_r, 0.5 * min(abs(rw), abs(rh))))
        if corner_r > 1e-6:
            # Deterministic 4-corner quarter-circle sampling in local coords (CCW starting bottom-left)
            local_pts: list[tuple[float, float]] = []
            arcs = (
                (corner_r, -rh + corner_r, math.pi, 1.5 * math.pi),
                (rw - corner_r, -rh + corner_r, 1.5 * math.pi, 2.0 * math.pi),
                (rw - corner_r, -corner_r, 0.0, 0.5 * math.pi),
                (corner_r, -corner_r, 0.5 * math.pi, math.pi),
            )
            steps = 4
            for acx, acy, a0, a1 in arcs:
                for k in range(steps + 1):
                    ang = a0 + (a1 - a0) * (k / steps)
                    local_pts.append((acx + corner_r * math.cos(ang), acy + corner_r * math.sin(ang)))
        else:
            local_pts = [(0.0, -rh), (rw, -rh), (rw, 0.0), (0.0, 0.0)]
        if abs(rot_deg % 360.0) > 1e-9:
            rad = math.radians(rot_deg)
            ca, sa = math.cos(rad), math.sin(rad)
            return [(rx + lx * ca - ly * sa, ry + lx * sa + ly * ca) for lx, ly in local_pts]
        return [(rx + lx, ry + ly) for lx, ly in local_pts]
    if tag == "CIRCLE" and len(path_obj) >= 4:
        cx, cy, r = float(path_obj[1]), float(path_obj[2]), abs(float(path_obj[3]))
        return [
            (cx + r * math.cos(2 * math.pi * k / 16), cy + r * math.sin(2 * math.pi * k / 16))
            for k in range(16)
        ]

    out: list[tuple[float, float]] = []
    i = 0
    n = len(path_obj)
    while i < n:
        tok = path_obj[i]
        if isinstance(tok, str):
            if tok in {"ARC", "CARC"}:
                # ["ARC"|"CARC", angleDeg, endX, endY]: deterministically sample the true circular arc
                if (
                    i + 3 < n
                    and isinstance(path_obj[i + 1], (int, float))
                    and not isinstance(path_obj[i + 1], bool)
                    and isinstance(path_obj[i + 2], (int, float))
                    and isinstance(path_obj[i + 3], (int, float))
                ):
                    ang_deg = float(path_obj[i + 1])
                    ex, ey = float(path_obj[i + 2]), float(path_obj[i + 3])
                    if out and 1.0 <= abs(ang_deg) <= 359.0:
                        sx, sy = out[-1]
                        dx, dy = ex - sx, ey - sy
                        chord = math.hypot(dx, dy)
                        tan_h = math.tan(math.radians(ang_deg) / 2.0)
                        if chord > 1e-6 and abs(tan_h) > 1e-6:
                            mx, my = 0.5 * (sx + ex), 0.5 * (sy + ey)
                            dist_c = (0.5 * chord) / tan_h
                            nx, ny = -dy / chord, dx / chord
                            acx, acy = mx + nx * dist_c, my + ny * dist_c
                            rad_a = math.hypot(sx - acx, sy - acy)
                            a0 = math.atan2(sy - acy, sx - acx)
                            sweep = math.radians(ang_deg)
                            n_seg = max(2, min(12, int(math.ceil(abs(ang_deg) / 22.5))))
                            for k in range(1, n_seg):
                                ak = a0 + sweep * (k / n_seg)
                                out.append((round(acx + rad_a * math.cos(ak), 3), round(acy + rad_a * math.sin(ak), 3)))
                    out.append((ex, ey))
                    i += 4
                    continue
                i += 2
                continue
            if tok == "C":
                # Cubic bezier: c1x,c1y, c2x,c2y, ex,ey
                if i + 6 < n and isinstance(path_obj[i + 5], (int, float)):
                    out.append((float(path_obj[i + 5]), float(path_obj[i + 6])))
                    i += 7
                    continue
            i += 1
            continue
        if isinstance(tok, (int, float)) and i + 1 < n and isinstance(path_obj[i + 1], (int, float)):
            out.append((float(tok), float(path_obj[i + 1])))
            i += 2
        else:
            i += 1
    return out


def points_bbox(pts: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    if not pts:
        return (0.0, 0.0, 0.0, 0.0)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _dedup_ring(poly: list[tuple[float, float]], eps: float = 1e-3) -> list[tuple[float, float]]:
    ring: list[tuple[float, float]] = []
    for px, py in poly:
        if not ring or math.hypot(px - ring[-1][0], py - ring[-1][1]) > eps:
            ring.append((float(px), float(py)))
    if len(ring) >= 2 and math.hypot(ring[0][0] - ring[-1][0], ring[0][1] - ring[-1][1]) <= eps:
        ring.pop()
    return ring


def polygon_signed_area(poly: list[tuple[float, float]]) -> float:
    ring = _dedup_ring(poly)
    if len(ring) < 3:
        return 0.0
    acc = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return 0.5 * acc


def is_valid_board_outline(poly: list[tuple[float, float]], *, min_area_mil2: float = 10_000.0) -> bool:
    ring = _dedup_ring(poly)
    if len(ring) < 3:
        return False
    if not all(math.isfinite(x) and math.isfinite(y) for x, y in ring):
        return False
    return abs(polygon_signed_area(ring)) >= min_area_mil2


def point_in_polygon(px: float, py: float, poly: list[tuple[float, float]], *, eps: float = 0.25) -> bool:
    ring = _dedup_ring(poly)
    n = len(ring)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        dx, dy = xi - xj, yi - yj
        l2 = dx * dx + dy * dy
        if l2 > 1e-9:
            t = max(0.0, min(1.0, ((px - xj) * dx + (py - yj) * dy) / l2))
            if math.hypot(px - (xj + t * dx), py - (yj + t * dy)) <= eps:
                return True
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def distance_point_to_polygon_edges(
    px: float, py: float, poly: Sequence[tuple[float, float]]
) -> float:
    """Return the minimum Euclidean distance from `(px, py)` to all edges of closed polygon `poly`."""
    ring = _dedup_ring(list(poly))
    n = len(ring)
    if n < 2:
        return float("inf")
    best = float("inf")
    for i in range(n):
        ax, ay = ring[i]
        bx, by = ring[(i + 1) % n]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 <= 1e-12:
            d = math.hypot(px - ax, py - ay)
        else:
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
            d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if d < best:
            best = d
    return best


def circle_vertices(cx: float, cy: float, radius_mil: float) -> list[tuple[float, float, float]]:
    """Represent a true circle as 4 filleted square control vertices (`r == half-width`) for exact 4x90° ARC V4 output."""
    r = abs(float(radius_mil))
    return [
        (round(cx - r, 3), round(cy - r, 3), round(r, 3)),
        (round(cx + r, 3), round(cy - r, 3), round(r, 3)),
        (round(cx + r, 3), round(cy + r, 3), round(r, 3)),
        (round(cx - r, 3), round(cy + r, 3), round(r, 3)),
    ]


def stadium_slot_vertices(
    x1: float, y1: float, x2: float, y2: float, width_mil: float
) -> list[tuple[float, float, float]]:
    """Build 4 filleted control vertices for a milled stadium slot from `(x1, y1)` to `(x2, y2)` of width `width_mil`."""
    r = max(0.5, abs(float(width_mil)) * 0.5)
    dx, dy = float(x2) - float(x1), float(y2) - float(y1)
    seg_len = math.hypot(dx, dy)
    if seg_len < 1e-3:
        return circle_vertices(float(x1), float(y1), r)
    ux, uy = dx / seg_len, dy / seg_len
    nx, ny = -uy, ux
    # Extend endpoints outward by `r` so total slot length = seg_len + width_mil and semicircles center at (x1,y1)/(x2,y2)
    p1x, p1y = float(x1) - ux * r, float(y1) - uy * r
    p2x, p2y = float(x2) + ux * r, float(y2) + uy * r
    return [
        (round(p1x - nx * r, 3), round(p1y - ny * r, 3), round(r, 3)),
        (round(p2x - nx * r, 3), round(p2y - ny * r, 3), round(r, 3)),
        (round(p2x + nx * r, 3), round(p2y + ny * r, 3), round(r, 3)),
        (round(p1x + nx * r, 3), round(p1y + ny * r, 3), round(r, 3)),
    ]


def filleted_polygon_to_v4_path(
    vertices: Sequence[tuple[float, float] | tuple[float, float, float]],
    *,
    default_radius_mil: float = 0.0,
) -> list[Any]:
    """Convert arbitrary `[x, y]` or `[x, y, fillet_r]` vertices (convex, concave L/T/notched, stadium, circle)
    into a closed EasyEDA Pro V4 `TPcbSinglePolygon` path using exact `"L"` and `"ARC"` primitives.
    """
    raw: list[tuple[float, float, float]] = []
    def_r = max(0.0, float(default_radius_mil))
    for v in vertices:
        vx = float(v[0])
        vy = float(v[1])
        vr = max(0.0, float(v[2])) if len(v) >= 3 else def_r
        if not raw or math.hypot(vx - raw[-1][0], vy - raw[-1][1]) > 1e-3:
            raw.append((vx, vy, vr))
    if len(raw) >= 2 and math.hypot(raw[0][0] - raw[-1][0], raw[0][1] - raw[-1][1]) <= 1e-3:
        raw.pop()
    n = len(raw)
    if n < 3:
        return []

    # Edge lengths & unit direction vectors from vertex i to (i + 1) % n
    edge_len: list[float] = []
    edge_u: list[tuple[float, float]] = []
    for i in range(n):
        ax, ay, _ = raw[i]
        bx, by, _ = raw[(i + 1) % n]
        dx, dy = bx - ax, by - ay
        elen = math.hypot(dx, dy)
        edge_len.append(elen)
        edge_u.append((dx / elen, dy / elen) if elen > 1e-9 else (0.0, 0.0))

    # Signed corner turn angle and tangent setback t_i = r_i * tan(|turn_i| / 2)
    turns: list[float] = []
    setbacks: list[float] = []
    for i in range(n):
        u_in = edge_u[(i - 1) % n]
        u_out = edge_u[i]
        cross = u_in[0] * u_out[1] - u_in[1] * u_out[0]
        dot = u_in[0] * u_out[0] + u_in[1] * u_out[1]
        turn = math.atan2(cross, dot)
        turns.append(turn)
        r_i = raw[i][2]
        if r_i > 1e-3 and 1.0 <= abs(math.degrees(turn)) <= 179.5:
            setbacks.append(r_i * math.tan(abs(turn) * 0.5))
        else:
            setbacks.append(0.0)

    # Scale overlapping adjacent setbacks on shared edges proportionally (supports tangent circles/stadiums cleanly!)
    for i in range(n):
        j = (i + 1) % n
        elen = edge_len[i]
        tot = setbacks[i] + setbacks[j]
        if elen > 1e-6 and tot > elen:
            scale = elen / tot
            setbacks[i] *= scale
            setbacks[j] *= scale

    # Build start/end tangency points for each vertex
    corners: list[tuple[tuple[float, float], tuple[float, float], float]] = []
    for i in range(n):
        px, py, _ = raw[i]
        t_i = setbacks[i]
        deg_i = math.degrees(turns[i])
        if t_i > 1e-3 and 1.0 <= abs(deg_i) <= 359.0:
            u_in = edge_u[(i - 1) % n]
            u_out = edge_u[i]
            s_pt = (round(px - t_i * u_in[0], 3), round(py - t_i * u_in[1], 3))
            e_pt = (round(px + t_i * u_out[0], 3), round(py + t_i * u_out[1], 3))
            corners.append((s_pt, e_pt, round(deg_i, 3)))
        else:
            pt = (round(px, 3), round(py, 3))
            corners.append((pt, pt, 0.0))

    start_pt = corners[0][0]
    path: list[Any] = [start_pt[0], start_pt[1]]
    cur_pt = start_pt
    in_line = False

    def _emit_line_to(pt: tuple[float, float]) -> None:
        nonlocal cur_pt, in_line
        if math.hypot(pt[0] - cur_pt[0], pt[1] - cur_pt[1]) <= 1e-3:
            return
        if not in_line:
            path.append("L")
            in_line = True
        path.extend([pt[0], pt[1]])
        cur_pt = pt

    def _emit_arc_to(pt: tuple[float, float], sweep_deg: float) -> None:
        nonlocal cur_pt, in_line
        if math.hypot(pt[0] - cur_pt[0], pt[1] - cur_pt[1]) <= 1e-3:
            return
        in_line = False
        path.extend(["ARC", sweep_deg, pt[0], pt[1]])
        cur_pt = pt

    for i in range(n):
        s_pt, e_pt, sweep_deg = corners[i]
        _emit_line_to(s_pt)
        if abs(sweep_deg) >= 1.0:
            _emit_arc_to(e_pt, sweep_deg)
    _emit_line_to(start_pt)
    return path


def expand_filleted_polygon(
    vertices: Sequence[tuple[float, float] | tuple[float, float, float]],
    *,
    default_radius_mil: float = 0.0,
) -> list[tuple[float, float]]:
    """Sample `[x, y]` or `[x, y, fillet_r]` vertices identically to EasyEDA Pro V4 `ARC` roundtrip decoding."""
    v4_path = filleted_polygon_to_v4_path(vertices, default_radius_mil=default_radius_mil)
    return _dedup_ring(parse_path_points(v4_path))


def rounded_rect_polygon(
    x1: float, y1: float, x2: float, y2: float, corner_radius_mil: float, *, arc_steps: int = 4
) -> list[tuple[float, float]]:
    """Build a CCW polygon for a rectangle or rounded-corner rectangle."""
    w, h = x2 - x1, y2 - y1
    r = max(0.0, min(float(corner_radius_mil), 0.5 * min(w, h) - 1.0))
    if r <= 1e-3:
        return [(round(x1, 3), round(y1, 3)), (round(x2, 3), round(y1, 3)), (round(x2, 3), round(y2, 3)), (round(x1, 3), round(y2, 3))]
    pts: list[tuple[float, float]] = []
    arcs = (
        (x1 + r, y1 + r, math.pi, 1.5 * math.pi),
        (x2 - r, y1 + r, 1.5 * math.pi, 2.0 * math.pi),
        (x2 - r, y2 - r, 0.0, 0.5 * math.pi),
        (x1 + r, y2 - r, 0.5 * math.pi, math.pi),
    )
    for acx, acy, a0, a1 in arcs:
        for k in range(arc_steps + 1):
            ang = a0 + (a1 - a0) * (k / arc_steps)
            pts.append((round(acx + r * math.cos(ang), 3), round(acy + r * math.sin(ang), 3)))
    return _dedup_ring(pts)


def inset_board_polygon(
    poly: list[tuple[float, float]],
    inset_mil: float,
    *,
    bbox: tuple[float, float, float, float] | None = None,
) -> list[tuple[float, float]]:
    """Inset a rectangular, rounded, circular, or concave (L/T/notched) board outline inward by `inset_mil` cleanly."""
    bb = bbox if bbox is not None else points_bbox(poly)
    bx1, by1, bx2, by2 = bb
    fallback = [
        (round(bx1 + inset_mil, 3), round(by1 + inset_mil, 3)),
        (round(bx2 - inset_mil, 3), round(by1 + inset_mil, 3)),
        (round(bx2 - inset_mil, 3), round(by2 - inset_mil, 3)),
        (round(bx1 + inset_mil, 3), round(by2 - inset_mil, 3)),
    ]
    ring = _dedup_ring(poly)
    if len(ring) <= 4 or inset_mil <= 0.0:
        return fallback
    area = polygon_signed_area(ring)
    if abs(area) < 1e-3:
        return fallback
    if area < 0.0:
        ring = list(reversed(ring))
    # Prefer exact Shapely negative buffer for arbitrary concave L/T/notched & circular polygons when available
    try:
        from shapely.geometry import MultiPolygon, Polygon

        shp = Polygon(ring)
        if not shp.is_valid:
            shp = shp.buffer(0)
        shrunk = shp.buffer(-float(inset_mil), join_style="mitre", mitre_limit=2.0)
        if isinstance(shrunk, MultiPolygon) and shrunk.geoms:
            shrunk = max(shrunk.geoms, key=lambda g: g.area)
        if isinstance(shrunk, Polygon) and not shrunk.is_empty and shrunk.area > 100.0:
            coords = [(round(float(x), 3), round(float(y), 3)) for x, y in list(shrunk.exterior.coords)[:-1]]
            coords = _dedup_ring(coords, eps=0.25)
            if len(coords) >= 3:
                return coords
    except Exception:
        pass
    # Pure-Python fallback: shift each directed CCW edge inward by its left-hand unit normal `(-uy, ux)`
    n = len(ring)
    shifted_edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for i in range(n):
        ax, ay = ring[i]
        bx, by = ring[(i + 1) % n]
        dx, dy = bx - ax, by - ay
        elen = math.hypot(dx, dy)
        if elen < 1e-4:
            continue
        nx, ny = -dy / elen, dx / elen
        shifted_edges.append(((ax + nx * inset_mil, ay + ny * inset_mil), (bx + nx * inset_mil, by + ny * inset_mil)))
    m = len(shifted_edges)
    if m < 3:
        return fallback
    out: list[tuple[float, float]] = []
    for i in range(m):
        (x1, y1), (x2, y2) = shifted_edges[i - 1]
        (x3, y3), (x4, y4) = shifted_edges[i]
        dx1, dy1 = x2 - x1, y2 - y1
        dx2, dy2 = x4 - x3, y4 - y3
        denom = dx1 * dy2 - dy1 * dx2
        if abs(denom) < 1e-6:
            ix, iy = 0.5 * (x2 + x3), 0.5 * (y2 + y3)
        else:
            t = ((x3 - x1) * dy2 - (y3 - y1) * dx2) / denom
            ix, iy = x1 + t * dx1, y1 + t * dy1
            # Clamp extreme miter spikes
            if math.hypot(ix - x2, iy - y2) > inset_mil * 3.0:
                ix, iy = 0.5 * (x2 + x3), 0.5 * (y2 + y3)
        if bx1 < ix < bx2 and by1 < iy < by2:
            out.append((round(ix, 3), round(iy, 3)))
    out = _dedup_ring(out, eps=0.5)
    if len(out) >= 3 and polygon_signed_area(out) > 100.0:
        return out
    return fallback


def parse_container_text(text: str, docs_by_key: dict[tuple[str, str], RawDoc] | None = None) -> list[RawDoc]:
    """Replay a V4 container file (`.esch2`, `.epcb2`, `.ecfg`, or `.epru`) into final-state RawDocs."""
    store = docs_by_key if docs_by_key is not None else {}
    cur_doc: RawDoc | None = None

    for raw_line in text.splitlines():
        if "||" not in raw_line:
            continue
        head_str, rest = raw_line.split("||", 1)
        body_str = rest[:-1] if rest.endswith("|") else rest
        head_str = head_str.strip()
        if not head_str:
            continue
        try:
            head = json.loads(head_str)
        except json.JSONDecodeError:
            continue

        rec_type = str(head.get("type") or "")
        if rec_type == "DOCHEAD":
            body = json.loads(body_str) if body_str.strip() else {}
            dtype = str(body.get("docType") or "")
            duuid = str(body.get("uuid") or "")
            dclient = str(body.get("client") or "")
            key = (dtype, duuid)
            if key not in store:
                store[key] = RawDoc(doc_type=dtype, uuid=duuid, client=dclient)
            cur_doc = store[key]
            continue

        if cur_doc is None:
            continue

        rec_id = str(head.get("id") if head.get("id") is not None else rec_type)
        ticket = int(head.get("ticket") or 0)

        if rec_type == "DELETE_DOC":
            if body_str.strip():
                try:
                    b = json.loads(body_str)
                    cur_doc.deleted = bool(b.get("isDelete", False))
                except json.JSONDecodeError:
                    pass
            continue

        prev = cur_doc.records.get(rec_id)
        if prev is not None and prev[0] > ticket:
            continue

        if not body_str.strip():
            # Empty body after `||` is a tombstone deletion in EasyEDA V4 consistency log
            cur_doc.records.pop(rec_id, None)
            continue

        try:
            body_obj = json.loads(body_str)
        except json.JSONDecodeError:
            continue
        if isinstance(body_obj, dict):
            cur_doc.records[rec_id] = (ticket, rec_type, body_obj)

    return [d for d in store.values() if not d.deleted]


def load_project_docs(project_path: Path) -> list[RawDoc]:
    """Load all non-deleted V4 documents from an `.eprj3` directory/file, `.epcb2`/`.esch2`, or `.epro2` zip."""
    p = project_path.resolve()
    docs_map: dict[tuple[str, str], RawDoc] = {}

    if p.is_file() and p.suffix.lower() == ".epro2":
        with zipfile.ZipFile(p, "r") as zf:
            for name in zf.namelist():
                if name.lower().endswith((".epru", ".esch2", ".epcb2", ".ecfg")):
                    txt = zf.read(name).decode("utf-8", errors="replace")
                    parse_container_text(txt, docs_map)
        return [d for d in docs_map.values() if not d.deleted]

    if p.is_file() and p.suffix.lower() == ".eprj3":
        p = p.parent

    if p.is_file() and p.suffix.lower() in {".epcb2", ".esch2", ".epru"}:
        parse_container_text(p.read_text(encoding="utf-8", errors="replace"), docs_map)
        return [d for d in docs_map.values() if not d.deleted]

    if p.is_dir():
        for sub in sorted(p.rglob("*")):
            if sub.is_file() and sub.suffix.lower() in {".esch2", ".epcb2", ".ecfg", ".epru"}:
                if ".tmp" in sub.parts:
                    continue
                parse_container_text(sub.read_text(encoding="utf-8", errors="replace"), docs_map)
        return [d for d in docs_map.values() if not d.deleted]

    raise FileNotFoundError(f"Unsupported or missing EasyEDA project path: {project_path}")


def _build_device_lookup(docs: list[RawDoc]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for d in docs:
        if d.doc_type != "DEVICE":
            continue
        meta = d.records.get("META")
        if not meta:
            continue
        body = meta[2]
        attrs = dict(body.get("attributes") or {})
        attrs.setdefault("_title", str(body.get("title") or ""))
        out[d.uuid] = {str(k): str(v) if v is not None else "" for k, v in attrs.items()}
    return out


def _build_symbol_pins(docs: list[RawDoc]) -> dict[str, dict[str, dict[str, Any]]]:
    """Map `symbol_uuid -> {pin_num -> {'name': pin_name, 'x': dotX, 'y': dotY}}`."""
    sym_map: dict[str, dict[str, dict[str, Any]]] = {}
    for d in docs:
        if d.doc_type != "SYMBOL":
            continue
        pin_elems: dict[str, dict[str, Any]] = {}
        pin_attrs: dict[str, dict[str, str]] = {}
        for rid, (_t, rtype, body) in d.records.items():
            if rtype == "PIN":
                pin_elems[rid] = body
            elif rtype == "ATTR":
                pid = str(body.get("parentId") or "")
                k = str(body.get("key") or "")
                v = str(body.get("value") or "")
                if pid and k:
                    pin_attrs.setdefault(pid, {})[k] = v
        by_num: dict[str, dict[str, Any]] = {}
        for eid, pbody in pin_elems.items():
            pa = pin_attrs.get(eid, {})
            pnum = pa.get("Pin Number") or str(pbody.get("num") or "")
            pname = pa.get("Pin Name") or pnum
            if pnum:
                raw_x = pbody.get("x") if pbody.get("x") is not None else pbody.get("dotX")
                raw_y = pbody.get("y") if pbody.get("y") is not None else pbody.get("dotY")
                by_num[pnum] = {
                    "name": pname,
                    "x": float(raw_x or 0.0),
                    "y": float(raw_y or 0.0),
                    "rotation": float(pbody.get("rotation") or 0.0),
                    "length": float(pbody.get("length") or 0.0),
                    "partId": str(pbody.get("partId") or ""),
                }
        sym_map[d.uuid] = by_num
    return sym_map


def _filter_symbol_pins_for_part(
    sp_map: dict[str, dict[str, Any]],
    comp_part_id: str,
) -> dict[str, dict[str, Any]]:
    """Filter multi-unit symbol pins to ONLY those belonging to this `COMPONENT`'s `partId` (`v2.0.0`)."""
    if not comp_part_id or not sp_map:
        return sp_map
    matched = {k: v for k, v in sp_map.items() if v.get("partId") == comp_part_id}
    return matched if matched else sp_map


def _build_footprint_lookup(docs: list[RawDoc]) -> dict[str, dict[str, Any]]:
    fp_map: dict[str, dict[str, Any]] = {}
    for d in docs:
        if d.doc_type != "FOOTPRINT":
            continue
        title = ""
        origin_x = 0.0
        origin_y = 0.0
        pads: list[dict[str, Any]] = []
        fp_vias: list[dict[str, Any]] = []
        fp_holes: list[list[tuple[float, float]]] = []
        fp_outlines: list[list[tuple[float, float]]] = []
        outline_pts: list[tuple[float, float]] = []
        body_pts_l48: list[tuple[float, float]] = []
        body_polys_l48: list[list[tuple[float, float]]] = []
        body_pts_l50: list[tuple[float, float]] = []
        silk_pts_l34: list[tuple[float, float]] = []
        silk_segs_l34: list[list[tuple[float, float]]] = []
        fp_attrs_3d: dict[str, str] = {}
        for rid, (_t, rtype, body) in d.records.items():
            if rtype == "META":
                title = str(body.get("title") or "")
            elif rtype == "CANVAS":
                origin_x = float(body.get("originX") or 0.0)
                origin_y = float(body.get("originY") or 0.0)
            elif rtype == "ATTR":
                ak_fp = str(body.get("key") or "")
                if ak_fp in {"3D Model", "3D Model Title", "3D Model Transform"}:
                    av_fp = body.get("value")
                    if av_fp is not None and str(av_fp).strip():
                        fp_attrs_3d[ak_fp] = str(av_fp).strip()
            elif rtype == "PAD":
                dp = body.get("defaultPad") or {}
                hole = body.get("hole") or {}
                htype = str(hole.get("holeType") or "ROUND").upper() if isinstance(hole, dict) else "ROUND"
                hw = float(hole.get("width") or 0.0) if isinstance(hole, dict) else 0.0
                hh = float(hole.get("height") or 0.0) if isinstance(hole, dict) else 0.0
                if htype == "SLOT" and hw > 0.0 and hh > 0.0:
                    eff_hole_d = min(hw, hh)
                else:
                    eff_hole_d = hw
                pad_cx = float(body.get("centerX") or 0.0)
                pad_cy = float(body.get("centerY") or 0.0)
                pad_w = float(dp.get("width") or 0.0)
                pad_h = float(dp.get("height") or 0.0)
                if (pad_w <= 0.0 or pad_h <= 0.0) and dp.get("path"):
                    poly_pts = parse_path_points(dp.get("path"))
                    if poly_pts:
                        pxs = [pt[0] for pt in poly_pts]
                        pys = [pt[1] for pt in poly_pts]
                        pad_w = max(pad_w, max(pxs) - min(pxs))
                        pad_h = max(pad_h, max(pys) - min(pys))
                        if pad_cx == 0.0 and pad_cy == 0.0:
                            pad_cx = 0.5 * (min(pxs) + max(pxs))
                            pad_cy = 0.5 * (min(pys) + max(pys))
                if pad_w <= 0.0:
                    pad_w = 20.0
                if pad_h <= 0.0:
                    pad_h = 20.0
                is_plated = bool(body.get("plated", True))
                pads.append(
                    {
                        "elem_id": rid,
                        "num": str(body.get("num") or ""),
                        "layer_id": int(body.get("layerId") or 1),
                        "cx": pad_cx,
                        "cy": pad_cy,
                        "w": pad_w,
                        "h": pad_h,
                        "pad_angle": float(body.get("padAngle") or 0.0),
                        "hole_d": eff_hole_d,
                        "hole_w": hw,
                        "hole_h": hh,
                        "hole_type": htype,
                        "hole_rel_angle": float(body.get("relativeAngle") or 0.0),
                        "pad_offset_x": float(body.get("padOffsetX") or 0.0),
                        "pad_offset_y": float(body.get("padOffsetY") or 0.0),
                        "plated": is_plated,
                        "pad_shape": str(dp.get("padType") or "RECT").upper(),
                    }
                )
                # Unplated (NPTH) mechanical mounting holes / slots in footprints also populate `fp_holes`
                if not is_plated and eff_hole_d > 0.1:
                    if htype == "SLOT" and hw > 0.1 and hh > 0.1:
                        slot_ang = math.radians(float(body.get("padAngle") or 0.0) + float(body.get("relativeAngle") or 0.0))
                        ca_s, sa_s = math.cos(slot_ang), math.sin(slot_ang)
                        half_span = max(0.0, 0.5 * (max(hw, hh) - min(hw, hh)))
                        s_verts = stadium_slot_vertices(
                            pad_cx - half_span * ca_s,
                            pad_cy - half_span * sa_s,
                            pad_cx + half_span * ca_s,
                            pad_cy + half_span * sa_s,
                            min(hw, hh),
                        )
                        s_pts = expand_filleted_polygon(s_verts)
                        if s_pts:
                            fp_holes.append(s_pts)
                    else:
                        r_h = eff_hole_d * 0.5
                        fp_holes.append(
                            [
                                (pad_cx + r_h * math.cos(2.0 * math.pi * k / 12), pad_cy + r_h * math.sin(2.0 * math.pi * k / 12))
                                for k in range(12)
                            ]
                        )
            elif rtype == "VIA":
                fp_vias.append(
                    {
                        "elem_id": rid,
                        "cx": float(body.get("centerX") or 0.0),
                        "cy": float(body.get("centerY") or 0.0),
                        "hole_d": float(body.get("holeDiameter") or 0.0),
                        "via_d": float(body.get("viaDiameter") or 24.0),
                    }
                )
            elif rtype == "HOLE":
                hd = float(body.get("diameter") or body.get("holeDiameter") or 0.0)
                hcx = float(body.get("centerX") or 0.0)
                hcy = float(body.get("centerY") or 0.0)
                if hd > 0.0:
                    fp_vias.append(
                        {
                            "elem_id": rid,
                            "cx": hcx,
                            "cy": hcy,
                            "hole_d": hd,
                            "via_d": hd,
                        }
                    )
                    r_h = hd * 0.5
                    fp_holes.append(
                        [
                            (hcx + r_h * math.cos(2.0 * math.pi * k / 12), hcy + r_h * math.sin(2.0 * math.pi * k / 12))
                            for k in range(12)
                        ]
                    )
            elif rtype == "FILL" and int(body.get("layerId") or 0) in {12, 47}:
                # EasyEDA Pro V4 Slot Region: `FILL` on layer 12 (MULTI) or 47 (HOLE); parallel subpaths are independent slots!
                for h_sub in parse_path_subpaths(body.get("path")):
                    if h_sub:
                        fp_holes.append(h_sub)
            elif rtype in {"SLOT", "SLOTREGION", "SLOT_REGION"}:
                sub_slots = parse_path_subpaths(body.get("path"))
                if sub_slots:
                    fp_holes.extend(sub_slots)
                else:
                    scx = float(body.get("centerX") or body.get("x") or 0.0)
                    scy = float(body.get("centerY") or body.get("y") or 0.0)
                    sw = float(body.get("width") or body.get("diameter") or 0.0)
                    sh = float(body.get("height") or sw)
                    if sw > 0.1 and sh > 0.1:
                        fp_holes.append(
                            [
                                (scx - sw * 0.5, scy - sh * 0.5),
                                (scx + sw * 0.5, scy - sh * 0.5),
                                (scx + sw * 0.5, scy + sh * 0.5),
                                (scx - sw * 0.5, scy + sh * 0.5),
                            ]
                        )
            elif rtype == "REGION" and (
                int(body.get("layerId") or 0) in {12, 47}
                or str(body.get("regionType") or "").upper() in {"SLOT", "SLOTREGION", "SLOT_REGION", "BOARD_CUTOUT", "CUTOUT"}
            ):
                for h_sub in parse_path_subpaths(body.get("path")):
                    if h_sub:
                        fp_holes.append(h_sub)
            elif rtype == "POLY" and (
                int(body.get("layerId") or 0) in {12, 47}
                or str(body.get("polyType") or "").upper() in {"BOARD_CUTOUT", "SLOT", "SLOTREGION", "SLOT_REGION"}
            ):
                for h_sub in parse_path_subpaths(body.get("path")):
                    if h_sub:
                        fp_holes.append(h_sub)
            elif rtype == "POLY" and (
                int(body.get("layerId") or 0) == 11 or str(body.get("polyType") or "") == "BOARD_OUTLINE"
            ):
                o_pts = parse_path_points(body.get("path"))
                if len(o_pts) >= 2:
                    fp_outlines.append(o_pts)
            elif rtype in {"POLY", "FILL", "REGION"} and int(body.get("layerId") or 0) in {3, 4, 48, 50}:
                lid_fp = int(body.get("layerId") or 0)
                subpaths = parse_path_subpaths(body.get("path"))
                if not subpaths:
                    pts_flat = parse_path_points(body.get("path"))
                    if pts_flat:
                        subpaths = [pts_flat]
                for sp in subpaths:
                    if not sp:
                        continue
                    if lid_fp == 48:
                        body_pts_l48.extend(sp)
                        if len(sp) >= 3:
                            body_polys_l48.append(sp)
                        outline_pts.extend(sp)
                    elif lid_fp == 50:
                        body_pts_l50.extend(sp)
                    else:  # Layer 3 (Top Silk) / Layer 4 (Bottom Silk)
                        silk_pts_l34.extend(sp)
                        if len(sp) >= 2:
                            silk_segs_l34.append(sp)
                        outline_pts.extend(sp)
        if origin_x != 0.0 or origin_y != 0.0:
            for pd in pads:
                pd["cx"] -= origin_x
                pd["cy"] -= origin_y
            for rv in fp_vias:
                rv["cx"] -= origin_x
                rv["cy"] -= origin_y
            fp_holes = [[(hx - origin_x, hy - origin_y) for hx, hy in ring] for ring in fp_holes]
            fp_outlines = [[(hx - origin_x, hy - origin_y) for hx, hy in ring] for ring in fp_outlines]
            outline_pts = [(ox - origin_x, oy - origin_y) for ox, oy in outline_pts]
            body_pts_l48 = [(ox - origin_x, oy - origin_y) for ox, oy in body_pts_l48]
            body_polys_l48 = [[(ox - origin_x, oy - origin_y) for ox, oy in ring] for ring in body_polys_l48]
            body_pts_l50 = [(ox - origin_x, oy - origin_y) for ox, oy in body_pts_l50]
            silk_pts_l34 = [(ox - origin_x, oy - origin_y) for ox, oy in silk_pts_l34]
            silk_segs_l34 = [[(ox - origin_x, oy - origin_y) for ox, oy in ring] for ring in silk_segs_l34]
        fp_map[d.uuid] = {
            "title": title,
            "origin_x": origin_x,
            "origin_y": origin_y,
            "pads": pads,
            "vias": fp_vias,
            "holes": fp_holes,
            "outlines": fp_outlines,
            "outline_pts": outline_pts,
            "body_pts_l48": body_pts_l48,
            "body_polys_l48": body_polys_l48,
            "body_pts_l50": body_pts_l50,
            "silk_pts_l34": silk_pts_l34,
            "silk_segs_l34": silk_segs_l34,
            "model_3d": fp_attrs_3d.get("3D Model", ""),
            "model_3d_title": fp_attrs_3d.get("3D Model Title", ""),
            "model_3d_transform": fp_attrs_3d.get("3D Model Transform", ""),
        }
    return fp_map


def _snap_endpoint_chains(
    chains: list[list[tuple[float, float]]],
    tol: float,
) -> list[list[tuple[float, float]]]:
    """Snap near-coincident endpoints across open chains so polygonize / graph traversal joins cleanly."""
    anchors: list[tuple[float, float]] = []

    def _snap(pt: tuple[float, float]) -> tuple[float, float]:
        for ax, ay in anchors:
            if math.hypot(pt[0] - ax, pt[1] - ay) <= tol:
                return (ax, ay)
        anchors.append(pt)
        return pt

    out: list[list[tuple[float, float]]] = []
    for seg in chains:
        if len(seg) < 2:
            continue
        s = list(seg)
        s[0] = _snap(s[0])
        s[-1] = _snap(s[-1])
        if len(s) == 2 and s[0] == s[1]:
            continue
        out.append(s)
    return out


def _stitch_outline_graph_pure(
    chains: list[list[tuple[float, float]]],
    tol: float,
) -> list[list[tuple[float, float]]]:
    """Pure-Python endpoint-graph closed-ring fallback when Shapely is unavailable."""
    used = [False] * len(chains)
    loops: list[list[tuple[float, float]]] = []
    for start_i in range(len(chains)):
        if used[start_i]:
            continue
        used[start_i] = True
        ring = list(chains[start_i])
        while True:
            head, tail = ring[0], ring[-1]
            if len(ring) >= 4 and math.hypot(tail[0] - head[0], tail[1] - head[1]) <= tol:
                break
            best_j = -1
            best_rev = False
            best_d = tol
            for j, seg in enumerate(chains):
                if used[j]:
                    continue
                d_fwd = math.hypot(tail[0] - seg[0][0], tail[1] - seg[0][1])
                d_rev = math.hypot(tail[0] - seg[-1][0], tail[1] - seg[-1][1])
                if d_fwd <= best_d:
                    best_d, best_j, best_rev = d_fwd, j, False
                if d_rev <= best_d:
                    best_d, best_j, best_rev = d_rev, j, True
            if best_j < 0:
                break
            used[best_j] = True
            seg_next = list(reversed(chains[best_j])) if best_rev else chains[best_j]
            ring.extend(seg_next[1:])
        if len(ring) >= 4 and math.hypot(ring[-1][0] - ring[0][0], ring[-1][1] - ring[0][1]) <= max(tol, 3.0):
            if math.hypot(ring[-1][0] - ring[0][0], ring[-1][1] - ring[0][1]) > 1e-3:
                ring.append(ring[0])
            if is_valid_board_outline(ring, min_area_mil2=1.0):
                loops.append(ring)
    return loops


def _chain_open_outline_segments(
    chains: list[list[tuple[float, float]]],
) -> list[tuple[float, float]]:
    """Order multi-segment L11 outline polylines across intentional open notch/cutout gaps."""
    if not chains:
        return []
    # Merge touching segments first (<= 6 mil), keeping the remaining open segments intact.
    remaining = [list(s) for s in chains if len(s) >= 2]
    if not remaining:
        return []
    # Start from the longest chain so perimeter orientation follows the main board edge.
    def _chain_len(pts: list[tuple[float, float]]) -> float:
        return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:], strict=False))

    remaining.sort(key=_chain_len, reverse=True)
    ring = list(remaining.pop(0))
    while remaining:
        tail = ring[-1]
        best_idx = 0
        best_rev = False
        best_d = float("inf")
        for i, seg in enumerate(remaining):
            d_fwd = math.hypot(tail[0] - seg[0][0], tail[1] - seg[0][1])
            d_rev = math.hypot(tail[0] - seg[-1][0], tail[1] - seg[-1][1])
            if d_fwd < best_d:
                best_d, best_idx, best_rev = d_fwd, i, False
            if d_rev < best_d:
                best_d, best_idx, best_rev = d_rev, i, True
        nxt = remaining.pop(best_idx)
        if best_rev:
            nxt.reverse()
        if math.hypot(nxt[0][0] - tail[0], nxt[0][1] - tail[1]) <= 2.0:
            ring.extend(nxt[1:])
        else:
            ring.extend(nxt)
    if len(ring) >= 3 and math.hypot(ring[-1][0] - ring[0][0], ring[-1][1] - ring[0][1]) > 1e-3:
        ring.append(ring[0])
    return ring if (len(ring) >= 4 and is_valid_board_outline(ring, min_area_mil2=1.0)) else []


def _stitch_outline_segments(
    polylines: Sequence[list[tuple[float, float]]],
    *,
    tol: float = 2.0,
    allow_open_bridge: bool = False,
) -> list[tuple[float, float]]:
    """Reconstruct the largest closed board outline from multi-segment Layer-11 POLY/LINE/ARC records.

    Uses `shapely.ops.polygonize` (with endpoint snapping <= `tol`) when available, falling back to
    a pure-Python endpoint-graph ring stitcher. When `allow_open_bridge=True` and strict closed rings
    are missing (or cover < 10% of total L11 bbox span, e.g. commercial open-notch exports like
    AirLink USB / AD9361 SDR), chains remaining open edges across connector gaps as a fallback.
    """
    chains = [list(pts) for pts in polylines if len(pts) >= 2]
    if not chains:
        return []

    snapped = _snap_endpoint_chains(chains, tol)
    loops: list[list[tuple[float, float]]] = []
    try:
        from shapely.geometry import LineString
        from shapely.ops import polygonize, unary_union

        ls_list = [LineString(seg) for seg in snapped if len(seg) >= 2]
        if ls_list:
            merged = unary_union(ls_list)
            for poly in polygonize(merged):
                if poly.is_empty or poly.area < 1.0:
                    continue
                coords = [(float(x), float(y)) for x, y in poly.exterior.coords]
                if len(coords) >= 4 and is_valid_board_outline(coords, min_area_mil2=1.0):
                    loops.append(coords)
    except Exception:
        loops = []

    if not loops:
        loops = _stitch_outline_graph_pure(snapped, max(tol, 1.5))

    best_closed = max(loops, key=lambda pts: abs(polygon_signed_area(pts))) if loops else []
    if allow_open_bridge:
        all_pts = [pt for seg in chains for pt in seg]
        bb = points_bbox(all_pts)
        bb_area = max(0.0, (bb[2] - bb[0]) * (bb[3] - bb[1]))
        closed_area = abs(polygon_signed_area(best_closed)) if best_closed else 0.0
        if bb_area >= 10000.0 and closed_area < 0.10 * bb_area:
            bridged = _chain_open_outline_segments(snapped)
            if bridged and abs(polygon_signed_area(bridged)) > closed_area * 1.5:
                return bridged
    return best_closed


def parse_pcb_from_docs(docs: list[RawDoc], pcb_title: str | None = None) -> ParsedPcb:
    """Reconstruct the active `ParsedPcb` geometry from loaded V4 documents."""
    pcb_docs = [d for d in docs if d.doc_type == "PCB"]
    if not pcb_docs:
        raise ValueError("No active PCB document found in project")

    selected: RawDoc | None = None
    if pcb_title:
        for d in pcb_docs:
            meta = d.records.get("META")
            if meta and str(meta[2].get("title") or "") == pcb_title:
                selected = d
                break
        if selected is None:
            if len(pcb_docs) == 1:
                selected = pcb_docs[0]
            else:
                avail = [
                    str((d.records.get("META") or (0, "", {}))[2].get("title") or d.uuid)
                    for d in pcb_docs
                ]
                raise ValueError(f"PCB document '{pcb_title}' not found; available: {avail}")
    else:
        # Pick the richest active PCB doc (most COMPONENT + LINE records)
        selected = max(
            pcb_docs,
            key=lambda d: sum(1 for _t, rt, _b in d.records.values() if rt in {"COMPONENT", "LINE", "VIA"}),
        )

    dev_lookup = _build_device_lookup(docs)
    fp_lookup = _build_footprint_lookup(docs)

    title = selected.uuid
    layers: dict[int, dict[str, Any]] = {}
    nets: set[str] = set()
    outline_pts: list[tuple[float, float]] = []
    outline_unsupported: list[str] = []
    outline_candidates: list[tuple[str, Any, list[tuple[float, float]]]] = []
    cutouts: list[tuple[float, float, float, float]] = []
    cutout_polygons: list[list[tuple[float, float]]] = []
    comp_raw: dict[str, dict[str, Any]] = {}
    comp_attrs: dict[str, dict[str, str]] = {}
    pad_nets: dict[tuple[str, str], str] = {}
    pad_nets_by_elem: dict[tuple[str, str], tuple[str, str]] = {}
    tracks: list[PcbTrack] = []
    vias: list[PcbVia] = []
    regions: list[PcbRegion] = []
    pours: list[PcbPour] = []
    fills: list[PcbPour] = []
    layer_phys: dict[int, dict[str, Any]] = {}
    poured_raw: list[tuple[str, dict[str, Any]]] = []
    poured_count = 0
    silk_texts: list[PcbSilkText] = []

    declared_nets: set[str] = set()
    declared_net_cases: dict[str, set[str]] = {}
    for rid, (_t, rtype, _body) in selected.records.items():
        if rtype == "NET":
            try:
                parsed_id = json.loads(rid)
                if isinstance(parsed_id, list) and len(parsed_id) >= 2 and parsed_id[1]:
                    dnet = str(parsed_id[1]).strip()
                    if dnet:
                        declared_nets.add(dnet)
                        declared_net_cases.setdefault(dnet.upper(), set()).add(dnet)
            except json.JSONDecodeError:
                pass
    unique_declared_by_upper: dict[str, str] = {
        u: next(iter(vs)) for u, vs in declared_net_cases.items() if len(vs) == 1
    }

    def _canon_net(raw_net: Any) -> str:
        s = str(raw_net or "")
        if not s or s in declared_nets:
            return s
        return unique_declared_by_upper.get(s.upper(), s)

    for rid, (_t, rtype, body) in selected.records.items():
        if rtype == "META":
            title = str(body.get("title") or selected.uuid)
        elif rtype == "LAYER":
            lid = int(body.get("layerId") or 0)
            if body.get("use", True):
                layers[lid] = body
        elif rtype == "LAYER_PHYS":
            try:
                parsed_id = json.loads(rid)
                if isinstance(parsed_id, list) and len(parsed_id) >= 2:
                    layer_phys[int(parsed_id[1])] = dict(body)
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
        elif rtype == "NET":
            try:
                parsed_id = json.loads(rid)
                if isinstance(parsed_id, list) and len(parsed_id) >= 2 and parsed_id[1]:
                    nets.add(str(parsed_id[1]))
            except json.JSONDecodeError:
                pass
        elif rtype == "POLY":
            lid = int(body.get("layerId") or 0)
            ptype = str(body.get("polyType") or "").upper()
            raw_path = body.get("path")
            if ptype in {"BOARD_CUTOUT", "SLOT", "SLOTREGION", "SLOT_REGION"} or lid in {12, 47}:
                for sub_pts in parse_path_subpaths(raw_path):
                    cutouts.append(points_bbox(sub_pts))
                    cutout_polygons.append(sub_pts)
            elif lid == 11 or ptype == "BOARD_OUTLINE":
                pts = parse_path_points(raw_path)
                if pts:
                    outline_candidates.append((ptype, raw_path, pts))
        elif rtype in {"SLOT", "SLOTREGION", "SLOT_REGION"}:
            sub_slots = parse_path_subpaths(body.get("path"))
            if sub_slots:
                for sub_pts in sub_slots:
                    cutouts.append(points_bbox(sub_pts))
                    cutout_polygons.append(sub_pts)
            else:
                scx = float(body.get("centerX") or body.get("x") or 0.0)
                scy = float(body.get("centerY") or body.get("y") or 0.0)
                sw = float(body.get("width") or body.get("diameter") or 0.0)
                sh = float(body.get("height") or sw)
                if sw > 0.1 and sh > 0.1:
                    s_poly = [
                        (scx - sw * 0.5, scy - sh * 0.5),
                        (scx + sw * 0.5, scy - sh * 0.5),
                        (scx + sw * 0.5, scy + sh * 0.5),
                        (scx - sw * 0.5, scy + sh * 0.5),
                    ]
                    cutouts.append(points_bbox(s_poly))
                    cutout_polygons.append(s_poly)
        elif rtype == "HOLE":
            hd = float(body.get("diameter") or body.get("holeDiameter") or 0.0)
            if hd > 0.1:
                hcx = float(body.get("centerX") or 0.0)
                hcy = float(body.get("centerY") or 0.0)
                r_h = hd * 0.5
                h_poly = [
                    (hcx + r_h * math.cos(2.0 * math.pi * k / 12), hcy + r_h * math.sin(2.0 * math.pi * k / 12))
                    for k in range(12)
                ]
                cutouts.append(points_bbox(h_poly))
                cutout_polygons.append(h_poly)
        elif rtype == "FILL":
            lid = int(body.get("layerId") or 0)
            raw_path = body.get("path")
            if lid in {12, 47}:
                for sub_pts in parse_path_subpaths(raw_path):
                    cutouts.append(points_bbox(sub_pts))
                    cutout_polygons.append(sub_pts)
            elif is_copper_layer_id(lid):
                pts = parse_path_points(raw_path)
                if pts:
                    ring_cnt, utoks = inspect_path_geometry(raw_path)
                    net = _canon_net(body.get("netName") or "")
                    if net:
                        nets.add(net)
                    fills.append(
                        PcbPour(
                            pour_id=rid,
                            net=net,
                            layer_id=lid,
                            name=str(body.get("name") or rid),
                            bbox=points_bbox(pts),
                            polygon=pts,
                            raw_ring_count=ring_cnt,
                            unsupported_tokens=utoks,
                        )
                    )
        elif rtype == "COMPONENT":
            comp_raw[rid] = body
        elif rtype == "ATTR":
            pid = str(body.get("parentId") or "")
            k = str(body.get("key") or "")
            v = body.get("value")
            if pid and k:
                comp_attrs.setdefault(pid, {})[k] = "" if v is None else str(v)
                if (
                    k == "Designator"
                    and v
                    and body.get("showValue", True) is not False
                    and body.get("valueVisible", True) is not False
                    and body.get("x") is not None
                ):
                    silk_texts.append(
                        PcbSilkText(
                            text_id=rid,
                            layer_id=int(body.get("layerId") or 3),
                            x=float(body.get("x") or 0.0),
                            y=float(body.get("y") or 0.0),
                            text=str(v).strip(),
                            font_size=float(body.get("fontSize") or 40.0),
                            angle=float(body.get("angle") or 0.0),
                            mirror=bool(body.get("mirror", False)),
                            origin=str(body.get("origin") or "CENTER_MIDDLE"),
                        )
                    )
        elif rtype == "PAD_NET":
            pnet = _canon_net(body.get("padNet") or "")
            if pnet:
                nets.add(pnet)
            try:
                arr = json.loads(rid)
                if isinstance(arr, list) and len(arr) >= 4:
                    cid_s, pnum_s, pelem_s = str(arr[1]), str(arr[2]), str(arr[3])
                    pad_nets[(cid_s, pnum_s)] = pnet
                    pad_nets_by_elem[(cid_s, pelem_s)] = (pnum_s, pnet)
            except json.JSONDecodeError:
                pass
        elif rtype == "LINE":
            net = _canon_net(body.get("netName") or "")
            if net:
                nets.add(net)
            tracks.append(
                PcbTrack(
                    track_id=rid,
                    net=net,
                    layer_id=int(body.get("layerId") or 1),
                    x1=float(body.get("startX") or 0.0),
                    y1=float(body.get("startY") or 0.0),
                    x2=float(body.get("endX") or 0.0),
                    y2=float(body.get("endY") or 0.0),
                    width=float(body.get("width") or 0.0),
                    locked=bool(body.get("locked", False)),
                )
            )
        elif rtype == "ARC":
            lid = int(body.get("layerId") or 0)
            if is_copper_layer_id(lid):
                net = _canon_net(body.get("netName") or "")
                if net:
                    nets.add(net)
                sx, sy = float(body.get("startX") or 0.0), float(body.get("startY") or 0.0)
                ex, ey = float(body.get("endX") or 0.0), float(body.get("endY") or 0.0)
                aw = float(body.get("width") or 0.0)
                ang_deg = float(body.get("angle") or 0.0)
                locked_a = bool(body.get("locked", False))
                dx, dy = ex - sx, ey - sy
                chord = math.hypot(dx, dy)
                if chord > 1e-6 and 1.0 <= abs(ang_deg) <= 359.0:
                    half_rad = math.radians(ang_deg) / 2.0
                    tan_h = math.tan(half_rad)
                    if abs(tan_h) > 1e-6:
                        mx, my = 0.5 * (sx + ex), 0.5 * (sy + ey)
                        # Perpendicular center offset from chord midpoint
                        dist_c = (0.5 * chord) / tan_h
                        nx, ny = -dy / chord, dx / chord
                        acx, acy = mx + nx * dist_c, my + ny * dist_c
                        rad_a = math.hypot(sx - acx, sy - acy)
                        a0 = math.atan2(sy - acy, sx - acx)
                        sweep = math.radians(ang_deg)
                        n_seg = max(2, min(16, int(math.ceil(abs(ang_deg) / 15.0))))
                        pts_a = [(sx, sy)]
                        for k in range(1, n_seg):
                            ak = a0 + sweep * (k / n_seg)
                            pts_a.append((acx + rad_a * math.cos(ak), acy + rad_a * math.sin(ak)))
                        pts_a.append((ex, ey))
                        for k in range(len(pts_a) - 1):
                            tracks.append(
                                PcbTrack(
                                    track_id=f"{rid}_arc{k}",
                                    net=net,
                                    layer_id=lid,
                                    x1=pts_a[k][0],
                                    y1=pts_a[k][1],
                                    x2=pts_a[k + 1][0],
                                    y2=pts_a[k + 1][1],
                                    width=aw,
                                    locked=locked_a,
                                )
                            )
                        continue
                tracks.append(
                    PcbTrack(
                        track_id=rid,
                        net=net,
                        layer_id=lid,
                        x1=sx,
                        y1=sy,
                        x2=ex,
                        y2=ey,
                        width=aw,
                        locked=locked_a,
                    )
                )
        elif rtype == "VIA":
            net = _canon_net(body.get("netName") or "")
            if net:
                nets.add(net)
            raw_vtype = str(body.get("viaType") or "NORMAL").strip().upper() or "NORMAL"
            raw_start = body.get("startLayerId", body.get("fromLayerId"))
            raw_end = body.get("endLayerId", body.get("toLayerId"))
            span_pair = body.get("layerSpan") if body.get("layerSpan") is not None else body.get("layerPair")
            if isinstance(span_pair, (list, tuple)) and len(span_pair) == 2:
                if raw_start is None:
                    raw_start = span_pair[0]
                if raw_end is None:
                    raw_end = span_pair[1]
            start_lid: int | None = None
            end_lid: int | None = None
            via_reasons: list[str] = []
            if raw_start is not None:
                try:
                    start_lid = int(raw_start)
                except (TypeError, ValueError):
                    via_reasons.append(f"MALFORMED_START_LAYER:{raw_start}")
            if raw_end is not None:
                try:
                    end_lid = int(raw_end)
                except (TypeError, ValueError):
                    via_reasons.append(f"MALFORMED_END_LAYER:{raw_end}")
            raw_unused = body.get("unusedInnerLayers")
            unused_inner: list[int] = []
            if isinstance(raw_unused, list):
                for item in raw_unused:
                    try:
                        unused_inner.append(int(item))
                    except (TypeError, ValueError):
                        via_reasons.append(f"MALFORMED_UNUSED_INNER_LAYER:{item}")
            elif raw_unused not in (None, False):
                via_reasons.append("MALFORMED_UNUSED_INNER_LAYERS")
            unused_tuple = tuple(sorted(set(unused_inner)))

            try:
                vx = float(body.get("centerX") if body.get("centerX") is not None else 0.0)
                vy = float(body.get("centerY") if body.get("centerY") is not None else 0.0)
                vhd = float(body.get("holeDiameter") if body.get("holeDiameter") is not None else 0.0)
                vvd = float(body.get("viaDiameter") if body.get("viaDiameter") is not None else 0.0)
            except (TypeError, ValueError):
                vx = vy = vhd = vvd = float("nan")
                via_reasons.append("INVALID_VIA_NUMBERS")

            if raw_vtype not in {"NORMAL", "THROUGH"}:
                via_reasons.append(f"UNSUPPORTED_VIA_TYPE:{raw_vtype}")
            if start_lid is not None or end_lid is not None:
                via_reasons.append(f"UNSUPPORTED_VIA_LAYER_SPAN:{start_lid}->{end_lid}")
            if unused_tuple:
                via_reasons.append(f"UNSUPPORTED_VIA_UNUSED_INNER_LAYERS:{list(unused_tuple)}")
            raw_via_lid = body.get("layerId")
            if raw_via_lid not in (None, 0, 12):
                via_reasons.append(f"UNSUPPORTED_VIA_LAYER_ID:{raw_via_lid}")
            for mod_key in ("padShape", "ringLayers", "layerDiameters", "annularRingByLayer"):
                if body.get(mod_key) not in (None, "", [], {}):
                    via_reasons.append(f"UNSUPPORTED_VIA_RING_MODIFIER:{mod_key}")
            if not all(math.isfinite(val) for val in (vx, vy, vhd, vvd)) or vhd <= 0.0 or vvd <= 0.0 or vhd > vvd:
                via_reasons.append("INVALID_VIA_RING_DIMENSIONS")

            vias.append(
                PcbVia(
                    via_id=rid,
                    net=net,
                    x=vx,
                    y=vy,
                    hole_d=vhd,
                    via_d=vvd,
                    via_type=raw_vtype,
                    start_layer_id=start_lid,
                    end_layer_id=end_lid,
                    unused_inner_layers=unused_tuple,
                    unsupported_reason=";".join(dict.fromkeys(via_reasons)) if via_reasons else None,
                    locked=bool(body.get("locked", False)),
                )
            )
        elif rtype == "REGION":
            reg_lid = int(body.get("layerId") or 1)
            reg_type = str(body.get("regionType") or "").upper()
            if reg_lid in {12, 47} or reg_type in {"SLOT", "SLOTREGION", "SLOT_REGION", "BOARD_CUTOUT", "CUTOUT"}:
                for sub_pts in parse_path_subpaths(body.get("path")):
                    cutouts.append(points_bbox(sub_pts))
                    cutout_polygons.append(sub_pts)
                continue
            pts = parse_path_points(body.get("path"))
            raw_pt = body.get("prohibitType") or []
            pt_list = [str(x) for x in raw_pt] if isinstance(raw_pt, list) else [str(raw_pt)]
            regions.append(
                PcbRegion(
                    region_id=rid,
                    layer_id=reg_lid,
                    prohibit_types=pt_list,
                    bbox=points_bbox(pts),
                    polygon=pts,
                    name=str(body.get("name") or ""),
                )
            )
        elif rtype == "POUR":
            raw_path = body.get("path")
            pts = parse_path_points(raw_path)
            ring_cnt, utoks = inspect_path_geometry(raw_path)
            net = _canon_net(body.get("netName") or "")
            if net:
                nets.add(net)
            pt_obj = body.get("pourType") if isinstance(body.get("pourType"), dict) else {}
            fineness_val = int(pt_obj.get("fineness") or 3)
            pours.append(
                PcbPour(
                    pour_id=rid,
                    net=net,
                    layer_id=int(body.get("layerId") or 1),
                    name=str(body.get("name") or rid),
                    bbox=points_bbox(pts),
                    polygon=pts,
                    raw_ring_count=ring_cnt,
                    unsupported_tokens=utoks,
                    fineness=fineness_val,
                    keep_island=bool(body.get("keepIsland", False)),
                    order=int(body.get("order") or 0),
                )
            )
        elif rtype == "POURED":
            poured_count += 1
            poured_raw.append((rid, body))
        elif rtype == "STRING":
            silk_texts.append(
                PcbSilkText(
                    text_id=rid,
                    layer_id=int(body.get("layerId") or 3),
                    x=float(body.get("x") or 0.0),
                    y=float(body.get("y") or 0.0),
                    text=str(body.get("text") or ""),
                    font_size=float(body.get("fontSize") or 40.0),
                    angle=float(body.get("angle") or 0.0),
                    mirror=bool(body.get("mirror", False)),
                    origin=str(body.get("origin") or "CENTER_MIDDLE"),
                )
            )

    # Resolve primary outer board outline vs internal layer-11 cutouts order-independently
    if outline_candidates:
        explicit_outlines = [c for c in outline_candidates if c[0] == "BOARD_OUTLINE"]
        closed_cands = [c for c in (explicit_outlines or outline_candidates) if is_valid_board_outline(c[2], min_area_mil2=1.0)]
        stitched_exp = _stitch_outline_segments([c[2] for c in (explicit_outlines or outline_candidates)], tol=3.5, allow_open_bridge=False)
        if not stitched_exp:
            stitched_exp = _stitch_outline_segments([c[2] for c in (explicit_outlines or outline_candidates)], tol=5.5, allow_open_bridge=True)
        stitched_all = _stitch_outline_segments([c[2] for c in outline_candidates], tol=3.5, allow_open_bridge=False)
        if not stitched_all:
            stitched_all = _stitch_outline_segments([c[2] for c in outline_candidates], tol=5.5, allow_open_bridge=True)
        # Commercial boards with a tiny closed corner/cutout loop plus an open multi-segment outer contour
        # (e.g. AirLink USB 86.5x50.8mm, AD9361 SDR 100x60mm) need open-bridge fallback when closed area < 10% of L11 bbox.
        all_ol_pts = [pt for c in outline_candidates for pt in c[2]]
        all_ol_bb = points_bbox(all_ol_pts)
        all_ol_bb_area = max(0.0, (all_ol_bb[2] - all_ol_bb[0]) * (all_ol_bb[3] - all_ol_bb[1]))
        area_exp = abs(polygon_signed_area(stitched_exp)) if stitched_exp else 0.0
        area_all = abs(polygon_signed_area(stitched_all)) if stitched_all else 0.0
        if all_ol_bb_area >= 10000.0 and max(area_exp, area_all) < 0.10 * all_ol_bb_area:
            bridged_exp = _stitch_outline_segments([c[2] for c in (explicit_outlines or outline_candidates)], tol=5.5, allow_open_bridge=True)
            bridged_all = _stitch_outline_segments([c[2] for c in outline_candidates], tol=5.5, allow_open_bridge=True)
            b_exp_a = abs(polygon_signed_area(bridged_exp)) if bridged_exp else 0.0
            b_all_a = abs(polygon_signed_area(bridged_all)) if bridged_all else 0.0
            if b_exp_a > area_exp:
                stitched_exp, area_exp = bridged_exp, b_exp_a
            if b_all_a > area_all:
                stitched_all, area_all = bridged_all, b_all_a
        stitched_best = stitched_all if area_all > area_exp * 1.05 else stitched_exp
        stitched_area = max(area_exp, area_all)
        single_best = max(closed_cands, key=lambda c: abs(polygon_signed_area(c[2]))) if closed_cands else None
        single_area = abs(polygon_signed_area(single_best[2])) if single_best else 0.0
        if stitched_best and stitched_area > single_area * 1.05:
            outline_pts = stitched_best
        elif single_best is not None:
            primary = single_best
            rc, utoks = inspect_path_geometry(primary[1], allow_arc=True)
            if rc != 1 and "MULTI_RING" not in utoks:
                outline_unsupported.append(f"OUTLINE_RING_COUNT:{rc}")
            outline_unsupported.extend(utoks)
            outline_pts = list(primary[2])
            for cand in outline_candidates:
                if cand is primary:
                    continue
                if cand[2]:
                    cutouts.append(points_bbox(cand[2]))
                    cutout_polygons.append(cand[2])
        else:
            for _pt, raw_p, pts_c in outline_candidates:
                rc, utoks = inspect_path_geometry(raw_p, allow_arc=True)
                if rc != 1 and "MULTI_RING" not in utoks:
                    outline_unsupported.append(f"OUTLINE_RING_COUNT:{rc}")
                outline_unsupported.extend(utoks)
                outline_pts.extend(pts_c)

    components: dict[str, PcbComponent] = {}
    footprint_vias: list[PcbVia] = []
    footprint_holes: list[tuple[float, float, float, float]] = []
    footprint_hole_polygons: list[list[tuple[float, float]]] = []
    footprint_hole_owners: list[str] = []
    footprint_outline_lines: list[tuple[float, float, float, float]] = []
    for cid, cbody in comp_raw.items():
        ca = comp_attrs.get(cid, {})
        des = ca.get("Designator", "").strip() or cid
        fp_uuid = ca.get("Footprint", "").strip()
        dev_uuid = ca.get("Device", "").strip()
        dev_meta = dev_lookup.get(dev_uuid, {})
        if not fp_uuid or fp_uuid not in fp_lookup:
            inherited_fp = str(dev_meta.get("Footprint") or "").strip()
            if inherited_fp and inherited_fp in fp_lookup:
                fp_uuid = inherited_fp
        fp_info = fp_lookup.get(
            fp_uuid,
            {
                "title": "",
                "pads": [],
                "vias": [],
                "outline_pts": [],
                "body_pts_l48": [],
                "body_polys_l48": [],
                "body_pts_l50": [],
                "silk_pts_l34": [],
                "silk_segs_l34": [],
                "model_3d": "",
                "model_3d_title": "",
                "model_3d_transform": "",
            },
        )

        cx = float(cbody.get("x") or 0.0)
        cy = float(cbody.get("y") or 0.0)
        cangle = float(cbody.get("angle") or 0.0)
        clayer = int(cbody.get("layerId") or 1)
        rad = math.radians(cangle)
        cos_a, sin_a = math.cos(rad), math.sin(rad)

        transformed_pads: list[PcbPad] = []
        extent_pts: list[tuple[float, float]] = []
        pad_extent_pts: list[tuple[float, float]] = []
        pad_local_pts: list[tuple[float, float]] = []

        active_fp_elem_ids = {rp["elem_id"] for rp in fp_info["pads"] if rp.get("elem_id")}
        has_active_elem_pad_nets = any((cid, eid) in pad_nets_by_elem for eid in active_fp_elem_ids)
        active_pad_nets_by_num: dict[str, str] = {}
        for eid in active_fp_elem_ids:
            hit_a = pad_nets_by_elem.get((cid, eid))
            if hit_a is not None and hit_a[0]:
                active_pad_nets_by_num[hit_a[0]] = hit_a[1]

        for rp in fp_info["pads"]:
            # EasyEDA Pro V4 (Y-up): Bottom-layer (`layerId == 2`) flips local Y -> -Y before CCW rotation by `angle`.
            lx = rp["cx"]
            ly = -rp["cy"] if clayer == 2 else rp["cy"]
            wx = cx + lx * cos_a - ly * sin_a
            wy = cy + lx * sin_a + ly * cos_a
            plid = rp["layer_id"]
            if clayer == 2 and plid == 1:
                plid = 2
            elif clayer == 2 and plid == 2:
                plid = 1
            elem_hit = pad_nets_by_elem.get((cid, rp["elem_id"]))
            if elem_hit is not None and (not rp["num"] or elem_hit[0] == rp["num"]):
                pnet = elem_hit[1]
            elif rp["num"] and rp["num"] in active_pad_nets_by_num:
                # In-place renumbered footprint (same active elem_ids, updated padNum in PAD_NET):
                # trust the active-footprint PAD_NET padNum while still rejecting historical replaced-footprint orphans.
                pnet = active_pad_nets_by_num[rp["num"]]
            elif elem_hit is not None:
                pnet = elem_hit[1]
            elif not has_active_elem_pad_nets and (cid, rp["num"]) in pad_nets:
                # Only fall back to legacy `(cid, pad_num)` when the component has no active `elem_id`-keyed
                # PAD_NET records; avoids pulling orphan PAD_NET entries from historical replaced footprints!
                pnet = pad_nets[(cid, rp["num"])]
            else:
                pnet = ""
            total_rot = (cangle + rp["pad_angle"]) % 180.0
            pw, ph = (rp["h"], rp["w"]) if 45.0 <= total_rot <= 135.0 else (rp["w"], rp["h"])
            transformed_pads.append(
                PcbPad(
                    num=rp["num"],
                    elem_id=rp["elem_id"],
                    net=pnet,
                    layer_id=plid,
                    x=wx,
                    y=wy,
                    width=pw,
                    height=ph,
                    hole_d=rp["hole_d"],
                    hole_w=float(rp.get("hole_w") or 0.0),
                    hole_h=float(rp.get("hole_h") or 0.0),
                    hole_type=str(rp.get("hole_type") or "ROUND"),
                    hole_rel_angle=float(rp.get("hole_rel_angle") or 0.0),
                    pad_offset_x=float(rp.get("pad_offset_x") or 0.0),
                    pad_offset_y=float(rp.get("pad_offset_y") or 0.0),
                    plated=bool(rp.get("plated", True)),
                    pad_local_w=float(rp["w"]),
                    pad_local_h=float(rp["h"]),
                    pad_shape=str(rp.get("pad_shape") or "RECT").upper(),
                    pad_angle=round((cangle + float(rp["pad_angle"])) % 360.0, 3),
                )
            )
            extent_pts.extend([(wx - pw / 2, wy - ph / 2), (wx + pw / 2, wy + ph / 2)])
            pad_extent_pts.extend([(wx - pw / 2, wy - ph / 2), (wx + pw / 2, wy + ph / 2)])
            pad_rot_local = rp["pad_angle"] % 180.0
            lpw, lph = (rp["h"], rp["w"]) if 45.0 <= pad_rot_local <= 135.0 else (rp["w"], rp["h"])
            pad_local_pts.extend(
                [
                    (rp["cx"] - lpw * 0.5, rp["cy"] - lph * 0.5),
                    (rp["cx"] + lpw * 0.5, rp["cy"] + lph * 0.5),
                ]
            )

        def _xform_local_pt(
            ox_l: float,
            oy_l: float,
            _cx: float = cx,
            _cy: float = cy,
            _cos_a: float = cos_a,
            _sin_a: float = sin_a,
            _clayer: int = clayer,
        ) -> tuple[float, float]:
            lx_p = ox_l
            ly_p = -oy_l if _clayer == 2 else oy_l
            return (_cx + lx_p * _cos_a - ly_p * _sin_a, _cy + lx_p * _sin_a + ly_p * _cos_a)

        for ox, oy in fp_info["outline_pts"]:
            extent_pts.append(_xform_local_pt(ox, oy))

        body_local_l48 = list(fp_info.get("body_pts_l48") or ())
        body_local_l50 = list(fp_info.get("body_pts_l50") or ())
        silk_local_l34 = list(fp_info.get("silk_pts_l34") or ())
        if body_local_l48:
            body_source = "L48"
            body_local_pts = body_local_l48
        elif body_local_l50:
            body_source = "L50"
            body_local_pts = body_local_l50
        elif pad_local_pts:
            body_source = "pad"
            body_local_pts = pad_local_pts
        else:
            body_source = "default"
            body_local_pts = [(-25.0, -25.0), (25.0, 25.0)]

        body_world_pts = [_xform_local_pt(ox, oy) for ox, oy in body_local_pts]
        body_bbox_val = points_bbox(body_world_pts)
        body_bbox_local_val = points_bbox(body_local_pts)
        if body_source == "L48":
            body_polys_world = [
                [_xform_local_pt(ox, oy) for ox, oy in ring]
                for ring in fp_info.get("body_polys_l48", ())
                if len(ring) >= 3
            ]
        elif body_local_l50:
            body_polys_world = [
                [
                    (body_bbox_val[0], body_bbox_val[1]),
                    (body_bbox_val[2], body_bbox_val[1]),
                    (body_bbox_val[2], body_bbox_val[3]),
                    (body_bbox_val[0], body_bbox_val[3]),
                ]
            ]
        else:
            body_polys_world = []

        if silk_local_l34:
            silk_source = "L3_L4"
            silk_local_pts = silk_local_l34
            silk_bbox_val = points_bbox([_xform_local_pt(ox, oy) for ox, oy in silk_local_pts])
            silk_bbox_local_val = points_bbox(silk_local_pts)
        else:
            silk_source = "body" if body_source in {"L48", "L50"} else body_source
            silk_bbox_val = body_bbox_val
            silk_bbox_local_val = body_bbox_local_val

        silk_segs_world: list[tuple[float, float, float, float]] = []
        for s_ring in fp_info.get("silk_segs_l34", ()):
            w_ring = [_xform_local_pt(ox, oy) for ox, oy in s_ring]
            for (ax_s, ay_s), (bx_s, by_s) in zip(w_ring, w_ring[1:], strict=False):
                silk_segs_world.append((ax_s, ay_s, bx_s, by_s))

        pad_bbox_val = points_bbox(pad_extent_pts) if pad_extent_pts else body_bbox_val
        pad_bbox_local_val = points_bbox(pad_local_pts) if pad_local_pts else body_bbox_local_val

        for rv in fp_info.get("vias", []):
            lx = rv["cx"]
            ly = -rv["cy"] if clayer == 2 else rv["cy"]
            wx = cx + lx * cos_a - ly * sin_a
            wy = cy + lx * sin_a + ly * cos_a
            velem_hit = pad_nets_by_elem.get((cid, rv["elem_id"]))
            vnet = velem_hit[1] if velem_hit is not None else ""
            footprint_vias.append(
                PcbVia(
                    via_id=f"{cid}:{rv['elem_id']}",
                    net=vnet,
                    x=wx,
                    y=wy,
                    hole_d=rv["hole_d"],
                    via_d=rv["via_d"],
                )
            )

        for rh_pts in fp_info.get("holes", []):
            w_hpts: list[tuple[float, float]] = []
            for hx_l, hy_l in rh_pts:
                lx = hx_l
                ly = -hy_l if clayer == 2 else hy_l
                w_hpts.append((cx + lx * cos_a - ly * sin_a, cy + lx * sin_a + ly * cos_a))
            if w_hpts:
                footprint_holes.append(points_bbox(w_hpts))
                footprint_hole_polygons.append(w_hpts)
                footprint_hole_owners.append(des)

        for ro_pts in fp_info.get("outlines", []):
            w_opts = [
                (
                    cx + ox_l * cos_a - (-oy_l if clayer == 2 else oy_l) * sin_a,
                    cy + ox_l * sin_a + (-oy_l if clayer == 2 else oy_l) * cos_a,
                )
                for ox_l, oy_l in ro_pts
            ]
            for (ax_o, ay_o), (bx_o, by_o) in zip(w_opts, w_opts[1:], strict=False):
                footprint_outline_lines.append((ax_o, ay_o, bx_o, by_o))

        if not extent_pts:
            extent_pts = [(cx - 25.0, cy - 25.0), (cx + 25.0, cy + 25.0)]

        mpn = ca.get("Manufacturer Part") or dev_meta.get("Manufacturer Part") or dev_meta.get("_title", "")
        lcsc = ca.get("Supplier Part") or dev_meta.get("Supplier Part", "")
        val = ca.get("Value") or ca.get("Name") or dev_meta.get("Value", "")
        bom_raw = (ca.get("Add into BOM") or dev_meta.get("Add into BOM") or "yes").strip().lower()
        add_bom = bom_raw not in {"no", "false", "0"}
        model_3d = (
            ca.get("3D Model")
            or dev_meta.get("3D Model")
            or fp_info.get("model_3d")
            or ""
        ).strip()
        model_3d_title = (
            ca.get("3D Model Title")
            or dev_meta.get("3D Model Title")
            or fp_info.get("model_3d_title")
            or ""
        ).strip()
        model_3d_transform = (
            ca.get("3D Model Transform")
            or dev_meta.get("3D Model Transform")
            or fp_info.get("model_3d_transform")
            or ""
        ).strip()

        components[des] = PcbComponent(
            comp_id=cid,
            designator=des,
            layer_id=clayer,
            x=cx,
            y=cy,
            angle=cangle,
            footprint_name=fp_info["title"] or dev_meta.get("Footprint", ""),
            mpn=mpn,
            lcsc=lcsc,
            value=val,
            add_into_bom=add_bom,
            model_3d=model_3d,
            model_3d_title=model_3d_title,
            model_3d_transform=model_3d_transform,
            pads=transformed_pads,
            bbox=points_bbox(extent_pts),
            pad_bbox=pad_bbox_val,
            body_bbox=body_bbox_val,
            silk_bbox=silk_bbox_val,
            pad_bbox_local=pad_bbox_local_val,
            body_bbox_local=body_bbox_local_val,
            silk_bbox_local=silk_bbox_local_val,
            body_source=body_source,
            silk_source=silk_source,
            body_polygons=body_polys_world,
            silk_segments=silk_segs_world,
        )

    b_bbox = points_bbox(outline_pts)
    if b_bbox == (0.0, 0.0, 0.0, 0.0) and components:
        all_c = [pt for c in components.values() for pt in ((c.bbox[0], c.bbox[1]), (c.bbox[2], c.bbox[3]))]
        b_bbox = points_bbox(all_c)

    # Reconstruct EasyEDA Pro V4 rebuilt POURED filled copper islands (scaled from 10-mil canvas units when detected)
    poured_islands: list[PouredIsland] = []
    if poured_raw and pours:
        pour_by_id = {pr.pour_id: pr for pr in pours}
        pour_by_layer_net: dict[tuple[int, str], list[PcbPour]] = {}
        for pr in pours:
            pour_by_layer_net.setdefault((pr.layer_id, pr.net), []).append(pr)
        max_board_coord = max((abs(c) for c in b_bbox), default=0.0)
        for pr_rid, pr_body in poured_raw:
            parent_pid = ""
            try:
                parsed_pid = json.loads(pr_rid)
                if isinstance(parsed_pid, list) and len(parsed_pid) >= 2:
                    parent_pid = str(parsed_pid[1])
            except (json.JSONDecodeError, TypeError, ValueError):
                parent_pid = str(pr_body.get("pourId") or pr_body.get("parentId") or "")
            parent_pour = pour_by_id.get(parent_pid)
            if parent_pour is None:
                pr_lid = pr_body.get("layerId")
                pr_net = str(pr_body.get("netName") or "")
                if pr_lid is not None and pr_net:
                    cands_ln = pour_by_layer_net.get((int(pr_lid), pr_net)) or []
                    if len(cands_ln) == 1:
                        parent_pour = cands_ln[0]
            if parent_pour is None:
                continue
            pf_entries = pr_body.get("pourFill")
            if not isinstance(pf_entries, list):
                continue
            filled_rings: list[list[tuple[float, float]]] = []
            all_raw_pts: list[tuple[float, float]] = []
            max_pf = 0.0
            for entry in pf_entries:
                if not isinstance(entry, dict) or entry.get("fill") is not True:
                    continue
                rings = entry.get("path")
                if not isinstance(rings, list) or not rings:
                    continue
                pts_r = parse_path_points(rings[0])
                if len(pts_r) < 3:
                    continue
                for px_r, py_r in pts_r:
                    max_pf = max(max_pf, abs(px_r), abs(py_r))
                all_raw_pts.extend(pts_r)
                filled_rings.append(pts_r)
            if not filled_rings:
                continue
            # Compare against the matching parent POUR polygon's max coordinate (falling back to board max only
            # when parent POUR has no geometry) so left-quadrant copper islands on large boards never fail the
            # 10-mil canvas unit scale detection and shrink 10x into false P17 slivers!
            max_parent_pour_coord = max(
                (max(abs(px), abs(py)) for px, py in parent_pour.polygon),
                default=max((abs(c) for c in parent_pour.bbox), default=0.0),
            )
            ref_coord = max_parent_pour_coord if max_parent_pour_coord > 10.0 else max_board_coord
            scale_pf = (
                10.0
                if (ref_coord > 50.0 and 0.04 < (max_pf / ref_coord) < 0.25)
                else 1.0
            )
            if scale_pf == 1.0 and max_pf > 0.0 and parent_pour.bbox != (0.0, 0.0, 0.0, 0.0):
                pbx1, pby1, pbx2, pby2 = parent_pour.bbox
                rbx1, rby1, rbx2, rby2 = points_bbox(all_raw_pts)
                fits_x10 = (
                    rbx1 * 10.0 >= pbx1 - 25.0
                    and rby1 * 10.0 >= pby1 - 25.0
                    and rbx2 * 10.0 <= pbx2 + 25.0
                    and rby2 * 10.0 <= pby2 + 25.0
                )
                outside_x1 = (
                    (rbx2 < pbx1 - 1.0)
                    or (rby2 < pby1 - 1.0)
                    or (rbx1 > pbx2 + 1.0)
                    or (rby1 > pby2 + 1.0)
                )
                if fits_x10 and outside_x1:
                    scale_pf = 10.0
            for raw_ring in filled_rings:
                scaled_ring = [(round(px_r * scale_pf, 3), round(py_r * scale_pf, 3)) for px_r, py_r in raw_ring]
                ibx1, iby1, ibx2, iby2 = points_bbox(scaled_ring)
                area2 = 0.0
                n_r = len(scaled_ring)
                for idx_r in range(n_r):
                    x_a, y_a = scaled_ring[idx_r]
                    x_b, y_b = scaled_ring[(idx_r + 1) % n_r]
                    area2 += x_a * y_b - x_b * y_a
                poured_islands.append(
                    PouredIsland(
                        pour_id=parent_pour.pour_id,
                        pour_name=parent_pour.name,
                        net=parent_pour.net,
                        layer_id=parent_pour.layer_id,
                        bbox=(ibx1, iby1, ibx2, iby2),
                        polygon=scaled_ring,
                        width_mil=round(ibx2 - ibx1, 2),
                        height_mil=round(iby2 - iby1, 2),
                        area_sq_mil=round(abs(area2) * 0.5, 1),
                    )
                )

    return ParsedPcb(
        title=title,
        uuid=selected.uuid,
        board_bbox=b_bbox,
        board_outline=outline_pts,
        cutouts=cutouts,
        layers=layers,
        nets=nets,
        components=components,
        tracks=tracks,
        vias=vias,
        regions=regions,
        pours=pours,
        poured_count=poured_count,
        silk_texts=silk_texts,
        footprint_vias=footprint_vias,
        footprint_holes=footprint_holes,
        board_outline_unsupported=tuple(dict.fromkeys(outline_unsupported)),
        fills=fills,
        layer_phys=layer_phys,
        poured_islands=poured_islands,
        footprint_outline_lines=footprint_outline_lines,
        cutout_polygons=cutout_polygons,
        footprint_hole_polygons=footprint_hole_polygons,
        footprint_hole_owners=footprint_hole_owners,
    )


def extract_enet_from_project(project_path: Path) -> dict[str, Any]:
    """Extract an `.enet`-compatible dictionary directly from an `.eprj3` or `.epro2` project."""
    docs = load_project_docs(project_path)
    dev_lookup = _build_device_lookup(docs)
    sym_pins = _build_symbol_pins(docs)
    fp_lookup = _build_footprint_lookup(docs)

    # Strategy A: If an active PCB has synced components + PAD_NETs, combine with SYMBOL pin names
    pcb_docs = [d for d in docs if d.doc_type == "PCB"]
    if pcb_docs:
        best_pcb = max(pcb_docs, key=lambda d: sum(1 for _t, rt, _b in d.records.values() if rt == "PAD_NET"))
        has_pad_nets = any(rt == "PAD_NET" for _t, rt, _b in best_pcb.records.values())
        if has_pad_nets:
            comp_raw: dict[str, dict[str, Any]] = {}
            comp_attrs: dict[str, dict[str, str]] = {}
            pad_net_map: dict[tuple[str, str], str] = {}
            pad_net_by_elem: dict[tuple[str, str], tuple[str, str]] = {}
            for rid, (_t, rtype, body) in best_pcb.records.items():
                if rtype == "COMPONENT":
                    comp_raw[rid] = body
                elif rtype == "ATTR":
                    pid = str(body.get("parentId") or "")
                    k = str(body.get("key") or "")
                    if pid and k:
                        comp_attrs.setdefault(pid, {})[k] = "" if body.get("value") is None else str(body.get("value"))
                elif rtype == "PAD_NET":
                    try:
                        arr = json.loads(rid)
                        if isinstance(arr, list) and len(arr) >= 3:
                            cid_s, pnum_s = str(arr[1]), str(arr[2])
                            pnet_s = str(body.get("padNet") or "")
                            pad_net_map[(cid_s, pnum_s)] = pnet_s
                            if len(arr) >= 4 and arr[3]:
                                pad_net_by_elem[(cid_s, str(arr[3]))] = (pnum_s, pnet_s)
                    except json.JSONDecodeError:
                        pass

            components_out: dict[str, Any] = {}
            for cid, _cbody in comp_raw.items():
                ca = comp_attrs.get(cid, {})
                des = ca.get("Designator", "").strip()
                if not des:
                    continue
                dev_uuid = ca.get("Device", "")
                sym_uuid = ca.get("Symbol", "")
                fp_uuid = ca.get("Footprint", "")
                dm = dev_lookup.get(dev_uuid, {})
                if not sym_uuid:
                    sym_uuid = dm.get("Symbol", "")
                if not fp_uuid:
                    fp_uuid = dm.get("Footprint", "")
                sp_map = sym_pins.get(sym_uuid, {})
                fp_info = fp_lookup.get(fp_uuid, {"title": "", "pads": []})

                active_elem_by_num: dict[str, list[str]] = {}
                for rp in fp_info["pads"]:
                    pnum_r = str(rp.get("num") or "")
                    eid_r = str(rp.get("elem_id") or "")
                    if pnum_r and eid_r:
                        active_elem_by_num.setdefault(pnum_r, []).append(eid_r)
                active_eids = {eid for eids in active_elem_by_num.values() for eid in eids}
                has_active_elem_hits = any((cid, eid) in pad_net_by_elem for eid in active_eids)
                active_enet_by_num: dict[str, str] = {}
                for eid in active_eids:
                    hit_a = pad_net_by_elem.get((cid, eid))
                    if hit_a is not None and hit_a[0] and hit_a[1]:
                        active_enet_by_num[hit_a[0]] = hit_a[1]

                pin_info_map: dict[str, dict[str, str]] = {}
                pad_nums = {rp["num"] for rp in fp_info["pads"]} | set(sp_map.keys())
                for pnum in sorted(pad_nums):
                    if not pnum:
                        continue
                    pname = sp_map.get(pnum, {}).get("name", pnum)
                    pnet = ""
                    if has_active_elem_hits and pnum in active_elem_by_num:
                        for eid in active_elem_by_num[pnum]:
                            hit = pad_net_by_elem.get((cid, eid))
                            if hit is not None and hit[1] and (not hit[0] or hit[0] == pnum):
                                pnet = hit[1]
                                break
                        if not pnet and pnum in active_enet_by_num:
                            pnet = active_enet_by_num[pnum]
                        if not pnet:
                            for eid in active_elem_by_num[pnum]:
                                hit = pad_net_by_elem.get((cid, eid))
                                if hit is not None and hit[1]:
                                    pnet = hit[1]
                                    break
                    elif not has_active_elem_hits:
                        pnet = pad_net_map.get((cid, pnum), "")
                    pin_info_map[pnum] = {"name": pname, "net": pnet}

                bom_raw = (ca.get("Add into BOM") or dm.get("Add into BOM") or "yes").strip().lower()
                components_out[cid] = {
                    "props": {
                        "Designator": des,
                        "Value": ca.get("Value") or dm.get("Value") or ca.get("Name") or "",
                        "Manufacturer Part": ca.get("Manufacturer Part") or dm.get("Manufacturer Part") or dm.get("_title", ""),
                        "Supplier Part": ca.get("Supplier Part") or dm.get("Supplier Part") or "",
                        "FootprintName": fp_info["title"] or dm.get("Footprint", ""),
                        "Add into BOM": "no" if bom_raw in {"no", "false", "0"} else "yes",
                    },
                    "pinInfoMap": pin_info_map,
                }
            if components_out:
                return {"components": components_out}

    # Strategy B: Schematic-only `.eprj3` / `.esch2` geometric wire + netlabel + power-flag union-find
    parent: dict[tuple[str, int, int], tuple[str, int, int]] = {}
    pt_net: dict[tuple[str, int, int], str] = {}

    def find(pt: tuple[str, int, int]) -> tuple[str, int, int]:
        parent.setdefault(pt, pt)
        while parent[pt] != pt:
            parent[pt] = parent[parent[pt]]
            pt = parent[pt]
        return pt

    def union(a: tuple[str, int, int], b: tuple[str, int, int]) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
            if rb in pt_net and ra not in pt_net:
                pt_net[ra] = pt_net[rb]

    components_sch: dict[str, Any] = {}
    pending_pins: list[tuple[str, str, str, tuple[str, int, int]]] = []

    for sdoc in (d for d in docs if d.doc_type == "SCH_PAGE"):
        suid = sdoc.uuid
        wire_nets: dict[str, str] = {}
        c_attrs: dict[str, dict[str, str]] = {}
        comps: dict[str, dict[str, Any]] = {}
        lines: list[dict[str, Any]] = []

        for rid, (_t, rtype, body) in sdoc.records.items():
            if rtype == "COMPONENT":
                comps[rid] = body
            elif rtype == "LINE":
                lines.append(body)
            elif rtype == "ATTR":
                pid = str(body.get("parentId") or "")
                k = str(body.get("key") or "")
                v = "" if body.get("value") is None else str(body.get("value"))
                if pid and k:
                    c_attrs.setdefault(pid, {})[k] = v
                    if k in {"NET", "AgentEDA Net"} and v:
                        wire_nets[pid] = v

        for lb in lines:
            p1 = (suid, round(float(lb.get("startX") or 0) * 10), round(float(lb.get("startY") or 0) * 10))
            p2 = (suid, round(float(lb.get("endX") or 0) * 10), round(float(lb.get("endY") or 0) * 10))
            union(p1, p2)
            lg = str(lb.get("lineGroup") or "")
            if lg in wire_nets:
                pt_net[find(p1)] = wire_nets[lg]

        for cid, cbody in comps.items():
            ca = c_attrs.get(cid, {})
            raw_attrs = cbody.get("attrs") or {}
            dev_name_json = raw_attrs.get("DeviceName")
            if dev_name_json and "Drawing-Symbol" in str(dev_name_json):
                continue
            cx = float(cbody.get("x") or 0.0)
            cy = float(cbody.get("y") or 0.0)
            rot = float(cbody.get("rotation") or 0.0)
            gnn = ca.get("Global Net Name") or ""
            if dev_name_json is None and gnn:
                # Power symbol or Port symbol at (cx, cy)
                pt = (suid, round(cx * 10), round(cy * 10))
                find(pt)
                pt_net[find(pt)] = gnn
                continue

            des = ca.get("Designator", "").strip()
            if not des:
                continue
            sym_uuid = ca.get("Symbol", "")
            dev_uuid = ca.get("Device", "")
            fp_uuid = ca.get("Footprint", "").strip()
            dm = dev_lookup.get(dev_uuid, {})
            if not fp_uuid or fp_uuid not in fp_lookup:
                inherited_fp_s = str(dm.get("Footprint") or "").strip()
                if inherited_fp_s and inherited_fp_s in fp_lookup:
                    fp_uuid = inherited_fp_s
            fp_title = fp_lookup.get(fp_uuid, {}).get("title", "") or dm.get("Footprint", "")
            sp_map = _filter_symbol_pins_for_part(sym_pins.get(sym_uuid, {}), str(cbody.get("partId") or ""))

            rad = math.radians(rot)
            cos_a, sin_a = math.cos(rad), math.sin(rad)
            pin_info_map: dict[str, dict[str, str]] = {}
            for pnum, pinfo in sp_map.items():
                # In V4 SYMBOL docs, PIN (dotX, dotY) is the wire connection tip!
                px, py = pinfo["x"], pinfo["y"]
                wx = cx + px * cos_a - py * sin_a
                wy = cy + px * sin_a + py * cos_a
                pt = (suid, round(wx * 10), round(wy * 10))
                find(pt)
                pin_info_map[pnum] = {"name": pinfo["name"], "net": ""}
                pending_pins.append((cid, pnum, pinfo["name"], pt))

            bom_raw = (ca.get("Add into BOM") or dm.get("Add into BOM") or "yes").strip().lower()
            components_sch[cid] = {
                "props": {
                    "Designator": des,
                    "Value": ca.get("Value") or ca.get("Name") or dm.get("Value") or "",
                    "Manufacturer Part": ca.get("Manufacturer Part") or dm.get("Manufacturer Part") or dm.get("_title", ""),
                    "Supplier Part": ca.get("Supplier Part") or dm.get("Supplier Part") or "",
                    "FootprintName": fp_title,
                    "Add into BOM": "no" if bom_raw in {"no", "false", "0"} else "yes",
                },
                "pinInfoMap": pin_info_map,
            }

    # Assign auto-net names to unnamed connected groups with >=2 pins
    auto_idx = 1
    root_names: dict[tuple[str, int, int], str] = {}
    for root_k, nname in pt_net.items():
        root_names[find(root_k)] = nname

    root_pin_counts: dict[tuple[str, int, int], int] = {}
    for _cid, _pnum, _pname, pt in pending_pins:
        r = find(pt)
        root_pin_counts[r] = root_pin_counts.get(r, 0) + 1

    for cid, pnum, _pname, pt in pending_pins:
        r = find(pt)
        nname = root_names.get(r, "")
        if not nname and root_pin_counts.get(r, 0) >= 2:
            nname = f"$AUTO_NET_{auto_idx}"
            auto_idx += 1
            root_names[r] = nname
        components_sch[cid]["pinInfoMap"][pnum]["net"] = nname

    # Merge multi-unit schematic instances (`U5.1`, `U5.2`, ..., `U5.5` -> `U5`) into one physical component
    merged_sch: dict[str, Any] = {}
    base_to_cid: dict[str, str] = {}
    for cid, comp in components_sch.items():
        raw_des = str(comp["props"].get("Designator") or "")
        base_des = re.sub(r"\.(?:\d+|P)$", "", raw_des)
        if base_des and base_des in base_to_cid:
            target = merged_sch[base_to_cid[base_des]]
            target["props"]["Designator"] = base_des
            target["pinInfoMap"].update(comp["pinInfoMap"])
        else:
            if base_des != raw_des:
                comp["props"]["Designator"] = base_des
            merged_sch[cid] = comp
            if base_des:
                base_to_cid[base_des] = cid

    return {"components": merged_sch}
