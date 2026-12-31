"""Offline native-DRC clearance parity, channel-capacity, near-pad fanout, and return-via gates.

Clean-room deterministic implementation built on Shapely spatial indexing (`STRtree`) and
exact analytical mil-space geometry (zero black-box graph search or maze routers).
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

MIL_TO_MM = 0.0254
_EPS = 1e-6
_CLEARANCE_EPS = 1e-3

_MOUNTING_HOLE_REF_RE = re.compile(r"^(?:H|MH|MTH)\d+[A-Za-z0-9_]*$", re.IGNORECASE)
_EDGE_CONN_DESIGNATOR_RE = re.compile(
    r"^(?:USB|TYPEC|RJ|HDMI|SMA|FPC|FFC|SD|TF|SIM|JACK|AUDIO)\d*[A-Za-z0-9_]*$",
    re.IGNORECASE,
)
_EDGE_CONN_META_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])("
    r"USB[-_]?C|TYPE[-_]?C|USB[-_]?A|USB[-_]?MICRO|MICRO[-_]?USB|MINI[-_]?USB|"
    r"RJ[-_]?45|MAGJACK|ETHERNET|AUDIO|PHONE[-_]?JACK|3\.?5MM|HEADPHONE|EARPHONE|"
    r"SMA|U\.?FL|IPEX|BNC|FPC|FFC|HDMI|DP[-_]?CONN|SD[-_]?CARD|TF[-_]?CARD|"
    r"MICRO[-_]?SD|SIM[-_]?CARD|NANO[-_]?SIM|DC[-_]?JACK|BARREL|XLR|RCA"
    r")(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_MECH_OR_SHIELD_NET_RE = re.compile(
    r"^(?:|NC|N/C|DNC\d*|GND\w*|AGND\w*|DGND\w*|PGND\w*|FGND\w*|SGND\w*|CGND\w*|"
    r"VSS\w*|SHIELD\w*|SHELL\w*|CHASSIS\w*|EARTH\w*|PE|MOUNT\w*|MECH\w*)$",
    re.IGNORECASE,
)
_SHELL_PAD_NUM_RE = re.compile(r"^(?:SH|EH|MP|MH|TAB|CASE|FIX|PEG)\d*$", re.IGNORECASE)
_SHELL_S_PAD_NUM_RE = re.compile(r"^S\d+$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Unit & Generic Data-Model Helpers
# ---------------------------------------------------------------------------


def mil_to_mm(mil: float) -> float:
    """Convert mils to millimeters."""
    return float(mil) * MIL_TO_MM


def mm_to_mil(mm: float) -> float:
    """Convert millimeters to mils."""
    return float(mm) / MIL_TO_MM


def _norm_net(net: Any) -> str:
    return str(net or "").strip()


def _is_foreign_net(net_a: Any, net_b: Any) -> bool:
    na = _norm_net(net_a)
    nb = _norm_net(net_b)
    return (not na) or (not nb) or (na != nb)


def _is_copper_layer(layer_id: int) -> bool:
    return layer_id in {1, 2} or 15 <= layer_id <= 46


def _all_copper_layers(pcb: Any) -> list[int]:
    cu: set[int] = set()
    for lid in getattr(pcb, "layers", None) or {}:
        if _is_copper_layer(int(lid)):
            cu.add(int(lid))
    for tr in getattr(pcb, "tracks", None) or ():
        lid = int(getattr(tr, "layer_id", 1))
        if _is_copper_layer(lid):
            cu.add(lid)
    for pr in getattr(pcb, "pours", None) or ():
        lid = int(getattr(pr, "layer_id", 1))
        if _is_copper_layer(lid):
            cu.add(lid)
    for comp in (getattr(pcb, "components", None) or {}).values():
        for pad in getattr(comp, "pads", None) or ():
            lid = int(getattr(pad, "layer_id", 1))
            if _is_copper_layer(lid):
                cu.add(lid)
    return sorted(cu) if cu else [1, 2]


def _via_copper_layers(via: Any, all_cu: Sequence[int]) -> set[int]:
    s_lid = getattr(via, "start_layer_id", None)
    e_lid = getattr(via, "end_layer_id", None)
    if s_lid is not None and e_lid is not None and s_lid in all_cu and e_lid in all_cu:
        i0 = all_cu.index(int(s_lid))
        i1 = all_cu.index(int(e_lid))
        if i0 > i1:
            i0, i1 = i1, i0
        layers = set(all_cu[i0 : i1 + 1])
    else:
        layers = set(all_cu)
    unused = getattr(via, "unused_inner_layers", None) or ()
    return layers - {int(u) for u in unused}


def _pad_layers(pad: Any, all_cu: Sequence[int]) -> set[int]:
    lid = int(getattr(pad, "layer_id", 1))
    hole_d = float(getattr(pad, "hole_d", 0.0) or 0.0)
    if lid == 12 or hole_d > 0.0:
        return set(all_cu)
    return {lid}


def _all_vias(pcb: Any) -> list[Any]:
    out = list(getattr(pcb, "vias", None) or ())
    out.extend(getattr(pcb, "footprint_vias", None) or ())
    return out


def _iter_pads(pcb: Any) -> list[tuple[str, Any, Any]]:
    """Return list of `(designator, comp, pad)` tuples across all components."""
    out: list[tuple[str, Any, Any]] = []
    comps = getattr(pcb, "components", None) or {}
    for des, comp in sorted(comps.items()):
        c_des = str(getattr(comp, "designator", None) or des)
        for pad in getattr(comp, "pads", None) or ():
            out.append((c_des, comp, pad))
    return out


def _heal_polygon(poly: Polygon) -> Polygon | None:
    if poly.is_empty:
        return None
    cur = poly if poly.is_valid else poly.buffer(0)
    if cur.is_empty:
        return None
    if cur.geom_type == "Polygon":
        return cur if cur.area > _EPS else None
    if hasattr(cur, "geoms"):
        polys = [g for g in cur.geoms if g.geom_type == "Polygon" and g.area > _EPS]
        if polys:
            return max(polys, key=lambda g: g.area)
    return None


def _coerce_polygon(obj: Any) -> Polygon | None:
    if obj is None:
        return None
    if isinstance(obj, Polygon):
        return _heal_polygon(obj)
    if isinstance(obj, Mapping):
        if "polygon" in obj and obj["polygon"]:
            return _coerce_polygon(obj["polygon"])
        if "bbox" in obj and obj["bbox"] and len(obj["bbox"]) == 4:
            x1, y1, x2, y2 = (float(v) for v in obj["bbox"])
            if x2 > x1 and y2 > y1:
                return box(x1, y1, x2, y2)
        return None
    if isinstance(obj, Sequence) and len(obj) >= 3:
        pts = [(float(p[0]), float(p[1])) for p in obj]
        return _heal_polygon(Polygon(pts))
    return None


def _outline_polygon(pcb: Any) -> Polygon | None:
    raw = getattr(pcb, "board_outline", None) or ()
    if len(raw) < 3:
        return None
    pts = [(float(p[0]), float(p[1])) for p in raw]
    return _heal_polygon(Polygon(pts))


def _region_polygon(reg: Any) -> Polygon | None:
    poly = _coerce_polygon(getattr(reg, "polygon", None))
    if poly is not None:
        return poly
    bb = getattr(reg, "bbox", None)
    if bb is not None and len(bb) == 4:
        x1, y1, x2, y2 = (float(v) for v in bb)
        if x2 > x1 and y2 > y1:
            return box(x1, y1, x2, y2)
    return None


def _pad_local_dims_angle(pad: Any) -> tuple[float, float, float, str]:
    lw = float(getattr(pad, "pad_local_w", 0.0) or 0.0)
    lh = float(getattr(pad, "pad_local_h", 0.0) or 0.0)
    if lw > 0.0 and lh > 0.0:
        w, h = lw, lh
    else:
        w = float(getattr(pad, "width", 0.0) or 0.0)
        h = float(getattr(pad, "height", 0.0) or 0.0)
    angle = float(getattr(pad, "pad_angle", 0.0) or 0.0)
    shape = str(getattr(pad, "pad_shape", "RECT") or "RECT").strip().upper()
    return w, h, angle, shape


def _pad_polygon(pad: Any, *, quad_segs: int = 16) -> Polygon:
    raw_poly = getattr(pad, "polygon", None)
    if raw_poly is not None:
        coerced = _coerce_polygon(raw_poly)
        if coerced is not None:
            return coerced
    cx = float(getattr(pad, "x", 0.0))
    cy = float(getattr(pad, "y", 0.0))
    w, h, angle_deg, shape = _pad_local_dims_angle(pad)
    hx = max(0.0, 0.5 * w)
    hy = max(0.0, 0.5 * h)
    if hx <= _EPS and hy <= _EPS:
        return Point(cx, cy).buffer(1e-3, quad_segs=4)

    if shape in {"CIRCLE", "ROUND"} or (shape == "ELLIPSE" and abs(w - h) <= 1e-6):
        return Point(cx, cy).buffer(max(hx, hy), quad_segs=quad_segs)

    if shape in {"OVAL", "OBLONG", "STADIUM", "SLOT"}:
        if w >= h:
            r = hy
            s = hx - hy
            geom = LineString([(-s, 0.0), (s, 0.0)]).buffer(r, quad_segs=quad_segs)
        else:
            r = hx
            s = hy - hx
            geom = LineString([(0.0, -s), (0.0, s)]).buffer(r, quad_segs=quad_segs)
    elif shape == "ELLIPSE":
        unit = Point(0.0, 0.0).buffer(1.0, quad_segs=quad_segs)
        geom = affinity.scale(unit, xfact=max(hx, 1e-6), yfact=max(hy, 1e-6), origin=(0.0, 0.0))
    else:
        geom = box(-hx, -hy, hx, hy)

    if abs(angle_deg % 360.0) > 1e-9:
        geom = affinity.rotate(geom, angle_deg, origin=(0.0, 0.0))
    return affinity.translate(geom, xoff=cx, yoff=cy)


def _circle_to_outline_clearance(cx: float, cy: float, radius: float, outline_poly: Polygon) -> float:
    """Exact clearance from circle `(cx, cy, radius)` to `outline_poly` exterior (negative if overhanging)."""
    pt = Point(cx, cy)
    d = float(outline_poly.exterior.distance(pt))
    return (d - radius) if outline_poly.covers(pt) else (-d - radius)


def _track_to_outline_clearance(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    width: float,
    outline_poly: Polygon,
) -> float:
    """Exact clearance from straight track segment + semicircular caps to `outline_poly` exterior."""
    half_w = 0.5 * max(0.0, width)
    line = LineString([(x1, y1), (x2, y2)])
    if outline_poly.covers(line):
        return float(outline_poly.exterior.distance(line)) - half_w
    # Part or all of the centerline lies outside the board outline.
    outside = line.difference(outline_poly)
    max_out = 0.0
    if not outside.is_empty:
        pts_to_check: list[tuple[float, float]] = []
        if outside.geom_type == "Point":
            pts_to_check.append((outside.x, outside.y))
        elif hasattr(outside, "coords"):
            pts_to_check.extend((float(c[0]), float(c[1])) for c in outside.coords)
        elif hasattr(outside, "geoms"):
            for g in outside.geoms:
                if hasattr(g, "coords"):
                    pts_to_check.extend((float(c[0]), float(c[1])) for c in g.coords)
        for px, py in pts_to_check:
            max_out = max(max_out, float(outline_poly.exterior.distance(Point(px, py))))
    return -max_out - half_w


def _pad_to_outline_clearance(pad: Any, outline_poly: Polygon) -> float:
    """Exact clearance from pad copper boundary to `outline_poly` exterior (negative if overhanging)."""
    cx = float(getattr(pad, "x", 0.0))
    cy = float(getattr(pad, "y", 0.0))
    w, h, angle_deg, shape = _pad_local_dims_angle(pad)
    if getattr(pad, "polygon", None) is None:
        if shape in {"CIRCLE", "ROUND"} or (shape == "ELLIPSE" and abs(w - h) <= 1e-6):
            return _circle_to_outline_clearance(cx, cy, 0.5 * max(w, h), outline_poly)
        if shape in {"OVAL", "OBLONG", "STADIUM", "SLOT"}:
            if w >= h:
                r, s = 0.5 * h, 0.5 * (w - h)
                rad = math.radians(angle_deg)
                dx, dy = s * math.cos(rad), s * math.sin(rad)
            else:
                r, s = 0.5 * w, 0.5 * (h - w)
                rad = math.radians(angle_deg)
                dx, dy = -s * math.sin(rad), s * math.cos(rad)
            return _track_to_outline_clearance(cx - dx, cy - dy, cx + dx, cy + dy, 2.0 * r, outline_poly)
    pgeom = _pad_polygon(pad, quad_segs=16)
    if outline_poly.covers(pgeom):
        return float(outline_poly.exterior.distance(pgeom))
    outside = pgeom.difference(outline_poly)
    max_out = 0.0
    if not outside.is_empty:
        boundary_pts: list[tuple[float, float]] = []
        geoms = [outside] if outside.geom_type == "Polygon" else list(getattr(outside, "geoms", ()))
        for g in geoms:
            if hasattr(g, "exterior"):
                boundary_pts.extend((float(c[0]), float(c[1])) for c in g.exterior.coords)
        for px, py in boundary_pts:
            max_out = max(max_out, float(outline_poly.exterior.distance(Point(px, py))))
    return -max_out


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _ellipse_point_distance(px: float, py: float, a: float, b: float) -> float:
    """Exact distance from `(px, py)` to axis-aligned ellipse `(x/a)^2 + (y/b)^2 = 1` (0 inside)."""
    if a <= _EPS and b <= _EPS:
        return math.hypot(px, py)
    if a <= _EPS:
        return math.hypot(px, py - _clamp(py, -b, b))
    if b <= _EPS:
        return math.hypot(px - _clamp(px, -a, a), py)
    x = abs(px)
    y = abs(py)
    if (x * x) / (a * a) + (y * y) / (b * b) <= 1.0 + 1e-12:
        return 0.0
    # Handle points on the axes analytically.
    if y <= 1e-14:
        return max(0.0, x - a)
    if x <= 1e-14:
        return max(0.0, y - b)
    # Solve g(t) = (a*x / (t + a^2))^2 + (b*y / (t + b^2))^2 - 1 = 0 for unique root t > -min(a^2, b^2).
    # Substitute u = t + min(a^2, b^2) > 0 for guaranteed strict monotonicity and overflow safety.
    a2, b2 = a * a, b * b
    t = max(a * x - a2, b * y - b2, 0.0)
    for _ in range(60):
        ta = t + a2
        tb = t + b2
        fx = (a * x) / ta
        fy = (b * y) / tb
        g = fx * fx + fy * fy - 1.0
        if abs(g) <= 1e-13:
            break
        dg = -2.0 * (fx * fx / ta + fy * fy / tb)
        step = g / dg
        t_next = t - step
        lo = -min(a2, b2)
        if t_next <= lo:
            t_next = 0.5 * (t + lo)
        if abs(t_next - t) <= 1e-13 * (1.0 + abs(t)):
            t = t_next
            break
        t = t_next
    cx = (a2 * x) / (t + a2)
    cy = (b2 * y) / (t + b2)
    return math.hypot(x - cx, y - cy)


# ---------------------------------------------------------------------------
# 1. Analytical Clearance Helpers
# ---------------------------------------------------------------------------


def trace_distance_mil(
    point_xy: tuple[float, float],
    start_xy: tuple[float, float],
    end_xy: tuple[float, float],
    sweep_deg: float = 0.0,
) -> float:
    """Exact analytical distance (mil) from `point_xy` to a straight segment or circular arc centerline.

    `sweep_deg` uses EasyEDA Pro's signed convention (`+` = CCW, `-` = CW). When `abs(sweep_deg) < 1e-6`,
    computes the exact straight segment distance with zero polygon chord error.
    """
    px, py = float(point_xy[0]), float(point_xy[1])
    sx, sy = float(start_xy[0]), float(start_xy[1])
    ex, ey = float(end_xy[0]), float(end_xy[1])
    dx, dy = ex - sx, ey - sy
    chord_sq = dx * dx + dy * dy
    if chord_sq <= 1e-24:
        return math.hypot(px - sx, py - sy)

    sweep = float(sweep_deg or 0.0)
    if abs(sweep) < 1e-6:
        t = _clamp(((px - sx) * dx + (py - sy) * dy) / chord_sq, 0.0, 1.0)
        return math.hypot(px - (sx + t * dx), py - (sy + t * dy))

    if abs(sweep) >= 360.0 - 1e-6:
        # Full circle implied by chord? Fall back to chord segment when degenerate.
        return min(math.hypot(px - sx, py - sy), math.hypot(px - ex, py - ey))

    chord = math.sqrt(chord_sq)
    mx, my = 0.5 * (sx + ex), 0.5 * (sy + ey)
    nx, ny = -dy / chord, dx / chord  # left-hand unit normal to chord S -> E
    if abs(abs(sweep) - 180.0) < 1e-9:
        dist_c = 0.0
    else:
        tan_half = math.tan(0.5 * math.radians(sweep))
        dist_c = (0.5 * chord) / tan_half

    cx, cy = mx + nx * dist_c, my + ny * dist_c
    radius = math.hypot(sx - cx, sy - cy)
    vpx, vpy = px - cx, py - cy
    dist_p = math.hypot(vpx, vpy)
    if dist_p <= 1e-12:
        return radius

    ang_s = math.atan2(sy - cy, sx - cx)
    ang_p = math.atan2(vpy, vpx)
    sweep_rad = math.radians(sweep)
    two_pi = 2.0 * math.pi
    if sweep_rad > 0.0:
        delta = (ang_p - ang_s) % two_pi
        on_arc = delta <= sweep_rad + 1e-11
    else:
        delta = (ang_s - ang_p) % two_pi
        on_arc = delta <= (-sweep_rad) + 1e-11

    if on_arc:
        return abs(dist_p - radius)
    return min(math.hypot(px - sx, py - sy), math.hypot(px - ex, py - ey))


def pad_edge_distance_mil(point_xy: tuple[float, float], pad: Any) -> float:
    """Exact analytical distance (mil) from `point_xy` to a rotated pad boundary (`0.0` inside/on pad).

    Uses exact local-axes formulas for round (`CIRCLE`/`ROUND`), oval/stadium (`OVAL`/`OBLONG`/`STADIUM`/`SLOT`),
    and non-circular `ELLIPSE` pads, and Shapely exact rotated box / polygon distance for `RECT`/`POLYGON`.
    """
    px, py = float(point_xy[0]), float(point_xy[1])
    raw_poly = getattr(pad, "polygon", None)
    if raw_poly is not None:
        coerced = _coerce_polygon(raw_poly)
        if coerced is not None:
            return float(coerced.distance(Point(px, py)))

    cx = float(getattr(pad, "x", 0.0))
    cy = float(getattr(pad, "y", 0.0))
    w, h, angle_deg, shape = _pad_local_dims_angle(pad)

    dx = px - cx
    dy = py - cy
    if abs(angle_deg % 360.0) > 1e-9:
        rad = math.radians(-angle_deg)
        ca, sa = math.cos(rad), math.sin(rad)
        lx = dx * ca - dy * sa
        ly = dx * sa + dy * ca
    else:
        lx, ly = dx, dy

    if shape in {"CIRCLE", "ROUND"} or (shape == "ELLIPSE" and abs(w - h) <= 1e-6):
        return max(0.0, math.hypot(lx, ly) - 0.5 * max(w, h))

    if shape in {"OVAL", "OBLONG", "STADIUM", "SLOT"}:
        if w >= h:
            r = 0.5 * h
            s = 0.5 * (w - h)
            return max(0.0, math.hypot(lx - _clamp(lx, -s, s), ly) - r)
        r = 0.5 * w
        s = 0.5 * (h - w)
        return max(0.0, math.hypot(lx, ly - _clamp(ly, -s, s)) - r)

    if shape == "ELLIPSE":
        return _ellipse_point_distance(lx, ly, 0.5 * w, 0.5 * h)

    # Exact rotated box via Shapely for RECT / RECTANGLE / ROUNDRECT / default shapes.
    hx, hy = 0.5 * max(0.0, w), 0.5 * max(0.0, h)
    rect = box(-hx, -hy, hx, hy)
    if abs(angle_deg % 360.0) > 1e-9:
        rect = affinity.rotate(rect, angle_deg, origin=(0.0, 0.0))
    rect = affinity.translate(rect, xoff=cx, yoff=cy)
    return float(rect.distance(Point(px, py)))


# ---------------------------------------------------------------------------
# 2. Offline Native Clearance Parity Audit
# ---------------------------------------------------------------------------


def _is_mounting_hole_comp(des: str, comp: Any) -> bool:
    if _MOUNTING_HOLE_REF_RE.match(des.strip()):
        return True
    meta = " ".join(str(getattr(comp, attr, "") or "") for attr in ("footprint_name", "value", "mpn"))
    if re.search(r"(?:MOUNT(?:ING)?[-_\s]?HOLE|M[2345][._]?\d*[-_\s]?HOLE|NPTH[-_\s]?M[2345])", meta, re.IGNORECASE):
        return True
    return False


def _is_edge_connector_comp(des: str, comp: Any, explicit_refs: set[str]) -> bool:
    d_up = des.strip().upper()
    if _is_mounting_hole_comp(des, comp):
        return False
    if d_up in explicit_refs:
        return True
    if _EDGE_CONN_DESIGNATOR_RE.match(des.strip()):
        return True
    meta = " ".join(str(getattr(comp, attr, "") or "") for attr in ("footprint_name", "value", "mpn"))
    return bool(meta and _EDGE_CONN_META_RE.search(meta))


def _is_shell_or_retention_pad(pad: Any) -> bool:
    net = _norm_net(getattr(pad, "net", ""))
    num = str(getattr(pad, "num", "") or "").strip()
    if _SHELL_PAD_NUM_RE.match(num):
        return True
    if _SHELL_S_PAD_NUM_RE.match(num) and _MECH_OR_SHIELD_NET_RE.match(net):
        return True
    return bool(_MECH_OR_SHIELD_NET_RE.match(net))


def audit_native_clearance_parity(
    pcb: Any,
    outline_min_mil: float = 11.8,
    track_via_min_mil: float = 4.0,
    hole_copper_min_mil: float = 8.0,
    edge_connector_refs: Collection[str] | None = None,
) -> dict[str, Any]:
    """1:1 offline mirror of EasyEDA Pro native `ClearanceError` checks.

    Checks:
      1. Copper-to-Board-Outline (`>= outline_min_mil`): pads, mounting-hole pads (`H*`), vias, and tracks.
         Legitimate board-edge mating connectors (tagged via `edge_connector_refs` or recognized
         USB-C / RJ45 / Audio / SMA / FPC footprints) are reported separately under `outline_advisories`,
         while mounting-hole pads, free vias, tracks, and non-edge-connector pads produce hard errors.
      2. Track / Via overlap with `PROHIBIT` regions prohibiting `TRACK`/`VIA`/`COPPER`/`ALL`.
      3. Foreign `Track <-> Via` clearance (`>= track_via_min_mil`) via Shapely `STRtree`.
      4. `Via-Drill <-> Foreign-Copper` clearance (`>= hole_copper_min_mil`) against tracks, pads, and vias.
    """
    explicit_refs = {str(r).strip().upper() for r in (edge_connector_refs or ())}
    all_cu = _all_copper_layers(pcb)
    outline_poly = _outline_polygon(pcb)
    tracks = list(getattr(pcb, "tracks", None) or ())
    vias = _all_vias(pcb)
    pads = _iter_pads(pcb)
    regions = list(getattr(pcb, "regions", None) or ())

    outline_errors: list[dict[str, Any]] = []
    outline_advisories: list[dict[str, Any]] = []
    prohibit_overlaps: list[dict[str, Any]] = []
    track_via_errors: list[dict[str, Any]] = []
    hole_copper_errors: list[dict[str, Any]] = []

    # --- 1. Copper-to-Board-Outline ---
    if outline_poly is not None:
        for des, comp, pad in pads:
            gap = _pad_to_outline_clearance(pad, outline_poly)
            if gap + _CLEARANCE_EPS >= outline_min_mil:
                continue
            is_mh = _is_mounting_hole_comp(des, comp)
            is_edge_conn = (not is_mh) and _is_edge_connector_comp(des, comp, explicit_refs)
            is_shell = _is_shell_or_retention_pad(pad)
            rec = {
                "kind": "pad",
                "ref": des,
                "pad_num": str(getattr(pad, "num", "")),
                "net": _norm_net(getattr(pad, "net", "")),
                "layer_id": int(getattr(pad, "layer_id", 1)),
                "x": round(float(getattr(pad, "x", 0.0)), 3),
                "y": round(float(getattr(pad, "y", 0.0)), 3),
                "gap_mil": round(gap, 3),
                "min_mil": round(float(outline_min_mil), 3),
                "is_mounting_hole": is_mh,
                "is_shell_or_retention": is_shell,
            }
            if is_edge_conn and (gap >= -_CLEARANCE_EPS or is_shell):
                rec["reason"] = "edge_connector_outline_margin"
                outline_advisories.append(rec)
            else:
                rec["reason"] = (
                    "mounting_hole_outline_clearance"
                    if is_mh
                    else ("edge_connector_electrical_overhang" if is_edge_conn else "pad_outline_clearance")
                )
                outline_errors.append(rec)

        for v in vias:
            vr = 0.5 * float(getattr(v, "via_d", 0.0))
            gap = _circle_to_outline_clearance(float(v.x), float(v.y), vr, outline_poly)
            if gap + _CLEARANCE_EPS < outline_min_mil:
                outline_errors.append(
                    {
                        "kind": "via",
                        "id": str(getattr(v, "via_id", "")),
                        "net": _norm_net(getattr(v, "net", "")),
                        "x": round(float(v.x), 3),
                        "y": round(float(v.y), 3),
                        "via_d": round(float(getattr(v, "via_d", 0.0)), 3),
                        "gap_mil": round(gap, 3),
                        "min_mil": round(float(outline_min_mil), 3),
                        "reason": "via_outline_clearance",
                    }
                )

        for tr in tracks:
            gap = _track_to_outline_clearance(
                float(tr.x1),
                float(tr.y1),
                float(tr.x2),
                float(tr.y2),
                float(getattr(tr, "width", 0.0)),
                outline_poly,
            )
            if gap + _CLEARANCE_EPS < outline_min_mil:
                outline_errors.append(
                    {
                        "kind": "track",
                        "id": str(getattr(tr, "track_id", "")),
                        "net": _norm_net(getattr(tr, "net", "")),
                        "layer_id": int(getattr(tr, "layer_id", 1)),
                        "x": round(0.5 * (float(tr.x1) + float(tr.x2)), 3),
                        "y": round(0.5 * (float(tr.y1) + float(tr.y2)), 3),
                        "width_mil": round(float(getattr(tr, "width", 0.0)), 3),
                        "gap_mil": round(gap, 3),
                        "min_mil": round(float(outline_min_mil), 3),
                        "reason": "track_outline_clearance",
                    }
                )

    # --- 2. Track / Via vs PROHIBIT Region Overlap ---
    reg_entries: list[tuple[Any, Polygon, set[str], int]] = []
    for reg in regions:
        rpoly = _region_polygon(reg)
        if rpoly is None:
            continue
        ptypes = {str(p).strip().upper() for p in (getattr(reg, "prohibit_types", None) or ())}
        if not (ptypes & {"TRACK", "VIA", "COPPER", "ALL"}):
            continue
        reg_entries.append((reg, rpoly, ptypes, int(getattr(reg, "layer_id", 12))))

    if reg_entries:
        reg_tree = STRtree([entry[1] for entry in reg_entries])
        for tr in tracks:
            t_lid = int(getattr(tr, "layer_id", 1))
            half_w = 0.5 * max(0.0, float(getattr(tr, "width", 0.0)))
            line = LineString([(float(tr.x1), float(tr.y1)), (float(tr.x2), float(tr.y2))])
            hit_idxs = reg_tree.query(line, predicate="dwithin", distance=half_w + _CLEARANCE_EPS)
            for idx in hit_idxs:
                reg, rpoly, ptypes, r_lid = reg_entries[int(idx)]
                if not (ptypes & {"TRACK", "COPPER", "ALL"}):
                    continue
                if r_lid != 12 and r_lid != t_lid:
                    continue
                dist = float(rpoly.distance(line))
                if dist + _CLEARANCE_EPS < half_w:
                    prohibit_overlaps.append(
                        {
                            "kind": "track",
                            "id": str(getattr(tr, "track_id", "")),
                            "net": _norm_net(getattr(tr, "net", "")),
                            "layer_id": t_lid,
                            "region_id": str(getattr(reg, "region_id", "")),
                            "region_name": str(getattr(reg, "name", "")),
                            "region_layer_id": r_lid,
                            "prohibit_types": sorted(ptypes),
                            "x": round(0.5 * (float(tr.x1) + float(tr.x2)), 3),
                            "y": round(0.5 * (float(tr.y1) + float(tr.y2)), 3),
                            "overlap_mil": round(half_w - dist, 3),
                        }
                    )

        for v in vias:
            vr = 0.5 * max(0.0, float(getattr(v, "via_d", 0.0)))
            v_layers = _via_copper_layers(v, all_cu) | set(all_cu)
            pt = Point(float(v.x), float(v.y))
            hit_idxs = reg_tree.query(pt, predicate="dwithin", distance=vr + _CLEARANCE_EPS)
            for idx in hit_idxs:
                reg, rpoly, ptypes, r_lid = reg_entries[int(idx)]
                if not (ptypes & {"VIA", "TRACK", "COPPER", "ALL"}):
                    continue
                if r_lid != 12 and r_lid not in v_layers:
                    continue
                dist = float(rpoly.distance(pt))
                if dist + _CLEARANCE_EPS < vr:
                    prohibit_overlaps.append(
                        {
                            "kind": "via",
                            "id": str(getattr(v, "via_id", "")),
                            "net": _norm_net(getattr(v, "net", "")),
                            "region_id": str(getattr(reg, "region_id", "")),
                            "region_name": str(getattr(reg, "name", "")),
                            "region_layer_id": r_lid,
                            "prohibit_types": sorted(ptypes),
                            "x": round(float(v.x), 3),
                            "y": round(float(v.y), 3),
                            "overlap_mil": round(vr - dist, 3),
                        }
                    )

    # --- 3 & 4. Foreign Track-to-Via & Via-Drill-to-Foreign-Copper via STRtree ---
    if vias:
        via_pts = [Point(float(v.x), float(v.y)) for v in vias]
        via_tree = STRtree(via_pts)
        via_cu_layers = [_via_copper_layers(v, all_cu) for v in vias]
        via_drill_r = [0.5 * max(0.0, float(getattr(v, "hole_d", 0.0))) for v in vias]
        via_outer_r = [0.5 * max(0.0, float(getattr(v, "via_d", 0.0))) for v in vias]
        max_via_r = max(via_outer_r) if via_outer_r else 0.0
        max_hole_r = max(via_drill_r) if via_drill_r else 0.0
        all_cu_set = set(all_cu)

        # Foreign tracks vs vias (both track-to-via ring AND track-to-via drill)
        for tr in tracks:
            t_net = _norm_net(getattr(tr, "net", ""))
            t_lid = int(getattr(tr, "layer_id", 1))
            half_w = 0.5 * max(0.0, float(getattr(tr, "width", 0.0)))
            s_xy = (float(tr.x1), float(tr.y1))
            e_xy = (float(tr.x2), float(tr.y2))
            line = LineString([s_xy, e_xy])
            query_r = half_w + max(max_via_r + track_via_min_mil, max_hole_r + hole_copper_min_mil) + _CLEARANCE_EPS
            for idx in via_tree.query(line, predicate="dwithin", distance=query_r):
                vi = int(idx)
                v = vias[vi]
                v_net = _norm_net(getattr(v, "net", ""))
                if not _is_foreign_net(t_net, v_net):
                    continue
                center_d = trace_distance_mil((float(v.x), float(v.y)), s_xy, e_xy)
                if t_lid in via_cu_layers[vi]:
                    ring_gap = center_d - half_w - via_outer_r[vi]
                    if ring_gap + _CLEARANCE_EPS < track_via_min_mil:
                        track_via_errors.append(
                            {
                                "track_id": str(getattr(tr, "track_id", "")),
                                "track_net": t_net,
                                "layer_id": t_lid,
                                "via_id": str(getattr(v, "via_id", "")),
                                "via_net": v_net,
                                "x": round(float(v.x), 3),
                                "y": round(float(v.y), 3),
                                "gap_mil": round(ring_gap, 3),
                                "min_mil": round(float(track_via_min_mil), 3),
                            }
                        )
                if t_lid in all_cu_set:
                    drill_gap = center_d - half_w - via_drill_r[vi]
                    if drill_gap + _CLEARANCE_EPS < hole_copper_min_mil:
                        hole_copper_errors.append(
                            {
                                "kind": "via_drill_to_track",
                                "via_id": str(getattr(v, "via_id", "")),
                                "via_net": v_net,
                                "other_id": str(getattr(tr, "track_id", "")),
                                "other_net": t_net,
                                "layer_id": t_lid,
                                "x": round(float(v.x), 3),
                                "y": round(float(v.y), 3),
                                "gap_mil": round(drill_gap, 3),
                                "min_mil": round(float(hole_copper_min_mil), 3),
                            }
                        )

        # Via drill vs foreign pads
        if pads:
            pad_geoms = [_pad_polygon(p, quad_segs=12) for _, _, p in pads]
            pad_tree = STRtree(pad_geoms)
            for vi, v in enumerate(vias):
                v_net = _norm_net(getattr(v, "net", ""))
                hr = via_drill_r[vi]
                pt = via_pts[vi]
                for pi in pad_tree.query(pt, predicate="dwithin", distance=hr + hole_copper_min_mil + 5.0):
                    des, _comp, pad = pads[int(pi)]
                    p_net = _norm_net(getattr(pad, "net", ""))
                    if not _is_foreign_net(v_net, p_net):
                        continue
                    if not (_pad_layers(pad, all_cu) & all_cu_set):
                        continue
                    d_edge = pad_edge_distance_mil((float(v.x), float(v.y)), pad)
                    drill_gap = d_edge - hr
                    if drill_gap + _CLEARANCE_EPS < hole_copper_min_mil:
                        hole_copper_errors.append(
                            {
                                "kind": "via_drill_to_pad",
                                "via_id": str(getattr(v, "via_id", "")),
                                "via_net": v_net,
                                "other_id": f"{des}.{getattr(pad, 'num', '')}",
                                "other_net": p_net,
                                "layer_id": int(getattr(pad, "layer_id", 1)),
                                "x": round(float(v.x), 3),
                                "y": round(float(v.y), 3),
                                "gap_mil": round(drill_gap, 3),
                                "min_mil": round(float(hole_copper_min_mil), 3),
                            }
                        )

        # Via drill vs foreign via outer copper ring (report each pair once using worst gap)
        pair_query_r = max_hole_r + max_via_r + hole_copper_min_mil + _CLEARANCE_EPS
        for vi, v1 in enumerate(vias):
            n1 = _norm_net(getattr(v1, "net", ""))
            for vj in via_tree.query(via_pts[vi], predicate="dwithin", distance=pair_query_r):
                j = int(vj)
                if j <= vi:
                    continue
                v2 = vias[j]
                n2 = _norm_net(getattr(v2, "net", ""))
                if not _is_foreign_net(n1, n2):
                    continue
                cd = math.hypot(float(v1.x) - float(v2.x), float(v1.y) - float(v2.y))
                g12 = cd - via_drill_r[vi] - via_outer_r[j]
                g21 = cd - via_drill_r[j] - via_outer_r[vi]
                worst = min(g12, g21)
                if worst + _CLEARANCE_EPS < hole_copper_min_mil:
                    drill_v, cu_v = (v1, v2) if g12 <= g21 else (v2, v1)
                    hole_copper_errors.append(
                        {
                            "kind": "via_drill_to_via",
                            "via_id": str(getattr(drill_v, "via_id", "")),
                            "via_net": _norm_net(getattr(drill_v, "net", "")),
                            "other_id": str(getattr(cu_v, "via_id", "")),
                            "other_net": _norm_net(getattr(cu_v, "net", "")),
                            "x": round(float(drill_v.x), 3),
                            "y": round(float(drill_v.y), 3),
                            "gap_mil": round(worst, 3),
                            "min_mil": round(float(hole_copper_min_mil), 3),
                        }
                    )

    error_count = (
        len(outline_errors) + len(prohibit_overlaps) + len(track_via_errors) + len(hole_copper_errors)
    )
    warning_count = len(outline_advisories)
    return {
        "ok": error_count == 0,
        "error_count": error_count,
        "warning_count": warning_count,
        "outline_errors": outline_errors,
        "outline_advisories": outline_advisories,
        "prohibit_overlaps": prohibit_overlaps,
        "track_via_errors": track_via_errors,
        "hole_copper_errors": hole_copper_errors,
    }


# ---------------------------------------------------------------------------
# 3. Contiguous Channel Capacity Measurement
# ---------------------------------------------------------------------------


def _project_geom_intervals(
    hit: Any,
    ax: float,
    ay: float,
    ux: float,
    uy: float,
    length: float,
) -> list[tuple[float, float]]:
    if hit is None or hit.is_empty:
        return []
    out: list[tuple[float, float]] = []

    def _collect(g: Any) -> None:
        if g.is_empty:
            return
        gt = g.geom_type
        if gt == "Point":
            t = _clamp((g.x - ax) * ux + (g.y - ay) * uy, 0.0, length)
            out.append((t, t))
        elif gt in {"LineString", "LinearRing"}:
            ts = [_clamp((float(c[0]) - ax) * ux + (float(c[1]) - ay) * uy, 0.0, length) for c in g.coords]
            if ts:
                out.append((min(ts), max(ts)))
        elif gt == "Polygon":
            ts = [_clamp((float(c[0]) - ax) * ux + (float(c[1]) - ay) * uy, 0.0, length) for c in g.exterior.coords]
            if ts:
                out.append((min(ts), max(ts)))
        elif hasattr(g, "geoms"):
            for sub in g.geoms:
                _collect(sub)

    _collect(hit)
    return out


def _open_spans_from_blocked(
    length: float,
    blocked: Sequence[tuple[float, float, str]],
) -> tuple[list[tuple[float, float, float, str | None, str | None]], float, list[str]]:
    """Subtract blocked intervals from `[0, length]`; return contiguous open spans & bottleneck labels."""
    if length <= _EPS:
        return [], 0.0, []
    valid = sorted(
        [(max(0.0, t0), min(length, t1), desc) for t0, t1, desc in blocked if t1 >= -_EPS and t0 <= length + _EPS],
        key=lambda item: (item[0], item[1]),
    )
    merged: list[tuple[float, float, list[str]]] = []
    for t0, t1, desc in valid:
        if not merged or t0 > merged[-1][1] + _EPS:
            merged.append((t0, t1, [desc]))
        else:
            prev_t0, prev_t1, prev_descs = merged[-1]
            if desc not in prev_descs:
                prev_descs.append(desc)
            merged[-1] = (prev_t0, max(prev_t1, t1), prev_descs)

    spans: list[tuple[float, float, float, str | None, str | None]] = []
    cursor = 0.0
    left_label: str | None = "cut_start"
    for t0, t1, descs in merged:
        if t0 > cursor + _EPS:
            spans.append((cursor, t0, t0 - cursor, left_label, ",".join(descs)))
        cursor = max(cursor, t1)
        left_label = ",".join(descs)
    if cursor < length - _EPS:
        spans.append((cursor, length, length - cursor, left_label, "cut_end"))

    if not spans:
        all_descs = sorted({d for _, _, ds in merged for d in ds})
        return [], 0.0, all_descs

    best = max(spans, key=lambda s: s[2])
    bottlenecks = [lbl for lbl in (best[3], best[4]) if lbl and lbl not in {"cut_start", "cut_end"}]
    if not bottlenecks and merged:
        bottlenecks = sorted({d for _, _, ds in merged for d in ds})
    return spans, best[2], list(dict.fromkeys(bottlenecks))


def _measure_single_cut(
    cut_xy: Sequence[Sequence[float]],
    layer_id: int,
    own_nets: set[str],
    outline_poly: Polygon | None,
    cutout_entries: Sequence[tuple[str, Polygon]],
    pad_entries: Sequence[tuple[str, set[int], Polygon]],
    reg_entries: Sequence[tuple[str, int, Polygon]],
    reserve_entries: Sequence[tuple[str, Polygon]],
    track_entries: Sequence[tuple[str, str, int, Polygon]],
    via_entries: Sequence[tuple[str, str, set[int], Polygon]],
) -> dict[str, Any]:
    (x0, y0), (x1, y1) = (float(cut_xy[0][0]), float(cut_xy[0][1])), (float(cut_xy[1][0]), float(cut_xy[1][1]))
    dx, dy = x1 - x0, y1 - y0
    length = math.hypot(dx, dy)
    if length <= _EPS:
        return {
            "cut": [[round(x0, 3), round(y0, 3)], [round(x1, 3), round(y1, 3)]],
            "length_mil": 0.0,
            "layout_mil": 0.0,
            "free_mil": 0.0,
            "layout_spans_mil": [],
            "free_spans_mil": [],
            "layout_obstacles": [],
            "free_obstacles": [],
        }
    ux, uy = dx / length, dy / length
    cut_line = LineString([(x0, y0), (x1, y1)])

    layout_blocked: list[tuple[float, float, str]] = []
    if outline_poly is not None:
        outside = cut_line.difference(outline_poly)
        for t0, t1 in _project_geom_intervals(outside, x0, y0, ux, uy, length):
            layout_blocked.append((t0, t1, "board_outline"))

    for desc, cpoly in cutout_entries:
        if cut_line.intersects(cpoly):
            for t0, t1 in _project_geom_intervals(cut_line.intersection(cpoly), x0, y0, ux, uy, length):
                layout_blocked.append((t0, t1, desc))

    for desc, p_layers, ppoly in pad_entries:
        if layer_id not in p_layers:
            continue
        if cut_line.intersects(ppoly):
            for t0, t1 in _project_geom_intervals(cut_line.intersection(ppoly), x0, y0, ux, uy, length):
                layout_blocked.append((t0, t1, desc))

    for desc, r_lid, rpoly in reg_entries:
        if r_lid != 12 and r_lid != layer_id:
            continue
        if cut_line.intersects(rpoly):
            for t0, t1 in _project_geom_intervals(cut_line.intersection(rpoly), x0, y0, ux, uy, length):
                layout_blocked.append((t0, t1, desc))

    for desc, res_poly in reserve_entries:
        if cut_line.intersects(res_poly):
            for t0, t1 in _project_geom_intervals(cut_line.intersection(res_poly), x0, y0, ux, uy, length):
                layout_blocked.append((t0, t1, desc))

    free_blocked = list(layout_blocked)
    for desc, t_net, t_lid, tpoly in track_entries:
        if t_lid != layer_id or (own_nets and t_net in own_nets):
            continue
        if cut_line.intersects(tpoly):
            for t0, t1 in _project_geom_intervals(cut_line.intersection(tpoly), x0, y0, ux, uy, length):
                free_blocked.append((t0, t1, desc))

    for desc, v_net, v_layers, vpoly in via_entries:
        if layer_id not in v_layers or (own_nets and v_net in own_nets):
            continue
        if cut_line.intersects(vpoly):
            for t0, t1 in _project_geom_intervals(cut_line.intersection(vpoly), x0, y0, ux, uy, length):
                free_blocked.append((t0, t1, desc))

    l_spans, l_max, l_obs = _open_spans_from_blocked(length, layout_blocked)
    f_spans, f_max, f_obs = _open_spans_from_blocked(length, free_blocked)
    return {
        "cut": [[round(x0, 3), round(y0, 3)], [round(x1, 3), round(y1, 3)]],
        "length_mil": round(length, 3),
        "layout_mil": round(l_max, 3),
        "free_mil": round(f_max, 3),
        "layout_spans_mil": [round(s[2], 3) for s in sorted(l_spans, key=lambda x: x[2], reverse=True)],
        "free_spans_mil": [round(s[2], 3) for s in sorted(f_spans, key=lambda x: x[2], reverse=True)],
        "layout_obstacles": l_obs,
        "free_obstacles": f_obs,
    }


def _collect_channel_obstacles(
    pcb: Any,
    extra_tracks: Sequence[Any] = (),
    extra_vias: Sequence[Any] = (),
    ignore_track_ids: Collection[str] = (),
    ignore_via_ids: Collection[str] = (),
) -> tuple[
    list[int],
    Polygon | None,
    list[tuple[str, Polygon]],
    list[tuple[str, set[int], Polygon]],
    list[tuple[str, int, Polygon]],
    list[tuple[str, str, int, Polygon]],
    list[tuple[str, str, set[int], Polygon]],
]:
    ign_t = set(ignore_track_ids)
    ign_v = set(ignore_via_ids)
    all_cu = _all_copper_layers(pcb)
    outline_poly = _outline_polygon(pcb)

    cutout_entries: list[tuple[str, Polygon]] = []
    for idx, cpoly in enumerate(getattr(pcb, "cutout_polygons", None) or ()):
        coerced = _coerce_polygon(cpoly)
        if coerced is not None:
            cutout_entries.append((f"cutout:{idx}", coerced))

    pad_entries: list[tuple[str, set[int], Polygon]] = []
    for des, _comp, pad in _iter_pads(pcb):
        pnum = str(getattr(pad, "num", ""))
        pnet = _norm_net(getattr(pad, "net", ""))
        label = f"pad:{des}.{pnum}" + (f"({pnet})" if pnet else "")
        pad_entries.append((label, _pad_layers(pad, all_cu), _pad_polygon(pad, quad_segs=12)))

    reg_entries: list[tuple[str, int, Polygon]] = []
    for reg in getattr(pcb, "regions", None) or ():
        ptypes = {str(p).strip().upper() for p in (getattr(reg, "prohibit_types", None) or ())}
        if not (ptypes & {"TRACK", "COPPER", "ALL"}):
            continue
        rpoly = _region_polygon(reg)
        if rpoly is not None:
            rid = str(getattr(reg, "name", None) or getattr(reg, "region_id", "region"))
            reg_entries.append((f"prohibit:{rid}", int(getattr(reg, "layer_id", 12)), rpoly))

    track_entries: list[tuple[str, str, int, Polygon]] = []
    for tr in (*list(getattr(pcb, "tracks", None) or ()), *extra_tracks):
        tid = str(getattr(tr, "track_id", ""))
        if tid in ign_t:
            continue
        t_net = _norm_net(getattr(tr, "net", ""))
        t_lid = int(getattr(tr, "layer_id", 1))
        tw = max(0.0, float(getattr(tr, "width", 0.0)))
        line = LineString([(float(tr.x1), float(tr.y1)), (float(tr.x2), float(tr.y2))])
        tpoly = line.buffer(0.5 * tw, quad_segs=8) if tw > 0.0 else line.buffer(0.01, quad_segs=4)
        track_entries.append((f"track:{t_net or tid}", t_net, t_lid, tpoly))

    via_entries: list[tuple[str, str, set[int], Polygon]] = []
    for v in (*_all_vias(pcb), *extra_vias):
        vid = str(getattr(v, "via_id", ""))
        if vid in ign_v:
            continue
        v_net = _norm_net(getattr(v, "net", ""))
        vr = 0.5 * max(0.0, float(getattr(v, "via_d", 0.0)))
        vpoly = Point(float(v.x), float(v.y)).buffer(max(vr, 0.01), quad_segs=12)
        via_entries.append((f"via:{v_net or vid}", v_net, _via_copper_layers(v, all_cu), vpoly))

    return all_cu, outline_poly, cutout_entries, pad_entries, reg_entries, track_entries, via_entries


def measure_channel_capacity(pcb: Any, channels: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Measure contiguous open routing width along each channel cut line (never sums fragments).

    Each channel dict defines `name`, `layer_id`, `nets`, `cuts`, `widths_mil`, `gaps_mil`,
    `edge_mil`, optional `reserve` polygons, and `required`.
    """
    (
        _all_cu,
        outline_poly,
        cutout_entries,
        pad_entries,
        reg_entries,
        track_entries,
        via_entries,
    ) = _collect_channel_obstacles(pcb)

    results: list[dict[str, Any]] = []
    blocked_required = 0
    for ch in channels:
        name = str(ch.get("name") or "channel")
        layer_id = int(ch.get("layer_id", 1))
        own_nets = {_norm_net(n) for n in (ch.get("nets") or ()) if _norm_net(n)}
        widths = [float(w) for w in (ch.get("widths_mil") or ())]
        gaps = [float(g) for g in (ch.get("gaps_mil") or ())]
        edge_mil = float(ch.get("edge_mil", 0.0))
        required_mil = sum(widths) + sum(gaps) + 2.0 * edge_mil
        is_required = bool(ch.get("required", True))
        cuts = list(ch.get("cuts") or ())

        reserve_entries: list[tuple[str, Polygon]] = []
        for idx, r_obj in enumerate(ch.get("reserve") or ()):
            rpoly = _coerce_polygon(r_obj)
            if rpoly is not None:
                rname = r_obj.get("name", f"reserve:{idx}") if isinstance(r_obj, Mapping) else f"reserve:{idx}"
                reserve_entries.append((str(rname), rpoly))

        cut_reports = [
            _measure_single_cut(
                cut_xy,
                layer_id,
                own_nets,
                outline_poly,
                cutout_entries,
                pad_entries,
                reg_entries,
                reserve_entries,
                track_entries,
                via_entries,
            )
            for cut_xy in cuts
        ]

        if cut_reports:
            worst_layout_idx = min(range(len(cut_reports)), key=lambda i: cut_reports[i]["layout_mil"])
            worst_free_idx = min(range(len(cut_reports)), key=lambda i: cut_reports[i]["free_mil"])
            layout_mil = float(cut_reports[worst_layout_idx]["layout_mil"])
            free_mil = float(cut_reports[worst_free_idx]["free_mil"])
            bottleneck = {
                "cut_index": worst_free_idx,
                "cut": cut_reports[worst_free_idx]["cut"],
                "layout_obstacles": cut_reports[worst_layout_idx]["layout_obstacles"],
                "free_obstacles": cut_reports[worst_free_idx]["free_obstacles"],
                "layout_spans_mil": cut_reports[worst_layout_idx]["layout_spans_mil"],
                "free_spans_mil": cut_reports[worst_free_idx]["free_spans_mil"],
            }
        else:
            layout_mil = 0.0
            free_mil = 0.0
            bottleneck = None

        layout_ok = layout_mil + _CLEARANCE_EPS >= required_mil
        free_ok = free_mil + _CLEARANCE_EPS >= required_mil
        blocked = not free_ok
        if blocked and is_required:
            blocked_required += 1

        results.append(
            {
                "name": name,
                "layer_id": layer_id,
                "nets": sorted(own_nets),
                "required": is_required,
                "required_mil": round(required_mil, 3),
                "layout_mil": round(layout_mil, 3),
                "free_mil": round(free_mil, 3),
                "layout_ok": layout_ok,
                "free_ok": free_ok,
                "blocked": blocked,
                "bottleneck": bottleneck,
                "cuts": cut_reports,
            }
        )

    return {
        "ok": blocked_required == 0,
        "blocked_required": blocked_required,
        "results": results,
    }


# ---------------------------------------------------------------------------
# 4. Deterministic Near-Pad Fanout Proposal & Audit Gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FanoutConfig:
    ring_gap_mil: float = 6.0
    drill_gap_mil: float = 8.0
    hole_to_hole_mil: float = 10.0
    edge_mil: float = 11.8
    step_mil: float = 2.0
    search_mil: float = 80.0
    track_gap_mil: float = 6.0
    closer_delta_mil: float = 2.0
    default_diam_mil: float = 16.0
    default_drill_mil: float = 8.0
    default_width_mil: float = 6.0
    keepouts: tuple[tuple[str, int, Polygon], ...] = ()


def _parse_fanout_cfg(cfg: Any) -> _FanoutConfig:
    def _get(keys: tuple[str, ...], default: float) -> float:
        if cfg is None:
            return default
        if isinstance(cfg, Mapping):
            for k in keys:
                if k in cfg and cfg[k] is not None:
                    return float(cfg[k])
        else:
            for k in keys:
                val = getattr(cfg, k, None)
                if val is not None:
                    return float(val)
        return default

    ring_gap = _get(("ring_gap_mil", "pad_gap_mil", "gap_mil"), 6.0)
    drill_gap = _get(("drill_gap_mil", "hole_copper_mil", "hole_copper_min_mil"), 8.0)
    hole_gap = _get(("hole_to_hole_mil", "drill_to_drill_mil", "via_hole_gap_mil"), 10.0)
    edge_mil = _get(("edge_mil", "outline_min_mil"), 11.8)
    step_mil = max(0.5, _get(("step_mil",), 2.0))
    search_mil = max(step_mil, _get(("search_mil", "max_dist_mil", "max_search_mil"), 80.0))
    track_gap = _get(("track_gap_mil", "foreign_gap_mil"), ring_gap)
    closer_delta = max(0.05, _get(("closer_delta_mil",), 2.0))
    def_diam = _get(("default_diam_mil", "diam_mil", "via_d"), 16.0)
    def_drill = _get(("default_drill_mil", "drill_mil", "hole_d"), 8.0)
    def_width = _get(("default_width_mil", "width_mil"), 6.0)

    raw_keepouts = (
        cfg.get("keepouts")
        if isinstance(cfg, Mapping)
        else getattr(cfg, "keepouts", None)
    ) or ()
    parsed_ko: list[tuple[str, int, Polygon]] = []
    for idx, ko in enumerate(raw_keepouts):
        poly = _coerce_polygon(ko)
        if poly is None:
            continue
        lid = int(ko.get("layer_id", 12)) if isinstance(ko, Mapping) else int(getattr(ko, "layer_id", 12))
        name = str(ko.get("name", f"keepout:{idx}")) if isinstance(ko, Mapping) else f"keepout:{idx}"
        parsed_ko.append((name, lid, poly))

    return _FanoutConfig(
        ring_gap_mil=ring_gap,
        drill_gap_mil=drill_gap,
        hole_to_hole_mil=hole_gap,
        edge_mil=edge_mil,
        step_mil=step_mil,
        search_mil=search_mil,
        track_gap_mil=track_gap,
        closer_delta_mil=closer_delta,
        default_diam_mil=def_diam,
        default_drill_mil=def_drill,
        default_width_mil=def_width,
        keepouts=tuple(parsed_ko),
    )


def _resolve_pin_ref(pcb: Any, pin_ref: str) -> tuple[str, Any, Any]:
    s = str(pin_ref or "").strip()
    if "." not in s:
        raise ValueError(f"pin_ref must be 'REF.PIN', got {pin_ref!r}")
    ref, num = s.split(".", 1)
    comps = getattr(pcb, "components", None) or {}
    comp = comps.get(ref)
    if comp is None:
        raise ValueError(f"Unknown component {ref!r} in PCB")
    for pad in getattr(comp, "pads", None) or ():
        if str(getattr(pad, "num", "")) == num:
            return ref, comp, pad
    raise ValueError(f"Unknown pin {num!r} on component {ref!r}")


def _pad_ray_exit_dist(pad: Any, ux: float, uy: float) -> float:
    px, py = float(pad.x), float(pad.y)
    w, h, _ang, shape = _pad_local_dims_angle(pad)
    if getattr(pad, "polygon", None) is None and (
        shape in {"CIRCLE", "ROUND"} or (shape == "ELLIPSE" and abs(w - h) <= 1e-6)
    ):
        return 0.5 * max(w, h)
    pgeom = _pad_polygon(pad, quad_segs=16)
    reach = max(w, h, 10.0) * 4.0 + 10.0
    ray = LineString([(px, py), (px + ux * reach, py + uy * reach)])
    hit = ray.intersection(pgeom.exterior)
    if hit.is_empty:
        return 0.5 * max(w, h)
    dists: list[float] = []

    def _collect(g: Any) -> None:
        if g.geom_type == "Point":
            dists.append(math.hypot(g.x - px, g.y - py))
        elif hasattr(g, "coords"):
            for c in g.coords:
                dists.append(math.hypot(float(c[0]) - px, float(c[1]) - py))
        elif hasattr(g, "geoms"):
            for sub in g.geoms:
                _collect(sub)

    _collect(hit)
    return max(dists) if dists else 0.5 * max(w, h)


@dataclass
class _StubTrack:
    track_id: str
    net: str
    layer_id: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float


@dataclass
class _StubVia:
    via_id: str
    net: str
    x: float
    y: float
    hole_d: float
    via_d: float


def _check_channel_preservation(
    pcb: Any,
    required_channels: Sequence[Mapping[str, Any]] | None,
    baseline_ok: Mapping[str, bool],
    cand_via: _StubVia,
    cand_tracks: Sequence[_StubTrack],
    extra_ignore_track_ids: set[str],
    extra_ignore_via_ids: set[str],
) -> bool:
    if not required_channels:
        return True
    active_names = [n for n, is_ok in baseline_ok.items() if is_ok]
    if not active_names:
        return True

    # Only re-evaluate channels whose cuts lie near the candidate via/stub.
    min_x = min([cand_via.x - 0.5 * cand_via.via_d] + [min(t.x1, t.x2) - 0.5 * t.width for t in cand_tracks])
    min_y = min([cand_via.y - 0.5 * cand_via.via_d] + [min(t.y1, t.y2) - 0.5 * t.width for t in cand_tracks])
    max_x = max([cand_via.x + 0.5 * cand_via.via_d] + [max(t.x1, t.x2) + 0.5 * t.width for t in cand_tracks])
    max_y = max([cand_via.y + 0.5 * cand_via.via_d] + [max(t.y1, t.y2) + 0.5 * t.width for t in cand_tracks])
    cand_box = box(min_x - 1.0, min_y - 1.0, max_x + 1.0, max_y + 1.0)

    to_check: list[Mapping[str, Any]] = []
    for ch in required_channels:
        cname = str(ch.get("name") or "channel")
        if not ch.get("required", True) or not baseline_ok.get(cname, False):
            continue
        if any(cand_box.intersects(LineString([tuple(c[0]), tuple(c[1])])) for c in (ch.get("cuts") or ())):
            to_check.append(ch)
    if not to_check:
        return True

    (
        _all_cu,
        outline_poly,
        cutout_entries,
        pad_entries,
        reg_entries,
        base_tracks,
        base_vias,
    ) = _collect_channel_obstacles(
        pcb,
        extra_tracks=cand_tracks,
        extra_vias=(cand_via,),
        ignore_track_ids=extra_ignore_track_ids,
        ignore_via_ids=extra_ignore_via_ids,
    )

    for ch in to_check:
        layer_id = int(ch.get("layer_id", 1))
        own_nets = {_norm_net(n) for n in (ch.get("nets") or ()) if _norm_net(n)}
        req_mil = (
            sum(float(w) for w in (ch.get("widths_mil") or ()))
            + sum(float(g) for g in (ch.get("gaps_mil") or ()))
            + 2.0 * float(ch.get("edge_mil", 0.0))
        )
        reserve_entries = [
            (f"reserve:{i}", rp)
            for i, ro in enumerate(ch.get("reserve") or ())
            if (rp := _coerce_polygon(ro)) is not None
        ]
        for cut_xy in ch.get("cuts") or ():
            rep = _measure_single_cut(
                cut_xy,
                layer_id,
                own_nets,
                outline_poly,
                cutout_entries,
                pad_entries,
                reg_entries,
                reserve_entries,
                base_tracks,
                base_vias,
            )
            if rep["free_mil"] + _CLEARANCE_EPS < req_mil:
                return False
    return True


def _propose_near_fanout_impl(
    pcb: Any,
    pin_ref: str,
    width_mil: float,
    drill_mil: float,
    diam_mil: float,
    cfg: Any,
    *,
    required_channels: Sequence[Mapping[str, Any]] | None = None,
    bends: bool = True,
    ignore_via_ids: set[str] | None = None,
    ignore_track_ids: set[str] | None = None,
) -> dict[str, Any]:
    fcfg = _parse_fanout_cfg(cfg)
    ref, _comp, pad = _resolve_pin_ref(pcb, pin_ref)
    pad_x, pad_y = float(pad.x), float(pad.y)
    pad_net = _norm_net(getattr(pad, "net", ""))
    pad_layer = int(getattr(pad, "layer_id", 1))
    all_cu = _all_copper_layers(pcb)
    pth_layers = set(all_cu)
    outline_poly = _outline_polygon(pcb)

    ign_vias = set(ignore_via_ids or ())
    ign_tracks = set(ignore_track_ids or ())

    vr = 0.5 * float(diam_mil)
    hr = 0.5 * float(drill_mil)
    hw = 0.5 * float(width_mil)
    min_pad_gap = max(vr + fcfg.ring_gap_mil, hr + fcfg.drill_gap_mil)

    # Pre-index obstacles for fast PTH collision checks.
    foreign_pads: list[tuple[Any, Polygon]] = []
    for p_des, _p_comp, p in _iter_pads(pcb):
        if p is pad or (p_des == ref and str(getattr(p, "num", "")) == str(getattr(pad, "num", ""))):
            continue
        if not (_pad_layers(p, all_cu) & pth_layers):
            continue
        if _is_foreign_net(pad_net, getattr(p, "net", "")):
            foreign_pads.append((p, _pad_polygon(p, quad_segs=12)))
    fpad_tree = STRtree([gp for _, gp in foreign_pads]) if foreign_pads else None

    foreign_tracks: list[tuple[Any, LineString]] = []
    for tr in getattr(pcb, "tracks", None) or ():
        tid = str(getattr(tr, "track_id", ""))
        if tid in ign_tracks:
            continue
        t_lid = int(getattr(tr, "layer_id", 1))
        if t_lid not in pth_layers:
            continue
        if _is_foreign_net(pad_net, getattr(tr, "net", "")):
            foreign_tracks.append((tr, LineString([(float(tr.x1), float(tr.y1)), (float(tr.x2), float(tr.y2))])))
    ftrack_tree = STRtree([gt for _, gt in foreign_tracks]) if foreign_tracks else None
    max_ftrack_hw = max((0.5 * float(getattr(tr, "width", 0.0)) for tr, _ in foreign_tracks), default=0.0)

    existing_vias: list[tuple[Any, Point, bool]] = []
    for v in _all_vias(pcb):
        vid = str(getattr(v, "via_id", ""))
        if vid in ign_vias:
            continue
        is_foreign = _is_foreign_net(pad_net, getattr(v, "net", ""))
        existing_vias.append((v, Point(float(v.x), float(v.y)), is_foreign))
    via_tree = STRtree([gv for _, gv, _ in existing_vias]) if existing_vias else None
    max_other_via_r = max((0.5 * float(getattr(v, "via_d", 0.0)) for v, _, _ in existing_vias), default=0.0)
    max_other_hole_r = max((0.5 * float(getattr(v, "hole_d", 0.0)) for v, _, _ in existing_vias), default=0.0)

    ko_entries: list[tuple[str, int, Polygon, set[str]]] = []
    for name, lid, poly in fcfg.keepouts:
        ko_entries.append((name, lid, poly, {"ALL"}))
    for reg in getattr(pcb, "regions", None) or ():
        ptypes = {str(x).strip().upper() for x in (getattr(reg, "prohibit_types", None) or ())}
        if not (ptypes & {"VIA", "TRACK", "COPPER", "ALL"}):
            continue
        rpoly = _region_polygon(reg)
        if rpoly is not None:
            ko_entries.append(
                (str(getattr(reg, "name", None) or getattr(reg, "region_id", "")), int(getattr(reg, "layer_id", 12)), rpoly, ptypes)
            )
    ko_tree = STRtree([e[2] for e in ko_entries]) if ko_entries else None

    baseline_ch_ok: dict[str, bool] = {}
    if required_channels:
        base_rep = measure_channel_capacity(pcb, required_channels)
        for item in base_rep["results"]:
            if item["required"]:
                baseline_ch_ok[item["name"]] = bool(item["free_ok"])

    # Build deterministic candidates along 8 cardinal/diagonal rays (+ short 45° elbow when bends=True).
    angles_deg = (0.0, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 315.0)
    candidates: list[tuple[float, int, int, float, float, float, list[tuple[float, float]]]] = []
    for dir_idx, ang in enumerate(angles_deg):
        rad = math.radians(ang)
        ux, uy = math.cos(rad), math.sin(rad)
        t_exit = _pad_ray_exit_dist(pad, ux, uy)
        d = min_pad_gap
        while d <= fcfg.search_mil + _CLEARANCE_EPS:
            vx = pad_x + ux * (t_exit + d)
            vy = pad_y + uy * (t_exit + d)
            cdist = math.hypot(vx - pad_x, vy - pad_y)
            candidates.append((cdist, 0, dir_idx, ang, vx, vy, [(pad_x, pad_y), (vx, vy)]))
            d += fcfg.step_mil

        if bends:
            # Short 45° elbow departing along `ang` by leg `s`, then turning ±45° by leg `b`.
            s_vals: list[float] = []
            s_cur = max(fcfg.step_mil, t_exit + 0.5 * fcfg.ring_gap_mil)
            while s_cur <= min(t_exit + 0.6 * fcfg.search_mil, t_exit + 28.0) + _CLEARANCE_EPS:
                s_vals.append(s_cur)
                s_cur += max(fcfg.step_mil * 2.0, 4.0)
            for s_len in s_vals:
                ex = pad_x + ux * s_len
                ey = pad_y + uy * s_len
                for turn in (-45.0, 45.0):
                    b_rad = math.radians(ang + turn)
                    bx_u, by_u = math.cos(b_rad), math.sin(b_rad)
                    b_len = max(fcfg.step_mil, 4.0)
                    while b_len <= fcfg.search_mil + _CLEARANCE_EPS:
                        vx = ex + bx_u * b_len
                        vy = ey + by_u * b_len
                        cdist = math.hypot(vx - pad_x, vy - pad_y)
                        if cdist > t_exit + fcfg.search_mil + _CLEARANCE_EPS:
                            break
                        candidates.append((cdist, 1, dir_idx, ang, vx, vy, [(pad_x, pad_y), (ex, ey), (vx, vy)]))
                        b_len += fcfg.step_mil

    candidates.sort(key=lambda item: (round(item[0], 4), item[1], item[2], round(item[4], 3), round(item[5], 3)))

    rejected: dict[str, int] = {
        "source_pad": 0,
        "outline": 0,
        "keepout": 0,
        "pad_foreign": 0,
        "track_foreign": 0,
        "via_foreign": 0,
        "hole_to_hole": 0,
        "stub_collision": 0,
        "channel_blocked": 0,
    }

    def _reject(reason: str) -> None:
        rejected[reason] = rejected.get(reason, 0) + 1

    # Helper checks a stub segment on `pad_layer`.
    def _stub_legal(path_pts: Sequence[tuple[float, float]]) -> bool:
        for a, b in zip(path_pts, path_pts[1:], strict=False):
            if math.hypot(b[0] - a[0], b[1] - a[1]) <= _EPS:
                continue
            seg = LineString([a, b])
            if outline_poly is not None:
                if _track_to_outline_clearance(a[0], a[1], b[0], b[1], width_mil, outline_poly) + _CLEARANCE_EPS < fcfg.edge_mil:
                    return False
            if ko_tree is not None:
                for ki in ko_tree.query(seg, predicate="dwithin", distance=hw + _CLEARANCE_EPS):
                    _kn, klid, kpoly, ktypes = ko_entries[int(ki)]
                    if (ktypes & {"TRACK", "COPPER", "ALL"}) and (klid == 12 or klid == pad_layer):
                        if float(kpoly.distance(seg)) + _CLEARANCE_EPS < hw:
                            return False
            if fpad_tree is not None:
                for pi in fpad_tree.query(seg, predicate="dwithin", distance=hw + fcfg.track_gap_mil + 2.0):
                    fp_obj, fp_poly = foreign_pads[int(pi)]
                    if pad_layer not in _pad_layers(fp_obj, all_cu):
                        continue
                    if float(fp_poly.distance(seg)) - hw + _CLEARANCE_EPS < fcfg.track_gap_mil:
                        return False
            if ftrack_tree is not None:
                for ti in ftrack_tree.query(seg, predicate="dwithin", distance=hw + max_ftrack_hw + fcfg.track_gap_mil + 1.0):
                    ft_obj, ft_line = foreign_tracks[int(ti)]
                    if int(getattr(ft_obj, "layer_id", 1)) != pad_layer:
                        continue
                    ft_hw = 0.5 * float(getattr(ft_obj, "width", 0.0))
                    if float(ft_line.distance(seg)) - hw - ft_hw + _CLEARANCE_EPS < fcfg.track_gap_mil:
                        return False
            if via_tree is not None:
                for vi in via_tree.query(seg, predicate="dwithin", distance=hw + max_other_via_r + fcfg.track_gap_mil + _CLEARANCE_EPS):
                    v_obj, _v_pt, is_f = existing_vias[int(vi)]
                    if not is_f:
                        continue
                    if pad_layer not in _via_copper_layers(v_obj, all_cu):
                        continue
                    cd = trace_distance_mil((float(v_obj.x), float(v_obj.y)), a, b)
                    if cd - hw - 0.5 * float(getattr(v_obj, "via_d", 0.0)) + _CLEARANCE_EPS < fcfg.track_gap_mil:
                        return False
        return True

    for cdist, is_bent, _dir_idx, ang_deg, vx, vy, path_pts in candidates:
        # 1. Source pad non-VIPPO spacing
        src_edge_d = pad_edge_distance_mil((vx, vy), pad)
        if src_edge_d + _CLEARANCE_EPS < min_pad_gap:
            _reject("source_pad")
            continue

        # 2. Board outline margin
        if outline_poly is not None:
            out_gap = _circle_to_outline_clearance(vx, vy, vr, outline_poly)
            if out_gap + _CLEARANCE_EPS < fcfg.edge_mil:
                _reject("outline")
                continue

        vpt = Point(vx, vy)
        # 3. Explicit keepouts & PROHIBIT regions
        ko_hit = False
        if ko_tree is not None:
            for ki in ko_tree.query(vpt, predicate="dwithin", distance=vr + _CLEARANCE_EPS):
                _kn, klid, kpoly, ktypes = ko_entries[int(ki)]
                if (ktypes & {"VIA", "COPPER", "ALL"}) and (klid == 12 or klid in pth_layers):
                    if float(kpoly.distance(vpt)) + _CLEARANCE_EPS < vr:
                        ko_hit = True
                        break
        if ko_hit:
            _reject("keepout")
            continue

        min_clr = src_edge_d - vr
        # 4. Foreign pads on ALL PTH layers (top, bottom, inner!)
        pad_hit = False
        if fpad_tree is not None:
            q_r = max(vr + fcfg.ring_gap_mil, hr + fcfg.drill_gap_mil) + 2.0
            for pi in fpad_tree.query(vpt, predicate="dwithin", distance=q_r):
                fp_obj, _fp_poly = foreign_pads[int(pi)]
                d_edge = pad_edge_distance_mil((vx, vy), fp_obj)
                if (d_edge - vr + _CLEARANCE_EPS < fcfg.ring_gap_mil) or (
                    d_edge - hr + _CLEARANCE_EPS < fcfg.drill_gap_mil
                ):
                    pad_hit = True
                    break
                min_clr = min(min_clr, d_edge - vr)
        if pad_hit:
            _reject("pad_foreign")
            continue

        # 5. Foreign tracks on ALL PTH layers
        trk_hit = False
        if ftrack_tree is not None:
            q_r = max(vr + fcfg.ring_gap_mil, hr + fcfg.drill_gap_mil) + max_ftrack_hw + 1.0
            for ti in ftrack_tree.query(vpt, predicate="dwithin", distance=q_r):
                ft_obj, _ft_line = foreign_tracks[int(ti)]
                ft_hw = 0.5 * float(getattr(ft_obj, "width", 0.0))
                cd = trace_distance_mil((vx, vy), (float(ft_obj.x1), float(ft_obj.y1)), (float(ft_obj.x2), float(ft_obj.y2)))
                if (cd - ft_hw - vr + _CLEARANCE_EPS < fcfg.ring_gap_mil) or (
                    cd - ft_hw - hr + _CLEARANCE_EPS < fcfg.drill_gap_mil
                ):
                    trk_hit = True
                    break
                min_clr = min(min_clr, cd - ft_hw - vr)
        if trk_hit:
            _reject("track_foreign")
            continue

        # 6. Existing vias (foreign copper & universal hole-to-hole clearance)
        via_hit = False
        h2h_hit = False
        if via_tree is not None:
            q_r = max(
                vr + max_other_via_r + fcfg.ring_gap_mil,
                hr + max_other_via_r + fcfg.drill_gap_mil,
                hr + max_other_hole_r + fcfg.hole_to_hole_mil,
            ) + _CLEARANCE_EPS
            for vi in via_tree.query(vpt, predicate="dwithin", distance=q_r):
                v_obj, _v_pt, is_f = existing_vias[int(vi)]
                cd = math.hypot(vx - float(v_obj.x), vy - float(v_obj.y))
                other_hr = 0.5 * float(getattr(v_obj, "hole_d", 0.0))
                other_vr = 0.5 * float(getattr(v_obj, "via_d", 0.0))
                if cd - hr - other_hr + _CLEARANCE_EPS < fcfg.hole_to_hole_mil:
                    h2h_hit = True
                    break
                if is_f and (
                    (cd - vr - other_vr + _CLEARANCE_EPS < fcfg.ring_gap_mil)
                    or (cd - hr - other_vr + _CLEARANCE_EPS < fcfg.drill_gap_mil)
                ):
                    via_hit = True
                    break
                if is_f:
                    min_clr = min(min_clr, cd - vr - other_vr)
        if h2h_hit:
            _reject("hole_to_hole")
            continue
        if via_hit:
            _reject("via_foreign")
            continue

        # 7. Stub track clearance on pad layer
        if not _stub_legal(path_pts):
            _reject("stub_collision")
            continue

        # 8. Required channel preservation
        cand_via = _StubVia(via_id="__cand__", net=pad_net, x=vx, y=vy, hole_d=float(drill_mil), via_d=float(diam_mil))
        cand_tracks = [
            _StubTrack(
                track_id=f"__cand_t{i}__",
                net=pad_net,
                layer_id=pad_layer,
                x1=a[0],
                y1=a[1],
                x2=b[0],
                y2=b[1],
                width=float(width_mil),
            )
            for i, (a, b) in enumerate(zip(path_pts, path_pts[1:], strict=False))
            if math.hypot(b[0] - a[0], b[1] - a[1]) > _EPS
        ]
        if not _check_channel_preservation(
            pcb, required_channels, baseline_ch_ok, cand_via, cand_tracks, ign_tracks, ign_vias
        ):
            _reject("channel_blocked")
            continue

        # Found strictly closest legal near-pad escape via.
        rx, ry = round(vx, 3), round(vy, 3)
        rounded_path = [[round(px, 3), round(py, 3)] for px, py in path_pts]
        track_dicts = [
            {
                "net": pad_net,
                "layerId": pad_layer,
                "x1": round(a[0], 3),
                "y1": round(a[1], 3),
                "x2": round(b[0], 3),
                "y2": round(b[1], 3),
                "width": round(float(width_mil), 3),
            }
            for a, b in zip(path_pts, path_pts[1:], strict=False)
            if math.hypot(b[0] - a[0], b[1] - a[1]) > _EPS
        ]
        via_dict = {
            "net": pad_net,
            "x": rx,
            "y": ry,
            "viaDiameter": round(float(diam_mil), 3),
            "holeDiameter": round(float(drill_mil), 3),
        }
        return {
            "ok": True,
            "found": True,
            "pin_ref": pin_ref,
            "net": pad_net,
            "layer_id": pad_layer,
            "pad_xy_mil": [round(pad_x, 3), round(pad_y, 3)],
            "proposed_via": {
                "x": rx,
                "y": ry,
                "via_d": round(float(diam_mil), 3),
                "hole_d": round(float(drill_mil), 3),
                "net": pad_net,
                "distance_mil": round(cdist, 3),
                "pad_edge_gap_mil": round(src_edge_d - vr, 3),
                "min_clearance_mil": round(min_clr, 3),
                "direction_deg": round(ang_deg, 1),
                "bent": bool(is_bent),
                "path_mil": rounded_path,
                "width_mil": round(float(width_mil), 3),
            },
            "tracks": track_dicts,
            "vias": [via_dict],
            "rejected_counts": rejected,
            "reason": None,
        }

    top_reason = max(rejected.items(), key=lambda kv: kv[1])[0] if any(rejected.values()) else "no_candidates"
    return {
        "ok": False,
        "found": False,
        "pin_ref": pin_ref,
        "net": pad_net,
        "layer_id": pad_layer,
        "pad_xy_mil": [round(pad_x, 3), round(pad_y, 3)],
        "proposed_via": None,
        "tracks": [],
        "vias": [],
        "rejected_counts": rejected,
        "reason": f"no_legal_fanout_site:{top_reason}",
    }


def propose_near_fanout(
    pcb: Any,
    pin_ref: str,
    width_mil: float,
    drill_mil: float,
    diam_mil: float,
    cfg: Any,
    required_channels: Sequence[Mapping[str, Any]] | None = None,
    bends: bool = True,
) -> dict[str, Any]:
    """Deterministically propose the closest legal near-pad escape via and stub track.

    Steps outward from `max(diam/2 + ring_gap, drill/2 + drill_gap)` along 8 cardinal/diagonal
    directions (plus short 45° elbows when `bends=True`), validating every candidate against
    board outline margin, explicit keepouts, `PROHIBIT` regions, foreign copper/pads/vias across
    all PTH layers, hole-to-hole clearance, and `required_channels` net-width preservation.
    """
    return _propose_near_fanout_impl(
        pcb,
        pin_ref,
        width_mil,
        drill_mil,
        diam_mil,
        cfg,
        required_channels=required_channels,
        bends=bends,
    )


def audit_fanout_gate(
    pcb: Any,
    cfg: Any,
    required_channels: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Audit existing multi-layer transition vias for `edge_violation`, `pad_contact`, and `closer_sample`."""
    fcfg = _parse_fanout_cfg(cfg)
    outline_poly = _outline_polygon(pcb)
    tracks = list(getattr(pcb, "tracks", None) or ())
    vias = list(getattr(pcb, "vias", None) or ())
    pads = _iter_pads(pcb)
    all_cu = _all_copper_layers(pcb)

    pads_by_net: dict[str, list[tuple[str, Any, Any]]] = {}
    for entry in pads:
        pnet = _norm_net(getattr(entry[2], "net", ""))
        if pnet:
            pads_by_net.setdefault(pnet, []).append(entry)

    tracks_by_net: dict[str, list[Any]] = {}
    for tr in tracks:
        tnet = _norm_net(getattr(tr, "net", ""))
        if tnet:
            tracks_by_net.setdefault(tnet, []).append(tr)

    closer_samples: list[dict[str, Any]] = []
    pad_contacts: list[dict[str, Any]] = []
    edge_violations: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    checked_vias = 0

    for v in vias:
        vnet = _norm_net(getattr(v, "net", ""))
        vx, vy = float(v.x), float(v.y)
        vr = 0.5 * float(getattr(v, "via_d", fcfg.default_diam_mil))
        vd = float(getattr(v, "via_d", fcfg.default_diam_mil))
        hd = float(getattr(v, "hole_d", fcfg.default_drill_mil))
        vid = str(getattr(v, "via_id", ""))

        # Gather same-net tracks directly touching this via.
        net_tracks = tracks_by_net.get(vnet, ())
        touching_tracks = [
            tr
            for tr in net_tracks
            if (
                math.hypot(float(tr.x1) - vx, float(tr.y1) - vy) <= vr + 1.5
                or math.hypot(float(tr.x2) - vx, float(tr.y2) - vy) <= vr + 1.5
            )
        ]
        touch_layers = {int(getattr(tr, "layer_id", 1)) for tr in touching_tracks}
        smd_net_pads = [
            (d, c, p)
            for d, c, p in pads_by_net.get(vnet, ())
            if float(getattr(p, "hole_d", 0.0) or 0.0) <= 0.1
            and int(getattr(p, "layer_id", 1)) in {1, 2}
        ]
        is_transition = (len(touch_layers) >= 2) or (
            bool(touch_layers)
            and any(int(getattr(p, "layer_id", 1)) != next(iter(touch_layers)) for _, _, p in smd_net_pads)
        ) or (bool(smd_net_pads) and not touching_tracks and vnet != "")
        if not is_transition:
            continue
        checked_vias += 1

        # 1. Edge violation check
        if outline_poly is not None:
            e_gap = _circle_to_outline_clearance(vx, vy, vr, outline_poly)
            if e_gap + _CLEARANCE_EPS < fcfg.edge_mil:
                rec = {
                    "kind": "edge_violation",
                    "via_id": vid,
                    "net": vnet,
                    "x": round(vx, 3),
                    "y": round(vy, 3),
                    "gap_mil": round(e_gap, 3),
                    "min_mil": round(fcfg.edge_mil, 3),
                }
                edge_violations.append(rec)
                findings.append(rec)

        # 2. Pad contact check (overlapping own SMD pad or foreign pad on PTH layers)
        for p_des, _p_comp, p in pads:
            if not (_pad_layers(p, all_cu) & set(all_cu)):
                continue
            p_net = _norm_net(getattr(p, "net", ""))
            d_edge = pad_edge_distance_mil((vx, vy), p)
            is_f = _is_foreign_net(vnet, p_net)
            is_own_smd = (not is_f) and float(getattr(p, "hole_d", 0.0) or 0.0) <= 0.1
            if (is_f and d_edge - vr + _CLEARANCE_EPS < 0.0) or (is_own_smd and d_edge - vr < -_CLEARANCE_EPS):
                rec = {
                    "kind": "pad_contact",
                    "via_id": vid,
                    "net": vnet,
                    "pad_ref": f"{p_des}.{getattr(p, 'num', '')}",
                    "pad_net": p_net,
                    "foreign": is_f,
                    "x": round(vx, 3),
                    "y": round(vy, 3),
                    "gap_mil": round(d_edge - vr, 3),
                }
                pad_contacts.append(rec)
                findings.append(rec)
                break

        # 3. Closer legal sample check relative to anchor SMD pad.
        if not smd_net_pads:
            continue
        direct_anchor: tuple[str, Any, Any] | None = None
        best_direct_d = float("inf")
        stub_ids: set[str] = set()
        for tr in touching_tracks:
            tx1, ty1, tx2, ty2 = float(tr.x1), float(tr.y1), float(tr.x2), float(tr.y2)
            ox, oy = (tx2, ty2) if math.hypot(tx1 - vx, ty1 - vy) <= math.hypot(tx2 - vx, ty2 - vy) else (tx1, ty1)
            for d, c, p in smd_net_pads:
                if int(getattr(p, "layer_id", 1)) != int(getattr(tr, "layer_id", 1)):
                    continue
                if pad_edge_distance_mil((ox, oy), p) <= 2.0:
                    cd = math.hypot(vx - float(p.x), vy - float(p.y))
                    stub_ids.add(str(getattr(tr, "track_id", "")))
                    if cd < best_direct_d:
                        best_direct_d = cd
                        direct_anchor = (d, c, p)

        anchor = direct_anchor
        if anchor is None:
            cand_anchors = [
                (math.hypot(vx - float(p.x), vy - float(p.y)), d, c, p)
                for d, c, p in smd_net_pads
            ]
            cand_anchors.sort(key=lambda item: item[0])
            if cand_anchors and cand_anchors[0][0] <= fcfg.search_mil + max(fcfg.step_mil * 5.0, 20.0):
                _, d, c, p = cand_anchors[0]
                anchor = (d, c, p)
        if anchor is None:
            continue

        a_des, _a_comp, a_pad = anchor
        pin_ref = f"{a_des}.{getattr(a_pad, 'num', '')}"
        cur_dist = math.hypot(vx - float(a_pad.x), vy - float(a_pad.y))
        stub_w = (
            float(getattr(touching_tracks[0], "width", fcfg.default_width_mil))
            if touching_tracks
            else fcfg.default_width_mil
        )
        prop = _propose_near_fanout_impl(
            pcb,
            pin_ref,
            stub_w,
            hd,
            vd,
            fcfg,
            required_channels=required_channels,
            bends=True,
            ignore_via_ids={vid},
            ignore_track_ids=stub_ids,
        )
        pv = prop.get("proposed_via")
        if prop.get("found") and pv is not None:
            prop_dist = float(pv["distance_mil"])
            if prop_dist + fcfg.closer_delta_mil < cur_dist:
                rec = {
                    "kind": "closer_sample",
                    "via_id": vid,
                    "pin_ref": pin_ref,
                    "net": vnet,
                    "x": round(vx, 3),
                    "y": round(vy, 3),
                    "current_dist_mil": round(cur_dist, 3),
                    "proposed_xy": [pv["x"], pv["y"]],
                    "proposed_dist_mil": round(prop_dist, 3),
                    "saving_mil": round(cur_dist - prop_dist, 3),
                }
                closer_samples.append(rec)
                findings.append(rec)

    error_count = len(closer_samples) + len(pad_contacts) + len(edge_violations)
    return {
        "ok": error_count == 0,
        "checked_vias": checked_vias,
        "error_count": error_count,
        "closer_samples": closer_samples,
        "pad_contacts": pad_contacts,
        "edge_violations": edge_violations,
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# 5. Shared Ground Return-Via Placement
# ---------------------------------------------------------------------------


def propose_return_vias(
    pcb: Any,
    signal_nets: Collection[str],
    ground_net: str = "GND",
    diam_mil: float = 16.0,
    drill_mil: float = 8.0,
    gap_mil: float = 6.3,
    max_dist_mil: float = 26.0,
    search_radius_mil: float = 63.0,
    step_mil: float = 2.0,
) -> dict[str, Any]:
    """Greedily propose minimal shared ground return vias covering uncovered high-speed signal vias.

    Finds vias on `signal_nets` whose nearest `ground_net` via exceeds `max_dist_mil`, evaluates legal
    full-stack PTH sites within the local neighborhood, and greedily selects the site covering the
    most uncovered signal vias (breaking ties by clearance margin, then proximity).
    """
    sig_set = {_norm_net(n) for n in signal_nets if _norm_net(n)}
    gnd_net = _norm_net(ground_net) or "GND"
    all_vias = _all_vias(pcb)
    all_cu = _all_copper_layers(pcb)
    pth_layers = set(all_cu)
    outline_poly = _outline_polygon(pcb)
    vr = 0.5 * float(diam_mil)
    hr = 0.5 * float(drill_mil)
    step = max(0.5, float(step_mil))
    edge_min = 11.8

    sig_vias = [v for v in all_vias if _norm_net(getattr(v, "net", "")) in sig_set]
    gnd_vias = [v for v in all_vias if _norm_net(getattr(v, "net", "")) == gnd_net]

    uncovered: list[tuple[Any, float | None]] = []
    for sv in sig_vias:
        if gnd_vias:
            nearest = min(math.hypot(float(sv.x) - float(gv.x), float(sv.y) - float(gv.y)) for gv in gnd_vias)
        else:
            nearest = None
        if nearest is None or nearest > max_dist_mil + _CLEARANCE_EPS:
            uncovered.append((sv, nearest))

    uncovered_before = len(uncovered)
    if not uncovered:
        return {
            "ok": True,
            "ground_net": gnd_net,
            "max_dist_mil": float(max_dist_mil),
            "uncovered_before": 0,
            "uncovered_after": 0,
            "proposed_vias": [],
            "still_uncovered": [],
        }

    # Pre-index all full-stack obstacles for fast legality & clearance evaluation.
    pad_items: list[tuple[Any, Polygon]] = []
    for _d, _c, p in _iter_pads(pcb):
        if _pad_layers(p, all_cu) & pth_layers:
            pad_items.append((p, _pad_polygon(p, quad_segs=12)))
    pad_tree = STRtree([gp for _, gp in pad_items]) if pad_items else None

    ftrack_items: list[tuple[Any, LineString]] = []
    for tr in getattr(pcb, "tracks", None) or ():
        if int(getattr(tr, "layer_id", 1)) not in pth_layers:
            continue
        if _is_foreign_net(gnd_net, getattr(tr, "net", "")):
            ftrack_items.append((tr, LineString([(float(tr.x1), float(tr.y1)), (float(tr.x2), float(tr.y2))])))
    ftrack_tree = STRtree([gt for _, gt in ftrack_items]) if ftrack_items else None
    max_ftrack_hw = max((0.5 * float(getattr(tr, "width", 0.0)) for tr, _ in ftrack_items), default=0.0)

    via_pts = [Point(float(v.x), float(v.y)) for v in all_vias]
    via_tree = STRtree(via_pts) if via_pts else None
    max_other_vr = max((0.5 * float(getattr(v, "via_d", 0.0)) for v in all_vias), default=0.0)
    max_other_hr = max((0.5 * float(getattr(v, "hole_d", 0.0)) for v in all_vias), default=0.0)

    ko_items: list[tuple[int, Polygon]] = []
    for reg in getattr(pcb, "regions", None) or ():
        ptypes = {str(x).strip().upper() for x in (getattr(reg, "prohibit_types", None) or ())}
        if not (ptypes & {"VIA", "COPPER", "ALL"}):
            continue
        rpoly = _region_polygon(reg)
        if rpoly is not None:
            ko_items.append((int(getattr(reg, "layer_id", 12)), rpoly))
    ko_tree = STRtree([rp for _, rp in ko_items]) if ko_items else None

    def _eval_site(cx: float, cy: float) -> float | None:
        """Return minimum clearance margin (mil) if `(cx, cy)` is a legal GND PTH via site, else None."""
        if outline_poly is not None:
            eg = _circle_to_outline_clearance(cx, cy, vr, outline_poly)
            if eg + _CLEARANCE_EPS < edge_min:
                return None
            min_clr = eg
        else:
            min_clr = float("inf")

        pt = Point(cx, cy)
        if ko_tree is not None:
            for ki in ko_tree.query(pt, predicate="dwithin", distance=vr + _CLEARANCE_EPS):
                rlid, rpoly = ko_items[int(ki)]
                if rlid == 12 or rlid in pth_layers:
                    if float(rpoly.distance(pt)) + _CLEARANCE_EPS < vr:
                        return None

        if pad_tree is not None:
            for pi in pad_tree.query(pt, predicate="dwithin", distance=vr + gap_mil + 2.0):
                p_obj, _ = pad_items[int(pi)]
                d_edge = pad_edge_distance_mil((cx, cy), p_obj)
                is_f = _is_foreign_net(gnd_net, getattr(p_obj, "net", ""))
                is_smd = float(getattr(p_obj, "hole_d", 0.0) or 0.0) <= 0.1
                if is_f:
                    if d_edge - vr + _CLEARANCE_EPS < gap_mil:
                        return None
                    min_clr = min(min_clr, d_edge - vr)
                elif is_smd and d_edge - vr < -_CLEARANCE_EPS:
                    # Avoid drilling directly inside an SMD GND pad.
                    return None

        if ftrack_tree is not None:
            for ti in ftrack_tree.query(pt, predicate="dwithin", distance=vr + max_ftrack_hw + gap_mil + 1.0):
                tr_obj, _ = ftrack_items[int(ti)]
                hw = 0.5 * float(getattr(tr_obj, "width", 0.0))
                cd = trace_distance_mil((cx, cy), (float(tr_obj.x1), float(tr_obj.y1)), (float(tr_obj.x2), float(tr_obj.y2)))
                if cd - hw - vr + _CLEARANCE_EPS < gap_mil:
                    return None
                min_clr = min(min_clr, cd - hw - vr)

        if via_tree is not None:
            q_r = max(vr + max_other_vr + gap_mil, hr + max_other_hr + gap_mil) + _CLEARANCE_EPS
            for vi in via_tree.query(pt, predicate="dwithin", distance=q_r):
                v_obj = all_vias[int(vi)]
                cd = math.hypot(cx - float(v_obj.x), cy - float(v_obj.y))
                o_vr = 0.5 * float(getattr(v_obj, "via_d", 0.0))
                o_hr = 0.5 * float(getattr(v_obj, "hole_d", 0.0))
                is_f = _is_foreign_net(gnd_net, getattr(v_obj, "net", ""))
                if cd - hr - o_hr + _CLEARANCE_EPS < gap_mil:
                    return None
                if is_f:
                    if cd - vr - o_vr + _CLEARANCE_EPS < gap_mil:
                        return None
                    min_clr = min(min_clr, cd - vr - o_vr)

        return 999.0 if not math.isfinite(min_clr) else min_clr

    # Generate deterministic covering candidates (lattice + pairwise midpoints within 2 * max_dist_mil).
    cover_r = min(float(max_dist_mil), float(search_radius_mil))
    cand_coords: set[tuple[float, float]] = set()
    for sv, _ in uncovered:
        sx, sy = float(sv.x), float(sv.y)
        n_steps = int(math.ceil(cover_r / step))
        gx0 = round(sx / step) * step
        gy0 = round(sy / step) * step
        for ix in range(-n_steps, n_steps + 1):
            cx = round(gx0 + ix * step, 3)
            dx = cx - sx
            if abs(dx) > cover_r + _CLEARANCE_EPS:
                continue
            for iy in range(-n_steps, n_steps + 1):
                cy = round(gy0 + iy * step, 3)
                if math.hypot(dx, cy - sy) <= cover_r + _CLEARANCE_EPS:
                    cand_coords.add((cx, cy))

    for i in range(len(uncovered)):
        s1 = uncovered[i][0]
        for j in range(i + 1, len(uncovered)):
            s2 = uncovered[j][0]
            if math.hypot(float(s1.x) - float(s2.x), float(s1.y) - float(s2.y)) <= 2.0 * cover_r + _CLEARANCE_EPS:
                cand_coords.add((round(0.5 * (float(s1.x) + float(s2.x)), 3), round(0.5 * (float(s1.y) + float(s2.y)), 3)))

    legal_sites: list[tuple[float, float, float]] = []
    for cx, cy in sorted(cand_coords):
        clr = _eval_site(cx, cy)
        if clr is not None:
            legal_sites.append((cx, cy, clr))

    remaining: list[tuple[Any, float | None]] = list(uncovered)
    proposed_vias: list[dict[str, Any]] = []

    while remaining:
        best_score: tuple[int, float, float, float, float] | None = None
        best_pick: tuple[float, float, float, list[int], list[float]] | None = None

        for cx, cy, clr in legal_sites:
            # Keep annular-ring and hole-to-hole clearance against already-proposed GND vias.
            min_pair_center = max(2.0 * vr, 2.0 * hr + gap_mil)
            if any(
                math.hypot(cx - pv["x"], cy - pv["y"]) + _CLEARANCE_EPS < min_pair_center
                for pv in proposed_vias
            ):
                continue
            cov_idxs: list[int] = []
            cov_dists: list[float] = []
            for ri, (sv, _) in enumerate(remaining):
                d = math.hypot(cx - float(sv.x), cy - float(sv.y))
                if d <= max_dist_mil + _CLEARANCE_EPS:
                    cov_idxs.append(ri)
                    cov_dists.append(d)
            if not cov_idxs:
                continue
            avg_d = sum(cov_dists) / len(cov_dists)
            score = (len(cov_idxs), round(clr, 3), -round(avg_d, 3), -cx, -cy)
            if best_score is None or score > best_score:
                best_score = score
                best_pick = (cx, cy, clr, cov_idxs, cov_dists)

        if best_pick is None:
            break

        cx, cy, clr, cov_idxs, cov_dists = best_pick
        covered_ids = [str(getattr(remaining[i][0], "via_id", "")) for i in cov_idxs]
        proposed_vias.append(
            {
                "x": round(cx, 3),
                "y": round(cy, 3),
                "via_d": round(float(diam_mil), 3),
                "hole_d": round(float(drill_mil), 3),
                "net": gnd_net,
                "covers": covered_ids,
                "min_clearance_mil": round(clr, 3),
                "avg_dist_mil": round(sum(cov_dists) / len(cov_dists), 3),
                "max_covered_dist_mil": round(max(cov_dists), 3),
            }
        )
        cov_set = set(cov_idxs)
        remaining = [item for idx, item in enumerate(remaining) if idx not in cov_set]

    still_uncovered: list[dict[str, Any]] = []
    if remaining:
        # Optional diagnostic search within `search_radius_mil` when no site existed inside `max_dist_mil`.
        for sv, nearest_gnd in remaining:
            sx, sy = float(sv.x), float(sv.y)
            nearest_legal_d: float | None = None
            nearest_legal_xy: list[float] | None = None
            n_steps = int(math.ceil(float(search_radius_mil) / max(step, 2.0)))
            fb_step = max(step, 2.0)
            for ix in range(-n_steps, n_steps + 1):
                for iy in range(-n_steps, n_steps + 1):
                    cx = round(sx + ix * fb_step, 3)
                    cy = round(sy + iy * fb_step, 3)
                    d = math.hypot(cx - sx, cy - sy)
                    if d <= max_dist_mil or d > float(search_radius_mil) + _CLEARANCE_EPS:
                        continue
                    if nearest_legal_d is not None and d >= nearest_legal_d:
                        continue
                    if _eval_site(cx, cy) is not None:
                        nearest_legal_d = d
                        nearest_legal_xy = [cx, cy]
            still_uncovered.append(
                {
                    "via_id": str(getattr(sv, "via_id", "")),
                    "net": _norm_net(getattr(sv, "net", "")),
                    "x": round(sx, 3),
                    "y": round(sy, 3),
                    "nearest_gnd_via_dist_mil": round(nearest_gnd, 3) if nearest_gnd is not None else None,
                    "nearest_legal_dist_mil": round(nearest_legal_d, 3) if nearest_legal_d is not None else None,
                    "nearest_legal_xy": nearest_legal_xy,
                }
            )

    return {
        "ok": len(still_uncovered) == 0,
        "ground_net": gnd_net,
        "max_dist_mil": float(max_dist_mil),
        "uncovered_before": uncovered_before,
        "uncovered_after": len(still_uncovered),
        "proposed_vias": proposed_vias,
        "still_uncovered": still_uncovered,
    }
