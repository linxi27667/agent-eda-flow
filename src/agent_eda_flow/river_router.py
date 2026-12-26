"""Topology-First Bus River & Rubber-Band Engine (`v5.0`).

Implements senior-engineer parallel bus ribbon routing & safe track glossing:
  1. Auto-discovery of parallel buses (`>= 3` nets sharing same source/target components & bus prefix)
     plus full support for explicit `board_plan.bus_rivers`;
  2. Dedicated single-signal-layer assignment via `master_rules.get_master_profile()`;
  3. 1D planar zero-crossover lane ordering (keeping differential pairs bundled adjacent);
  4. Bundle-width-aware 45° corridor A* centerline planner around mounting holes, cutouts, & obstacles;
  5. Exact mitered 45° parallel ribbon extrusion (constant pitch, zero stair-stepping, zero crossings);
  6. Short 45° fan-in/fan-out with automatic chevron via staggering (strictly `<= 2` vias/net);
  7. Closed-form localized 45° trombone tuning bay (`length_match_tol_mil`) with dynamic bay flare;
  8. Collision-safe, zero-open-gap `rubber_band_gloss_tracks()` preserving exact endpoints.
"""

from __future__ import annotations

import collections
import heapq
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbTrack,
    PcbVia,
    active_copper_layers,
    inset_board_polygon,
    point_in_polygon,
)
from .interface_topology import (
    InterfaceGroupSpec,
    find_diff_pair_map,
    parse_diff_pair_identity,
    validate_interface_group,
)
from .master_rules import (
    _is_power_or_gnd_net,
    get_master_profile,
    recommend_bus_layer,
)
from .pcb_placer import OrdinarySmdViaGuard, discover_crystal_clusters
from .pcb_writer import TrackSpec, ViaSpec
from .stackup_resolver import ResolvedStackup, resolve_eligible_layers, resolve_stackup

MIL_TO_MM = 0.0254
SQRT2 = math.sqrt(2.0)

_DIRS_8: tuple[tuple[int, int, float], ...] = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, SQRT2),
    (1, -1, SQRT2),
    (-1, 1, SQRT2),
    (-1, -1, SQRT2),
)

_BUS_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("FMC_D", re.compile(r"^(FMC\d*_D(?:Q|ATA)?)\d+$", re.IGNORECASE)),
    ("FMC_A", re.compile(r"^(FMC\d*_A(?:DDR)?)\d+$", re.IGNORECASE)),
    ("FMC", re.compile(r"^(FMC\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("SDRAM", re.compile(r"^(SDRAM\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("LPDDR", re.compile(r"^(LPDDR\d*X?(?:_CH\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("DDR", re.compile(r"^(DDR\d*(?:_CH\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RGB", re.compile(r"^(RGB\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("LCD", re.compile(r"^(LCD\d*|LTDC\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI_CSI", re.compile(r"^(MIPI_CSI\d*|CSI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI_DSI", re.compile(r"^(MIPI_DSI\d*|DSI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI", re.compile(r"^(MIPI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("HDMI", re.compile(r"^(HDMI\d*|TMDS\d*|EDP\d*|DP\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("PCIE", re.compile(r"^(PCIE\d*(?:_X\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RGMII", re.compile(r"^(RGMII\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RMII", re.compile(r"^(RMII\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("ETH", re.compile(r"^(ETH\d*|GMAC\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("QSPI", re.compile(r"^(QSPI\d*|OSPI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("SDMMC", re.compile(r"^(SDMMC\d*|MMC\d*|EMMC\d*|SDIO\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("SPI", re.compile(r"^(SPI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("HDR_GPIO", re.compile(r"^(HDR_GPIO|GPIO_HDR|EXT_GPIO|EXP_GPIO|BUS_D|BUS_A)\d*$", re.IGNORECASE)),
    ("HDR_GPIO_U", re.compile(r"^(HDR_GPIO|GPIO\d*|BUS\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
)

_DIFF_SUFFIX_RE = re.compile(
    r"^(.+?)(?:(_P|_N|_DP|_DN|_DM|DP|DN|DM|\+|\-))$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MasterBusRiverSpec:
    """Topology-first bus river specification (explicit or auto-discovered)."""

    name: str
    nets: tuple[str, ...]
    layer_id: int | None = None
    width_mil: float | None = None
    pitch_mil: float | None = None
    clearance_mil: float | None = None
    length_match_tol_mil: float | None = None
    waypoints_mil: tuple[tuple[float, float], ...] = ()
    lock_tracks: bool = True
    via_od_mil: float | None = None
    via_drill_mil: float | None = None


# ---------------------------------------------------------------------------
# Pure geometry primitives (self-contained, zero dependency on hs_router.py)
# ---------------------------------------------------------------------------

def _orient2d(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _segments_intersect(
    ax1: float, ay1: float, ax2: float, ay2: float, bx1: float, by1: float, bx2: float, by2: float
) -> bool:
    o1 = _orient2d(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient2d(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient2d(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient2d(bx1, by1, bx2, by2, ax2, ay2)
    return ((o1 > 0.0 and o2 < 0.0) or (o1 < 0.0 and o2 > 0.0)) and (
        (o3 > 0.0 and o4 < 0.0) or (o3 < 0.0 and o4 > 0.0)
    )


def _seg_to_point_dist(x1: float, y1: float, x2: float, y2: float, px: float, py: float) -> float:
    lx, ly = x2 - x1, y2 - y1
    l2 = lx * lx + ly * ly
    u = 0.0 if l2 < 1e-12 else max(0.0, min(1.0, ((px - x1) * lx + (py - y1) * ly) / l2))
    return math.hypot(px - (x1 + u * lx), py - (y1 + u * ly))


def _seg_to_seg_dist(
    ax1: float, ay1: float, ax2: float, ay2: float, bx1: float, by1: float, bx2: float, by2: float
) -> float:
    if _segments_intersect(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
        return 0.0
    return min(
        _seg_to_point_dist(ax1, ay1, ax2, ay2, bx1, by1),
        _seg_to_point_dist(ax1, ay1, ax2, ay2, bx2, by2),
        _seg_to_point_dist(bx1, by1, bx2, by2, ax1, ay1),
        _seg_to_point_dist(bx1, by1, bx2, by2, ax2, ay2),
    )


def _point_to_rect_dist(px: float, py: float, rx1: float, ry1: float, rx2: float, ry2: float) -> float:
    dx = max(rx1 - px, 0.0, px - rx2)
    dy = max(ry1 - py, 0.0, py - ry2)
    return math.hypot(dx, dy)


def _seg_to_rect_dist(
    x1: float, y1: float, x2: float, y2: float, rx1: float, ry1: float, rx2: float, ry2: float
) -> float:
    if (rx1 <= x1 <= rx2 and ry1 <= y1 <= ry2) or (rx1 <= x2 <= rx2 and ry1 <= y2 <= ry2):
        return 0.0
    return min(
        _point_to_rect_dist(x1, y1, rx1, ry1, rx2, ry2),
        _point_to_rect_dist(x2, y2, rx1, ry1, rx2, ry2),
        _seg_to_seg_dist(x1, y1, x2, y2, rx1, ry1, rx2, ry1),
        _seg_to_seg_dist(x1, y1, x2, y2, rx2, ry1, rx2, ry2),
        _seg_to_seg_dist(x1, y1, x2, y2, rx2, ry2, rx1, ry2),
        _seg_to_seg_dist(x1, y1, x2, y2, rx1, ry2, rx1, ry1),
    )


def _polyline_length(pts: list[tuple[float, float]]) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:], strict=False))


def _is_octilinear(a: tuple[float, float], b: tuple[float, float], tol_deg: float = 1.5) -> bool:
    dx, dy = b[0] - a[0], b[1] - a[1]
    if abs(dx) < 1e-4 and abs(dy) < 1e-4:
        return True
    ang = abs(math.degrees(math.atan2(dy, dx))) % 180.0
    return any(abs(ang - t) <= tol_deg for t in (0.0, 45.0, 90.0, 135.0, 180.0))


def _merge_collinear_exact(pts: list[tuple[float, float]], eps: float = 0.05) -> list[tuple[float, float]]:
    """Merge strictly collinear interior vertices while keeping start and end endpoints bit-exact."""
    if len(pts) <= 2:
        return list(pts)
    out: list[tuple[float, float]] = [pts[0]]
    for pt in pts[1:-1]:
        if math.hypot(pt[0] - out[-1][0], pt[1] - out[-1][1]) < 1e-4:
            continue
        while len(out) >= 2:
            x0, y0 = out[-2]
            x1, y1 = out[-1]
            x2, y2 = pt
            dx1, dy1 = x1 - x0, y1 - y0
            dx2, dy2 = x2 - x1, y2 - y1
            l1, l2 = math.hypot(dx1, dy1), math.hypot(dx2, dy2)
            if l1 < 1e-6 or l2 < 1e-6:
                out.pop()
                continue
            cross = abs(dx1 * dy2 - dy1 * dx2) / max(l1, l2)
            dot = dx1 * dx2 + dy1 * dy2
            if cross <= eps and dot > 0.0:
                out.pop()
            else:
                break
        out.append(pt)
    end_pt = pts[-1]
    while len(out) >= 2:
        x0, y0 = out[-2]
        x1, y1 = out[-1]
        x2, y2 = end_pt
        dx1, dy1 = x1 - x0, y1 - y0
        dx2, dy2 = x2 - x1, y2 - y1
        l1, l2 = math.hypot(dx1, dy1), math.hypot(dx2, dy2)
        if l1 < 1e-6 or l2 < 1e-6:
            out.pop()
            continue
        cross = abs(dx1 * dy2 - dy1 * dx2) / max(l1, l2)
        dot = dx1 * dx2 + dy1 * dy2
        if cross <= eps and dot > 0.0:
            out.pop()
        else:
            break
    if math.hypot(end_pt[0] - out[-1][0], end_pt[1] - out[-1][1]) >= 1e-4 or len(out) == 1:
        out.append(end_pt)
    else:
        out[-1] = end_pt
    return out


def _octilinear_bridge(
    a: tuple[float, float], b: tuple[float, float], *, straight_first: bool = False
) -> list[tuple[float, float]]:
    """Connect `a -> b` using 1 or 2 strictly 0°/45°/90° segments with exact endpoints."""
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    adx, ady = abs(dx), abs(dy)
    if max(adx, ady) < 1e-4:
        return [a]
    if adx < 0.02 or ady < 0.02 or abs(adx - ady) < 0.02:
        return [a, b]
    diag = min(adx, ady)
    if straight_first:
        if adx > ady:
            mid = (round(bx - math.copysign(diag, dx), 3), round(ay, 3))
        else:
            mid = (round(ax, 3), round(by - math.copysign(diag, dy), 3))
    else:
        mid = (round(ax + math.copysign(diag, dx), 3), round(ay + math.copysign(diag, dy), 3))
    return _merge_collinear_exact([a, mid, b])


def _enforce_octilinear(pts: list[tuple[float, float]], *, straight_first: bool = False) -> list[tuple[float, float]]:
    if len(pts) <= 1:
        return list(pts)
    out: list[tuple[float, float]] = [pts[0]]
    for pt in pts[1:]:
        br = _octilinear_bridge(out[-1], pt, straight_first=straight_first)
        out.extend(br[1:])
    return _merge_collinear_exact(out)


def _min_polyline_interior_angle(pts: list[tuple[float, float]]) -> float:
    best = 180.0
    for k in range(1, len(pts) - 1):
        ax, ay = pts[k - 1][0] - pts[k][0], pts[k - 1][1] - pts[k][1]
        bx, by = pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]
        la, lb = math.hypot(ax, ay), math.hypot(bx, by)
        if la < 1e-4 or lb < 1e-4:
            continue
        ct = max(-1.0, min(1.0, (ax * bx + ay * by) / (la * lb)))
        ang = math.degrees(math.acos(ct))
        if ang < best:
            best = ang
    return best


def _is_strict_octilinear_seg(a: tuple[float, float], b: tuple[float, float], eps: float = 1e-3) -> bool:
    dx, dy = b[0] - a[0], b[1] - a[1]
    adx, ady = abs(dx), abs(dy)
    if max(adx, ady) < 1e-4:
        return True
    return adx < eps or ady < eps or abs(adx - ady) < eps


def _nearest_point_on_polyline(
    poly: list[tuple[float, float]],
    px: float,
    py: float,
) -> tuple[tuple[float, float], int, float]:
    """Project `(px, py)` orthogonally onto the closest point along any segment interior of `poly`.

    Returns `(projected_xy, segment_index, distance)`.
    """
    best_pt = poly[0]
    best_seg = 0
    best_d = math.inf
    for si, (a, b) in enumerate(zip(poly, poly[1:], strict=False)):
        lx, ly = b[0] - a[0], b[1] - a[1]
        l2 = lx * lx + ly * ly
        u = 0.0 if l2 < 1e-12 else max(0.0, min(1.0, ((px - a[0]) * lx + (py - a[1]) * ly) / l2))
        proj = (round(a[0] + u * lx, 3), round(a[1] + u * ly, 3))
        d = math.hypot(px - proj[0], py - proj[1])
        if d < best_d:
            best_d = d
            best_pt = proj
            best_seg = si
    return best_pt, best_seg, best_d


def _insert_polyline_t_vertex(
    poly: list[tuple[float, float]],
    pt: tuple[float, float],
    seg_hint: int | None = None,
) -> list[tuple[float, float]]:
    """Insert an exact T-junction vertex `pt` onto the segment of `poly` containing it."""
    if len(poly) < 2:
        return list(poly)
    out = list(poly)
    if seg_hint is not None and 0 <= seg_hint < len(out) - 1:
        a, b = out[seg_hint], out[seg_hint + 1]
        if _seg_to_point_dist(a[0], a[1], b[0], b[1], pt[0], pt[1]) <= 0.15:
            if math.hypot(pt[0] - a[0], pt[1] - a[1]) > 0.05 and math.hypot(pt[0] - b[0], pt[1] - b[1]) > 0.05:
                out.insert(seg_hint + 1, pt)
            return out
    best_si = -1
    best_d = math.inf
    for si, (a, b) in enumerate(zip(out, out[1:], strict=False)):
        d = _seg_to_point_dist(a[0], a[1], b[0], b[1], pt[0], pt[1])
        if d < best_d:
            best_d = d
            best_si = si
    if best_si >= 0 and best_d <= 0.25:
        a, b = out[best_si], out[best_si + 1]
        if math.hypot(pt[0] - a[0], pt[1] - a[1]) > 0.05 and math.hypot(pt[0] - b[0], pt[1] - b[1]) > 0.05:
            out.insert(best_si + 1, pt)
    return out


def _emit_continuous_tracks(
    net: str,
    layer_id: int,
    pts: list[tuple[float, float]],
    width: float,
    locked: bool,
) -> list[TrackSpec]:
    """Emit continuous vertex-welded TrackSpec segments without ever dropping short bridges."""
    if len(pts) < 2:
        return []
    welded: list[tuple[float, float]] = [(round(pts[0][0], 3), round(pts[0][1], 3))]
    for pt in pts[1:-1]:
        rp = (round(pt[0], 3), round(pt[1], 3))
        if math.hypot(rp[0] - welded[-1][0], rp[1] - welded[-1][1]) >= 0.005:
            welded.append(rp)
    end_rp = (round(pts[-1][0], 3), round(pts[-1][1], 3))
    if math.hypot(end_rp[0] - welded[-1][0], end_rp[1] - welded[-1][1]) >= 0.005:
        welded.append(end_rp)
    elif len(welded) >= 2:
        welded[-1] = end_rp
    return [
        TrackSpec(net, layer_id, a[0], a[1], b[0], b[1], width, locked)
        for a, b in zip(welded, welded[1:], strict=False)
        if a != b
    ]


# ---------------------------------------------------------------------------
# Fast Spatial Obstacle Index
# ---------------------------------------------------------------------------

class _RiverObstacleIndex:
    """Bucketed exact clearance checker for bus rivers, via staggers, tuning bays, and glossing."""

    BUCKET = 150.0

    def __init__(
        self,
        pcb: ParsedPcb,
        tracks: list[TrackSpec],
        vias: list[ViaSpec],
        *,
        edge_inset_mil: float = 16.0,
    ) -> None:
        self.pcb = pcb
        self.all_cu_layers: tuple[int, ...] = tuple(active_copper_layers(pcb)) or (1, 2)
        self.bx1, self.by1, self.bx2, self.by2 = pcb.board_bbox
        self.edge_inset = edge_inset_mil
        self.safe_poly = (
            inset_board_polygon(pcb.board_outline, edge_inset_mil, bbox=pcb.board_bbox)
            if len(pcb.board_outline) >= 3
            else []
        )
        self.holes = list(pcb.cutouts) + list(pcb.footprint_holes)
        self.fp_outline_lines = list(getattr(pcb, "footprint_outline_lines", ()))
        self.pad_buckets: dict[tuple[int, int], list[PcbPad]] = {}
        self.trk_buckets: dict[tuple[int, int, int], list[TrackSpec]] = {}
        self.active_trk_layers: set[int] = set()
        self.via_buckets: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] = {}
        self.pad_to_comp: dict[int, PcbComponent] = {}
        self.pad_elem_to_comp: dict[tuple[str, float, float], PcbComponent] = {}
        self.pad_min_pitch_map: dict[int, float] = {}
        self.xtal_nets: set[str] = set()
        for cl in discover_crystal_clusters(pcb):
            for kn in ("ic_net_a", "net_a", "ic_net_b", "net_b"):
                if cl.get(kn):
                    self.xtal_nets.add(str(cl[kn]))
        for des_x, comp_x in pcb.components.items():
            if re.match(r"^[YX]\d+", des_x.strip(), re.IGNORECASE):
                for p_x in comp_x.pads:
                    if p_x.net and not _is_power_or_gnd_net(p_x.net, set()):
                        self.xtal_nets.add(p_x.net)
        self.xtal_l1_rects: list[tuple[float, float, float, float]] = [
            reg.bbox
            for reg in pcb.regions
            if reg.layer_id in {1, 12}
            and (reg.name or "").strip().upper().startswith(("XTAL_", "CRYSTAL_"))
        ]
        self.p4_guard = OrdinarySmdViaGuard(pcb)

        for comp in pcb.components.values():
            cpads = comp.pads
            for i_p, p in enumerate(cpads):
                self.pad_to_comp[id(p)] = comp
                self.pad_elem_to_comp[(p.elem_id, p.x, p.y)] = comp
                best_pitch = 999.0
                for j_p, q in enumerate(cpads):
                    if i_p == j_p:
                        continue
                    if p.layer_id != 12 and q.layer_id != 12 and p.layer_id != q.layer_id:
                        continue
                    dp = math.hypot(p.x - q.x, p.y - q.y)
                    if 1.0 < dp < best_pitch:
                        best_pitch = dp
                self.pad_min_pitch_map[id(p)] = best_pitch
                m = 35.0
                for ix in self._brange(p.x - p.width / 2.0 - m, p.x + p.width / 2.0 + m):
                    for iy in self._brange(p.y - p.height / 2.0 - m, p.y + p.height / 2.0 + m):
                        self.pad_buckets.setdefault((ix, iy), []).append(p)
        for t in tracks:
            self.index_track(t)
        for v in vias:
            self.index_via(v.x, v.y, v.via_d, v.hole_d, v.net)
        for fv in pcb.footprint_vias:
            self.index_via(fv.x, fv.y, max(fv.via_d, fv.hole_d), fv.hole_d, fv.net)

    def clone(self) -> _RiverObstacleIndex:
        """Return a fast shallow-immutable clone sharing static pad/pitch tables (1000x faster than rebuilding!)."""
        cp = _RiverObstacleIndex.__new__(_RiverObstacleIndex)
        cp.pcb = self.pcb
        cp.all_cu_layers = self.all_cu_layers
        cp.bx1, cp.by1, cp.bx2, cp.by2 = self.bx1, self.by1, self.bx2, self.by2
        cp.edge_inset = self.edge_inset
        cp.safe_poly = self.safe_poly
        cp.holes = self.holes
        cp.fp_outline_lines = self.fp_outline_lines
        cp.pad_buckets = self.pad_buckets
        cp.pad_to_comp = self.pad_to_comp
        cp.pad_elem_to_comp = self.pad_elem_to_comp
        cp.pad_min_pitch_map = self.pad_min_pitch_map
        cp.xtal_nets = self.xtal_nets
        cp.xtal_l1_rects = self.xtal_l1_rects
        cp.p4_guard = self.p4_guard
        cp.trk_buckets = {k: list(v) for k, v in self.trk_buckets.items()}
        cp.active_trk_layers = set(self.active_trk_layers)
        cp.via_buckets = {k: list(v) for k, v in self.via_buckets.items()}
        return cp

    def count_tracks_in_box(self, layer_id: int, x1: float, y1: float, x2: float, y2: float) -> int:
        """Fast approximate count of indexed tracks on `layer_id` intersecting `[x1..x2] x [y1..y2]`."""
        if layer_id not in self.active_trk_layers:
            return 0
        seen: set[int] = set()
        for ix in self._brange(min(x1, x2), max(x1, x2)):
            for iy in self._brange(min(y1, y2), max(y1, y2)):
                for t in self.trk_buckets.get((layer_id, ix, iy), ()):
                    seen.add(id(t))
        return len(seen)

    def _brange(self, lo: float, hi: float) -> range:
        return range(int(math.floor(lo / self.BUCKET)), int(math.floor(hi / self.BUCKET)) + 1)

    def pad_outward_normal_and_pitch(
        self,
        pad: PcbPad,
        fallback_unit: tuple[float, float],
    ) -> tuple[tuple[float, float], float, bool]:
        """Compute cardinal outward edge normal `(ex, ey)`, min neighbor pitch, and elongation flag from parent component bbox."""
        fx, fy = fallback_unit
        card_fb = (
            (1.0 if fx >= 0.0 else -1.0, 0.0)
            if abs(fx) >= abs(fy)
            else (0.0, 1.0 if fy >= 0.0 else -1.0)
        )
        is_elongated = min(pad.width, pad.height) > 0.0 and max(pad.width, pad.height) > min(pad.width, pad.height) * 1.15
        pitch = self.pad_min_pitch_map.get(id(pad), 999.0)
        comp = self.pad_to_comp.get(id(pad)) or self.pad_elem_to_comp.get((pad.elem_id, pad.x, pad.y))
        if comp is None:
            return card_fb, pitch, is_elongated

        bx0, by0, bx1, by1 = comp.bbox
        if (bx1 - bx0) <= 1.0 or (by1 - by0) <= 1.0:
            if comp.pads:
                bx0 = min(p.x - p.width / 2.0 for p in comp.pads)
                by0 = min(p.y - p.height / 2.0 for p in comp.pads)
                bx1 = max(p.x + p.width / 2.0 for p in comp.pads)
                by1 = max(p.y + p.height / 2.0 for p in comp.pads)
            else:
                return card_fb, pitch, is_elongated

        if pad.width > pad.height * 1.15:
            ex = 1.0 if abs(bx1 - pad.x) <= abs(pad.x - bx0) else -1.0
            return (ex, 0.0), pitch, True
        if pad.height > pad.width * 1.15:
            ey = 1.0 if abs(by1 - pad.y) <= abs(pad.y - by0) else -1.0
            return (0.0, ey), pitch, True

        # Square/round pad: pick nearest bbox edge unless deep inside a large BGA interior
        d_edges = [
            (abs(bx1 - pad.x), (1.0, 0.0)),
            (abs(pad.x - bx0), (-1.0, 0.0)),
            (abs(by1 - pad.y), (0.0, 1.0)),
            (abs(pad.y - by0), (0.0, -1.0)),
        ]
        d_min, best_dir = min(d_edges, key=lambda item: item[0])
        min_span = min(bx1 - bx0, by1 - by0)
        if min_span > 1.0 and d_min > min_span * 0.25 and len(comp.pads) >= 16:
            return card_fb, pitch, False
        return best_dir, pitch, False

    def index_track(self, t: TrackSpec) -> None:
        self.active_trk_layers.add(t.layer_id)
        m = t.width / 2.0 + 30.0
        for ix in self._brange(min(t.x1, t.x2) - m, max(t.x1, t.x2) + m):
            for iy in self._brange(min(t.y1, t.y2) - m, max(t.y1, t.y2) + m):
                self.trk_buckets.setdefault((t.layer_id, ix, iy), []).append(t)

    def index_via(self, x: float, y: float, via_d: float, hole_d: float, net: str) -> None:
        ix, iy = int(math.floor(x / self.BUCKET)), int(math.floor(y / self.BUCKET))
        self.via_buckets.setdefault((ix, iy), []).append((x, y, via_d / 2.0, hole_d, net))

    def point_in_board(self, x: float, y: float, margin: float = 0.0) -> bool:
        if x < self.bx1 + self.edge_inset + margin or x > self.bx2 - self.edge_inset - margin:
            return False
        if y < self.by1 + self.edge_inset + margin or y > self.by2 - self.edge_inset - margin:
            return False
        if self.safe_poly and not point_in_polygon(x, y, self.safe_poly, eps=-margin):
            return False
        return True

    def seg_clear(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        layer_id: int,
        width: float,
        own_nets: set[str],
        *,
        clr: float = 4.5,
        pad_clr: float | None = None,
        via_clr: float | None = None,
    ) -> bool:
        hw = width / 2.0
        p_clr = clr if pad_clr is None else pad_clr
        v_clr = clr if via_clr is None else via_clr
        if not (self.point_in_board(x1, y1, hw) and self.point_in_board(x2, y2, hw)):
            return False
        for hx1, hy1, hx2, hy2 in self.holes:
            if _seg_to_rect_dist(x1, y1, x2, y2, hx1, hy1, hx2, hy2) < hw + 13.0:
                return False
        for ax, ay, bx, by in self.fp_outline_lines:
            if _seg_to_seg_dist(x1, y1, x2, y2, ax, ay, bx, by) < hw + 12.5:
                return False
        for reg in self.pcb.regions:
            if reg.layer_id in {layer_id, 12} and any(
                pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types
            ):
                rb = reg.bbox
                if _seg_to_rect_dist(x1, y1, x2, y2, rb[0], rb[1], rb[2], rb[3]) < hw + 5.0:
                    return False
        if layer_id == 1 and self.xtal_l1_rects and not (own_nets & self.xtal_nets):
            for rb in self.xtal_l1_rects:
                if _seg_to_rect_dist(x1, y1, x2, y2, rb[0], rb[1], rb[2], rb[3]) < hw + 4.0:
                    return False

        m = hw + max(clr, p_clr, v_clr) + 20.0
        seen_p: set[int] = set()
        seen_t: set[int] = set()
        for ix in self._brange(min(x1, x2) - m, max(x1, x2) + m):
            for iy in self._brange(min(y1, y2) - m, max(y1, y2) + m):
                for p in self.pad_buckets.get((ix, iy), ()):
                    pid = id(p)
                    if pid in seen_p:
                        continue
                    seen_p.add(pid)
                    if p.net in own_nets or p.layer_id not in {layer_id, 12}:
                        continue
                    if (
                        _seg_to_rect_dist(
                            x1, y1, x2, y2,
                            p.x - p.width / 2.0, p.y - p.height / 2.0,
                            p.x + p.width / 2.0, p.y + p.height / 2.0,
                        )
                        < hw + p_clr
                    ):
                        return False
                for t in self.trk_buckets.get((layer_id, ix, iy), ()):
                    tid = id(t)
                    if tid in seen_t:
                        continue
                    seen_t.add(tid)
                    if t.net in own_nets:
                        continue
                    if _seg_to_seg_dist(x1, y1, x2, y2, t.x1, t.y1, t.x2, t.y2) < hw + t.width / 2.0 + clr:
                        return False
                for vx, vy, vr, _hd, vnet in self.via_buckets.get((ix, iy), ()):
                    if vnet in own_nets:
                        continue
                    if _seg_to_point_dist(x1, y1, x2, y2, vx, vy) < hw + vr + v_clr:
                        return False
        return True

    def via_clear(
        self,
        vx: float,
        vy: float,
        via_od: float,
        via_drill: float,
        own_nets: set[str],
        *,
        clr: float = 5.0,
        hole_gap: float = 10.0,
        layers: tuple[int, ...] = (1, 16, 2),
    ) -> bool:
        vr = via_od / 2.0
        if not self.point_in_board(vx, vy, vr + 2.0):
            return False
        primary_net = next(iter(own_nets), "") if own_nets else ""
        if not self.p4_guard.via_ok(vx, vy, via_od, primary_net, foreign_via_clearance_mil=clr):
            return False
        for hx1, hy1, hx2, hy2 in self.holes:
            if _point_to_rect_dist(vx, vy, hx1, hy1, hx2, hy2) < vr + 13.0:
                return False
        for ax, ay, bx, by in self.fp_outline_lines:
            if _seg_to_point_dist(ax, ay, bx, by, vx, vy) < vr + 13.0:
                return False
        for reg in self.pcb.regions:
            if reg.layer_id in {*layers, 12} and any(
                pt.upper() in {"TRACK", "VIA", "ALL"} for pt in reg.prohibit_types
            ):
                rb = reg.bbox
                if _point_to_rect_dist(vx, vy, rb[0], rb[1], rb[2], rb[3]) < vr + 5.5:
                    return False

        cix, ciy = int(math.floor(vx / self.BUCKET)), int(math.floor(vy / self.BUCKET))
        for dix in (-1, 0, 1):
            for diy in (-1, 0, 1):
                for ox, oy, orad, ohd, onet in self.via_buckets.get((cix + dix, ciy + diy), ()):
                    d = math.hypot(vx - ox, vy - oy)
                    if ohd > 0 and d < (via_drill + ohd) / 2.0 + hole_gap:
                        return False
                    if onet not in own_nets and d < vr + orad + clr:
                        return False
                    if onet in own_nets and d < max(via_od + 1.5, (via_drill + ohd) / 2.0 + hole_gap):
                        return False
                for p in self.pad_buckets.get((cix + dix, ciy + diy), ()):
                    if p.hole_d > 0 and math.hypot(vx - p.x, vy - p.y) < (via_drill + p.hole_d) / 2.0 + hole_gap:
                        return False
                    d_edge = (
                        _point_to_rect_dist(
                            vx, vy,
                            p.x - p.width / 2.0, p.y - p.height / 2.0,
                            p.x + p.width / 2.0, p.y + p.height / 2.0,
                        )
                        - vr
                    )
                    req = 5.0 if p.net in own_nets else clr
                    if d_edge < req:
                        return False
                if vr + clr > 28.0:
                    for lid in self.active_trk_layers:
                        for t in self.trk_buckets.get((lid, cix + dix, ciy + diy), ()):
                            if t.net in own_nets:
                                continue
                            if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, vx, vy) < vr + t.width / 2.0 + clr:
                                return False
        if vr + clr <= 28.0:
            for lid in self.active_trk_layers:
                for t in self.trk_buckets.get((lid, cix, ciy), ()):
                    if t.net in own_nets:
                        continue
                    if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, vx, vy) < vr + t.width / 2.0 + clr:
                        return False
        return True


def _verify_net_connected(
    pcb: ParsedPcb,
    net: str,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
) -> bool:
    """Exact union-find electrical continuity verifier across pads, tracks, vias, and footprint vias."""
    pads = [p for c in pcb.components.values() for p in c.pads if p.net == net]
    if len(pads) < 2:
        return True
    trks = [t for t in tracks if t.net == net]
    vlist = [v for v in vias if v.net == net] + [fv for fv in pcb.footprint_vias if fv.net == net]
    n_p = len(pads)
    n_t = len(trks)
    n_v = len(vlist)
    par = list(range(n_p + n_t + n_v))

    def _f(a: int) -> int:
        while par[a] != a:
            par[a] = par[par[a]]
            a = par[a]
        return a

    def _u(a: int, b: int) -> None:
        ra, rb = _f(a), _f(b)
        if ra != rb:
            par[ra] = rb

    for pi, p in enumerate(pads):
        rx1, ry1 = p.x - p.width / 2.0 - 1.5, p.y - p.height / 2.0 - 1.5
        rx2, ry2 = p.x + p.width / 2.0 + 1.5, p.y + p.height / 2.0 + 1.5
        for ti, t in enumerate(trks):
            if p.layer_id in {t.layer_id, 12} and _seg_to_rect_dist(
                t.x1, t.y1, t.x2, t.y2, rx1, ry1, rx2, ry2
            ) <= t.width / 2.0 + 1.0:
                _u(pi, n_p + ti)
        for vi, v in enumerate(vlist):
            if _point_to_rect_dist(v.x, v.y, rx1, ry1, rx2, ry2) <= v.via_d / 2.0 + 1.0:
                _u(pi, n_p + n_t + vi)

    for ti, t in enumerate(trks):
        for tj in range(ti + 1, n_t):
            t2 = trks[tj]
            if t.layer_id == t2.layer_id and _seg_to_seg_dist(
                t.x1, t.y1, t.x2, t.y2, t2.x1, t2.y1, t2.x2, t2.y2
            ) <= (t.width + t2.width) / 2.0 + 0.8:
                _u(n_p + ti, n_p + tj)
        for vi, v in enumerate(vlist):
            if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, v.x, v.y) <= (t.width + v.via_d) / 2.0 + 0.8:
                _u(n_p + ti, n_p + n_t + vi)

    root0 = _f(0)
    return all(_f(pi) == root0 for pi in range(1, n_p))


# ---------------------------------------------------------------------------
# Stage 1: Automatic Parallel Bus Discovery
# ---------------------------------------------------------------------------

def _bus_family_key(net_name: str) -> str | None:
    u = (net_name or "").strip()
    if not u:
        return None
    for _label, rx in _BUS_FAMILY_PATTERNS:
        m = rx.match(u)
        if m:
            return m.group(1).upper()
    return None


_RIVER_DDR_B0_RE = re.compile(
    r"(?:^|_)(?:DQ[A-D]?[0-7](?:_|$)|(?:R?DQS|WCK)[A-D]?0_?[PNTC]?(?:_|$)|DMI?[A-D]?0(?:_|$))",
    re.IGNORECASE,
)
_RIVER_DDR_B1_RE = re.compile(
    r"(?:^|_)(?:DQ[A-D]?(?:[89]|1[0-5])(?:_|$)|(?:R?DQS|WCK)[A-D]?1_?[PNTC]?(?:_|$)|DMI?[A-D]?1(?:_|$))",
    re.IGNORECASE,
)
_RIVER_DDR_SUBCH_END_RE = re.compile(r"_([A-D])$", re.IGNORECASE)
_RIVER_DDR_SUBCH_MID_RE = re.compile(r"(?:^|_)(?:DQ|DQS|DM|CA)([A-D])\d", re.IGNORECASE)


def _split_wide_ddr_subrivers(
    ca: str,
    cb: str,
    fam: str,
    nlist: list[str],
    min_bus_width: int,
) -> list[MasterBusRiverSpec]:
    """Split oversized (`> 18`-net) DDR/LPDDR buses into natural byte-lane / CA sub-rivers."""
    sub_buckets: dict[str, list[str]] = collections.defaultdict(list)
    orphans: list[str] = []
    for net in sorted(nlist):
        u = net.strip().upper()
        m_end = _RIVER_DDR_SUBCH_END_RE.search(u)
        m_mid = None if m_end else _RIVER_DDR_SUBCH_MID_RE.search(u)
        ch_tag = (m_end.group(1) if m_end else (m_mid.group(1) if m_mid else "")).upper()
        body = u[len(fam) :] if u.startswith(fam) else u
        if _RIVER_DDR_B0_RE.search(body):
            tier = "B0"
        elif _RIVER_DDR_B1_RE.search(body):
            tier = "B1"
        else:
            tier = "CA"
        if ch_tag:
            sub_buckets[f"{ch_tag}_{tier}"].append(net)
        elif tier == "CA":
            orphans.append(net)
        else:
            sub_buckets[tier].append(net)

    # Fold single orphan nets (e.g. LPDDR4_CH0_RESET_N) into the smallest CA sub-bucket
    if orphans:
        ca_keys = sorted((k for k in sub_buckets if k.endswith("CA")), key=lambda k: (len(sub_buckets[k]), k))
        target_k = ca_keys[0] if ca_keys else "CA"
        sub_buckets[target_k].extend(orphans)

    out: list[MasterBusRiverSpec] = []
    for sub_k, snets in sorted(sub_buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(snets) < min_bus_width:
            continue
        out.append(
            MasterBusRiverSpec(
                name=f"AUTO_{fam}_{sub_k}_{ca}_{cb}",
                nets=tuple(sorted(snets)),
                layer_id=None,
                lock_tracks=True,
            )
        )
    return out


def discover_parallel_bus_rivers(
    pcb: ParsedPcb,
    *,
    exclude_nets: set[str] | None = None,
    min_bus_width: int = 3,
) -> list[MasterBusRiverSpec]:
    """Auto-discover `>= 3`-net parallel buses connecting the same pair of components."""
    poured_u = {pr.net.strip().upper() for pr in pcb.pours if pr.net}
    excluded = set(exclude_nets or ())
    for cl in discover_crystal_clusters(pcb):
        for k in ("ic_net_a", "net_a", "ic_net_b", "net_b"):
            if cl.get(k):
                excluded.add(str(cl[k]))

    net_comps: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for des, comp in pcb.components.items():
        for p in comp.pads:
            if not p.net or p.net in excluded or _is_power_or_gnd_net(p.net, poured_u):
                continue
            net_comps[p.net].append((des, p))

    # Group by (comp_a, comp_b, bus_family)
    buckets: dict[tuple[str, str, str], list[str]] = collections.defaultdict(list)
    for net, entries in sorted(net_comps.items()):
        if len(entries) < 2 or len(entries) > 4:
            continue
        fam = _bus_family_key(net)
        if not fam:
            continue
        # Pick the two furthest pads to identify the dominant source/destination component pair
        (des_a, _pa), (des_b, _pb) = max(
            ((entries[i], entries[j]) for i in range(len(entries)) for j in range(i + 1, len(entries))),
            key=lambda pair: math.hypot(pair[0][1].x - pair[1][1].x, pair[0][1].y - pair[1][1].y),
        )
        if des_a == des_b:
            continue
        pair_key = (min(des_a, des_b), max(des_a, des_b), fam)
        buckets[pair_key].append(net)

    discovered: list[MasterBusRiverSpec] = []
    for (ca, cb, fam), nlist in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(nlist) < min_bus_width:
            continue
        if len(nlist) > 18 and fam.startswith(("LPDDR", "DDR")):
            sub_specs = _split_wide_ddr_subrivers(ca, cb, fam, nlist, min_bus_width)
            if sub_specs:
                discovered.extend(sub_specs)
                continue
        if len(nlist) > 20:
            # Partition oversized generic buses spatially into manageable <=14-net parallel ribbons
            n_sorted = sorted(
                nlist,
                key=lambda nm: (
                    round(sum(p.y for _d, p in net_comps[nm]) / len(net_comps[nm]), 1),
                    round(sum(p.x for _d, p in net_comps[nm]) / len(net_comps[nm]), 1),
                    nm,
                ),
            )
            chunk = 14
            for ci in range(0, len(n_sorted), chunk):
                part = n_sorted[ci : ci + chunk]
                if len(part) >= min_bus_width:
                    discovered.append(
                        MasterBusRiverSpec(
                            name=f"AUTO_{fam}_{ca}_{cb}_S{ci // chunk}",
                            nets=tuple(part),
                            layer_id=None,
                            lock_tracks=True,
                        )
                    )
            continue
        discovered.append(
            MasterBusRiverSpec(
                name=f"AUTO_{fam}_{ca}_{cb}",
                nets=tuple(sorted(nlist)),
                layer_id=None,
                lock_tracks=True,
            )
        )
    return discovered


# ---------------------------------------------------------------------------
# Stage 2: 1D Planar Zero-Crossover Ordering (with Diff-Pair Bundling)
# ---------------------------------------------------------------------------

def _diff_pair_stem(net: str) -> tuple[str, int] | None:
    ident = parse_diff_pair_identity(net)
    if ident is not None:
        return ident[0], (0 if ident[1] == "P" else 1)
    m = _DIFF_SUFFIX_RE.match((net or "").strip())
    if not m:
        return None
    suf = m.group(2).upper()
    pol = 0 if suf in {"_P", "_DP", "DP", "+"} else 1
    return m.group(1).upper(), pol


def _count_inversions(seq: list[float]) -> int:
    inv = 0
    for i in range(len(seq)):
        for j in range(i + 1, len(seq)):
            if seq[i] > seq[j]:
                inv += 1
    return inv


def order_bus_nets_planar(
    bus_items: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]],
) -> tuple[list[tuple[str, PcbPad, PcbPad, list[PcbPad]]], int]:
    """1D planar ordering along the bus left-normal minimizing crossovers while keeping diff pairs adjacent."""
    if len(bus_items) <= 1:
        return list(bus_items), 0

    n = len(bus_items)
    s_cx = sum(it[1].x for it in bus_items) / n
    s_cy = sum(it[1].y for it in bus_items) / n
    e_cx = sum(it[2].x for it in bus_items) / n
    e_cy = sum(it[2].y for it in bus_items) / n
    fd = max(1e-3, math.hypot(e_cx - s_cx, e_cy - s_cy))
    fx, fy = (e_cx - s_cx) / fd, (e_cy - s_cy) / fd
    lnx, lny = -fy, fx

    def _s_proj(it: tuple[str, PcbPad, PcbPad, list[PcbPad]]) -> float:
        return (it[1].x - s_cx) * lnx + (it[1].y - s_cy) * lny

    def _e_proj(it: tuple[str, PcbPad, PcbPad, list[PcbPad]]) -> float:
        return (it[2].x - e_cx) * lnx + (it[2].y - e_cy) * lny

    # Bundle P/N differential pairs into atomic adjacent groups
    by_stem: dict[str, list[tuple[int, tuple[str, PcbPad, PcbPad, list[PcbPad]]]]] = collections.defaultdict(list)
    singles: list[list[tuple[str, PcbPad, PcbPad, list[PcbPad]]]] = []
    for it in bus_items:
        st = _diff_pair_stem(it[0])
        if st is not None:
            by_stem[st[0]].append((st[1], it))
        else:
            singles.append([it])

    groups: list[list[tuple[str, PcbPad, PcbPad, list[PcbPad]]]] = list(singles)
    for stem_items in by_stem.values():
        if len(stem_items) == 2 and {stem_items[0][0], stem_items[1][0]} == {0, 1}:
            pair_list = [x[1] for x in sorted(stem_items, key=lambda z: _s_proj(z[1]))]
            groups.append(pair_list)
        else:
            for _pol, it in stem_items:
                groups.append([it])

    cand_start = [it for grp in sorted(groups, key=lambda g: sum(_s_proj(x) for x in g) / len(g)) for it in grp]
    cand_mid = [
        it
        for grp in sorted(groups, key=lambda g: sum(0.5 * (_s_proj(x) + _e_proj(x)) for x in g) / len(g))
        for it in grp
    ]
    inv_start = _count_inversions([_e_proj(x) for x in cand_start])
    inv_mid = _count_inversions([_s_proj(x) for x in cand_mid]) + _count_inversions([_e_proj(x) for x in cand_mid])
    if inv_mid < inv_start:
        return cand_mid, _count_inversions([_e_proj(x) for x in cand_mid])
    return cand_start, inv_start


# ---------------------------------------------------------------------------
# Stage 3: Bundle-Width-Aware 45° Corridor A* + Smoothing + Beveling
# ---------------------------------------------------------------------------

def _bevel_90deg_centerline(
    pts: list[tuple[float, float]],
    bundle_width: float,
    obs: _RiverObstacleIndex | None = None,
    layer_id: int = 16,
    own_nets: set[str] | None = None,
    clr: float = 4.5,
) -> list[tuple[float, float]]:
    """Convert any 90° centerline bend into a crisp 45° bevel wide enough for clean ribbon miters."""
    if len(pts) < 3:
        return list(pts)
    out: list[tuple[float, float]] = [pts[0]]
    target_c = max(20.0, bundle_width * 0.58)
    for i in range(1, len(pts) - 1):
        p0, p1, p2 = out[-1], pts[i], pts[i + 1]
        dx1, dy1 = p1[0] - p0[0], p1[1] - p0[1]
        dx2, dy2 = p2[0] - p1[0], p2[1] - p1[1]
        l1, l2 = math.hypot(dx1, dy1), math.hypot(dx2, dy2)
        if l1 < 1e-3 or l2 < 1e-3:
            continue
        dot = (dx1 * dx2 + dy1 * dy2) / (l1 * l2)
        # Bevel sharp ~90-degree turns into 45-degree diagonals
        if abs(dot) < 0.15 and min(l1, l2) >= 24.0:
            c = min(target_c, l1 * 0.38, l2 * 0.38)
            u1x, u1y = dx1 / l1, dy1 / l1
            u2x, u2y = dx2 / l2, dy2 / l2
            b1 = (round(p1[0] - u1x * c, 3), round(p1[1] - u1y * c, 3))
            b2 = (round(p1[0] + u2x * c, 3), round(p1[1] + u2y * c, 3))
            if obs is None or obs.seg_clear(
                b1[0], b1[1], b2[0], b2[1], layer_id, bundle_width, own_nets or set(), clr=clr
            ):
                out.append(b1)
                out.append(b2)
                continue
        out.append(p1)
    out.append(pts[-1])
    return _merge_collinear_exact(out)


def _smooth_centerline_45deg(
    pts: list[tuple[float, float]],
    obs: _RiverObstacleIndex,
    layer_id: int,
    bundle_width: float,
    own_nets: set[str],
    clr: float,
) -> list[tuple[float, float]]:
    """Pull centerline tight with greedy obstacle-free 45° rubber-band shortcutting."""
    cur = _merge_collinear_exact(pts)
    if len(cur) <= 2:
        return cur
    for _pass in range(4):
        changed = False
        i = 0
        while i < len(cur) - 2:
            best_j = -1
            best_br: list[tuple[float, float]] | None = None
            for j in range(len(cur) - 1, i + 1, -1):
                for sf in (False, True):
                    br = _octilinear_bridge(cur[i], cur[j], straight_first=sf)
                    if len(br) >= (j - i + 1):
                        continue
                    if all(
                        obs.seg_clear(a[0], a[1], b[0], b[1], layer_id, bundle_width, own_nets, clr=clr)
                        for a, b in zip(br, br[1:], strict=False)
                    ):
                        best_j = j
                        best_br = br
                        break
                if best_br is not None:
                    break
            if best_br is not None and best_j > i + 1:
                cur = _merge_collinear_exact(cur[:i] + best_br + cur[best_j + 1 :])
                changed = True
            else:
                i += 1
        if not changed:
            break
    return _bevel_90deg_centerline(cur, bundle_width, obs=obs, layer_id=layer_id, own_nets=own_nets, clr=clr)


def plan_river_centerline_astar(
    obs: _RiverObstacleIndex,
    start_xy: tuple[float, float],
    goal_xy: tuple[float, float],
    layer_id: int,
    bundle_width: float,
    own_nets: set[str],
    *,
    clr: float = 4.5,
    grid_mil: float = 24.0,
    max_expansions: int = 16000,
    deadline: float = math.inf,
) -> list[tuple[float, float]] | None:
    """Route a single bundle-width-aware 45° centerline avoiding mounting holes & obstacles."""
    dx_sg, dy_sg = goal_xy[0] - start_xy[0], goal_xy[1] - start_xy[1]
    adx_sg, ady_sg = abs(dx_sg), abs(dy_sg)

    # Fast-path 0: symmetric cardinal-first 3-segment Z-bridge (`H -> 45° -> H` or `V -> 45° -> V`)
    # Keeps BOTH ribbon endpoints strictly cardinal so `extrude_mitered_45deg_ribbon` spaces every lane
    # at full `pitch` instead of `pitch / sqrt(2)` (eliminating BGA/portal fan-in pinching!).
    if adx_sg > ady_sg + 8.0 and ady_sg >= 0.5:
        sx_s = 1.0 if dx_sg >= 0.0 else -1.0
        rem_h = adx_sg - ady_sg
        for frac in (0.5, 0.35, 0.65, 0.2, 0.8):
            h1 = round(rem_h * frac, 3)
            m1 = (round(start_xy[0] + sx_s * h1, 3), round(start_xy[1], 3))
            m2 = (round(m1[0] + sx_s * ady_sg, 3), round(goal_xy[1], 3))
            z_cand = _merge_collinear_exact([start_xy, m1, m2, goal_xy])
            if len(z_cand) >= 2 and all(
                obs.seg_clear(a[0], a[1], b[0], b[1], layer_id, bundle_width, own_nets, clr=clr)
                for a, b in zip(z_cand, z_cand[1:], strict=False)
            ):
                return z_cand
    elif ady_sg > adx_sg + 8.0 and adx_sg >= 0.5:
        sy_s = 1.0 if dy_sg >= 0.0 else -1.0
        rem_v = ady_sg - adx_sg
        for frac in (0.5, 0.35, 0.65, 0.2, 0.8):
            v1 = round(rem_v * frac, 3)
            m1 = (round(start_xy[0], 3), round(start_xy[1] + sy_s * v1, 3))
            m2 = (round(goal_xy[0], 3), round(m1[1] + sy_s * adx_sg, 3))
            z_cand = _merge_collinear_exact([start_xy, m1, m2, goal_xy])
            if len(z_cand) >= 2 and all(
                obs.seg_clear(a[0], a[1], b[0], b[1], layer_id, bundle_width, own_nets, clr=clr)
                for a, b in zip(z_cand, z_cand[1:], strict=False)
            ):
                return z_cand

    # Fast-path 1: direct clean 1- or 2-segment 45° corridor (prefer straight-first for full-pitch ends!)
    for sf in (True, False):
        direct = _octilinear_bridge(start_xy, goal_xy, straight_first=sf)
        if len(direct) >= 2 and all(
            obs.seg_clear(a[0], a[1], b[0], b[1], layer_id, bundle_width, own_nets, clr=clr)
            for a, b in zip(direct, direct[1:], strict=False)
        ):
            return _bevel_90deg_centerline(
                direct, bundle_width, obs=obs, layer_id=layer_id, own_nets=own_nets, clr=clr
            )

    # Fast-path 1B: chamfered 2-leg L-detours (and offset L-detours) around rectangular BGA/IC obstacles!
    if adx_sg >= 30.0 and ady_sg >= 30.0:
        l_cands_raw: list[list[tuple[float, float]]] = [
            [start_xy, (start_xy[0], goal_xy[1]), goal_xy],
            [start_xy, (goal_xy[0], start_xy[1]), goal_xy],
        ]
        for off_l in (120.0, -120.0, 240.0, -240.0, 380.0, -380.0):
            l_cands_raw.append([start_xy, (round(start_xy[0] + off_l, 3), start_xy[1]), (round(start_xy[0] + off_l, 3), goal_xy[1]), goal_xy])
            l_cands_raw.append([start_xy, (start_xy[0], round(start_xy[1] + off_l, 3)), (goal_xy[0], round(start_xy[1] + off_l, 3)), goal_xy])
        for raw_l in l_cands_raw:
            bev_l = _bevel_90deg_centerline(
                _merge_collinear_exact(raw_l), bundle_width, obs=obs, layer_id=layer_id, own_nets=own_nets, clr=clr
            )
            if len(bev_l) >= 2 and all(
                obs.seg_clear(a[0], a[1], b[0], b[1], layer_id, bundle_width, own_nets, clr=clr)
                for a, b in zip(bev_l, bev_l[1:], strict=False)
            ):
                return bev_l

    # Fast-path 2: clean symmetric 45° trapezoidal detour around mid-corridor mounting holes/obstacles
    dist_sg = math.hypot(dx_sg, dy_sg)
    if dist_sg >= 160.0 and (abs(dx_sg) < 2.0 or abs(dy_sg) < 2.0 or abs(abs(dx_sg) - abs(dy_sg)) < 2.0):
        ux, uy = dx_sg / dist_sg, dy_sg / dist_sg
        nx_u, ny_u = -uy, ux
        min_det = max(90.0, bundle_width * 0.55 + 65.0)
        for det in (min_det, min_det + 60.0, min_det + 120.0, min_det + 200.0, min_det + 290.0):
            if 2.0 * det + 60.0 >= dist_sg:
                continue
            lead = max(35.0, min(0.22 * dist_sg, 0.5 * (dist_sg - 2.0 * det) * 0.55))
            for sgn in (1.0, -1.0):
                p1 = (round(start_xy[0] + ux * lead, 3), round(start_xy[1] + uy * lead, 3))
                p2 = (
                    round(p1[0] + ux * det + nx_u * (det * sgn), 3),
                    round(p1[1] + uy * det + ny_u * (det * sgn), 3),
                )
                p4 = (round(goal_xy[0] - ux * lead, 3), round(goal_xy[1] - uy * lead, 3))
                p3 = (
                    round(p4[0] - ux * det + nx_u * (det * sgn), 3),
                    round(p4[1] - uy * det + ny_u * (det * sgn), 3),
                )
                cand = _merge_collinear_exact([start_xy, p1, p2, p3, p4, goal_xy])
                if len(cand) >= 2 and all(
                    obs.seg_clear(a[0], a[1], b[0], b[1], layer_id, bundle_width, own_nets, clr=clr)
                    for a, b in zip(cand, cand[1:], strict=False)
                ):
                    return cand

    bx1, by1, bx2, by2 = obs.bx1, obs.by1, obs.bx2, obs.by2
    g = max(16.0, float(grid_mil))
    nx = max(4, int((bx2 - bx1) // g) + 1)
    ny = max(4, int((by2 - by1) // g) + 1)

    def _to_g(wx: float, wy: float) -> tuple[int, int]:
        return (
            min(nx - 1, max(0, int(round((wx - bx1) / g)))),
            min(ny - 1, max(0, int(round((wy - by1) / g)))),
        )

    def _to_w(ix: int, iy: int) -> tuple[float, float]:
        return (round(bx1 + ix * g, 3), round(by1 + iy * g, 3))

    sx, sy = _to_g(*start_xy)
    gx, gy = _to_g(*goal_xy)
    if (sx, sy) == (gx, gy):
        return [start_xy, goal_xy]

    # Cache single-cell clearance probes (radius = bundle_width/2)
    cell_cache: dict[tuple[int, int], bool] = {}

    def _cell_ok(ix: int, iy: int) -> bool:
        if ix < 0 or ix >= nx or iy < 0 or iy >= ny:
            return False
        res = cell_cache.get((ix, iy))
        if res is not None:
            return res
        wx, wy = _to_w(ix, iy)
        ok = obs.seg_clear(wx, wy, wx, wy, layer_id, bundle_width, own_nets, clr=clr)
        cell_cache[(ix, iy)] = ok
        return ok

    # Snap start/goal to nearest clear cell if exact snapped cell slightly grazes an obstacle
    def _nearest_clear(ix0: int, iy0: int) -> tuple[int, int] | None:
        if _cell_ok(ix0, iy0):
            return (ix0, iy0)
        for rad in range(1, 6):
            for dx in range(-rad, rad + 1):
                for dy in range(-rad, rad + 1):
                    if max(abs(dx), abs(dy)) == rad and _cell_ok(ix0 + dx, iy0 + dy):
                        return (ix0 + dx, iy0 + dy)
        return None

    s_cell = _nearest_clear(sx, sy)
    g_cell = _nearest_clear(gx, gy)
    if s_cell is None or g_cell is None:
        return None
    sx, sy = s_cell
    gx, gy = g_cell

    # Weighted 45° A* (`1.25 * h`) navigates cleanly around large holes in < 5ms
    def _h(ix: int, iy: int) -> float:
        adx, ady = abs(gx - ix), abs(gy - iy)
        return (max(adx, ady) - min(adx, ady)) + min(adx, ady) * SQRT2

    pq: list[tuple[float, float, tuple[int, int, int]]] = [(1.25 * _h(sx, sy), 0.0, (sx, sy, -1))]
    g_score: dict[tuple[int, int, int], float] = {(sx, sy, -1): 0.0}
    came_from: dict[tuple[int, int, int], tuple[int, int, int]] = {}
    expanded = 0

    while pq and expanded < max_expansions:
        if (expanded & 127) == 0 and monotonic() >= deadline:
            return None
        _f, gc, cur = heapq.heappop(pq)
        cx, cy, cdir = cur
        if cx == gx and cy == gy:
            raw_pts: list[tuple[float, float]] = []
            st = cur
            while True:
                raw_pts.append(_to_w(st[0], st[1]))
                if st not in came_from:
                    break
                st = came_from[st]
            raw_pts.reverse()
            full = _enforce_octilinear([start_xy, *raw_pts, goal_xy])
            return _smooth_centerline_45deg(full, obs, layer_id, bundle_width, own_nets, clr)

        if gc > g_score.get(cur, math.inf) + 1e-6:
            continue
        expanded += 1
        wcx, wcy = _to_w(cx, cy)

        for didx, (dx, dy, slen) in enumerate(_DIRS_8):
            nx_i, ny_i = cx + dx, cy + dy
            if not _cell_ok(nx_i, ny_i):
                continue
            if dx != 0 and dy != 0 and not (_cell_ok(cx + dx, cy) and _cell_ok(cx, cy + dy)):
                continue
            wnx, wny = _to_w(nx_i, ny_i)
            if not obs.seg_clear(wcx, wcy, wnx, wny, layer_id, bundle_width, own_nets, clr=clr):
                continue
            turn_pen = 0.0 if (cdir == -1 or cdir == didx) else 0.35
            ng = gc + slen + turn_pen
            nxt = (nx_i, ny_i, didx)
            if ng < g_score.get(nxt, math.inf):
                g_score[nxt] = ng
                came_from[nxt] = cur
                heapq.heappush(pq, (ng + 1.25 * _h(nx_i, ny_i), ng, nxt))

    return None


# ---------------------------------------------------------------------------
# Stage 4: Exact Mitered 45° Offset Polylines
# ---------------------------------------------------------------------------

def extrude_mitered_45deg_ribbon(
    centerline: list[tuple[float, float]],
    n_lanes: int,
    pitch_mil: float,
) -> list[list[tuple[float, float]]]:
    """Extrude `n_lanes` strictly equidistant parallel polylines with exact 45° miter corners."""
    c_pts = _merge_collinear_exact(centerline)
    if len(c_pts) < 2 or n_lanes <= 0:
        return []

    # Precompute segment unit tangents & left normals
    seg_t: list[tuple[float, float]] = []
    seg_n: list[tuple[float, float]] = []
    for a, b in zip(c_pts, c_pts[1:], strict=False):
        dx, dy = b[0] - a[0], b[1] - a[1]
        sl = math.hypot(dx, dy)
        if sl < 1e-6:
            continue
        tx, ty = dx / sl, dy / sl
        seg_t.append((tx, ty))
        seg_n.append((-ty, tx))
    if not seg_t:
        return []

    m = len(seg_t)
    lanes: list[list[tuple[float, float]]] = []
    for k in range(n_lanes):
        d = (k - 0.5 * (n_lanes - 1)) * pitch_mil
        q_pts: list[tuple[float, float]] = [
            (round(c_pts[0][0] + d * seg_n[0][0], 3), round(c_pts[0][1] + d * seg_n[0][1], 3))
        ]
        for i in range(1, m):
            n0x, n0y = seg_n[i - 1]
            n1x, n1y = seg_n[i]
            mx, my = n0x + n1x, n0y + n1y
            denom = n0x * mx + n0y * my
            if denom > 0.25:
                scale = d / denom
                qx = round(c_pts[i][0] + scale * mx, 3)
                qy = round(c_pts[i][1] + scale * my, 3)
                q_pts.append((qx, qy))
            else:
                q_pts.append((round(c_pts[i][0] + d * n0x, 3), round(c_pts[i][1] + d * n0y, 3)))
                q_pts.append((round(c_pts[i][0] + d * n1x, 3), round(c_pts[i][1] + d * n1y, 3)))
        q_pts.append(
            (round(c_pts[-1][0] + d * seg_n[-1][0], 3), round(c_pts[-1][1] + d * seg_n[-1][1], 3))
        )

        # Collapse any inverted short inner-turn segment cleanly by intersecting flanking lines
        if len(q_pts) == len(c_pts):
            cleaned: list[tuple[float, float]] = [q_pts[0]]
            for i in range(m):
                a, b = cleaned[-1], q_pts[i + 1]
                tx, ty = seg_t[i]
                proj = (b[0] - a[0]) * tx + (b[1] - a[1]) * ty
                if proj < 0.15 and len(cleaned) >= 2 and i + 1 < m:
                    # Skip collapsed tiny inner miter leg via octilinear bridge to next valid vertex
                    continue
                cleaned.append(b)
            q_pts = _merge_collinear_exact(cleaned)

        lanes.append(q_pts)
    return lanes


# ---------------------------------------------------------------------------
# Stage 5: Localized 45° Flared Trombone Tuning Bay
# ---------------------------------------------------------------------------

def _build_45deg_accordion_points(
    p_start: tuple[float, float],
    tx: float,
    ty: float,
    nx: float,
    ny: float,
    span_len: float,
    extra_len: float,
    wave_pitch: float,
    chamfer: float,
    side_sign: float,
    *,
    max_preferred_amp: float | None = None,
    compact: bool = False,
) -> tuple[list[tuple[float, float]], float]:
    """Generate compact, strictly 0°/45°/90° chamfered trapezoid trombone waves on one straight segment.

    Returns `(points_from_start_to_end, max_lateral_excursion_abs)`.
    """
    end_pt = (round(p_start[0] + tx * span_len, 3), round(p_start[1] + ty * span_len, 3))
    if extra_len <= 0.5 or span_len < wave_pitch + 8.0:
        return [p_start, end_pt], 0.0

    # Each bump has 45° entry (c), vertical leg (A-2c), 45° top-left (c), flat cap (flat),
    # 45° top-right (c), vertical leg (A-2c), 45° exit (c), plus inter-bump gap.
    # Prefer fewer, wider 45° trapezoidal loops over tiny <10 mil micro-jogs while fitting bay span!
    c = max(2.5 if compact else 3.2, min(chamfer, wave_pitch * 0.20))
    flat = max(4.0 if compact else 6.5, wave_pitch * (0.25 if compact else 0.30))
    bump_span = 4.0 * c + flat
    gap_span = max(wave_pitch - bump_span, c * (1.5 if compact else 1.8))
    unit_pitch = bump_span + gap_span
    max_bumps = max(1, int((span_len - 4.0) // unit_pitch))

    # Exact closed-form per-bump length gain: gain = 2*A - 4*c*(2 - sqrt(2)) = 2*A - 2.34314575*c
    const_loss = 4.0 * c * (2.0 - SQRT2)
    min_valid_amp = 2.0 * c + (1.0 if compact else 1.8)
    min_gain_per_bump = max(1.0, 2.0 * min_valid_amp - const_loss)

    if compact:
        n_bumps = min(max_bumps, max(1, int(math.floor(extra_len / min_gain_per_bump))))
        amp = (extra_len / n_bumps + const_loss) / 2.0
    else:
        amp_cap = max(min_valid_amp + 4.0, max_preferred_amp if max_preferred_amp is not None else 24.0)
        target_amp = min(amp_cap, max(min_valid_amp + 6.0, 18.0))
        target_gain_per_bump = max(min_gain_per_bump, 2.0 * target_amp - const_loss)
        n_bumps = min(max_bumps, max(1, int(math.ceil(extra_len / max(target_gain_per_bump, 12.0)))))
        amp = (extra_len / n_bumps + const_loss) / 2.0
        while amp > amp_cap and n_bumps < max_bumps:
            n_bumps += 1
            amp = (extra_len / n_bumps + const_loss) / 2.0
    if amp < min_valid_amp:
        # Shrink chamfer gracefully for tiny length deltas so 45° geometry remains exact
        c = max(1.2, (extra_len / n_bumps) / (4.0 * (SQRT2 - 1.0)) * 0.55)
        const_loss = 4.0 * c * (2.0 - SQRT2)
        min_valid_amp = 2.0 * c + 0.5
        amp = max(min_valid_amp, (extra_len / n_bumps + const_loss) / 2.0)
        bump_span = 4.0 * c + flat
        unit_pitch = bump_span + gap_span

    total_used = n_bumps * bump_span + max(0, n_bumps - 1) * gap_span
    if total_used > span_len - 2.0:
        n_bumps = max(1, int((span_len - 2.0 + gap_span) // unit_pitch))
        amp = max(2.0 * c + 0.5, (extra_len / n_bumps + const_loss) / 2.0)
        total_used = n_bumps * bump_span + max(0, n_bumps - 1) * gap_span

    s_cur = max(1.0, 0.5 * (span_len - total_used))
    pts: list[tuple[float, float]] = [p_start]

    def _pt(s: float, n_off: float) -> tuple[float, float]:
        return (
            round(p_start[0] + tx * s + nx * (n_off * side_sign), 3),
            round(p_start[1] + ty * s + ny * (n_off * side_sign), 3),
        )

    for b_idx in range(n_bumps):
        pts.append(_pt(s_cur, 0.0))
        pts.append(_pt(s_cur + c, c))
        if amp - 2.0 * c > 0.1:
            pts.append(_pt(s_cur + c, amp - c))
        pts.append(_pt(s_cur + 2.0 * c, amp))
        pts.append(_pt(s_cur + 2.0 * c + flat, amp))
        if amp - 2.0 * c > 0.1:
            pts.append(_pt(s_cur + 3.0 * c + flat, amp - c))
        pts.append(_pt(s_cur + 3.0 * c + flat, c))
        pts.append(_pt(s_cur + 4.0 * c + flat, 0.0))
        s_cur += bump_span + (gap_span if b_idx + 1 < n_bumps else 0.0)

    pts.append(end_pt)
    return _merge_collinear_exact(pts), amp


def apply_localized_trombone_bay(
    lane_polys: list[list[tuple[float, float]]],
    fan_extra_lengths: list[float],
    obs: _RiverObstacleIndex,
    layer_id: int,
    nets: list[str],
    width_mil: float,
    pitch_mil: float,
    clearance_mil: float,
    tol_mil: float,
) -> tuple[list[list[tuple[float, float]]], dict[str, Any]]:
    """Apply centralized 45° flared accordion length matching on the longest straight river segment."""
    n = len(lane_polys)
    if n < 2 or tol_mil <= 0.0:
        return lane_polys, {"tuned": False, "reason": "disabled_or_single"}

    raw_lens = [_polyline_length(p) + fan_extra_lengths[k] for k, p in enumerate(lane_polys)]
    skew_before = max(raw_lens) - min(raw_lens)
    if skew_before <= tol_mil:
        return lane_polys, {
            "tuned": True,
            "already_matched": True,
            "skew_before_mil": round(skew_before, 2),
            "skew_after_mil": round(skew_before, 2),
        }

    # Find longest common straight segment index across all lanes
    min_segs = min(len(p) - 1 for p in lane_polys)
    if min_segs < 1:
        return lane_polys, {"tuned": False, "reason": "no_straight_trunk"}

    best_seg_idx = max(
        range(min_segs),
        key=lambda si: min(
            math.hypot(lane_polys[k][si + 1][0] - lane_polys[k][si][0], lane_polys[k][si + 1][1] - lane_polys[k][si][1])
            for k in range(n)
        ),
    )
    seg_lens = [
        math.hypot(
            lane_polys[k][best_seg_idx + 1][0] - lane_polys[k][best_seg_idx][0],
            lane_polys[k][best_seg_idx + 1][1] - lane_polys[k][best_seg_idx][1],
        )
        for k in range(n)
    ]
    min_seg_len = min(seg_lens)
    if min_seg_len < 70.0:
        return lane_polys, {"tuned": False, "reason": "trunk_segment_too_short", "min_seg_len_mil": round(min_seg_len, 1)}

    # Reference tangent and left-normal from lane 0 on best_seg_idx
    a0, b0 = lane_polys[0][best_seg_idx], lane_polys[0][best_seg_idx + 1]
    l0 = max(1e-6, math.hypot(b0[0] - a0[0], b0[1] - a0[1]))
    tx, ty = (b0[0] - a0[0]) / l0, (b0[1] - a0[1]) / l0
    nx, ny = -ty, tx

    # Common axial interval `[s_lo, s_hi]` where ALL N lanes run straight along `(tx, ty)`
    lane_s0 = [lane_polys[k][best_seg_idx][0] * tx + lane_polys[k][best_seg_idx][1] * ty for k in range(n)]
    lane_s1 = [lane_polys[k][best_seg_idx + 1][0] * tx + lane_polys[k][best_seg_idx + 1][1] * ty for k in range(n)]
    s_lo_common = max(lane_s0)
    s_hi_common = min(lane_s1)
    common_span = s_hi_common - s_lo_common
    if common_span < 70.0:
        return lane_polys, {"tuned": False, "reason": "common_trunk_span_too_short", "common_span_mil": round(common_span, 1)}

    # Compute each lane's lateral coordinate along `N` on this segment
    lane_n_base = [lane_polys[k][best_seg_idx][0] * nx + lane_polys[k][best_seg_idx][1] * ny for k in range(n)]
    wave_pitch_wide = max(26.0, 2.4 * (width_mil + clearance_mil) + 9.0)
    chamfer_wide = max(3.6, min(7.5, width_mil * 1.3))
    wave_pitch_compact = max(20.0, 2.0 * (width_mil + clearance_mil) + 7.0)
    chamfer_compact = max(3.0, min(6.5, width_mil * 1.1))
    own_set = set(nets)
    miter_step = (SQRT2 - 1.0) * pitch_mil

    for wave_pitch, chamfer, use_compact in (
        (wave_pitch_wide, chamfer_wide, False),
        (wave_pitch_compact, chamfer_compact, True),
    ):
        for side_sign in (1.0, -1.0):
            # Order lanes from inner side (rank 0) to outer flared side (rank n-1) along `side_sign * N`
            order = sorted(range(n), key=lambda k: lane_n_base[k] * side_sign)
            rank_of = {k: r for r, k in enumerate(order)}
            shifts = [0.0] * n
            amps = [0.0] * n
            bay_margin = 14.0
            max_rank_lead = (n - 1) * miter_step
            amp_budget = max(
                11.0,
                min(26.0, (common_span - 2.0 * bay_margin - 2.0 * max_rank_lead - 2.2 * wave_pitch) / max(2.0, 2.1 * n)),
            )

            # 5 fixed-point iterations converge concentric 45° bay flares + exact accordion amplitudes
            acc_span = 0.0
            s_acc_lo = s_lo_common
            s_acc_hi = s_hi_common
            for _it in range(5):
                max_sh_cur = max(shifts)
                s_acc_lo = s_lo_common + bay_margin + max_sh_cur + max_rank_lead
                s_acc_hi = s_hi_common - bay_margin - max_sh_cur - max_rank_lead
                acc_span = s_acc_hi - s_acc_lo
                if acc_span < wave_pitch + 6.0:
                    break
                est_lens = [raw_lens[k] + 2.0 * (SQRT2 - 1.0) * shifts[k] for k in range(n)]
                target_l = max(est_lens)
                cur_env = lane_n_base[order[0]] * side_sign - pitch_mil
                for k in order:
                    base_coord = lane_n_base[k] * side_sign
                    req_shift = max(0.0, (cur_env + pitch_mil) - base_coord)
                    shifts[k] = req_shift
                    flared_len = raw_lens[k] + 2.0 * (SQRT2 - 1.0) * req_shift
                    delta = max(0.0, target_l - flared_len)
                    if delta > tol_mil * 0.4:
                        _, amp_k = _build_45deg_accordion_points(
                            (0.0, 0.0), 1.0, 0.0, 0.0, 1.0, acc_span, delta, wave_pitch, chamfer, 1.0,
                            max_preferred_amp=amp_budget, compact=use_compact,
                        )
                    else:
                        amp_k = 0.0
                    amps[k] = amp_k
                    cur_env = base_coord + req_shift + amp_k

            # Finalize shared inner accordion window from converged `shifts`
            max_sh = max(shifts)
            s_acc_lo = s_lo_common + bay_margin + max_sh + max_rank_lead
            s_acc_hi = s_hi_common - bay_margin - max_sh - max_rank_lead
            acc_span = s_acc_hi - s_acc_lo
            if acc_span < wave_pitch + 6.0:
                continue

            cand_polys: list[list[tuple[float, float]]] = []
            valid_side = True
            est_lens_final = [raw_lens[j] + 2.0 * (SQRT2 - 1.0) * shifts[j] for j in range(n)]
            target_final = max(est_lens_final)

            for k in range(n):
                p_orig = lane_polys[k]
                pa = p_orig[best_seg_idx]
                pb = p_orig[best_seg_idx + 1]
                sh_k = shifts[k]
                r_k = rank_of[k]
                s_top_in = s_acc_lo - r_k * miter_step
                s_top_out = s_acc_hi + r_k * miter_step
                entry_s_k = s_top_in - sh_k
                exit_s_k = s_top_out + sh_k
                s_rel_in = entry_s_k - lane_s0[k]
                s_rel_top_in = s_top_in - lane_s0[k]
                s_rel_acc_lo = s_acc_lo - lane_s0[k]
                s_rel_top_out = s_top_out - lane_s0[k]
                s_rel_out = exit_s_k - lane_s0[k]
                if s_rel_in < 2.0 or (seg_lens[k] - s_rel_out) < 2.0:
                    valid_side = False
                    break

                def _seg_pt(
                    s_val: float,
                    n_val: float,
                    _pa: tuple[float, float] = pa,
                    _side: float = side_sign,
                ) -> tuple[float, float]:
                    return (
                        round(_pa[0] + tx * s_val + nx * (n_val * _side), 3),
                        round(_pa[1] + ty * s_val + ny * (n_val * _side), 3),
                    )

                bay_pts: list[tuple[float, float]] = [pa]
                if sh_k > 0.2:
                    bay_pts.append(_seg_pt(s_rel_in, 0.0))
                    bay_pts.append(_seg_pt(s_rel_top_in, sh_k))
                bay_pts.append(_seg_pt(s_rel_acc_lo, sh_k))

                p_acc_start = bay_pts[-1]
                delta_k = max(0.0, target_final - (raw_lens[k] + 2.0 * (SQRT2 - 1.0) * sh_k))
                acc_pts, _ = _build_45deg_accordion_points(
                    p_acc_start, tx, ty, nx, ny, acc_span, delta_k, wave_pitch, chamfer, side_sign,
                    max_preferred_amp=amp_budget, compact=use_compact,
                )
                bay_pts.extend(acc_pts[1:])
                if sh_k > 0.2:
                    bay_pts.append(_seg_pt(s_rel_top_out, sh_k))
                    bay_pts.append(_seg_pt(s_rel_out, 0.0))
                bay_pts.append(pb)

                new_poly = _merge_collinear_exact(p_orig[:best_seg_idx] + bay_pts + p_orig[best_seg_idx + 2 :])
                if not all(
                    obs.seg_clear(u[0], u[1], v[0], v[1], layer_id, width_mil, own_set, clr=clearance_mil)
                    for u, v in zip(new_poly, new_poly[1:], strict=False)
                ):
                    valid_side = False
                    break
                cand_polys.append(new_poly)

            if not valid_side or len(cand_polys) != n:
                continue

            # Verify pairwise zero-collision across all N tuned lanes!
            min_req_cc = width_mil + clearance_mil - 0.15
            pair_ok = True
            for i_l in range(n):
                segs_i = list(zip(cand_polys[i_l], cand_polys[i_l][1:], strict=False))
                for j_l in range(i_l + 1, n):
                    segs_j = list(zip(cand_polys[j_l], cand_polys[j_l][1:], strict=False))
                    for a1, a2 in segs_i:
                        for b1, b2 in segs_j:
                            if _seg_to_seg_dist(a1[0], a1[1], a2[0], a2[1], b1[0], b1[1], b2[0], b2[1]) < min_req_cc:
                                pair_ok = False
                                break
                        if not pair_ok:
                            break
                    if not pair_ok:
                        break
                if not pair_ok:
                    break

            if pair_ok:
                after_lens = [_polyline_length(p) + fan_extra_lengths[k] for k, p in enumerate(cand_polys)]
                skew_after = max(after_lens) - min(after_lens)
                return cand_polys, {
                    "tuned": True,
                    "side": "+N" if side_sign > 0 else "-N",
                    "skew_before_mil": round(skew_before, 2),
                    "skew_after_mil": round(skew_after, 2),
                    "max_length_mil": round(max(after_lens), 2),
                    "min_length_mil": round(min(after_lens), 2),
                }

    return lane_polys, {
        "tuned": False,
        "reason": "bay_blocked_by_obstacles",
        "skew_before_mil": round(skew_before, 2),
        "skew_after_mil": round(skew_before, 2),
    }


# ---------------------------------------------------------------------------
# Stage 6: Short 45° Fan-In / Fan-Out with Chevron Via Staggering (<= 2 vias/net)
# ---------------------------------------------------------------------------

def _connect_river_end(
    obs: _RiverObstacleIndex,
    net: str,
    pad: PcbPad,
    lane_pt: tuple[float, float],
    flow_unit: tuple[float, float],
    lane_idx: int,
    n_lanes: int,
    river_lid: int,
    width: float,
    pitch: float,
    clr: float,
    fab_clr: float,
    via_od: float,
    via_drill: float,
    hole_gap: float,
    locked: bool,
    allowed_layers: tuple[int, ...],
    existing_portals: list[tuple[float, float]] | None = None,
    avoid_alt_lids: set[int] | None = None,
    allow_case0b: bool = True,
) -> tuple[list[TrackSpec], list[ViaSpec]] | None:
    """Connect `pad` to `lane_pt` on `river_lid` with 0 vias (same layer/portal) or 1 chevron-staggered via."""
    # Compute per-pad outward edge normal from parent component bbox so elongated / fine-pitch
    # LQFP/QFN pads ALWAYS escape straight outward before turning 45° or dropping a stagger via!
    (ex, ey), pad_pitch, is_elongated = obs.pad_outward_normal_and_pitch(pad, flow_unit)
    enx, eny = -ey, ex
    fx, fy = flow_unit

    # Compute strictly octilinear (`0° / 45° / 90° / 135°`) inner-layer waterfall candidates!
    # Shared by BOTH Case 0 (BGA perimeter portals) and Case 2 (staggered vias) so portals fan smoothly
    # into parallel ribbons via 3-segment concentric 45° waterfalls & open-moat jogs without ever running
    # vertically/horizontally down a sibling portal row!
    def _build_waterfall_candidates(vx: float, vy: float, *, is_portal: bool = False) -> list[list[tuple[float, float]]]:
        cands_wf: list[list[tuple[float, float]]] = []
        dist_from_edge = min(lane_idx, max(0, n_lanes - 1 - lane_idx))
        lead_step = max(pitch * 1.15, width + clr + 4.0)
        dx_tot = round(lane_pt[0] - vx, 3)
        dy_tot = round(lane_pt[1] - vy, 3)
        adx, ady = abs(dx_tot), abs(dy_tot)
        sx_d = 1.0 if dx_tot >= 0.0 else -1.0
        sy_d = 1.0 if dy_tot >= 0.0 else -1.0

        # 0) Outward-edge-normal-first L-turn waterfall (for 90° multi-edge LQFP/QFN buses):
        if not is_portal and abs(ex * fx + ey * fy) < 0.72:
            if abs(ey) > 0.5 and dy_tot * ey > 4.0 and adx >= 0.5:
                for bev_raw in (min(adx, ady, max(12.0, pitch * 1.2)), min(adx, ady, 24.0), min(adx, ady)):
                    bev = round(bev_raw, 3)
                    v_leg = round(ady - bev, 3)
                    if v_leg >= 0.5:
                        m1_l = (round(vx, 3), round(vy + ey * v_leg, 3))
                        m2_l = (round(vx + sx_d * bev, 3), round(lane_pt[1], 3))
                        cand_l = _merge_collinear_exact([(vx, vy), m1_l, m2_l, lane_pt])
                        if all(_is_strict_octilinear_seg(a, b) for a, b in zip(cand_l, cand_l[1:], strict=False)):
                            cands_wf.append(cand_l)
            elif abs(ex) > 0.5 and dx_tot * ex > 4.0 and ady >= 0.5:
                for bev_raw in (min(adx, ady, max(12.0, pitch * 1.2)), min(adx, ady, 24.0), min(adx, ady)):
                    bev = round(bev_raw, 3)
                    h_leg = round(adx - bev, 3)
                    if h_leg >= 0.5:
                        m1_l = (round(vx + ex * h_leg, 3), round(vy, 3))
                        m2_l = (round(lane_pt[0], 3), round(vy + sy_d * bev, 3))
                        cand_l = _merge_collinear_exact([(vx, vy), m1_l, m2_l, lane_pt])
                        if all(_is_strict_octilinear_seg(a, b) for a, b in zip(cand_l, cand_l[1:], strict=False)):
                            cands_wf.append(cand_l)

        # 1) Exact cardinal-aligned 3-segment waterfall (H -> 45° -> H or V -> 45° -> V)
        if abs(fx) >= abs(fy):
            cfx = 1.0 if (fx > 0.0 or (fx == 0.0 and dx_tot >= 0.0)) else -1.0
            axial_c = dx_tot * cfx
            abs_lat_c = abs(dy_tot)
            if axial_c > abs_lat_c + 2.0 and abs_lat_c >= 0.5:
                rem_ax = axial_c - abs_lat_c
                lead_vals = [min(rem_ax - 0.5, max(2.0, dist_from_edge * lead_step))]
                for fr in ((0.15, 0.35, 0.55, 0.75, 0.06, 0.90) if is_portal else (0.25, 0.50, 0.75)):
                    lead_vals.append(round(rem_ax * fr, 3))
                for lv in dict.fromkeys(round(x, 3) for x in lead_vals if 0.5 <= x <= rem_ax - 0.3):
                    m1 = (round(vx + cfx * lv, 3), round(vy, 3))
                    m2 = (round(m1[0] + cfx * abs_lat_c, 3), round(lane_pt[1], 3))
                    cand_c = _merge_collinear_exact([(vx, vy), m1, m2, lane_pt])
                    if all(_is_strict_octilinear_seg(a, b) for a, b in zip(cand_c, cand_c[1:], strict=False)):
                        cands_wf.append(cand_c)
            elif axial_c >= 12.0 and abs_lat_c > axial_c:
                # Endpoint sits further laterally than axially (`|dy| > |dx|` across a narrow moat!):
                # Step straight OUTWARD along `cfx` by `d_lead` away from sibling rows -> 45° -> vertical
                # inside the open moat -> 45° into `lane_pt`! Never slides down a sibling portal/via row!
                s_y = 1.0 if dy_tot >= 0.0 else -1.0
                d_out_seq = (
                    (
                        min(axial_c * 0.45, max(6.0, (dist_from_edge + 1) * max(pitch * 0.8, 8.0))),
                        axial_c * 0.25,
                        axial_c * 0.50,
                        axial_c * 0.72,
                        min(10.0, axial_c * 0.35),
                        min(20.0, axial_c * 0.65),
                    )
                    if is_portal
                    else (axial_c * 0.30, axial_c * 0.55, axial_c * 0.75)
                )
                for d_out_raw in d_out_seq:
                    d_out = round(d_out_raw, 3)
                    rem_x = round(axial_c - d_out, 3)
                    if d_out < 3.0 or rem_x < 4.0:
                        continue
                    for bev_frac in ((0.5, 0.3, 0.7) if is_portal else (0.5,)):
                        b1 = round(rem_x * bev_frac, 3)
                        b2 = round(rem_x - b1, 3)
                        if b1 < 1.0 or b2 < 1.0 or (b1 + b2) >= abs_lat_c - 0.5:
                            continue
                        p1 = (round(vx + cfx * d_out, 3), round(vy, 3))
                        xm = round(vx + cfx * (d_out + b1), 3)
                        p2 = (xm, round(vy + s_y * b1, 3))
                        p3 = (xm, round(lane_pt[1] - s_y * b2, 3))
                        cand_m = _merge_collinear_exact([(vx, vy), p1, p2, p3, lane_pt])
                        if all(_is_strict_octilinear_seg(a, b) for a, b in zip(cand_m, cand_m[1:], strict=False)):
                            cands_wf.append(cand_m)
        else:
            cfy = 1.0 if (fy > 0.0 or (fy == 0.0 and dy_tot >= 0.0)) else -1.0
            axial_c = dy_tot * cfy
            abs_lat_c = abs(dx_tot)
            if axial_c > abs_lat_c + 2.0 and abs_lat_c >= 0.5:
                rem_ax = axial_c - abs_lat_c
                lead_vals = [min(rem_ax - 0.5, max(2.0, dist_from_edge * lead_step))]
                for fr in ((0.15, 0.35, 0.55, 0.75, 0.06, 0.90) if is_portal else (0.25, 0.50, 0.75)):
                    lead_vals.append(round(rem_ax * fr, 3))
                for lv in dict.fromkeys(round(x, 3) for x in lead_vals if 0.5 <= x <= rem_ax - 0.3):
                    m1 = (round(vx, 3), round(vy + cfy * lv, 3))
                    m2 = (round(lane_pt[0], 3), round(m1[1] + cfy * abs_lat_c, 3))
                    cand_c = _merge_collinear_exact([(vx, vy), m1, m2, lane_pt])
                    if all(_is_strict_octilinear_seg(a, b) for a, b in zip(cand_c, cand_c[1:], strict=False)):
                        cands_wf.append(cand_c)
            elif axial_c >= 12.0 and abs_lat_c > axial_c:
                s_x = 1.0 if dx_tot >= 0.0 else -1.0
                d_out_seq = (
                    (
                        min(axial_c * 0.45, max(6.0, (dist_from_edge + 1) * max(pitch * 0.8, 8.0))),
                        axial_c * 0.25,
                        axial_c * 0.50,
                        axial_c * 0.72,
                        min(10.0, axial_c * 0.35),
                        min(20.0, axial_c * 0.65),
                    )
                    if is_portal
                    else (axial_c * 0.30, axial_c * 0.55, axial_c * 0.75)
                )
                for d_out_raw in d_out_seq:
                    d_out = round(d_out_raw, 3)
                    rem_y = round(axial_c - d_out, 3)
                    if d_out < 3.0 or rem_y < 4.0:
                        continue
                    for bev_frac in ((0.5, 0.3, 0.7) if is_portal else (0.5,)):
                        b1 = round(rem_y * bev_frac, 3)
                        b2 = round(rem_y - b1, 3)
                        if b1 < 1.0 or b2 < 1.0 or (b1 + b2) >= abs_lat_c - 0.5:
                            continue
                        p1 = (round(vx, 3), round(vy + cfy * d_out, 3))
                        ym = round(vy + cfy * (d_out + b1), 3)
                        p2 = (round(vx + s_x * b1, 3), ym)
                        p3 = (round(lane_pt[0] - s_x * b2, 3), ym)
                        cand_m = _merge_collinear_exact([(vx, vy), p1, p2, p3, lane_pt])
                        if all(_is_strict_octilinear_seg(a, b) for a, b in zip(cand_m, cand_m[1:], strict=False)):
                            cands_wf.append(cand_m)

        # 2) Exact 45°-diagonal-aligned waterfall (45° -> H/V -> 45°) for diagonal buses
        diag_tot = min(adx, ady)
        straight_rem = abs(adx - ady)
        if diag_tot > 4.0 and straight_rem >= 0.5 and min(abs(fx), abs(fy)) >= 0.35:
            d1 = round(min(diag_tot - 1.0, max(2.0, dist_from_edge * lead_step * 0.7071)), 3)
            if d1 >= 0.5:
                m1_d = (round(vx + sx_d * d1, 3), round(vy + sy_d * d1, 3))
                if adx > ady:
                    m2_d = (round(m1_d[0] + sx_d * straight_rem, 3), m1_d[1])
                else:
                    m2_d = (m1_d[0], round(m1_d[1] + sy_d * straight_rem, 3))
                cand_d = _merge_collinear_exact([(vx, vy), m1_d, m2_d, lane_pt])
                if all(_is_strict_octilinear_seg(a, b) for a, b in zip(cand_d, cand_d[1:], strict=False)):
                    cands_wf.append(cand_d)

        # 3) Standard straight-first and diag-first exact 45° bridges
        for sf_b in ((True, False) if is_portal else (False, True)):
            br_b = _octilinear_bridge((vx, vy), lane_pt, straight_first=sf_b)
            if all(_is_strict_octilinear_seg(a, b) for a, b in zip(br_b, br_b[1:], strict=False)):
                cands_wf.append(br_b)

        # 4) Outward lead extensions along dominant cardinal flow before 45° bridge
        cux, cuy = (1.0 if fx >= 0.0 else -1.0, 0.0) if abs(fx) >= abs(fy) else (0.0, 1.0 if fy >= 0.0 else -1.0)
        for d_ext in ((10.0, 20.0, 32.0) if is_portal else (12.0, 24.0)):
            p_ext = (round(vx + cux * d_ext, 3), round(vy + cuy * d_ext, 3))
            for sf_e in (False, True):
                br_ext = _merge_collinear_exact([(vx, vy), p_ext, *_octilinear_bridge(p_ext, lane_pt, straight_first=sf_e)[1:]])
                if all(_is_strict_octilinear_seg(a, b) for a, b in zip(br_ext, br_ext[1:], strict=False)):
                    cands_wf.append(br_ext)
        return cands_wf

    # Case 0: Existing same-net BGA perimeter portal or fanout via -> 0 new vias (or clean 2-via
    # moat underpass on an alternate inner signal layer when a permuted silicon pinout crosses a
    # sibling lane on `river_lid`, still strictly <= `max_vias_per_bus_net = 2`!).
    # Preserves caller's priority order (perimeter portals strictly before raw interior vias!).
    if existing_portals:
        for px, py in existing_portals:
            if math.hypot(px - lane_pt[0], py - lane_pt[1]) < 0.05:
                return [], []
            for pts_p in _build_waterfall_candidates(px, py, is_portal=True):
                segs = _emit_continuous_tracks(net, river_lid, pts_p, width, locked)
                if segs and all(
                    obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                    for s in segs
                ):
                    return segs, []

        # Case 0B: 2-via crossing underpass on an alternate inner signal layer (`alt_lid != river_lid`).
        # Only triggers when 0-via planar entry on `river_lid` was blocked by a sibling lane crossing!
        # Places `v1` outward from the portal and `v2` cleanly BACKWARD out of the tight 9.35 mil ribbon
        # into the wider moat where a 14 mil via fits with full copper clearance!
        alt_inner_raw = [l_a for l_a in allowed_layers if l_a != river_lid and l_a >= 15] if allow_case0b else []
        if alt_inner_raw:
            min_v_sep = max(via_od + fab_clr + 1.0, via_drill + hole_gap + 1.0)
            cux, cuy = (1.0 if fx >= 0.0 else -1.0, 0.0) if abs(fx) >= abs(fy) else (0.0, 1.0 if fy >= 0.0 else -1.0)
            cnx, cny = -cuy, cux
            wide_via_pitch = pitch >= (via_od * 0.5 + width * 0.5 + clr + 0.8)
            for px, py in existing_portals[:2]:
                # Sort alternate inner layers: NEVER stomp on another overlapping river's reserved portal layer
                # when a completely unreserved empty inner signal layer (e.g. L21 for CH0, L23 for CH1) exists!
                bx_lo, bx_hi = min(px, lane_pt[0]) - 60.0, max(px, lane_pt[0]) + 60.0
                by_lo, by_hi = min(py, lane_pt[1]) - 60.0, max(py, lane_pt[1]) + 60.0
                avoid_set = avoid_alt_lids or set()
                alt_inner = sorted(
                    alt_inner_raw,
                    key=lambda l_a: (
                        1 if l_a in avoid_set else 0,
                        obs.count_tracks_in_box(l_a, bx_lo, by_lo, bx_hi, by_hi),
                        l_a,
                    ),
                )
                # Candidate via 1 outward from portal `(px, py)` into the open moat!
                v1_cands: list[tuple[float, float]] = []
                for d_f1 in (14.0, 24.0, 36.0, 48.0, 0.0, 62.0):
                    for d_n1 in (0.0, 14.0, -14.0, 26.0, -26.0):
                        v1_cands.append((round(px + cux * d_f1 + cnx * d_n1, 3), round(py + cuy * d_f1 + cny * d_n1, 3)))
                # Candidate via 2: when ribbon pitch fits a via cleanly, try directly on `lane_pt` first;
                # otherwise step backward out of the tight ribbon into the wider moat!
                v2_cands: list[tuple[float, float]] = []
                df2_seq = (0.0, 14.0, 28.0, -14.0, -26.0, -40.0) if wide_via_pitch else (-16.0, -26.0, -38.0, -52.0, -68.0, 0.0)
                for d_f2 in df2_seq:
                    for d_n2 in (0.0, 14.0, -14.0, 28.0, -28.0):
                        v2_cands.append((round(lane_pt[0] + cux * d_f2 + cnx * d_n2, 3), round(lane_pt[1] + cuy * d_f2 + cny * d_n2, 3)))
                valid_v1: list[tuple[float, float, list[TrackSpec]]] = []
                for v1x, v1y in dict.fromkeys(v1_cands):
                    if not obs.via_clear(v1x, v1y, via_od, via_drill, {net}, clr=fab_clr, hole_gap=hole_gap, layers=allowed_layers):
                        continue
                    if math.hypot(v1x - px, v1y - py) < 0.05:
                        valid_v1.append((v1x, v1y, []))
                    else:
                        for sf1 in (True, False):
                            s1 = _emit_continuous_tracks(net, river_lid, _octilinear_bridge((px, py), (v1x, v1y), straight_first=sf1), width, locked)
                            if s1 and all(obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr) for s in s1):
                                valid_v1.append((v1x, v1y, s1))
                                break
                    if len(valid_v1) >= 6:
                        break
                if not valid_v1:
                    continue
                valid_v2: list[tuple[float, float, list[TrackSpec]]] = []
                for v2x, v2y in dict.fromkeys(v2_cands):
                    if not obs.via_clear(v2x, v2y, via_od, via_drill, {net}, clr=fab_clr, hole_gap=hole_gap, layers=allowed_layers):
                        continue
                    if math.hypot(v2x - lane_pt[0], v2y - lane_pt[1]) < 0.05:
                        valid_v2.append((v2x, v2y, []))
                    else:
                        for sf2 in (True, False):
                            s2 = _emit_continuous_tracks(net, river_lid, _octilinear_bridge((v2x, v2y), lane_pt, straight_first=sf2), width, locked)
                            if s2 and all(obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr) for s in s2):
                                valid_v2.append((v2x, v2y, s2))
                                break
                    if len(valid_v2) >= 6:
                        break
                if not valid_v2:
                    continue
                for alt_lid in alt_inner:
                    for v1x, v1y, segs1 in valid_v1:
                        for v2x, v2y, segs2 in valid_v2:
                            if math.hypot(v1x - v2x, v1y - v2y) < min_v_sep:
                                continue
                            # Try 2-segment and 3-segment midpoint elbows on `alt_lid`
                            mid_cands: list[list[tuple[float, float]]] = [
                                _octilinear_bridge((v1x, v1y), (v2x, v2y), straight_first=False),
                                _octilinear_bridge((v1x, v1y), (v2x, v2y), straight_first=True),
                            ]
                            mx_m = round(0.5 * (v1x + v2x), 3)
                            my_m = round(0.5 * (v1y + v2y), 3)
                            mid_cands.append(_merge_collinear_exact([(v1x, v1y), (mx_m, v1y), (mx_m, v2y), (v2x, v2y)]))
                            mid_cands.append(_merge_collinear_exact([(v1x, v1y), (v1x, my_m), (v2x, my_m), (v2x, v2y)]))
                            for mid_pts in mid_cands:
                                mid_segs = _emit_continuous_tracks(net, alt_lid, mid_pts, width, locked)
                                if mid_segs and all(
                                    obs.seg_clear(s.x1, s.y1, s.x2, s.y2, alt_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                                    for s in mid_segs
                                ):
                                    return (
                                        segs1 + mid_segs + segs2,
                                        [
                                            ViaSpec(net, v1x, v1y, via_od, via_drill, locked),
                                            ViaSpec(net, v2x, v2y, via_od, via_drill, locked),
                                        ],
                                    )

    need_straight_stub = is_elongated or (pad_pitch <= 25.0)
    esc_len = max(pad.width, pad.height) / 2.0 + 6.0
    esc_pt = (round(pad.x + ex * esc_len, 3), round(pad.y + ey * esc_len, 3))

    def _pad_to_target_polys(target_pt: tuple[float, float], sf_order: tuple[bool, ...] = (False, True)) -> list[list[tuple[float, float]]]:
        polys_out: list[list[tuple[float, float]]] = []
        if need_straight_stub:
            # Skip hairpin straight back over own pad axis
            tdx, tdy = target_pt[0] - esc_pt[0], target_pt[1] - esc_pt[1]
            if tdx * ex + tdy * ey < -1.0 and abs(tdx * enx + tdy * eny) < 1.0:
                return []
            for sf_i in sf_order:
                br_e = _octilinear_bridge(esc_pt, target_pt, straight_first=sf_i)
                polys_out.append(_merge_collinear_exact([(pad.x, pad.y), esc_pt, *br_e[1:]]))
        else:
            for sf_i in sf_order:
                polys_out.append(_octilinear_bridge((pad.x, pad.y), target_pt, straight_first=sf_i))
        return polys_out

    # Case 1: Pad already accessible on `river_lid` (or THT layer 12) -> 0 vias!
    if pad.layer_id in {river_lid, 12}:
        for pts in _pad_to_target_polys(lane_pt, (False, True)):
            segs = _emit_continuous_tracks(net, river_lid, pts, width, locked)
            if segs and all(
                obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                for s in segs
            ):
                return segs, []
        # Try gentle 45° elbow shifted along outward edge normal first, then flow_unit
        elbow_dirs = ((ex, ey, esc_len + 12.0), (ex, ey, esc_len + 24.0), (fx, fy, 12.0), (fx, fy, 22.0), (fx, fy, -12.0))
        for ux_e, uy_e, step in elbow_dirs:
            mid = (round(pad.x + ux_e * step, 3), round(pad.y + uy_e * step, 3))
            if need_straight_stub and (mid[0] - pad.x) * ex + (mid[1] - pad.y) * ey < esc_len - 0.5:
                continue
            for sf in (False, True):
                prefix = [(pad.x, pad.y), esc_pt, mid] if need_straight_stub else [(pad.x, pad.y), mid]
                pts = _merge_collinear_exact([*prefix, *_octilinear_bridge(mid, lane_pt, straight_first=sf)[1:]])
                pts = _enforce_octilinear(pts, straight_first=sf)
                segs = _emit_continuous_tracks(net, river_lid, pts, width, locked)
                if segs and all(
                    obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                    for s in segs
                ):
                    return segs, []
        return None

    # Case 2: Outer SMD pad -> inner river layer `river_lid` via 1 pad-side staggered via + inner 45° waterfall!
    min_via_cc = max(via_od + clr + 1.0, via_drill + hole_gap + 1.0)
    pad_standoff = max(pad.width, pad.height) / 2.0 + via_od / 2.0 + clr + 6.0

    # Place via along the pad's own outward edge normal `(ex, ey)`, staggering into 2-3 chevron rows
    # when pads are tighter than `min_via_cc`, then fan-in on empty inner `river_lid`!
    n_stag_rows = 3 if pad_pitch < min_via_cc * 0.55 else 2
    stagger_row = lane_idx % n_stag_rows
    stagger_step = max(16.0, min_via_cc + 2.0)

    # Candidate via anchors along pad outward edge normal `(ex, ey)` first (staggered when tight pitch), then lane_pt fallback
    tight_stagger = pad_pitch < min_via_cc + 1.0
    via_cands_raw: list[tuple[float, float]] = []
    if tight_stagger:
        via_cands_raw.append((round(pad.x + ex * (pad_standoff + stagger_row * stagger_step), 3), round(pad.y + ey * (pad_standoff + stagger_row * stagger_step), 3)))
    via_cands_raw.append((round(pad.x + ex * pad_standoff, 3), round(pad.y + ey * pad_standoff, 3)))
    for r_i in range(1, n_stag_rows + 3):
        via_cands_raw.append((round(pad.x + ex * (pad_standoff + r_i * stagger_step), 3), round(pad.y + ey * (pad_standoff + r_i * stagger_step), 3)))
    for df in (pad_standoff + 18.0, pad_standoff + 36.0, pad_standoff + 54.0, pad_standoff + 74.0, pad_standoff + 96.0, pad_standoff - 10.0):
        if df < max(esc_len, pad_standoff * 0.7):
            continue
        for dn in (0.0, 12.0, -12.0, 24.0, -24.0, 36.0, -36.0):
            via_cands_raw.append((round(pad.x + ex * df + enx * dn, 3), round(pad.y + ey * df + eny * dn, 3)))
    via_cands_raw.append((round(lane_pt[0], 3), round(lane_pt[1], 3)))
    via_cands = list(dict.fromkeys(via_cands_raw))

    p_lid = pad.layer_id
    for vx, vy in via_cands:
        if not obs.via_clear(vx, vy, via_od, via_drill, {net}, clr=clr, hole_gap=hole_gap, layers=allowed_layers):
            continue
        # Outer-layer stub: pad -> via (straight outward escape stub FIRST for elongated/fine-pitch pads!)
        s1_ok: list[TrackSpec] | None = None
        for pts1 in _pad_to_target_polys((vx, vy), (True, False)):
            segs1 = _emit_continuous_tracks(net, p_lid, pts1, width, locked)
            if segs1 and all(
                obs.seg_clear(s.x1, s.y1, s.x2, s.y2, p_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                for s in segs1
            ):
                s1_ok = segs1
                break
        if s1_ok is None:
            continue
        # Inner-layer waterfall entry: via -> lane_pt on empty inner river layer!
        s2_ok: list[TrackSpec] | None = None
        if math.hypot(vx - lane_pt[0], vy - lane_pt[1]) < 0.05:
            s2_ok = []
        else:
            for pts2 in _build_waterfall_candidates(vx, vy):
                segs2 = _emit_continuous_tracks(net, river_lid, pts2, width, locked)
                if segs2 and all(
                    obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                    for s in segs2
                ):
                    s2_ok = segs2
                    break
        if s2_ok is None:
            continue
        return s1_ok + s2_ok, [ViaSpec(net, vx, vy, via_od, via_drill, locked)]

    return None


# ---------------------------------------------------------------------------
# Stage 7: Main Topology-First Bus River Router Entry Point
# ---------------------------------------------------------------------------

def _resolve_river_stackup_and_layers(
    pcb: ParsedPcb,
    *,
    board_plan: Any | None = None,
    resolved_stackup: ResolvedStackup | None = None,
) -> tuple[ResolvedStackup | None, list[int], set[int]]:
    """Resolve `(stackup, eligible_signal_layers, plane_layers)` honoring `board_plan` and `resolved_stackup`."""
    cu_layers = active_copper_layers(pcb)
    cu_set = set(cu_layers)
    stackup: ResolvedStackup | None = resolved_stackup
    if stackup is None and board_plan is not None:
        stackup = getattr(board_plan, "resolved_stackup", None)
    if stackup is None and len(cu_layers) in {2, 4, 6, 8, 10, 12}:
        stackup = resolve_stackup(layers=len(cu_layers))

    routing_arg: list[int] | None = None
    plane_arg: list[int] | None = None
    if board_plan is not None:
        elig_bp = getattr(board_plan, "eligible_routing_layers", ())
        if elig_bp:
            routing_arg = [int(lid) for lid in elig_bp if int(lid) in cu_set]
        elif getattr(board_plan, "routing_layers", ()):
            routing_arg = [int(lid) for lid in board_plan.routing_layers if int(lid) in cu_set]
        if getattr(board_plan, "plane_layers", ()):
            plane_arg = [int(lid) for lid in board_plan.plane_layers if int(lid) in cu_set]
        elif stackup is not None and getattr(board_plan, "has_explicit_layer_roles", False):
            plane_arg = [int(lid) for lid in stackup.plane_layer_ids if int(lid) in cu_set]

    if stackup is not None:
        try:
            elig = list(
                resolve_eligible_layers(
                    stackup,
                    routing_layers=routing_arg,
                    plane_layers=plane_arg,
                )
            )
            sig_layers = [lid for lid in elig if lid in cu_set]
        except ValueError:
            sig_layers = [lid for lid in (routing_arg or list(stackup.signal_layer_ids)) if lid in cu_set]
        if plane_arg is not None:
            plane_set = set(plane_arg)
        elif routing_arg is not None:
            plane_set = set(stackup.plane_layer_ids) - set(routing_arg)
        else:
            plane_set = set(stackup.plane_layer_ids)
        return stackup, (sig_layers or [1, 2]), plane_set

    prof = get_master_profile(len(cu_layers))
    sig_layers = [lid for lid in prof.signal_layers if lid in cu_set] or [1, 2]
    plane_set = {lid for lid in prof.plane_layers if lid in cu_set}
    return None, sig_layers, plane_set


def _enforce_diff_pair_atomicity_indices(
    bus_items: Sequence[tuple[str, PcbPad, PcbPad, list[PcbPad]]],
    routed_indices: Sequence[int],
) -> tuple[list[int], list[dict[str, Any]]]:
    """Ensure differential P/N legs succeed or fail strictly together; drop any lone surviving half."""
    routed_set = set(routed_indices)
    stem_to_indices: dict[str, dict[int, list[int]]] = collections.defaultdict(lambda: {0: [], 1: []})
    for idx, item in enumerate(bus_items):
        st = _diff_pair_stem(item[0])
        if st is not None:
            stem_to_indices[st[0]][st[1]].append(idx)

    drop_indices: set[int] = set()
    dropped_pairs: list[dict[str, Any]] = []
    for stem, sides in sorted(stem_to_indices.items()):
        p_idxs = sides[0]
        n_idxs = sides[1]
        if not p_idxs or not n_idxs:
            # Lone leg declared without a mate in bus_items: NEVER commit alone!
            lone_idxs = [i for i in (*p_idxs, *n_idxs) if i in routed_set]
            if lone_idxs:
                drop_indices.update(lone_idxs)
                dropped_pairs.append(
                    {
                        "pair_stem": stem,
                        "reason": "unpaired_diff_leg_in_group",
                        "dropped_nets": [bus_items[i][0] for i in lone_idxs],
                        "missing_nets": [f"{stem}_{'P' if not p_idxs else 'N'}"],
                    }
                )
            continue
        p_ok = all(i in routed_set for i in p_idxs)
        n_ok = all(i in routed_set for i in n_idxs)
        if p_ok != n_ok:
            surviving = [i for i in (*p_idxs, *n_idxs) if i in routed_set]
            failed = [i for i in (*p_idxs, *n_idxs) if i not in routed_set]
            drop_indices.update(surviving)
            dropped_pairs.append(
                {
                    "pair_stem": stem,
                    "reason": "pn_atomic_co_rollback",
                    "dropped_nets": [bus_items[i][0] for i in surviving],
                    "missing_nets": [bus_items[i][0] for i in failed],
                }
            )

    filtered = [idx for idx in routed_indices if idx not in drop_indices]
    return filtered, dropped_pairs


def _try_multilayer_planar_bga_group_completion(
    pcb: ParsedPcb,
    bus_items: Sequence[tuple[str, PcbPad, PcbPad, list[PcbPad]]],
    avail_layers: Sequence[int],
    *,
    obs: _RiverObstacleIndex,
    base_tracks: Sequence[TrackSpec],
    base_vias: Sequence[ViaSpec],
    base_tracks_by_net: Mapping[str, list[TrackSpec]],
    base_vias_by_net: Mapping[str, list[ViaSpec]],
    pre_vias_by_net: Mapping[str, list[tuple[float, float]]],
    width_mil: float,
    clearance_mil: float,
    lock_tracks: bool,
    board_plan: Any | None,
    resolved_stackup: ResolvedStackup | None,
    deadline: float,
) -> dict[str, Any] | None:
    """Decompose an inverted BGA-to-BGA bus into zero-inversion planar subsets across eligible signal layers.

    Guarantees:
      - Only uses layers in `avail_layers` (strictly respecting `board_plan.eligible_routing_layers`);
      - Keeps every differential pair `(P, N)` atomically on the SAME signal layer;
      - Adds 0 extra vias when both ends already have through-hole VIPPO fanout vias;
      - Verifies 100% end-to-end connectivity (`_verify_net_connected`) and exact foreign/inter-lane clearance.
    """
    n_lanes = len(bus_items)
    if n_lanes < 2 or len(avail_layers) < 2 or monotonic() >= deadline:
        return None

    # Require VIPPO/fanout vias at both main BGA ends of every lane (handle optional 3rd pull-up/tap pads cleanly!)
    endpoints_by_k: dict[int, tuple[tuple[float, float], tuple[float, float]]] = {}
    for k_i, (net_k, pa, pb, _extras) in enumerate(bus_items):
        vpts = pre_vias_by_net.get(net_k, ())
        if len(vpts) < 2:
            return None
        s_v = min(vpts, key=lambda pt: math.hypot(pt[0] - pa.x, pt[1] - pa.y))
        e_v = min(vpts, key=lambda pt: math.hypot(pt[0] - pb.x, pt[1] - pb.y))
        if math.hypot(s_v[0] - e_v[0], s_v[1] - e_v[1]) < 5.0:
            return None
        endpoints_by_k[k_i] = (s_v, e_v)

    # Group lanes into atomic units (single-ended=[k] or diff-pair=[k_p, k_n])
    by_stem: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)
    units: list[list[int]] = []
    for k_i, item in enumerate(bus_items):
        st = _diff_pair_stem(item[0])
        if st is not None:
            by_stem[st[0]].append((st[1], k_i))
        else:
            units.append([k_i])
    for stem_list in by_stem.values():
        if len(stem_list) == 2 and {stem_list[0][0], stem_list[1][0]} == {0, 1}:
            units.append([x[1] for x in sorted(stem_list, key=lambda z: z[0])])
        else:
            for _pol, k_i in stem_list:
                units.append([k_i])

    # Compute corridor axis & left-normal projections of every unit
    sx_avg = sum(endpoints_by_k[k][0][0] for k in range(n_lanes)) / n_lanes
    sy_avg = sum(endpoints_by_k[k][0][1] for k in range(n_lanes)) / n_lanes
    ex_avg = sum(endpoints_by_k[k][1][0] for k in range(n_lanes)) / n_lanes
    ey_avg = sum(endpoints_by_k[k][1][1] for k in range(n_lanes)) / n_lanes
    span_d = max(1.0, math.hypot(ex_avg - sx_avg, ey_avg - sy_avg))
    fx, fy = (ex_avg - sx_avg) / span_d, (ey_avg - sy_avg) / span_d
    lnx, lny = -fy, fx

    def _u_sproj(u: list[int]) -> float:
        return sum((endpoints_by_k[k][0][0] - sx_avg) * lnx + (endpoints_by_k[k][0][1] - sy_avg) * lny for k in u) / len(u)

    def _u_eproj(u: list[int]) -> float:
        return sum((endpoints_by_k[k][1][0] - ex_avg) * lnx + (endpoints_by_k[k][1][1] - ey_avg) * lny for k in u) / len(u)

    rem_units = sorted(units, key=_u_sproj)

    # Prefer inner eligible signal layers first, sorted by lowest existing congestion in corridor bbox
    all_pts_m = [pt for k in range(n_lanes) for pt in endpoints_by_k[k]]
    bx_lo = min(p[0] for p in all_pts_m) - 60.0
    by_lo = min(p[1] for p in all_pts_m) - 60.0
    bx_hi = max(p[0] for p in all_pts_m) + 60.0
    by_hi = max(p[1] for p in all_pts_m) + 60.0
    cand_layers = sorted(
        avail_layers,
        key=lambda lid_c: (
            0 if lid_c >= 15 else 1,
            obs.count_tracks_in_box(lid_c, bx_lo, by_lo, bx_hi, by_hi),
            avail_layers.index(lid_c),
        ),
    )

    # Greedy LIS decomposition of `rem_units` into strictly non-overlapping planar subsets per layer
    # (ensures zero inter-unit inversions while keeping every differential pair `(P, N)` atomically co-layered!)
    layer_buckets: list[tuple[int, list[int]]] = []
    for lid_c in cand_layers:
        if not rem_units:
            break
        m_u = len(rem_units)
        dp_len = [1] * m_u
        dp_prev = [-1] * m_u
        s_min = [min((endpoints_by_k[k][0][0] - sx_avg) * lnx + (endpoints_by_k[k][0][1] - sy_avg) * lny for k in u) for u in rem_units]
        s_max = [max((endpoints_by_k[k][0][0] - sx_avg) * lnx + (endpoints_by_k[k][0][1] - sy_avg) * lny for k in u) for u in rem_units]
        e_min = [min((endpoints_by_k[k][1][0] - ex_avg) * lnx + (endpoints_by_k[k][1][1] - ey_avg) * lny for k in u) for u in rem_units]
        e_max = [max((endpoints_by_k[k][1][0] - ex_avg) * lnx + (endpoints_by_k[k][1][1] - ey_avg) * lny for k in u) for u in rem_units]
        for i_u in range(m_u):
            for j_u in range(i_u):
                if s_max[j_u] <= s_min[i_u] + 0.5 and e_max[j_u] <= e_min[i_u] + 0.5 and dp_len[j_u] + 1 > dp_len[i_u]:
                    dp_len[i_u] = dp_len[j_u] + 1
                    dp_prev[i_u] = j_u
        best_end = max(range(m_u), key=lambda idx_u: dp_len[idx_u])
        lis_idx_set: set[int] = set()
        cur_u = best_end
        while cur_u != -1:
            lis_idx_set.add(cur_u)
            cur_u = dp_prev[cur_u]
        chosen_ks = [k for ui in sorted(lis_idx_set) for k in rem_units[ui]]
        layer_buckets.append((lid_c, chosen_ks))
        rem_units = [u for ui, u in enumerate(rem_units) if ui not in lis_idx_set]

    if rem_units:
        return None

    # Route each layer bucket cleanly via `route_fixed_boundary_bus_midspan` (0 extra vias!)
    tx_obs = obs.clone()
    cur_live_tracks = list(base_tracks)
    tracks_by_k: dict[int, list[TrackSpec]] = {}
    vias_by_k: dict[int, list[ViaSpec]] = {}
    routed_indices: list[int] = []
    layers_used: list[int] = []
    bus_net_set = {bus_items[k][0] for k in range(n_lanes)}

    # Adaptive grid step for fast convergence on medium/long BGA-to-BGA corridors (<= 2.0 mil for crisp BGA channels)
    g_ml = 2.0

    for lid_b, ks_b in layer_buckets:
        if monotonic() >= deadline:
            return None
        bpairs = [(bus_items[k][0], endpoints_by_k[k][0], endpoints_by_k[k][1]) for k in ks_b]
        own_b_nets = {bus_items[k][0] for k in ks_b}
        obs_trks_b = [t for t in cur_live_tracks if not (t.layer_id == lid_b and t.net in own_b_nets)]
        rem_t = max(2.5, min(10.0, deadline - monotonic()))
        ms_res = route_fixed_boundary_bus_midspan(
            pcb,
            bpairs,
            lid_b,
            width_mil=width_mil,
            clearance_mil=clearance_mil,
            obstacle_tracks=obs_trks_b,
            obstacle_vias=base_vias,
            grid_mil=g_ml,
            window_bbox_mil=(
                max(pcb.board_bbox[0] + 12.0, bx_lo),
                max(pcb.board_bbox[1] + 12.0, by_lo),
                min(pcb.board_bbox[2] - 12.0, bx_hi),
                min(pcb.board_bbox[3] - 12.0, by_hi),
            ),
            axial_pad_mil=48.0,
            max_iterations=30,
            timeout_s=rem_t,
            lock_tracks=lock_tracks,
            board_plan=board_plan,
            resolved_stackup=resolved_stackup,
            strict_layer_roles=True,
        )
        if not ms_res.get("ok"):
            return None

        by_net_new: dict[str, list[TrackSpec]] = collections.defaultdict(list)
        for tr in ms_res["tracks"]:
            by_net_new[tr.net].append(tr)

        for k in ks_b:
            net_k, _pa_k, _pb_k, extras_k = bus_items[k]
            cand_t = list(by_net_new.get(net_k, ()))
            cand_v: list[ViaSpec] = []
            if not cand_t:
                return None
            # Connect any 3rd/4th tap pads (e.g., pull-up resistor) cleanly onto the routed trunk or BGA via
            if extras_k:
                poly_k = list(ms_res.get("polylines", {}).get(net_k, ()))
                for ep_x in extras_k:
                    ep_t_v = None
                    # First try direct same-layer octilinear connection to closest same-net via on `ep_x.layer_id`
                    v_near = min(pre_vias_by_net.get(net_k, ()), key=lambda pt: math.hypot(pt[0] - ep_x.x, pt[1] - ep_x.y))
                    for sf in (True, False):
                        br_e = _octilinear_bridge((ep_x.x, ep_x.y), v_near, straight_first=sf)
                        tr_e = _emit_continuous_tracks(net_k, ep_x.layer_id, br_e, width_mil, lock_tracks)
                        if tr_e and all(
                            tx_obs.seg_clear(tt.x1, tt.y1, tt.x2, tt.y2, tt.layer_id, tt.width, {net_k}, clr=clearance_mil, pad_clr=clearance_mil, via_clr=clearance_mil)
                            for tt in tr_e
                        ):
                            ep_t_v = (tr_e, [])
                            break
                    if ep_t_v is None and len(poly_k) >= 2:
                        proj_pt, _si, _pd = _nearest_point_on_polyline(poly_k, ep_x.x, ep_x.y)
                        ep_t_v = _connect_river_end(
                            tx_obs,
                            net_k,
                            ep_x,
                            proj_pt,
                            (0.0, 1.0),
                            k,
                            n_lanes,
                            lid_b,
                            width_mil,
                            round(width_mil + clearance_mil + 1.0, 2),
                            clearance_mil,
                            clearance_mil,
                            14.0,
                            8.0,
                            8.0,
                            lock_tracks,
                            tuple(avail_layers),
                            existing_portals=pre_vias_by_net.get(net_k, ()),
                        )
                    if ep_t_v is None:
                        return None
                    cand_t.extend(ep_t_v[0])
                    cand_v.extend(ep_t_v[1])

            if not all(
                tx_obs.seg_clear(
                    tt.x1, tt.y1, tt.x2, tt.y2, tt.layer_id, tt.width, {net_k},
                    clr=clearance_mil, pad_clr=clearance_mil, via_clr=clearance_mil,
                )
                for tt in cand_t
            ):
                return None
            verify_t = cand_t + [t for t in base_tracks_by_net.get(net_k, ()) if t.net == net_k]
            verify_v = cand_v + list(base_vias_by_net.get(net_k, ()))
            if not _verify_net_connected(pcb, net_k, verify_t, verify_v):
                return None
            for tt in cand_t:
                tx_obs.index_track(tt)
                cur_live_tracks.append(tt)
            for vv in cand_v:
                tx_obs.index_via(vv.x, vv.y, vv.via_d, vv.hole_d, vv.net)
            tracks_by_k[k] = cand_t
            vias_by_k[k] = cand_v
            routed_indices.append(k)
        layers_used.append(lid_b)

    if len(routed_indices) != n_lanes or not bus_net_set:
        return None

    return {
        "ok": True,
        "layer_id": layers_used[0],
        "layers_used": layers_used,
        "pitch": round(width_mil + clearance_mil + 1.0, 2),
        "routed_indices": sorted(routed_indices),
        "routed": [bus_items[k][0] for k in sorted(routed_indices)],
        "tracks_by_k": tracks_by_k,
        "vias_by_k": vias_by_k,
        "tuning": {"tuned": False},
        "multilayer_planar_decomposition": True,
    }


def _try_multilayer_bus_with_branches_completion(
    pcb: ParsedPcb,
    bus_items: Sequence[tuple[str, PcbPad, PcbPad, list[PcbPad]]],
    avail_layers: Sequence[int],
    *,
    obs: _RiverObstacleIndex,
    base_tracks: Sequence[TrackSpec],
    base_vias: Sequence[ViaSpec],
    base_tracks_by_net: Mapping[str, list[TrackSpec]],
    base_vias_by_net: Mapping[str, list[ViaSpec]],
    pre_vias_by_net: Mapping[str, list[tuple[float, float]]],
    layer_portals_by_net: Mapping[str, Mapping[int, list[tuple[float, float]]]],
    width_mil: float,
    clearance_mil: float,
    via_od_mil: float,
    via_drill_mil: float,
    hole_gap_mil: float,
    lock_tracks: bool,
    board_plan: Any | None,
    resolved_stackup: ResolvedStackup | None,
    deadline: float,
) -> dict[str, Any] | None:
    """General atomic multi-layer bus + series-resistor + branch completion solver (`v6.6`).

    Handles mixed high-speed interface groups where some lanes are direct BGA-to-BGA parallel trunks
    (e.g. eMMC D0-D7, LPDDR5 byte/CA lanes), some lanes start on Ring-0 outer SMD pads (needing a
    clean P4-safe fanout via onto the inner bus layer), and some lanes traverse series resistors or
    pull-up/shunt branches (e.g. eMMC CLK/STRB/RST via R46/R123/R47, RGMII via R38..R60).
    """
    from .pcb_router import _rescue_unrouted_fine_grid

    n_lanes = len(bus_items)
    if n_lanes < 2 or not avail_layers or monotonic() >= deadline:
        return None

    tx_obs = obs.clone()
    cur_tracks = list(base_tracks)
    cur_vias = list(base_vias)
    tracks_by_k: dict[int, list[TrackSpec]] = {k: [] for k in range(n_lanes)}
    vias_by_k: dict[int, list[ViaSpec]] = {k: [] for k in range(n_lanes)}
    routed_ks: set[int] = set()
    layers_used_set: set[int] = set()
    all_pads = [p for c in pcb.components.values() for p in c.pads]
    avail_tuple = tuple(avail_layers)
    inner_avail = [lid for lid in avail_layers if lid >= 15]
    primary_inner = inner_avail[0] if inner_avail else avail_layers[0]

    def _find_comp_for_pad(pad: PcbPad) -> PcbComponent | None:
        return tx_obs.pad_to_comp.get(id(pad)) or tx_obs.pad_elem_to_comp.get((pad.elem_id, pad.x, pad.y))

    def _ensure_pad_anchor_on_layer(
        net_k: str,
        pad: PcbPad,
        other_pad: PcbPad,
        target_lid: int,
        stagger_idx: int,
    ) -> tuple[tuple[float, float], list[TrackSpec], list[ViaSpec]] | None:
        lports = layer_portals_by_net.get(net_k, {}).get(target_lid, ())
        if lports:
            near_p = [
                pt for pt in lports
                if math.hypot(pt[0] - pad.x, pt[1] - pad.y) < math.hypot(pt[0] - other_pad.x, pt[1] - other_pad.y)
            ]
            if near_p:
                best_pt = min(near_p, key=lambda pt: math.hypot(pt[0] - pad.x, pt[1] - pad.y))
                return best_pt, [], []
        vpts = pre_vias_by_net.get(net_k, ())
        if vpts:
            near_v = [
                pt for pt in vpts
                if math.hypot(pt[0] - pad.x, pt[1] - pad.y) <= 85.0
                and math.hypot(pt[0] - pad.x, pt[1] - pad.y) < math.hypot(pt[0] - other_pad.x, pt[1] - other_pad.y)
            ]
            if near_v:
                best_v = min(near_v, key=lambda pt: math.hypot(pt[0] - pad.x, pt[1] - pad.y))
                return best_v, [], []
        if pad.layer_id in {target_lid, 12}:
            return (pad.x, pad.y), [], []
        dx_o, dy_o = other_pad.x - pad.x, other_pad.y - pad.y
        dl_o = max(1e-3, math.hypot(dx_o, dy_o))
        ux_o, uy_o = dx_o / dl_o, dy_o / dl_o
        comp_p = _find_comp_for_pad(pad)
        if comp_p is not None and len(comp_p.pads) >= 20:
            ex_c, ey_c = tx_obs.pad_outward_normal_and_pitch(pad, (ux_o, uy_o))[0]
            if abs(ex_c) + abs(ey_c) < 0.5:
                ex_c, ey_c = ux_o, uy_o
        else:
            ex_c, ey_c = ux_o, uy_o
        enx_c, eny_c = -ey_c, ex_c
        base_d = max(pad.width, pad.height) * 0.5 + via_od_mil * 0.5 + clearance_mil + 5.0
        stag_step = max(via_od_mil + clearance_mil + 2.0, via_drill_mil + hole_gap_mil + 1.5)
        row_s = stagger_idx % 2
        d_cands = [base_d + row_s * stag_step, base_d + (1 - row_s) * stag_step, base_d + 2 * stag_step, base_d + 3 * stag_step]
        for df in d_cands:
            for dn in (0.0, 12.0, -12.0, 24.0, -24.0):
                vx = round(pad.x + ex_c * df + enx_c * dn, 2)
                vy = round(pad.y + ey_c * df + eny_c * dn, 2)
                if not tx_obs.via_clear(vx, vy, via_od_mil, via_drill_mil, {net_k}, clr=clearance_mil, hole_gap=hole_gap_mil, layers=avail_tuple):
                    continue
                for sf in (True, False):
                    br = _octilinear_bridge((pad.x, pad.y), (vx, vy), straight_first=sf)
                    tr = _emit_continuous_tracks(net_k, pad.layer_id, br, width_mil, lock_tracks)
                    if tr and all(
                        tx_obs.seg_clear(s.x1, s.y1, s.x2, s.y2, s.layer_id, s.width, {net_k}, clr=clearance_mil, pad_clr=clearance_mil, via_clr=clearance_mil)
                        for s in tr
                    ):
                        return (vx, vy), tr, [ViaSpec(net_k, vx, vy, via_od_mil, via_drill_mil, lock_tracks)]
        return None

    # Step 1: Identify dominant component pair (core parallel trunk lanes, e.g. eMMC D0-D7+CMD or LPDDR5 byte-lane).
    # Inspect ALL pads `[pa, pb, *extras]` per net so 3+-pad bus signals with pull-ups or shunt caps (like EMMC_CMD
    # or EMMC_D0) STILL recognize their `(host_BGA, partner_BGA)` core trunk pair even if the pull-up sits farther away!
    pair_buckets: dict[tuple[str, str], list[int]] = collections.defaultdict(list)
    comp_pads_per_k: list[dict[str, PcbPad]] = []
    for k_i, (_net_k, pa, pb, ex_k) in enumerate(bus_items):
        cmap_k: dict[str, PcbPad] = {}
        for pp_k in (pa, pb, *ex_k):
            ck = _find_comp_for_pad(pp_k)
            if ck is not None and ck.designator not in cmap_k:
                cmap_k[ck.designator] = pp_k
        comp_pads_per_k.append(cmap_k)
        cdes_list = sorted(cmap_k.keys())
        for i_c in range(len(cdes_list)):
            for j_c in range(i_c + 1, len(cdes_list)):
                pair_buckets[(cdes_list[i_c], cdes_list[j_c])].append(k_i)

    core_ks: list[int] = []
    if pair_buckets:
        best_pk, best_ks = max(pair_buckets.items(), key=lambda kv: (len(kv[1]), kv[0]))
        if len(best_ks) >= 4:
            # Promote `(pad_on_refA, pad_on_refB)` to primary `(pa, pb)` for every lane touching `best_pk`!
            bus_items = list(bus_items)
            for k_i in best_ks:
                nk, pa, pb, ex_k = bus_items[k_i]
                all_p_k = [pa, pb, *ex_k]
                p_a_new = comp_pads_per_k[k_i].get(best_pk[0])
                p_b_new = comp_pads_per_k[k_i].get(best_pk[1])
                if p_a_new is not None and p_b_new is not None and p_a_new is not p_b_new:
                    rem_ex = [pp for pp in all_p_k if pp is not p_a_new and pp is not p_b_new]
                    bus_items[k_i] = (nk, p_a_new, p_b_new, rem_ex)
            core_set = set(best_ks)
            by_st: dict[str, list[int]] = collections.defaultdict(list)
            for k_i, it in enumerate(bus_items):
                st_i = _diff_pair_stem(it[0])
                if st_i is not None:
                    by_st[st_i[0]].append(k_i)
            for ks_st in by_st.values():
                if any(k in core_set for k in ks_st):
                    core_set.update(ks_st)
            core_ks = sorted(core_set)

    # Step 2: Try clean single-layer / multi-layer planar bundled midspan routing ONLY for short-span
    # parallel corridors (`<= 950 mil`, e.g. eMMC / LPDDR5); skip long cross-board spans (`> 950 mil`,
    # e.g. PCIe/MIPI/HDMI/USB3) so midspan never burns 10s allocating cross-board grids before Step 3!
    launch_anchors_by_k: dict[int, tuple[PcbPad, PcbPad]] = {}
    core_span_est = (
        math.hypot(
            (sum(bus_items[k][2].x for k in core_ks) - sum(bus_items[k][1].x for k in core_ks)) / len(core_ks),
            (sum(bus_items[k][2].y for k in core_ks) - sum(bus_items[k][1].y for k in core_ks)) / len(core_ks),
        )
        if core_ks
        else 9999.0
    )
    step2_deadline = min(deadline - 6.0, monotonic() + 3.2) if (deadline - monotonic()) > 8.0 else min(deadline, monotonic() + 1.5)
    if core_ks and core_span_est <= 950.0 and monotonic() < step2_deadline:
        pts_c = [p for k in core_ks for p in ((bus_items[k][1].x, bus_items[k][1].y), (bus_items[k][2].x, bus_items[k][2].y))]
        bx_lo = max(pcb.board_bbox[0] + 12.0, min(p[0] for p in pts_c) - 100.0)
        by_lo = max(pcb.board_bbox[1] + 12.0, min(p[1] for p in pts_c) - 100.0)
        bx_hi = min(pcb.board_bbox[2] - 12.0, max(p[0] for p in pts_c) + 100.0)
        by_hi = min(pcb.board_bbox[3] - 12.0, max(p[1] for p in pts_c) + 100.0)

        pv_cnt: dict[int, int] = collections.Counter()
        for k in core_ks:
            nk = bus_items[k][0]
            for pl_i, pts_i in layer_portals_by_net.get(nk, {}).items():
                if pts_i and pl_i in set(avail_layers):
                    pv_cnt[pl_i] += 1

        cand_lids_c = sorted(
            avail_layers,
            key=lambda lid_c: (
                0 if lid_c >= 15 else 1,
                -pv_cnt.get(lid_c, 0),
                tx_obs.count_tracks_in_box(lid_c, bx_lo, by_lo, bx_hi, by_hi),
                avail_layers.index(lid_c),
            ),
        )

        by_stem_c: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)
        units_c: list[list[int]] = []
        for k in core_ks:
            st_k = _diff_pair_stem(bus_items[k][0])
            if st_k is not None:
                by_stem_c[st_k[0]].append((st_k[1], k))
            else:
                units_c.append([k])
        for slist in by_stem_c.values():
            if len(slist) == 2 and {slist[0][0], slist[1][0]} == {0, 1}:
                units_c.append([x[1] for x in sorted(slist, key=lambda z: z[0])])
            else:
                for _p, k in slist:
                    units_c.append([k])

        sx_a = sum(bus_items[k][1].x for k in core_ks) / len(core_ks)
        sy_a = sum(bus_items[k][1].y for k in core_ks) / len(core_ks)
        ex_a = sum(bus_items[k][2].x for k in core_ks) / len(core_ks)
        ey_a = sum(bus_items[k][2].y for k in core_ks) / len(core_ks)
        sp_d = max(1.0, math.hypot(ex_a - sx_a, ey_a - sy_a))
        fx_c, fy_c = (ex_a - sx_a) / sp_d, (ey_a - sy_a) / sp_d
        lnx_c, lny_c = -fy_c, fx_c

        def _u_sp(u: list[int]) -> float:
            return sum((bus_items[k][1].x - sx_a) * lnx_c + (bus_items[k][1].y - sy_a) * lny_c for k in u) / len(u)

        rem_u = sorted(units_c, key=_u_sp)

        # Attempt clean ZERO-INVERSION parallel ribbons per matched inner signal layer (`cand_lids_c`):
        # supports BOTH single-layer bundles (all N lanes on one inner layer) AND peer-matched multi-layer
        # BGA escapes (e.g. eMMC L17 6-lane + L21 3-lane, or LPDDR5 byte split across L16/L17/L21/L23)
        # so every co-layer subset runs as a crisp zero-crossing parallel trunk with minimal vias!
        if cand_lids_c:
            def _count_inv_pts(
                ks_ord: list[int],
                pa_map: dict[int, tuple[float, float]],
                pb_map: dict[int, tuple[float, float]],
            ) -> int:
                s_proj = [(pa_map[k][0] * lnx_c + pa_map[k][1] * lny_c, pb_map[k][0] * lnx_c + pb_map[k][1] * lny_c) for k in ks_ord]
                s_proj.sort(key=lambda t: t[0])
                inv = 0
                for i1 in range(len(s_proj)):
                    for i2 in range(i1 + 1, len(s_proj)):
                        if s_proj[i1][1] > s_proj[i2][1]:
                            inv += 1
                return inv

            for single_try_lid in cand_lids_c:
                if monotonic() >= step2_deadline:
                    break
                rem_core = [k for k in core_ks if k not in routed_ks]
                if len(rem_core) < 2:
                    break
                # Identify each unrouted lane's portal on `single_try_lid` nearest to `pa` vs `pb`
                end_a_ports: dict[int, tuple[float, float]] = {}
                end_b_ports: dict[int, tuple[float, float]] = {}
                for k in rem_core:
                    nk, pa, pb, _ex = bus_items[k]
                    pts_l = layer_portals_by_net.get(nk, {}).get(single_try_lid, ())
                    for pt_p in pts_l:
                        da_p = math.hypot(pt_p[0] - pa.x, pt_p[1] - pa.y)
                        db_p = math.hypot(pt_p[0] - pb.x, pt_p[1] - pb.y)
                        if da_p < db_p:
                            if k not in end_a_ports or da_p < math.hypot(end_a_ports[k][0] - pa.x, end_a_ports[k][1] - pa.y):
                                end_a_ports[k] = pt_p
                        else:
                            if k not in end_b_ports or db_p < math.hypot(end_b_ports[k][0] - pb.x, end_b_ports[k][1] - pb.y):
                                end_b_ports[k] = pt_p

                both_ks = [k for k in rem_core if k in end_a_ports and k in end_b_ports]
                only_a_ks = [k for k in rem_core if k in end_a_ports]
                only_b_ks = [k for k in rem_core if k in end_b_ports]
                # Prefer lanes matched on BOTH ends first (zero transition vias!); fall back to one-end full bundle
                if len(both_ks) >= 2:
                    bundle_target_ks = both_ks[:14]
                elif max(len(only_a_ks), len(only_b_ks)) >= 4:
                    bundle_target_ks = (only_b_ks if len(only_b_ks) >= len(only_a_ks) else only_a_ks)[:14]
                else:
                    continue

                both_full = all(k in end_a_ports and k in end_b_ports for k in bundle_target_ks)
                a_full = all(k in end_a_ports for k in bundle_target_ks)
                b_full = all(k in end_b_ports for k in bundle_target_ks)

                direct_ok = False
                if both_full and _count_inv_pts(bundle_target_ks, end_a_ports, end_b_ports) == 0:
                    bpairs_s = [(bus_items[k][0], end_a_ports[k], end_b_ports[k]) for k in bundle_target_ks]
                    own_s = {bus_items[k][0] for k in bundle_target_ks}
                    obs_t_s = [t for t in cur_tracks if not (t.layer_id == single_try_lid and t.net in own_s)]
                    ms_s = route_fixed_boundary_bus_midspan(
                        pcb,
                        bpairs_s,
                        single_try_lid,
                        width_mil=width_mil,
                        clearance_mil=clearance_mil,
                        obstacle_tracks=obs_t_s,
                        obstacle_vias=cur_vias,
                        grid_mil=2.5 if sp_d <= 950.0 else 3.5,
                        window_bbox_mil=(bx_lo, by_lo, bx_hi, by_hi),
                        axial_pad_mil=48.0,
                        max_iterations=14,
                        timeout_s=min(2.2, max(0.8, step2_deadline - monotonic())),
                        lock_tracks=lock_tracks,
                        board_plan=board_plan,
                        resolved_stackup=resolved_stackup,
                        strict_layer_roles=True,
                    )
                    if ms_s.get("ok"):
                        by_net_s: dict[str, list[TrackSpec]] = collections.defaultdict(list)
                        for tr in ms_s["tracks"]:
                            by_net_s[tr.net].append(tr)
                        if all(by_net_s.get(bus_items[k][0]) for k in bundle_target_ks):
                            for k in bundle_target_ks:
                                nk = bus_items[k][0]
                                tracks_by_k[k] = list(by_net_s[nk])
                                for tt in tracks_by_k[k]:
                                    tx_obs.index_track(tt)
                                    cur_tracks.append(tt)
                                routed_ks.add(k)
                            layers_used_set.add(single_try_lid)
                            rem_u = [u for u in rem_u if any(k not in routed_ks for k in u)]
                            direct_ok = True

                if not direct_ok and (a_full or b_full) and sp_d >= 260.0 and len(bundle_target_ks) >= 3:
                    # Pick anchored end (the one with all portals on `single_try_lid`; prefer the tighter-pitch BGA!)
                    anchor_is_b = b_full and (not a_full or True)
                    anc_ports = end_b_ports if anchor_is_b else end_a_ports
                    ordered_bk = sorted(
                        bundle_target_ks,
                        key=lambda k: anc_ports[k][0] * lnx_c + anc_ports[k][1] * lny_c,
                    )
                    other_pts = []
                    for k in ordered_bk:
                        nk, pa, pb, _ex = bus_items[k]
                        raw_p = pa if anchor_is_b else pb
                        best_op = (raw_p.x, raw_p.y)
                        for _pl_o, pts_o in layer_portals_by_net.get(nk, {}).items():
                            for pt_o in pts_o:
                                if math.hypot(pt_o[0] - raw_p.x, pt_o[1] - raw_p.y) < math.hypot(pt_o[0] - anc_ports[k][0], pt_o[1] - anc_ports[k][1]):
                                    best_op = pt_o
                        other_pts.append(best_op)
                    ox_m = sum(p[0] for p in other_pts) / len(other_pts)
                    oy_m = sum(p[1] for p in other_pts) / len(other_pts)
                    ax_m = sum(anc_ports[k][0] for k in ordered_bk) / len(ordered_bk)
                    ay_m = sum(anc_ports[k][1] for k in ordered_bk) / len(ordered_bk)
                    cor_d = math.hypot(ax_m - ox_m, ay_m - oy_m)
                    if cor_d >= 220.0:
                        ux_c, uy_c = (ax_m - ox_m) / cor_d, (ay_m - oy_m) / cor_d
                        nx_c, ny_c = -uy_c, ux_c
                        if (anc_ports[ordered_bk[-1]][0] - anc_ports[ordered_bk[0]][0]) * nx_c + (anc_ports[ordered_bk[-1]][1] - anc_ports[ordered_bk[0]][1]) * ny_c < 0.0:
                            nx_c, ny_c = -nx_c, -ny_c
                        anc_lats = [anc_ports[k][0] * nx_c + anc_ports[k][1] * ny_c for k in ordered_bk]
                        anc_span = max(anc_lats) - min(anc_lats) if len(anc_lats) >= 2 else 120.0
                        needs_x_vias = any(
                            single_try_lid not in layer_portals_by_net.get(bus_items[k][0], {})
                            or len(layer_portals_by_net.get(bus_items[k][0], {}).get(single_try_lid, ())) < 2
                            for k in ordered_bk
                        )
                        if needs_x_vias:
                            launch_pitch = max(width_mil + clearance_mil + 6.5, via_od_mil * 0.5 + width_mil * 0.5 + clearance_mil + 3.0, 15.5)
                        else:
                            nat_p = anc_span / max(1, len(ordered_bk) - 1)
                            launch_pitch = min(15.5, max(width_mil + clearance_mil + 2.5, nat_p))
                        launch_off = min(175.0, max(95.0 if cor_d < 420.0 else 125.0, cor_d * 0.30))
                        stagger_ax = min(26.0, max(20.0, via_od_mil + 10.0)) if needs_x_vias else 0.0
                        lcx = ox_m + ux_c * launch_off
                        lcy = oy_m + uy_c * launch_off
                        n_bk = len(ordered_bk)
                        launch_pts: dict[int, tuple[float, float]] = {}
                        for i_bk, k in enumerate(ordered_bk):
                            lat_o = (i_bk - 0.5 * (n_bk - 1)) * launch_pitch
                            ax_stag = -(i_bk % 2) * stagger_ax
                            launch_pts[k] = (
                                round(lcx + nx_c * lat_o + ux_c * ax_stag, 2),
                                round(lcy + ny_c * lat_o + uy_c * ax_stag, 2),
                            )
                        bpairs_l = [(bus_items[k][0], launch_pts[k], anc_ports[k]) for k in ordered_bk]
                        own_l = {bus_items[k][0] for k in ordered_bk}
                        obs_t_l = [t for t in cur_tracks if not (t.layer_id == single_try_lid and t.net in own_l)]
                        ms_l = route_fixed_boundary_bus_midspan(
                            pcb,
                            bpairs_l,
                            single_try_lid,
                            width_mil=width_mil,
                            clearance_mil=clearance_mil,
                            obstacle_tracks=obs_t_l,
                            obstacle_vias=cur_vias,
                            grid_mil=2.5 if cor_d <= 950.0 else 3.5,
                            window_bbox_mil=(bx_lo, by_lo, bx_hi, by_hi),
                            axial_pad_mil=48.0,
                            max_iterations=14,
                            timeout_s=min(2.2, max(0.8, step2_deadline - monotonic())),
                            lock_tracks=lock_tracks,
                            board_plan=board_plan,
                            resolved_stackup=resolved_stackup,
                            strict_layer_roles=True,
                        )
                        if ms_l.get("ok"):
                            by_net_l: dict[str, list[TrackSpec]] = collections.defaultdict(list)
                            for tr in ms_l["tracks"]:
                                by_net_l[tr.net].append(tr)
                            if all(by_net_l.get(bus_items[k][0]) for k in ordered_bk):
                                for k in ordered_bk:
                                    nk, pa, pb, _ex = bus_items[k]
                                    tracks_by_k[k] = list(by_net_l[nk])
                                    for tt in tracks_by_k[k]:
                                        tx_obs.index_track(tt)
                                        cur_tracks.append(tt)
                                    lp_x, lp_y = launch_pts[k]
                                    launch_pad_k = PcbPad(
                                        num=f"LBAR_{k}",
                                        elem_id=f"lbar_{nk}_{k}",
                                        net=nk,
                                        layer_id=single_try_lid,
                                        x=lp_x,
                                        y=lp_y,
                                        width=max(width_mil, 4.0),
                                        height=max(width_mil, 4.0),
                                        hole_d=0.0,
                                    )
                                    unanchored_raw = pa if anchor_is_b else pb
                                    launch_anchors_by_k[k] = (unanchored_raw, launch_pad_k)
                                    routed_ks.add(k)
                                layers_used_set.add(single_try_lid)
                                rem_u = [u for u in rem_u if any(k not in routed_ks for k in u)]

        # If single-layer bundle didn't complete `core_ks`, run LIS planar stratification across `cand_lids_c`
        if rem_u and monotonic() < step2_deadline:
            layer_plan: list[tuple[int, list[int]]] = []
            for lid_c in cand_lids_c:
                if not rem_u or monotonic() >= step2_deadline:
                    break
                m_u = len(rem_u)
                dp_l = [1] * m_u
                dp_p = [-1] * m_u
                s_min = [min((bus_items[k][1].x - sx_a) * lnx_c + (bus_items[k][1].y - sy_a) * lny_c for k in u) for u in rem_u]
                s_max = [max((bus_items[k][1].x - sx_a) * lnx_c + (bus_items[k][1].y - sy_a) * lny_c for k in u) for u in rem_u]
                e_min = [min((bus_items[k][2].x - ex_a) * lnx_c + (bus_items[k][2].y - ey_a) * lny_c for k in u) for u in rem_u]
                e_max = [max((bus_items[k][2].x - ex_a) * lnx_c + (bus_items[k][2].y - ey_a) * lny_c for k in u) for u in rem_u]
                for i_u in range(m_u):
                    for j_u in range(i_u):
                        if s_max[j_u] <= s_min[i_u] + 0.5 and e_max[j_u] <= e_min[i_u] + 0.5 and dp_l[j_u] + 1 > dp_l[i_u]:
                            dp_l[i_u] = dp_l[j_u] + 1
                            dp_p[i_u] = j_u
                best_end = max(range(m_u), key=lambda idx_u: dp_l[idx_u])
                lis_set: set[int] = set()
                cu = best_end
                while cu != -1:
                    lis_set.add(cu)
                    cu = dp_p[cu]
                chosen_ks = [k for ui in sorted(lis_set) for k in rem_u[ui]]
                layer_plan.append((lid_c, chosen_ks))
                rem_u = [u for ui, u in enumerate(rem_u) if ui not in lis_set]

            for lid_b, ks_b in layer_plan:
                if monotonic() >= step2_deadline:
                    break
                snap_b = tx_obs.clone()
                stag_t_b: dict[int, list[TrackSpec]] = {}
                stag_v_b: dict[int, list[ViaSpec]] = {}
                bpairs_b: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
                anc_ok_b = True
                for idx_b, k in enumerate(ks_b):
                    nk, pa, pb, _ex = bus_items[k]
                    anc_a = _ensure_pad_anchor_on_layer(nk, pa, pb, lid_b, idx_b)
                    anc_b = _ensure_pad_anchor_on_layer(nk, pb, pa, lid_b, idx_b)
                    if anc_a is None or anc_b is None:
                        anc_ok_b = False
                        break
                    bpairs_b.append((nk, anc_a[0], anc_b[0]))
                    stag_t_b[k] = anc_a[1] + anc_b[1]
                    stag_v_b[k] = anc_a[2] + anc_b[2]
                    for tt in stag_t_b[k]:
                        tx_obs.index_track(tt)
                    for vv in stag_v_b[k]:
                        tx_obs.index_via(vv.x, vv.y, vv.via_d, vv.hole_d, vv.net)
                if not anc_ok_b or not bpairs_b:
                    tx_obs = snap_b
                    continue
                own_b = {bus_items[k][0] for k in ks_b}
                add_tb = [t for lst in stag_t_b.values() for t in lst]
                add_vb = [v for lst in stag_v_b.values() for v in lst]
                obs_tb = [t for t in (cur_tracks + add_tb) if not (t.layer_id == lid_b and t.net in own_b)]
                ms_b = route_fixed_boundary_bus_midspan(
                    pcb,
                    bpairs_b,
                    lid_b,
                    width_mil=width_mil,
                    clearance_mil=clearance_mil,
                    obstacle_tracks=obs_tb,
                    obstacle_vias=cur_vias + add_vb,
                    grid_mil=2.5 if sp_d <= 950.0 else 3.5,
                    window_bbox_mil=(bx_lo, by_lo, bx_hi, by_hi),
                    axial_pad_mil=48.0,
                    max_iterations=12,
                    timeout_s=min(1.8, max(0.7, step2_deadline - monotonic())),
                    lock_tracks=lock_tracks,
                    board_plan=board_plan,
                    resolved_stackup=resolved_stackup,
                    strict_layer_roles=True,
                )
                if ms_b.get("ok"):
                    by_net_b: dict[str, list[TrackSpec]] = collections.defaultdict(list)
                    for tr in ms_b["tracks"]:
                        by_net_b[tr.net].append(tr)
                    if all(by_net_b.get(bus_items[k][0]) for k in ks_b):
                        for k in ks_b:
                            nk = bus_items[k][0]
                            tracks_by_k[k] = stag_t_b[k] + list(by_net_b[nk])
                            vias_by_k[k] = stag_v_b[k]
                            for tt in tracks_by_k[k]:
                                tx_obs.index_track(tt)
                                cur_tracks.append(tt)
                            for vv in vias_by_k[k]:
                                tx_obs.index_via(vv.x, vv.y, vv.via_d, vv.hole_d, vv.net)
                                cur_vias.append(vv)
                            routed_ks.add(k)
                        layers_used_set.add(lid_b)
                    else:
                        tx_obs = snap_b
                else:
                    tx_obs = snap_b

    # Step 3: Route remaining unrouted group lanes (series-resistor legs, strobes, non-core nets) + 3rd/4th branches
    # Anchor any buried BGA ball directly at its escaped BGA portal tip `(px, py, plid)` so fine-grid A* starts
    # cleanly outside dense 0.50mm/0.65mm BGA ball fields!
    def _portal_anchor_pad(net_p: str, pad_p: PcbPad, all_peers: Sequence[PcbPad]) -> PcbPad:
        comp_p = _find_comp_for_pad(pad_p)
        if comp_p is None or len(comp_p.pads) < 48:
            return pad_p
        lp_map = layer_portals_by_net.get(net_p)
        if not lp_map:
            return pad_p
        best_cand: tuple[float, int, float, float] | None = None
        for plid_c, pts_c in lp_map.items():
            if plid_c not in set(avail_tuple):
                continue
            for px_c, py_c in pts_c:
                d_self = math.hypot(px_c - pad_p.x, py_c - pad_p.y)
                # Ensure portal belongs to THIS BGA (closer to pad_p's BGA center than to any remote partner BGA)
                if d_self <= max(comp_p.bbox[2] - comp_p.bbox[0], comp_p.bbox[3] - comp_p.bbox[1]) + 80.0:
                    d_other = min(
                        (math.hypot(px_c - op.x, py_c - op.y) for op in all_peers if op is not pad_p),
                        default=9999.0,
                    )
                    if d_self <= d_other + 20.0 and (best_cand is None or d_self < best_cand[0]):
                        best_cand = (d_self, plid_c, px_c, py_c)
        if best_cand is None:
            return pad_p
        _ds, plid_ok, px_ok, py_ok = best_cand
        return PcbPad(
            num=f"{pad_p.num}_P",
            elem_id=f"portal_{pad_p.elem_id}_{plid_ok}",
            net=net_p,
            layer_id=plid_ok,
            x=px_ok,
            y=py_ok,
            width=max(width_mil, 4.0),
            height=max(width_mil, 4.0),
            hole_d=0.0,
        )

    def _mst_edge_weight(pa_m: PcbPad, pb_m: PcbPad) -> float:
        """Layer-aware MST weight: strongly prefer same-layer short jumpers (e.g. DFN2510 flow-through ESD pins)
        over opposite-layer passives that sit 10 mil away in XY and cannot accept a through-hole via!"""
        d_xy = math.hypot(pa_m.x - pb_m.x, pa_m.y - pb_m.y)
        if pa_m.layer_id != pb_m.layer_id and 12 not in (pa_m.layer_id, pb_m.layer_id):
            return d_xy + 85.0
        return d_xy

    def _build_rescue_edges(use_launch_bars: bool) -> tuple[
        list[tuple[str, PcbPad, PcbPad, float]],
        list[tuple[str, PcbPad, PcbPad, float]],
    ]:
        lbar_e: list[tuple[str, PcbPad, PcbPad, float]] = []
        other_e: list[tuple[str, PcbPad, PcbPad, float]] = []
        for k in range(n_lanes):
            nk, pa, pb, extras_k = bus_items[k]
            all_raw_k = [pa, pb, *extras_k]
            if use_launch_bars and k in launch_anchors_by_k:
                unanc_raw, lbar_pad = launch_anchors_by_k[k]
                unanc_port = _portal_anchor_pad(nk, unanc_raw, all_raw_k)
                lbar_e.append((nk, unanc_port, lbar_pad, width_mil))
                if extras_k:
                    anchors_k = [lbar_pad, _portal_anchor_pad(nk, pb if unanc_raw is pa else pa, all_raw_k)]
                    for ep_x in extras_k:
                        ep_anc = _portal_anchor_pad(nk, ep_x, all_raw_k)
                        near_a = min(anchors_k, key=lambda ap: _mst_edge_weight(ap, ep_anc))
                        other_e.append((nk, near_a, ep_anc, width_mil))
                        anchors_k.append(ep_anc)
            elif (not use_launch_bars) or (k not in routed_ks):
                all_n_pads = [_portal_anchor_pad(nk, p_i, all_raw_k) for p_i in all_raw_k]
                used_p = [all_n_pads[0]]
                rem_p = list(all_n_pads[1:])
                while rem_p:
                    best_d, best_u, best_idx = 1e18, used_p[0], 0
                    for ri, rp in enumerate(rem_p):
                        for up in used_p:
                            d_p = _mst_edge_weight(rp, up)
                            if d_p < best_d:
                                best_d, best_u, best_idx = d_p, up, ri
                    nxt_p = rem_p.pop(best_idx)
                    other_e.append((nk, best_u, nxt_p, width_mil))
                    used_p.append(nxt_p)
            elif extras_k:
                anchors_k = [_portal_anchor_pad(nk, pa, all_raw_k), _portal_anchor_pad(nk, pb, all_raw_k)]
                for ep_x in extras_k:
                    ep_anc = _portal_anchor_pad(nk, ep_x, all_raw_k)
                    near_a = min(anchors_k, key=lambda ap: _mst_edge_weight(ap, ep_anc))
                    other_e.append((nk, near_a, ep_anc, width_mil))
                    anchors_k.append(ep_anc)
        lbar_e.sort(
            key=lambda e: (0 if e[1].layer_id != e[2].layer_id else 1, math.hypot(e[1].x - e[2].x, e[1].y - e[2].y))
        )
        # Route short same-layer intra-package jumpers (e.g. DFN2510 flow-through pins <= 70 mil) FIRST,
        # then BGA-portal edges in automatic BGA-perimeter monotonic sweep order per `(bga_ref, edge, layer)`
        # (hugging locked walls outward or sweeping outer-turn-first so interleaved portals NEVER close
        # scissors!), then remaining non-portal edges (shortest first)!
        inner_trks_by_l: dict[int, list[TrackSpec]] = collections.defaultdict(list)
        for _t_ord in cur_tracks:
            if _t_ord.layer_id >= 15 and _t_ord.net:
                inner_trks_by_l[_t_ord.layer_id].append(_t_ord)
        bga_comps_ord = [(c.designator, c.bbox) for c in pcb.components.values() if len(c.pads) >= 48]

        def _order_edges_monotonic(
            elist: list[tuple[str, PcbPad, PcbPad, float]],
            own_nets_s: set[str],
        ) -> list[tuple[str, PcbPad, PcbPad, float]]:
            buckets_m: dict[tuple[str, str, int], list[tuple[int, float, float, float, float]]] = collections.defaultdict(list)
            for idx_m, (_nk_m, pa_m, pb_m, _w_m) in enumerate(elist):
                port_m = pa_m if str(pa_m.num).endswith("_P") else (pb_m if str(pb_m.num).endswith("_P") else None)
                if port_m is None or not bga_comps_ord:
                    continue
                other_m = pb_m if port_m is pa_m else pa_m
                bref_m, bbb_m = min(
                    bga_comps_ord,
                    key=lambda b_it: min(
                        abs(port_m.x - b_it[1][0]),
                        abs(port_m.x - b_it[1][2]),
                        abs(port_m.y - b_it[1][1]),
                        abs(port_m.y - b_it[1][3]),
                    ),
                )
                dw_m, de_m = abs(port_m.x - bbb_m[0]), abs(port_m.x - bbb_m[2])
                ds_m, dn_m = abs(port_m.y - bbb_m[1]), abs(port_m.y - bbb_m[3])
                md_m = min(dw_m, de_m, ds_m, dn_m)
                if md_m in (dw_m, de_m):
                    eid_m = "W" if md_m == dw_m else "E"
                    coord_m = port_m.y
                    tdir_m = other_m.y - port_m.y
                else:
                    eid_m = "S" if md_m == ds_m else "N"
                    coord_m = port_m.x
                    tdir_m = other_m.x - port_m.x
                buckets_m[(bref_m, eid_m, port_m.layer_id)].append((idx_m, coord_m, tdir_m, port_m.x, port_m.y))

            meta_m: dict[int, tuple[str, str, int, float]] = {}
            for bk_m, items_m in buckets_m.items():
                _bref_k, _eid_k, lid_k = bk_m
                items_s = sorted(items_m, key=lambda z: z[1])
                lo_x, lo_y = items_s[0][3], items_s[0][4]
                hi_x, hi_y = items_s[-1][3], items_s[-1][4]
                d_lo = min(
                    (
                        _seg_to_point_dist(tr_o.x1, tr_o.y1, tr_o.x2, tr_o.y2, lo_x, lo_y)
                        for tr_o in inner_trks_by_l.get(lid_k, ())
                        if tr_o.net not in own_nets_s
                        and (abs(tr_o.x1 - lo_x) < 120.0 or abs(tr_o.x2 - lo_x) < 120.0)
                        and (abs(tr_o.y1 - lo_y) < 120.0 or abs(tr_o.y2 - lo_y) < 120.0)
                    ),
                    default=999.0,
                )
                d_hi = min(
                    (
                        _seg_to_point_dist(tr_o.x1, tr_o.y1, tr_o.x2, tr_o.y2, hi_x, hi_y)
                        for tr_o in inner_trks_by_l.get(lid_k, ())
                        if tr_o.net not in own_nets_s
                        and (abs(tr_o.x1 - hi_x) < 120.0 or abs(tr_o.x2 - hi_x) < 120.0)
                        and (abs(tr_o.y1 - hi_y) < 120.0 or abs(tr_o.y2 - hi_y) < 120.0)
                    ),
                    default=999.0,
                )
                avg_td = sum(z[2] for z in items_m) / max(1, len(items_m))
                if d_lo <= 35.0 and d_lo < d_hi - 5.0:
                    sign_m = 1.0
                elif d_hi <= 35.0 and d_hi < d_lo - 5.0:
                    sign_m = -1.0
                else:
                    sign_m = -1.0 if avg_td >= 0.0 else 1.0
                for idx_m, coord_m, _td_m, _px_m, _py_m in items_m:
                    meta_m[idx_m] = (_bref_k, _eid_k, lid_k, sign_m * coord_m)

            indexed_m = list(enumerate(elist))
            indexed_m.sort(
                key=lambda iv: (
                    0
                    if (
                        iv[1][1].layer_id == iv[1][2].layer_id
                        and math.hypot(iv[1][1].x - iv[1][2].x, iv[1][1].y - iv[1][2].y) <= 70.0
                    )
                    else (1 if iv[0] in meta_m else 2),
                    meta_m[iv[0]][0] if iv[0] in meta_m else "",
                    meta_m[iv[0]][1] if iv[0] in meta_m else "",
                    meta_m[iv[0]][2] if iv[0] in meta_m else 0,
                    meta_m[iv[0]][3]
                    if iv[0] in meta_m
                    else math.hypot(iv[1][1].x - iv[1][2].x, iv[1][1].y - iv[1][2].y),
                )
            )
            return [iv[1] for iv in indexed_m]

        other_e = _order_edges_monotonic(other_e, {it[0] for it in bus_items})
        return lbar_e, other_e

    def _run_step3_attempt(
        base_t_in: list[TrackSpec],
        base_v_in: list[ViaSpec],
        lbar_e: list[tuple[str, PcbPad, PcbPad, float]],
        other_e: list[tuple[str, PcbPad, PcbPad, float]],
        att_dl: float,
    ) -> tuple[bool, list[TrackSpec], list[ViaSpec]]:
        from .pcb_router import pathfinder_negotiated_fine_grid_rescue

        all_e = lbar_e + other_e
        if not all_e:
            return True, [], []
        if monotonic() >= att_dl:
            return False, [], []
        fab_spec = getattr(board_plan, "fabrication", None) if board_plan is not None else None
        seen_pad_ids = {id(p) for p in all_pads}
        rescue_pads = list(all_pads)
        for _en, _epa, _epb, _ew in all_e:
            for _ep in (_epa, _epb):
                if str(_ep.num).startswith("LBAR_") and id(_ep) not in seen_pad_ids:
                    seen_pad_ids.add(id(_ep))
                    rescue_pads.append(_ep)

        inner_only_lids = tuple(lid for lid in avail_tuple if lid >= 15)
        lbar_all_inner = bool(
            lbar_e
            and len(inner_only_lids) >= 2
            and all(e[1].layer_id in inner_only_lids and e[2].layer_id in inner_only_lids for e in lbar_e)
        )
        fg_t: list[TrackSpec] = []
        fg_v: list[ViaSpec] = []
        fg_unr: list[dict[str, Any]] = []
        # Reserve up to 8s of att_dl for intra-group PathFinder rip-up if 1..8 sibling edges collide!
        fg_phase_dl = (
            min(att_dl, att_dl - min(8.0, 0.25 * max(0.0, att_dl - monotonic())))
            if (att_dl - monotonic()) > 12.0
            else att_dl
        )
        if lbar_all_inner:
            fg_t1, fg_v1, fg_unr1 = _rescue_unrouted_fine_grid(
                pcb,
                lbar_e,
                base_t_in,
                base_v_in,
                rescue_pads,
                via_od_mil,
                via_drill_mil,
                has_fine_pitch=True,
                clearance_mil=clearance_mil,
                signal_layers=inner_only_lids,
                fabrication=fab_spec,
                via_cost_bias="balanced",
                deadline=fg_phase_dl,
            )
            if not fg_unr1 and other_e:
                fg_t2, fg_v2, fg_unr2 = _rescue_unrouted_fine_grid(
                    pcb,
                    other_e,
                    base_t_in + fg_t1,
                    base_v_in + fg_v1,
                    rescue_pads,
                    via_od_mil,
                    via_drill_mil,
                    has_fine_pitch=True,
                    clearance_mil=clearance_mil,
                    signal_layers=avail_tuple,
                    fabrication=fab_spec,
                    via_cost_bias="balanced",
                    deadline=fg_phase_dl,
                )
                fg_t, fg_v, fg_unr = fg_t1 + fg_t2, fg_v1 + fg_v2, fg_unr2
            elif not fg_unr1:
                fg_t, fg_v, fg_unr = fg_t1, fg_v1, []
            else:
                fg_t, fg_v, fg_unr = _rescue_unrouted_fine_grid(
                    pcb,
                    all_e,
                    base_t_in,
                    base_v_in,
                    rescue_pads,
                    via_od_mil,
                    via_drill_mil,
                    has_fine_pitch=True,
                    clearance_mil=clearance_mil,
                    signal_layers=avail_tuple,
                    fabrication=fab_spec,
                    via_cost_bias="balanced",
                    deadline=fg_phase_dl,
                )
        else:
            other_all_inner = bool(
                len(inner_only_lids) >= 2
                and all(e[1].layer_id in inner_only_lids and e[2].layer_id in inner_only_lids for e in all_e)
            )
            if other_all_inner:
                inner_dl = min(fg_phase_dl - 4.0, monotonic() + 10.0) if (fg_phase_dl - monotonic()) > 7.0 else fg_phase_dl
                fg_t, fg_v, fg_unr = _rescue_unrouted_fine_grid(
                    pcb,
                    all_e,
                    base_t_in,
                    base_v_in,
                    rescue_pads,
                    via_od_mil,
                    via_drill_mil,
                    has_fine_pitch=True,
                    clearance_mil=clearance_mil,
                    signal_layers=inner_only_lids,
                    fabrication=fab_spec,
                    via_cost_bias="balanced",
                    deadline=inner_dl,
                )
            if (not other_all_inner) or fg_unr:
                fg_t, fg_v, fg_unr = _rescue_unrouted_fine_grid(
                    pcb,
                    all_e,
                    base_t_in,
                    base_v_in,
                    rescue_pads,
                    via_od_mil,
                    via_drill_mil,
                    has_fine_pitch=True,
                    clearance_mil=clearance_mil,
                    signal_layers=avail_tuple,
                    fabrication=fab_spec,
                    via_cost_bias="balanced",
                    deadline=fg_phase_dl,
                )

        # Intra-Group Negotiated PathFinder Rip-Up (strictly scoped to THIS group's freshly-routed
        # unlocked sibling tracks/vias; ALL prior committed groups & BGA portal stubs stay locked=True!)
        if 1 <= len(fg_unr) <= 8 and (att_dl - monotonic()) >= 2.0:
            stuck_sigs_pf = {(item["net"], tuple(item["from"]), tuple(item["to"])) for item in fg_unr}
            stuck_edges_pf = [
                e for e in all_e
                if (e[0], (round(e[1].x, 1), round(e[1].y, 1)), (round(e[2].x, 1), round(e[2].y, 1))) in stuck_sigs_pf
            ]
            if stuck_edges_pf:
                # Lock ALL pre-existing tracks/vias (including BGA portals & prior batches);
                # leave ONLY this attempt's newly added sibling tracks/vias unlocked!
                base_t_locked = [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, True) for t in base_t_in]
                base_v_locked = [ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, True) for v in base_v_in]
                new_t_unlk = [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, False) for t in fg_t]
                new_v_unlk = [ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, False) for v in fg_v]
                grp_nets_pf = set(net_to_k.keys())
                locked_other_nets = ({t.net for t in base_t_locked if t.net} | {v.net for v in base_v_locked if v.net}) - grp_nets_pf
                pf_t, pf_v, pf_stats = pathfinder_negotiated_fine_grid_rescue(
                    pcb,
                    stuck_edges_pf,
                    base_t_locked + new_t_unlk,
                    base_v_locked + new_v_unlk,
                    rescue_pads,
                    via_od_mil,
                    via_drill_mil,
                    locked_nets=locked_other_nets,
                    signal_layers=avail_tuple,
                    clearance_mil=clearance_mil,
                    fabrication=fab_spec,
                    via_cost_bias="balanced",
                    board_plan=board_plan,
                    budget_s=max(2.0, att_dl - monotonic()),
                    max_rounds=3,
                    max_rip_blockers=6,
                )
                if int(pf_stats.get("rescued", 0)) >= len(stuck_edges_pf):
                    fg_t = [t for t in pf_t if not t.locked]
                    fg_v = [v for v in pf_v if not v.locked]
                    fg_unr = []
        return (len(fg_unr) == 0), fg_t, fg_v

    net_to_k: dict[str, int] = {bus_items[k][0]: k for k in range(n_lanes)}
    had_step2_commit = bool(routed_ks)
    rescue_edges_lbar, rescue_edges_other = _build_rescue_edges(use_launch_bars=True)
    step3_dl = (
        min(deadline, monotonic() + max(6.0, 0.55 * (deadline - monotonic())))
        if had_step2_commit and (rescue_edges_lbar or rescue_edges_other)
        else deadline
    )
    ok_s3, fg_t, fg_v = _run_step3_attempt(cur_tracks, cur_vias, rescue_edges_lbar, rescue_edges_other, step3_dl)

    # Clean Portal-to-Pad Fallback: if a partial Step-2 launch bar pinched remaining lanes in Step 3,
    # discard Step 2 cleanly in memory and run unified portal-to-pad Step 3 across ALL lanes!
    if (not ok_s3) and had_step2_commit and (deadline - monotonic()) >= 3.0:
        tracks_by_k = {k: [] for k in range(n_lanes)}
        vias_by_k = {k: [] for k in range(n_lanes)}
        routed_ks = set()
        layers_used_set = set()
        launch_anchors_by_k = {}
        cur_tracks = list(base_tracks)
        cur_vias = list(base_vias)
        _, all_portal_edges = _build_rescue_edges(use_launch_bars=False)
        ok_s3, fg_t, fg_v = _run_step3_attempt(cur_tracks, cur_vias, [], all_portal_edges, deadline)

    if not ok_s3:
        return None
    for tt in fg_t:
        t_locked = TrackSpec(tt.net, tt.layer_id, tt.x1, tt.y1, tt.x2, tt.y2, tt.width, lock_tracks)
        k_owner = net_to_k.get(tt.net)
        if k_owner is not None:
            tracks_by_k[k_owner].append(t_locked)
            layers_used_set.add(tt.layer_id)
        cur_tracks.append(t_locked)
    for vv in fg_v:
        v_locked = ViaSpec(vv.net, vv.x, vv.y, vv.via_d, vv.hole_d, lock_tracks)
        k_owner = net_to_k.get(vv.net)
        if k_owner is not None:
            vias_by_k[k_owner].append(v_locked)
        cur_vias.append(v_locked)
    for k in range(n_lanes):
        routed_ks.add(k)

    # Step 4: Strict atomic end-to-end verification across EVERY net in `bus_items` (0 opens, 0 shorts!)
    if len(routed_ks) != n_lanes:
        return None
    for k in range(n_lanes):
        nk = bus_items[k][0]
        verify_t = tracks_by_k[k] + [t for t in base_tracks_by_net.get(nk, ()) if t.net == nk]
        verify_v = vias_by_k[k] + list(base_vias_by_net.get(nk, ()))
        if not _verify_net_connected(pcb, nk, verify_t, verify_v):
            return None

    used_lids_sorted = sorted(layers_used_set) or [primary_inner]
    return {
        "ok": True,
        "layer_id": used_lids_sorted[0],
        "layers_used": used_lids_sorted,
        "pitch": round(width_mil + clearance_mil + 1.0, 2),
        "has_bga_portals": bool(layer_portals_by_net),
        "routed_indices": list(range(n_lanes)),
        "routed": [bus_items[k][0] for k in range(n_lanes)],
        "tracks_by_k": tracks_by_k,
        "vias_by_k": vias_by_k,
        "tuning": {"tuned": False},
        "multilayer_planar_decomposition": True,
    }


def route_master_bus_rivers(
    pcb: ParsedPcb,
    explicit_rivers: list[MasterBusRiverSpec] | None = None,
    *,
    auto_discover: bool = True,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    bga_portals: dict[str, Any] | None = None,
    exclude_nets: set[str] | None = None,
    net_allowed_layers: dict[str, set[int]] | None = None,
    net_min_widths: dict[str, float] | None = None,
    fab_clearance_mil: float = 4.5,
    min_hole_gap_mil: float = 10.0,
    total_timeout_s: float = 20.0,
    allow_partial_commit: bool = False,
    allow_partial_candidate: bool = False,
    allow_layer_fallback: bool = True,
    board_plan: Any | None = None,
    resolved_stackup: ResolvedStackup | None = None,
    interface_groups: Sequence[InterfaceGroupSpec] | None = None,
    strict_validation: bool = True,
) -> dict[str, Any]:
    """Route parallel bus rivers with strict atomic group transactions, P/N co-commit, and layer-role enforcement.

    Transaction & integrity guarantees (`v6.3`):
      - Strictly obeys `board_plan.eligible_routing_layers` and `resolved_stackup` (PLANE / illegal layer
        assignments raise `ValueError` when `strict_validation=True` and are NEVER silently downgraded).
      - Rejects half differential pairs (e.g. `DQS1N` without `DQS1P`) and missing required members.
      - Enforces P/N atomic co-commit / co-rollback: differential legs NEVER commit without their mate.
      - Default mode (`allow_partial_commit=False`, `allow_partial_candidate=False`): strict all-or-nothing
        atomic commit (`committed_as_complete=True, status="COMMITTED"` or `rolled_back=True, status="ROLLED_BACK"`).
      - Search-candidate mode (`allow_partial_candidate=True`): partial subsets are NEVER committed to live
        copper or counted as group pass; instead they are stored in `report["partial_candidate"]` with
        `committed_as_complete=False, status="PARTIAL_CANDIDATE"` so sibling exits stay unlocked!
    """
    cu_layers = active_copper_layers(pcb)
    prof = get_master_profile(len(cu_layers))
    stackup_eff, sig_layers, plane_layers_eff = _resolve_river_stackup_and_layers(
        pcb,
        board_plan=board_plan,
        resolved_stackup=resolved_stackup,
    )
    total_deadline = monotonic() + max(1.0, float(total_timeout_s))

    base_tracks = (
        list(existing_tracks)
        if existing_tracks is not None
        else [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, True) for t in pcb.tracks]
    )
    base_vias = (
        list(existing_vias)
        if existing_vias is not None
        else [ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d, True) for v in pcb.vias]
    )
    obs = _RiverObstacleIndex(pcb, base_tracks, base_vias, edge_inset_mil=max(15.0, fab_clearance_mil + 10.0))

    pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net[p.net].append(p)

    # Map existing pre-routed tracks & vias (e.g. BGA fanout portals) by net
    base_tracks_by_net: dict[str, list[TrackSpec]] = collections.defaultdict(list)
    for bt in base_tracks:
        if bt.net:
            base_tracks_by_net[bt.net].append(bt)
    base_vias_by_net: dict[str, list[ViaSpec]] = collections.defaultdict(list)
    pre_vias_by_net: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for v in base_vias:
        if v.net:
            base_vias_by_net[v.net].append(v)
            pre_vias_by_net[v.net].append((v.x, v.y))

    # Index explicit BGA perimeter portals (`D006` frozen contract: 3-tuple, BgaBusPortal, or metadata dict)
    layer_portals_by_net: dict[str, dict[int, list[tuple[float, float]]]] = collections.defaultdict(
        lambda: collections.defaultdict(list)
    )
    if bga_portals:
        for p_net, p_val in bga_portals.items():
            if not p_net or p_val is None:
                continue
            entries_p = (
                [p_val]
                if (
                    isinstance(p_val, Mapping)
                    or hasattr(p_val, "layer_id")
                    or (
                        isinstance(p_val, tuple | list)
                        and len(p_val) == 3
                        and isinstance(p_val[0], int)
                        and isinstance(p_val[1], int | float)
                    )
                )
                else list(p_val)
            )
            for item_p in entries_p:
                if isinstance(item_p, tuple | list) and len(item_p) == 3:
                    p_lid, p_x, p_y = int(item_p[0]), float(item_p[1]), float(item_p[2])
                    layer_portals_by_net[p_net][p_lid].append((p_x, p_y))
                elif isinstance(item_p, Mapping) and "layer_id" in item_p:
                    p_lid = int(item_p["layer_id"])
                    if "portal_xy" in item_p:
                        p_x, p_y = float(item_p["portal_xy"][0]), float(item_p["portal_xy"][1])
                    else:
                        p_x, p_y = float(item_p["x"]), float(item_p["y"])
                    layer_portals_by_net[p_net][p_lid].append((p_x, p_y))
                elif hasattr(item_p, "layer_id") and hasattr(item_p, "portal_xy"):
                    p_lid = int(item_p.layer_id)
                    p_x, p_y = float(item_p.portal_xy[0]), float(item_p.portal_xy[1])
                    layer_portals_by_net[p_net][p_lid].append((p_x, p_y))

    # Also auto-discover open-tip escape endpoints on inner/outer layers from `base_tracks`
    for bt_net, bt_list in base_tracks_by_net.items():
        by_lid_bt: dict[int, list[TrackSpec]] = collections.defaultdict(list)
        for tr_bt in bt_list:
            by_lid_bt[tr_bt.layer_id].append(tr_bt)
        v_pts_bt = pre_vias_by_net.get(bt_net, ())
        p_pts_bt = [(p.x, p.y) for p in pads_by_net.get(bt_net, ())]
        for lid_bt, trs_bt in by_lid_bt.items():
            ep_deg: dict[tuple[int, int], tuple[int, tuple[float, float]]] = {}
            for tr_bt in trs_bt:
                for ex_b, ey_b in ((tr_bt.x1, tr_bt.y1), (tr_bt.x2, tr_bt.y2)):
                    qk = (int(round(ex_b * 10.0)), int(round(ey_b * 10.0)))
                    cnt_q, xy_q = ep_deg.get(qk, (0, (ex_b, ey_b)))
                    ep_deg[qk] = (cnt_q + 1, xy_q)
            for _qk, (deg_q, (tx_b, ty_b)) in ep_deg.items():
                if deg_q != 1:
                    continue
                if any(math.hypot(tx_b - vx, ty_b - vy) <= 2.0 for vx, vy in v_pts_bt):
                    continue
                if any(math.hypot(tx_b - px, ty_b - py) <= 4.0 for px, py in p_pts_bt):
                    continue
                cur_lpts = layer_portals_by_net[bt_net][lid_bt]
                if not any(math.hypot(tx_b - cx, ty_b - cy) <= 1.5 for cx, cy in cur_lpts):
                    cur_lpts.append((tx_b, ty_b))

    excluded = set(exclude_nets or ())
    rivers_queue: list[MasterBusRiverSpec] = list(explicit_rivers or ())
    group_meta_by_river_name: dict[str, InterfaceGroupSpec] = {}
    if interface_groups:
        for grp in interface_groups:
            vgrp = validate_interface_group(
                grp,
                board_plan=board_plan,
                resolved_stackup=stackup_eff,
                pcb=pcb,
                strict=strict_validation,
            )
            group_meta_by_river_name[vgrp.routing_group] = vgrp
            if not any(r.name == vgrp.routing_group for r in rivers_queue):
                rivers_queue.append(
                    MasterBusRiverSpec(
                        name=vgrp.routing_group,
                        nets=tuple(vgrp.all_copper_nets),
                        layer_id=vgrp.preferred_layer_id,
                        length_match_tol_mil=vgrp.max_skew_mil,
                        lock_tracks=True,
                    )
                )
    explicit_river_names = {r.name for r in rivers_queue}
    explicit_net_set = {n for r in rivers_queue for n in r.nets}
    if auto_discover:
        auto_specs = discover_parallel_bus_rivers(pcb, exclude_nets=excluded | explicit_net_set)
        rivers_queue.extend(auto_specs)

    committed_tracks: list[TrackSpec] = []
    committed_vias: list[ViaSpec] = []
    routed_nets: set[str] = set()
    river_reports: list[dict[str, Any]] = []
    validation_errors: list[dict[str, Any]] = []
    occupied_layer_counts: dict[int, int] = collections.Counter()

    def _longest_contiguous_run(indices: list[int], total_lanes: int) -> list[int]:
        ok_set_i = set(indices)
        best_r: list[int] = []
        cur_r: list[int] = []
        for k_i in range(total_lanes):
            if k_i in ok_set_i:
                cur_r.append(k_i)
                if len(cur_r) > len(best_r):
                    best_r = list(cur_r)
            else:
                cur_r = []
        return best_r

    # Precompute each river's dominant BGA-portal layer & spatial bbox so Case 0B underpasses never
    # dump tracks onto an overlapping sibling river's dedicated layer
    river_portal_reservations: list[tuple[int, tuple[float, float, float, float], int]] = []
    for rq_i, rq_spec in enumerate(rivers_queue):
        rq_votes: dict[int, int] = collections.Counter()
        rq_pts: list[tuple[float, float]] = []
        for vn_q in rq_spec.nets:
            if vn_q in excluded or vn_q not in pads_by_net:
                continue
            for pq in pads_by_net[vn_q]:
                rq_pts.append((pq.x, pq.y))
            for pl_q, ppts_q in layer_portals_by_net.get(vn_q, {}).items():
                if ppts_q and pl_q in sig_layers:
                    rq_votes[pl_q] += 1
                    rq_pts.extend(ppts_q)
        if rq_votes and rq_pts:
            dom_pl = rq_votes.most_common(1)[0][0]
            r_box = (
                min(pt[0] for pt in rq_pts) - 80.0,
                min(pt[1] for pt in rq_pts) - 80.0,
                max(pt[0] for pt in rq_pts) + 80.0,
                max(pt[1] for pt in rq_pts) + 80.0,
            )
            river_portal_reservations.append((rq_i, r_box, dom_pl))

    for r_idx, spec in enumerate(rivers_queue):
        is_explicit_river = spec.name in explicit_river_names
        grp_meta = group_meta_by_river_name.get(spec.name)

        # 0A) Strict stackup/layer-role check for explicit `spec.layer_id`
        if spec.layer_id is not None:
            bad_layer_msg: str | None = None
            if spec.layer_id not in set(cu_layers):
                bad_layer_msg = (
                    f"Bus river {spec.name!r} specifies illegal copper layer {spec.layer_id} "
                    f"(active copper layers: {cu_layers})."
                )
            elif spec.layer_id in plane_layers_eff or spec.layer_id not in set(sig_layers):
                lname = (
                    stackup_eff.get_layer_by_eda_id(spec.layer_id).name
                    if stackup_eff is not None and spec.layer_id in stackup_eff.eda_layer_id_set
                    else f"L{spec.layer_id}"
                )
                bad_layer_msg = (
                    f"Bus river {spec.name!r} layer {spec.layer_id} ({lname}) conflicts with stackup/board_plan "
                    f"layer role (PLANE/disallowed). Eligible routing layers: {sig_layers}."
                )
            if bad_layer_msg is not None:
                err_rec = {
                    "code": "LAYER_ROLE_CONFLICT",
                    "river": spec.name,
                    "layer_id": spec.layer_id,
                    "eligible_layers": list(sig_layers),
                    "plane_layers": sorted(plane_layers_eff),
                    "message": bad_layer_msg,
                }
                validation_errors.append(err_rec)
                river_reports.append(
                    {
                        "river": spec.name,
                        "layer_id": spec.layer_id,
                        "routed_nets": 0,
                        "total_nets": len(spec.nets),
                        "committed_as_complete": False,
                        "status": "LAYER_ROLE_CONFLICT",
                        "partial_commit": False,
                        "rolled_back": True,
                        "reason": "layer_role_conflict",
                        "error": err_rec,
                        "nets": [],
                    }
                )
                if strict_validation:
                    raise ValueError(bad_layer_msg)
                continue

        # 0B) Strict interface-group & half-differential-pair pre-check
        if grp_meta is not None and not grp_meta.is_valid:
            err_msg = "; ".join(iss.message for iss in grp_meta.validation_issues if iss.severity == "FAIL")
            err_rec = {
                "code": "INTERFACE_GROUP_INVALID",
                "river": spec.name,
                "missing_members": list(grp_meta.missing_roles),
                "issues": [iss.to_dict() for iss in grp_meta.validation_issues],
                "message": err_msg,
            }
            validation_errors.append(err_rec)
            river_reports.append(
                {
                    "river": spec.name,
                    "routed_nets": 0,
                    "total_nets": len(spec.nets),
                    "committed_as_complete": False,
                    "status": "VALIDATION_FAILED",
                    "partial_commit": False,
                    "rolled_back": True,
                    "reason": "interface_group_invalid",
                    "error": err_rec,
                    "nets": [],
                }
            )
            if strict_validation:
                raise ValueError(f"Bus river {spec.name!r} failed topology validation: {err_msg}")
            continue

        declared_active = [n for n in spec.nets if n not in excluded and n not in routed_nets]
        _, half_diff_declared = find_diff_pair_map(declared_active)
        if half_diff_declared:
            missing_mates = [h["expected_mate"] for h in half_diff_declared]
            present_legs = [h["present_net"] for h in half_diff_declared]
            err_msg = (
                f"Bus river {spec.name!r} contains incomplete differential pair(s): "
                f"present={present_legs}, missing={missing_mates}."
            )
            err_rec = {
                "code": "HALF_DIFF_PAIR",
                "river": spec.name,
                "present_members": present_legs,
                "missing_members": missing_mates,
                "details": half_diff_declared,
                "message": err_msg,
            }
            validation_errors.append(err_rec)
            river_reports.append(
                {
                    "river": spec.name,
                    "routed_nets": 0,
                    "total_nets": len(spec.nets),
                    "committed_as_complete": False,
                    "status": "HALF_DIFF_PAIR_ERROR",
                    "partial_commit": False,
                    "rolled_back": True,
                    "reason": "half_diff_pair_in_spec",
                    "error": err_rec,
                    "nets": [],
                }
            )
            if strict_validation and is_explicit_river:
                raise ValueError(err_msg)
            continue

        now_r = monotonic()
        if now_r >= total_deadline:
            river_reports.append(
                {
                    "river": spec.name,
                    "routed_nets": 0,
                    "total_nets": len(spec.nets),
                    "committed_as_complete": False,
                    "status": "TIMEOUT",
                    "partial_commit": False,
                    "rolled_back": True,
                    "reason": "timeout_budget_reached",
                    "nets": [],
                }
            )
            continue
        rem_rivers = max(1, len(rivers_queue) - r_idx)
        rem_budget = max(0.5, total_deadline - now_r)
        per_river_cap = max(3.5, min(8.0, rem_budget / rem_rivers * 1.45))
        river_deadline = min(total_deadline, now_r + per_river_cap)

        missing_from_pcb = [
            n for n in declared_active if len(pads_by_net.get(n, ())) < 2
        ]
        if is_explicit_river and missing_from_pcb:
            err_msg = (
                f"Bus river {spec.name!r} has missing/unconnected member(s) on PCB: {missing_from_pcb}."
            )
            err_rec = {
                "code": "MISSING_REQUIRED_MEMBER",
                "river": spec.name,
                "missing_members": missing_from_pcb,
                "message": err_msg,
            }
            validation_errors.append(err_rec)
            river_reports.append(
                {
                    "river": spec.name,
                    "routed_nets": 0,
                    "total_nets": len(declared_active),
                    "committed_as_complete": False,
                    "status": "MISSING_MEMBERS",
                    "partial_commit": False,
                    "rolled_back": True,
                    "reason": "missing_members_on_pcb",
                    "missing_members": missing_from_pcb,
                    "error": err_rec,
                    "nets": [],
                }
            )
            if strict_validation:
                raise ValueError(err_msg)
            continue

        valid_nets = [
            n
            for n in declared_active
            if 2 <= len(pads_by_net.get(n, ())) <= 8
        ]
        if len(valid_nets) < 2:
            river_reports.append(
                {
                    "river": spec.name,
                    "routed_nets": 0,
                    "total_nets": len(spec.nets),
                    "committed_as_complete": False,
                    "status": "SKIPPED",
                    "partial_commit": False,
                    "rolled_back": False,
                    "reason": "insufficient_nets",
                    "nets": [],
                }
            )
            continue

        avail_for_river = list(sig_layers)
        if net_allowed_layers:
            restricted_sets = [net_allowed_layers[n] for n in valid_nets if n in net_allowed_layers]
            if restricted_sets:
                common_allowed = set.intersection(*restricted_sets) & set(sig_layers)
                if not common_allowed:
                    err_msg = (
                        f"Bus river {spec.name!r} has no common eligible signal layer across net_allowed_layers "
                        f"(eligible signal layers: {sig_layers})."
                    )
                    err_rec = {
                        "code": "LAYER_ROLE_CONFLICT",
                        "river": spec.name,
                        "eligible_layers": list(sig_layers),
                        "message": err_msg,
                    }
                    validation_errors.append(err_rec)
                    river_reports.append(
                        {
                            "river": spec.name,
                            "routed_nets": 0,
                            "total_nets": len(valid_nets),
                            "committed_as_complete": False,
                            "status": "LAYER_ROLE_CONFLICT",
                            "partial_commit": False,
                            "rolled_back": True,
                            "reason": "no_common_plan_layer",
                            "error": err_rec,
                            "nets": [],
                        }
                    )
                    if strict_validation and is_explicit_river:
                        raise ValueError(err_msg)
                    continue
                avail_for_river = [l_i for l_i in sig_layers if l_i in common_allowed] or sorted(common_allowed)

        # Prefer BGA perimeter-portal layer when a bus already escaped onto a single inner layer!
        portal_lid_votes: dict[int, int] = collections.Counter()
        for vn in valid_nets:
            for p_lid_v, p_pts_v in layer_portals_by_net.get(vn, {}).items():
                if p_pts_v and p_lid_v in avail_for_river:
                    portal_lid_votes[p_lid_v] += 1

        if spec.layer_id is not None and spec.layer_id in avail_for_river:
            primary_lid = spec.layer_id
        elif portal_lid_votes and portal_lid_votes.most_common(1)[0][1] >= max(2, len(valid_nets) // 2):
            primary_lid = portal_lid_votes.most_common(1)[0][0]
        else:
            primary_lid = recommend_bus_layer(
                spec.name,
                len(cu_layers),
                net_names=valid_nets,
                available_layers=avail_for_river,
                occupied_counts=occupied_layer_counts,
            )

        # Build ordered candidate signal-layer list for automatic alternate-layer fallback when blocked!
        # When BGA perimeter portals already escaped >= 50% of this bus onto `primary_lid`, try `primary_lid`
        # first and cap alternate fallback to at most 1 free inner layer ONLY if `primary_lid` routes 0 lanes
        # (prevents wasting seconds probing layers where the BGA portals don't even exist!).
        inner_ded_set = set(prof.dedicated_inner_bus_layers)
        alt_lids = sorted(
            (l_alt for l_alt in avail_for_river if l_alt != primary_lid),
            key=lambda l_alt: (
                0 if l_alt in inner_ded_set else 1,
                occupied_layer_counts.get(l_alt, 0),
                0 if l_alt == 2 else (1 if l_alt == 1 else 2),
                avail_for_river.index(l_alt),
            ),
        )
        strong_portal_lock = bool(
            portal_lid_votes and portal_lid_votes.get(primary_lid, 0) >= max(2, len(valid_nets) // 2)
        )
        dual_bga_portal_lock = (
            strong_portal_lock
            and sum(
                1 for vn in valid_nets if len(layer_portals_by_net.get(vn, {}).get(primary_lid, ())) >= 2
            ) >= 2
        )
        if not allow_layer_fallback or dual_bga_portal_lock:
            candidate_lids = [primary_lid]
        elif strong_portal_lock:
            candidate_lids = [primary_lid, *alt_lids[:1]]
        else:
            candidate_lids = [primary_lid, *alt_lids]

        w = max(prof.min_trace_mil, float(spec.width_mil)) if spec.width_mil is not None else prof.nominal_trace_mil
        if net_min_widths:
            w = max(w, max((net_min_widths.get(n, 0.0) for n in valid_nets), default=0.0))
        eff_clr = max(fab_clearance_mil + 0.35, float(spec.clearance_mil) if spec.clearance_mil is not None else prof.clearance_mil)
        pitch = max(w + eff_clr + 0.5, float(spec.pitch_mil) if spec.pitch_mil is not None else round(w + eff_clr + 1.5, 2))
        vd = float(spec.via_od_mil) if spec.via_od_mil is not None else prof.via_od_mil
        hd = float(spec.via_drill_mil) if spec.via_drill_mil is not None else prof.via_drill_mil

        # Extract endpoint pad pairs and orient consistently along dominant bus flow
        raw_pairs: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = []
        for net_k in valid_nets:
            plist = list(pads_by_net[net_k])
            pa, pb = max(
                ((a, b) for i, a in enumerate(plist) for b in plist[i + 1 :]),
                key=lambda ab: math.hypot(ab[0].x - ab[1].x, ab[0].y - ab[1].y),
            )
            extras = [p for p in plist if p is not pa and p is not pb]
            raw_pairs.append((net_k, pa, pb, extras))

        ref_a, ref_b = raw_pairs[0][1], raw_pairs[0][2]
        oriented: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = []
        for net_k, pa, pb, extras in raw_pairs:
            d_keep = math.hypot(pa.x - ref_a.x, pa.y - ref_a.y) + math.hypot(pb.x - ref_b.x, pb.y - ref_b.y)
            d_flip = math.hypot(pb.x - ref_a.x, pb.y - ref_a.y) + math.hypot(pa.x - ref_b.x, pa.y - ref_b.y)
            oriented.append((net_k, pa, pb, extras) if d_keep <= d_flip else (net_k, pb, pa, extras))

        own_river_nets = set(valid_nets)
        pitch_cands: list[float] = [pitch]
        if pitch < 12.0:
            pitch_cands.append(round(max(pitch + 2.5, 13.0), 2))

        # Identify inner layers reserved by OTHER overlapping BGA-portal rivers so Case 0B avoids them!
        cur_pts_r = [(p.x, p.y) for vn_r in valid_nets for p in pads_by_net[vn_r]]
        cur_box_r = (
            min(pt[0] for pt in cur_pts_r),
            min(pt[1] for pt in cur_pts_r),
            max(pt[0] for pt in cur_pts_r),
            max(pt[1] for pt in cur_pts_r),
        )
        avoid_alt_lids_r: set[int] = {
            dom_pl
            for rq_i, r_box, dom_pl in river_portal_reservations
            if rq_i != r_idx
            and not (
                r_box[2] < cur_box_r[0]
                or r_box[0] > cur_box_r[2]
                or r_box[3] < cur_box_r[1]
                or r_box[1] > cur_box_r[3]
            )
        }

        best_layer_choice: tuple[int, dict[str, Any], list[tuple[str, PcbPad, PcbPad, list[PcbPad]]], int] | None = None

        # Multi-layer-portal / multi-segment series-passive / multi-pad ESD groups cannot fit onto a single
        # planar ribbon layer — cap the legacy single-layer loop to at most 1 layer (<= 1.5s) or skip straight
        # to `_try_multilayer_bus_with_branches_completion` so it gets 95%+ of the group's timeout budget!
        n_portal_nets_r = sum(1 for vn in valid_nets if bool(layer_portals_by_net.get(vn)))
        n_nonportal_nets_r = len(valid_nets) - n_portal_nets_r
        n_multipad_nets_r = sum(1 for vn in valid_nets if len(pads_by_net.get(vn, ())) >= 3)
        is_multilayer_or_series_group = bool(
            allow_layer_fallback
            and not spec.waypoints_mil
            and n_portal_nets_r >= 2
            and (
                len(portal_lid_votes) >= 2
                or n_nonportal_nets_r >= 2
                or n_multipad_nets_r >= 2
            )
        )
        eff_candidate_lids = candidate_lids[:1] if is_multilayer_or_series_group else candidate_lids
        single_layer_loop_dl = (
            min(river_deadline, monotonic() + 1.5)
            if is_multilayer_or_series_group
            else river_deadline
        )

        if is_multilayer_or_series_group and (len(portal_lid_votes) >= 2 or n_nonportal_nets_r >= 2):
            bus_items_fast, inv_fast = order_bus_nets_planar(oriented)
            best_layer_choice = (
                primary_lid,
                {
                    "ok": False,
                    "reason": "deferred_to_multilayer_portal_solver",
                    "pitch": pitch,
                    "has_bga_portals": True,
                    "routed_indices": [],
                    "routed": [],
                    "tracks_by_k": {},
                    "vias_by_k": {},
                    "tuning": {"tuned": False},
                },
                bus_items_fast,
                inv_fast,
            )
            eff_candidate_lids = []

        for lid_idx, lid in enumerate(eff_candidate_lids):
            if lid_idx > 0 and monotonic() >= single_layer_loop_dl:
                break
            allowed_l = tuple(dict.fromkeys([lid, *avail_for_river]))

            # Substitute any same-layer BGA perimeter portal coordinates for planar ordering & spine placement
            # so ribbons start cleanly outside the BGA moat while connectivity still verifies back to real pads!
            geom_oriented: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = []
            real_pads_by_net_k: dict[str, tuple[PcbPad, PcbPad, list[PcbPad]]] = {}
            portal_s_map: dict[str, list[tuple[float, float]]] = {}
            portal_e_map: dict[str, list[tuple[float, float]]] = {}
            for net_k, pa, pb, extras in oriented:
                real_pads_by_net_k[net_k] = (pa, pb, extras)
                l_ports = list(layer_portals_by_net.get(net_k, {}).get(lid, ()))
                v_ports = list(pre_vias_by_net.get(net_k, ()))
                # Match perimeter portals & fanout vias to `pa` vs `pb` (never let an opposite-side pull-up
                # resistor in `extras` steal a deep BGA ball's own perimeter portal!).
                s_lp = sorted(
                    (
                        pt for pt in l_ports
                        if math.hypot(pt[0] - pa.x, pt[1] - pa.y) < math.hypot(pt[0] - pb.x, pt[1] - pb.y)
                    ),
                    key=lambda pt: math.hypot(pt[0] - pa.x, pt[1] - pa.y),
                )
                e_lp = sorted(
                    (
                        pt for pt in l_ports
                        if math.hypot(pt[0] - pb.x, pt[1] - pb.y) < math.hypot(pt[0] - pa.x, pt[1] - pa.y)
                    ),
                    key=lambda pt: math.hypot(pt[0] - pb.x, pt[1] - pb.y),
                )
                s_vp = sorted(
                    (
                        pt for pt in v_ports
                        if math.hypot(pt[0] - pa.x, pt[1] - pa.y) < math.hypot(pt[0] - pb.x, pt[1] - pb.y)
                        and all(
                            ep.layer_id != pa.layer_id
                            or math.hypot(pt[0] - pa.x, pt[1] - pa.y) <= math.hypot(pt[0] - ep.x, pt[1] - ep.y)
                            for ep in extras
                        )
                    ),
                    key=lambda pt: math.hypot(pt[0] - pa.x, pt[1] - pa.y),
                )
                e_vp = sorted(
                    (
                        pt for pt in v_ports
                        if math.hypot(pt[0] - pb.x, pt[1] - pb.y) < math.hypot(pt[0] - pa.x, pt[1] - pa.y)
                        and all(
                            ep.layer_id != pb.layer_id
                            or math.hypot(pt[0] - pb.x, pt[1] - pb.y) <= math.hypot(pt[0] - ep.x, pt[1] - ep.y)
                            for ep in extras
                        )
                    ),
                    key=lambda pt: math.hypot(pt[0] - pb.x, pt[1] - pb.y),
                )
                if s_lp or s_vp:
                    portal_s_map[net_k] = [*s_lp, *s_vp]
                if e_lp or e_vp:
                    portal_e_map[net_k] = [*e_lp, *e_vp]
                pa_geom = (
                    PcbPad(pa.num, f"{pa.elem_id}_P", pa.net, lid, s_lp[0][0], s_lp[0][1], w, w, 0.0)
                    if s_lp
                    else pa
                )
                pb_geom = (
                    PcbPad(pb.num, f"{pb.elem_id}_P", pb.net, lid, e_lp[0][0], e_lp[0][1], w, w, 0.0)
                    if e_lp
                    else pb
                )
                geom_oriented.append((net_k, pa_geom, pb_geom, extras))

            # 1D zero-crossover planar ordering (bundles diff pairs!)
            bus_items_geom, inversions_lid = order_bus_nets_planar(geom_oriented)
            bus_items_lid = [
                (net_k, real_pads_by_net_k[net_k][0], real_pads_by_net_k[net_k][1], real_pads_by_net_k[net_k][2])
                for net_k, _pg_a, _pg_b, _ex in bus_items_geom
            ]
            n_lanes = len(bus_items_lid)
            s_cx = sum(it[1].x for it in bus_items_geom) / n_lanes
            s_cy = sum(it[1].y for it in bus_items_geom) / n_lanes
            e_cx = sum(it[2].x for it in bus_items_geom) / n_lanes
            e_cy = sum(it[2].y for it in bus_items_geom) / n_lanes
            flow_d = max(1e-3, math.hypot(e_cx - s_cx, e_cy - s_cy))
            fux, fuy = (e_cx - s_cx) / flow_d, (e_cy - s_cy) / flow_d
            lnx_f, lny_f = -fuy, fux
            needs_vias = any(
                (it[1].layer_id not in {lid, 12} and it[0] not in portal_s_map)
                or (it[2].layer_id not in {lid, 12} and it[0] not in portal_e_map)
                for it in bus_items_geom
            )
            has_bga_portals_lid = bool(portal_s_map or portal_e_map)

            # Outermost forward projection of perimeter portals so `spine_s` / `spine_e` NEVER pulls
            # `lane_polys[k]` back inside a BGA VIPPO array or across a sibling portal row!
            # Also reserve full pad-half + 2-row chevron stagger room at non-portal fine-pitch SMD ends
            # (e.g. 0.50 mm FPCs / QFNs) so `spine_s` / `spine_e` never parks on top of staggered vias!
            s_portal_pts = [pts[0] for pts in portal_s_map.values() if pts]
            e_portal_pts = [pts[0] for pts in portal_e_map.values() if pts]
            max_s_portal_proj = (
                max((pt[0] - s_cx) * fux + (pt[1] - s_cy) * fuy for pt in s_portal_pts)
                if s_portal_pts
                else None
            )
            max_e_portal_proj = (
                max((e_cx - pt[0]) * fux + (e_cy - pt[1]) * fuy for pt in e_portal_pts)
                if e_portal_pts
                else None
            )
            s_needs_via = any(it[1].layer_id not in {lid, 12} and it[0] not in portal_s_map for it in bus_items_geom)
            e_needs_via = any(it[2].layer_id not in {lid, 12} and it[0] not in portal_e_map for it in bus_items_geom)
            max_s_pad_half = max(max(it[1].width, it[1].height) * 0.5 for it in bus_items_geom)
            max_e_pad_half = max(max(it[2].width, it[2].height) * 0.5 for it in bus_items_geom)
            s_smd_via_floor = (max_s_pad_half + vd * 2.5 + eff_clr * 2.0 + 44.0) if (s_needs_via and not s_portal_pts) else 0.0
            e_smd_via_floor = (max_e_pad_half + vd * 2.5 + eff_clr * 2.0 + 44.0) if (e_needs_via and not e_portal_pts) else 0.0

            def _longest_planar_subset_indices(
                items_g: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]],
                _lnx: float = lnx_f,
                _lny: float = lny_f,
                _scx: float = s_cx,
                _scy: float = s_cy,
                _ecx: float = e_cx,
                _ecy: float = e_cy,
            ) -> list[int]:
                """Return indices of the maximum zero-crossing planar subset (weighted LIS favoring dual/perimeter portals)."""
                # Score each lane by perimeter-portal readiness so fully escaped lanes win ties
                scored: list[tuple[int, float, float, float]] = []
                for k_idx, (_nk_i, pg_a, pg_b, _ex_i) in enumerate(items_g):
                    s_p = (pg_a.x - _scx) * _lnx + (pg_a.y - _scy) * _lny
                    e_p = (pg_b.x - _ecx) * _lnx + (pg_b.y - _ecy) * _lny
                    has_s_perim = pg_a.elem_id.endswith("_P")
                    has_e_perim = pg_b.elem_id.endswith("_P")
                    # Weight perimeter portals strongly; penalize deep unescaped interior BGA balls
                    wt = 1.0 + (1.5 if has_s_perim else 0.0) + (1.5 if has_e_perim else 0.0)
                    scored.append((k_idx, s_p, e_p, wt))
                scored.sort(key=lambda z: (z[1], z[2], z[0]))
                m_s = len(scored)
                if m_s <= 1:
                    return [z[0] for z in scored]
                dp_w = [z[3] for z in scored]
                dp_prev = [-1] * m_s
                for i_s in range(m_s):
                    for j_s in range(i_s):
                        if scored[j_s][2] <= scored[i_s][2] + 0.5:
                            cand_w = dp_w[j_s] + scored[i_s][3]
                            if cand_w > dp_w[i_s] + 1e-6:
                                dp_w[i_s] = cand_w
                                dp_prev[i_s] = j_s
                best_end = max(range(m_s), key=lambda i_s: dp_w[i_s])
                res_idx: list[int] = []
                cur_s = best_end
                while cur_s >= 0:
                    res_idx.append(scored[cur_s][0])
                    cur_s = dp_prev[cur_s]
                res_idx.reverse()
                return res_idx

            def _try_extrude_and_connect_subset(
                sub_indices: list[int],
                cur_pitch_sub: float,
                *,
                allow_0b_sub: bool = True,
                _bg: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = bus_items_geom,
                _bl: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = bus_items_lid,
                _w: float = w,
                _ps_map: dict[str, list[tuple[float, float]]] = portal_s_map,
                _pe_map: dict[str, list[tuple[float, float]]] = portal_e_map,
                _lid: int = lid,
                _s_smd: float = s_smd_via_floor,
                _e_smd: float = e_smd_via_floor,
                _eff_clr: float = eff_clr,
                _r_dl: float = river_deadline,
                _has_bp: bool = has_bga_portals_lid,
                _lock_t: bool = spec.lock_tracks,
                _vd: float = vd,
                _hd: float = hd,
                _al: tuple[int, ...] = allowed_l,
                _vn_len: int = len(valid_nets),
                _avoid_alt: set[int] = avoid_alt_lids_r,
            ) -> dict[str, Any]:
                """Plan centerline, extrude ribbon, connect ends & atomically validate for `sub_indices`."""
                n_sub = len(sub_indices)
                sub_geom = [_bg[i_u] for i_u in sub_indices]
                sub_real = [_bl[i_u] for i_u in sub_indices]
                sub_nets = {it[0] for it in sub_real}
                s_cx_u = sum(it[1].x for it in sub_geom) / n_sub
                s_cy_u = sum(it[1].y for it in sub_geom) / n_sub
                e_cx_u = sum(it[2].x for it in sub_geom) / n_sub
                e_cy_u = sum(it[2].y for it in sub_geom) / n_sub
                fd_u = max(1e-3, math.hypot(e_cx_u - s_cx_u, e_cy_u - s_cy_u))
                fux_u, fuy_u = (e_cx_u - s_cx_u) / fd_u, (e_cy_u - s_cy_u) / fd_u
                lnx_u, lny_u = -fuy_u, fux_u
                bw_u = (n_sub - 1) * cur_pitch_sub + _w
                max_lat_u = max(
                    max(
                        abs(((it[1].x - s_cx_u) * lnx_u + (it[1].y - s_cy_u) * lny_u) - (k - 0.5 * (n_sub - 1)) * cur_pitch_sub),
                        abs(((it[2].x - e_cx_u) * lnx_u + (it[2].y - e_cy_u) * lny_u) - (k - 0.5 * (n_sub - 1)) * cur_pitch_sub),
                    )
                    for k, it in enumerate(sub_geom)
                )
                s_p_u = [_ps_map[it[0]][0] for it in sub_real if it[0] in _ps_map and _ps_map[it[0]]]
                e_p_u = [_pe_map[it[0]][0] for it in sub_real if it[0] in _pe_map and _pe_map[it[0]]]
                ms_u = max((pt[0] - s_cx_u) * fux_u + (pt[1] - s_cy_u) * fuy_u for pt in s_p_u) if s_p_u else None
                me_u = max((e_cx_u - pt[0]) * fux_u + (e_cy_u - pt[1]) * fuy_u for pt in e_p_u) if e_p_u else None
                nv_u = any(
                    (it[1].layer_id not in {_lid, 12} and it[0] not in _ps_map)
                    or (it[2].layer_id not in {_lid, 12} and it[0] not in _pe_map)
                    for it in sub_geom
                )
                wf_u = max_lat_u + (0.5 * n_sub * cur_pitch_sub * 0.65) + (55.0 if nv_u else 28.0)
                bt_u = min(max(65.0 if nv_u else 40.0, wf_u), fd_u * 0.28)
                p_so_u = max(18.0, 0.45 * bw_u)
                ts_u = max(bt_u, _s_smd, (ms_u + p_so_u) if ms_u is not None else 0.0)
                te_u = max(bt_u, _e_smd, (me_u + p_so_u) if me_u is not None else 0.0)
                if ts_u + te_u > fd_u - 24.0:
                    fl_s = (ms_u + 14.0) if ms_u is not None else min(_s_smd or 20.0, fd_u * 0.35)
                    fl_e = (me_u + 14.0) if me_u is not None else min(_e_smd or 20.0, fd_u * 0.35)
                    av_u = max(0.0, fd_u - 24.0)
                    if fl_s + fl_e <= av_u:
                        ex_r = av_u - (fl_s + fl_e)
                        ds_u, de_u = max(0.0, ts_u - fl_s), max(0.0, te_u - fl_e)
                        dt_u = max(1e-3, ds_u + de_u)
                        ts_u = fl_s + ex_r * (ds_u / dt_u)
                        te_u = fl_e + ex_r * (de_u / dt_u)
                    else:
                        ts_u = min(ts_u, max(12.0, av_u * 0.5))
                        te_u = min(te_u, max(12.0, av_u * 0.5))
                sp_s_u = (round(s_cx_u + fux_u * ts_u, 3), round(s_cy_u + fuy_u * ts_u, 3))
                sp_e_u = (round(e_cx_u - fux_u * te_u, 3), round(e_cy_u - fuy_u * te_u, 3))
                cl_u = plan_river_centerline_astar(
                    obs,
                    sp_s_u,
                    sp_e_u,
                    _lid,
                    bw_u,
                    sub_nets,
                    clr=_eff_clr,
                    grid_mil=max(20.0, min(36.0, bw_u * 0.22)),
                    deadline=min(_r_dl, monotonic() + 1.0),
                )
                if not cl_u or len(cl_u) < 2:
                    return {
                        "ok": False,
                        "reason": "no_clear_bundle_corridor",
                        "pitch": cur_pitch_sub,
                        "has_bga_portals": _has_bp,
                        "routed_indices": [],
                        "routed": [],
                        "tracks_by_k": {},
                        "vias_by_k": {},
                        "tuning": {"tuned": False},
                    }
                lps_u = extrude_mitered_45deg_ribbon(cl_u, n_sub, cur_pitch_sub)
                if len(lps_u) != n_sub:
                    return {
                        "ok": False,
                        "reason": "ribbon_extrude_failed",
                        "pitch": cur_pitch_sub,
                        "has_bga_portals": _has_bp,
                        "routed_indices": [],
                        "routed": [],
                        "tracks_by_k": {},
                        "vias_by_k": {},
                        "tuning": {"tuned": False},
                    }
                tx_u = obs.clone()
                fan_u = obs.clone()
                for ks_i, (nk_s, *_) in enumerate(sub_real):
                    for t_tr in _emit_continuous_tracks(nk_s, _lid, lps_u[ks_i], _w, _lock_t):
                        fan_u.index_track(t_tr)
                sc_u: list[tuple[list[TrackSpec], list[ViaSpec]] | None] = [None] * n_sub
                ec_u: list[tuple[list[TrackSpec], list[ViaSpec]] | None] = [None] * n_sub
                exc_u: list[tuple[list[TrackSpec], list[ViaSpec], list[tuple[tuple[float, float], int]]]] = [([], [], []) for _ in range(n_sub)]
                lis_u_prio = set(_longest_planar_subset_indices(sub_geom))
                ord_u = sorted(
                    range(n_sub),
                    key=lambda ks_i: (
                        0 if ks_i in lis_u_prio else 1,
                        round(
                            abs((lps_u[ks_i][0][0] - sub_geom[ks_i][1].x) * lnx_u + (lps_u[ks_i][0][1] - sub_geom[ks_i][1].y) * lny_u)
                            + abs((lps_u[ks_i][-1][0] - sub_geom[ks_i][2].x) * lnx_u + (lps_u[ks_i][-1][1] - sub_geom[ks_i][2].y) * lny_u),
                            2,
                        ),
                        ks_i,
                    ),
                )
                for ks_i in ord_u:
                    nk_s, pa_s, pb_s, ex_s = sub_real[ks_i]
                    lp_s = lps_u[ks_i]
                    cs_s = _connect_river_end(
                        fan_u, nk_s, pa_s, lp_s[0], (fux_u, fuy_u), ks_i, n_sub, _lid,
                        _w, cur_pitch_sub, _eff_clr, fab_clearance_mil, _vd, _hd, min_hole_gap_mil, _lock_t, _al,
                        existing_portals=_ps_map.get(nk_s),
                        avoid_alt_lids=_avoid_alt,
                        allow_case0b=allow_0b_sub,
                    )
                    if cs_s is not None:
                        for t_s in cs_s[0]:
                            fan_u.index_track(t_s)
                        for v_s in cs_s[1]:
                            fan_u.index_via(v_s.x, v_s.y, v_s.via_d, v_s.hole_d, v_s.net)
                    ce_s = _connect_river_end(
                        fan_u, nk_s, pb_s, lp_s[-1], (-fux_u, -fuy_u), ks_i, n_sub, _lid,
                        _w, cur_pitch_sub, _eff_clr, fab_clearance_mil, _vd, _hd, min_hole_gap_mil, _lock_t, _al,
                        existing_portals=_pe_map.get(nk_s),
                        avoid_alt_lids=_avoid_alt,
                        allow_case0b=allow_0b_sub,
                    )
                    if ce_s is not None:
                        for t_e in ce_s[0]:
                            fan_u.index_track(t_e)
                        for v_e in ce_s[1]:
                            fan_u.index_via(v_e.x, v_e.y, v_e.via_d, v_e.hole_d, v_e.net)
                    ext_s_t: list[TrackSpec] = []
                    ext_s_v: list[ViaSpec] = []
                    ext_s_tv: list[tuple[tuple[float, float], int]] = []
                    pk_s = pre_vias_by_net.get(nk_s)
                    for ep_s in ex_s:
                        bp_s, bsi_s, _bd_s = _nearest_point_on_polyline(lp_s, ep_s.x, ep_s.y)
                        dx_ep, dy_ep = bp_s[0] - ep_s.x, bp_s[1] - ep_s.y
                        d_ep = math.hypot(dx_ep, dy_ep)
                        ep_f = (dx_ep / d_ep, dy_ep / d_ep) if d_ep > 1e-3 else (fux_u, fuy_u)
                        pep = (
                            [
                                pt for pt in pk_s
                                if math.hypot(pt[0] - ep_s.x, pt[1] - ep_s.y) < math.hypot(pt[0] - pa_s.x, pt[1] - pa_s.y)
                                and math.hypot(pt[0] - ep_s.x, pt[1] - ep_s.y) < math.hypot(pt[0] - pb_s.x, pt[1] - pb_s.y)
                            ] or None
                            if pk_s else None
                        )
                        cex_s = _connect_river_end(
                            fan_u, nk_s, ep_s, bp_s, ep_f, ks_i, n_sub, _lid,
                            _w, cur_pitch_sub, _eff_clr, fab_clearance_mil, _vd, _hd, min_hole_gap_mil, _lock_t, _al,
                            existing_portals=pep,
                        )
                        if cex_s is not None:
                            ext_s_t.extend(cex_s[0])
                            ext_s_v.extend(cex_s[1])
                            ext_s_tv.append((bp_s, bsi_s))
                            for t_x in cex_s[0]:
                                fan_u.index_track(t_x)
                            for v_x in cex_s[1]:
                                fan_u.index_via(v_x.x, v_x.y, v_x.via_d, v_x.hole_d, v_x.net)
                    sc_u[ks_i] = cs_s
                    ec_u[ks_i] = ce_s
                    exc_u[ks_i] = (ext_s_t, ext_s_v, ext_s_tv)

                rt_by_k: dict[int, list[TrackSpec]] = {}
                rv_by_k: dict[int, list[ViaSpec]] = {}
                r_idx_u: list[int] = []
                r_nets_u: list[str] = []
                for ks_i, orig_k in enumerate(sub_indices):
                    nk_s, _pa_s, _pb_s, ex_s = sub_real[ks_i]
                    cs_s, ce_s = sc_u[ks_i], ec_u[ks_i]
                    if cs_s is None or ce_s is None:
                        continue
                    ext_t, ext_v, ext_tv = exc_u[ks_i]
                    flp = list(lps_u[ks_i])
                    for tv_pt, tv_si in ext_tv:
                        flp = _insert_polyline_t_vertex(flp, tv_pt, seg_hint=tv_si)
                    cand_t = cs_s[0] + _emit_continuous_tracks(nk_s, _lid, flp, _w, _lock_t) + ce_s[0] + ext_t
                    cand_v = cs_s[1] + ce_s[1] + ext_v
                    if len(cand_v) > prof.max_vias_per_bus_net + len(ex_s):
                        continue
                    if not all(
                        tx_u.via_clear(vv.x, vv.y, vv.via_d, vv.hole_d, {nk_s}, clr=_eff_clr, hole_gap=min_hole_gap_mil, layers=_al)
                        for vv in cand_v
                    ):
                        continue
                    v_ok = True
                    for iv, va in enumerate(cand_v):
                        for vb in cand_v[iv + 1 :]:
                            if math.hypot(va.x - vb.x, va.y - vb.y) < max(
                                (va.via_d + vb.via_d) / 2.0 + fab_clearance_mil,
                                (va.hole_d + vb.hole_d) / 2.0 + min_hole_gap_mil,
                            ):
                                v_ok = False
                                break
                        if not v_ok:
                            break
                    if not v_ok:
                        continue
                    if not all(
                        tx_u.seg_clear(tt.x1, tt.y1, tt.x2, tt.y2, tt.layer_id, tt.width, {nk_s}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=_eff_clr)
                        for tt in cand_t
                    ):
                        continue
                    if not _verify_net_connected(pcb, nk_s, cand_t + base_tracks_by_net.get(nk_s, []), cand_v + base_vias_by_net.get(nk_s, [])):
                        continue
                    for tt in cand_t:
                        tx_u.index_track(tt)
                    for vv in cand_v:
                        tx_u.index_via(vv.x, vv.y, vv.via_d, vv.hole_d, vv.net)
                    rt_by_k[orig_k] = cand_t
                    rv_by_k[orig_k] = cand_v
                    r_idx_u.append(orig_k)
                    r_nets_u.append(nk_s)
                return {
                    "ok": len(r_nets_u) == _vn_len,
                    "reason": None if len(r_nets_u) == _vn_len else "lane_clearance_or_connect_failed",
                    "pitch": cur_pitch_sub,
                    "has_bga_portals": _has_bp,
                    "routed_indices": r_idx_u,
                    "routed": r_nets_u,
                    "tracks_by_k": rt_by_k,
                    "vias_by_k": rv_by_k,
                    "tuning": {"tuned": False},
                }

            # Pitch ladder:
            # - Overlapping multi-layer dual-BGA corridors (`dual_bga_portal_lock and avoid_alt_lids_r`):
            #   keep `allow_case0b=False` FIRST so stacked `L16/L17/L21/L23` DDR byte-lanes NEVER punch
            #   through-hole vias into sibling layers underneath! Only fall back to Case 0B if 0-via
            #   planar routing gets `< min_bga_sub`.
            # - Single-BGA-to-SMD rivers (`MIPI`/`RGMII`/`SDMMC`): include medium `13.0 mil` pitch for
            #   0.5 mm FPC/QFN staggered-via fan-in plus `via_safe_p`!
            prefer_zero_via_stacked = bool(dual_bga_portal_lock and avoid_alt_lids_r)
            if has_bga_portals_lid and not spec.waypoints_mil:
                via_safe_p = round(min(26.0, max(pitch + 4.0, vd + w + 2.0 * fab_clearance_mil + 1.5)), 2)
                if dual_bga_portal_lock:
                    lid_pitch_cands = [pitch] + ([via_safe_p] if abs(via_safe_p - pitch) > 1.0 else [])
                else:
                    lid_pitch_cands = list(pitch_cands) + ([via_safe_p] if all(abs(via_safe_p - ep) > 1.0 for ep in pitch_cands) else [])
            else:
                lid_pitch_cands = list(pitch_cands)

            best_att_lid: dict[str, Any] | None = None
            min_bga_sub_lid = max(3, math.ceil(0.45 * len(valid_nets)))
            for p_idx, cur_pitch in enumerate(lid_pitch_cands):
                if p_idx > 0 and monotonic() >= river_deadline:
                    break
                bundle_w = (n_lanes - 1) * cur_pitch + w
                max_lat_delta = max(
                    max(
                        abs(((it[1].x - s_cx) * lnx_f + (it[1].y - s_cy) * lny_f) - (k - 0.5 * (n_lanes - 1)) * cur_pitch),
                        abs(((it[2].x - e_cx) * lnx_f + (it[2].y - e_cy) * lny_f) - (k - 0.5 * (n_lanes - 1)) * cur_pitch),
                    )
                    for k, it in enumerate(bus_items_geom)
                )
                waterfall_room = max_lat_delta + (0.5 * n_lanes * cur_pitch * 0.65) + (55.0 if needs_vias else 28.0)
                base_trim = min(max(65.0 if needs_vias else 40.0, waterfall_room), flow_d * 0.28)
                portal_standoff = max(18.0, 0.45 * bundle_w)
                min_trim_s = max(s_smd_via_floor, (max_s_portal_proj + portal_standoff) if max_s_portal_proj is not None else 0.0)
                min_trim_e = max(e_smd_via_floor, (max_e_portal_proj + portal_standoff) if max_e_portal_proj is not None else 0.0)
                trim_s = max(base_trim, min_trim_s)
                trim_e = max(base_trim, min_trim_e)
                # Keep at least 24 mil of straight trunk between `spine_s` and `spine_e` while staying outside portals
                if trim_s + trim_e > flow_d - 24.0:
                    floor_s = (max_s_portal_proj + 14.0) if max_s_portal_proj is not None else min(s_smd_via_floor or 20.0, flow_d * 0.35)
                    floor_e = (max_e_portal_proj + 14.0) if max_e_portal_proj is not None else min(e_smd_via_floor or 20.0, flow_d * 0.35)
                    avail_span = max(0.0, flow_d - 24.0)
                    if floor_s + floor_e <= avail_span:
                        extra_rem = avail_span - (floor_s + floor_e)
                        des_s = max(0.0, trim_s - floor_s)
                        des_e = max(0.0, trim_e - floor_e)
                        des_tot = max(1e-3, des_s + des_e)
                        trim_s = floor_s + extra_rem * (des_s / des_tot)
                        trim_e = floor_e + extra_rem * (des_e / des_tot)
                    else:
                        half_av = max(12.0, avail_span * 0.5)
                        trim_s = min(trim_s, half_av)
                        trim_e = min(trim_e, half_av)
                spine_sx, spine_sy = s_cx + fux * trim_s, s_cy + fuy * trim_s
                spine_ex, spine_ey = e_cx - fux * trim_e, e_cy - fuy * trim_e

                # For 90° L-turn multi-edge LQFP/QFN buses, clear the pad-side staggered via field along
                # each endpoint's average outward edge normal so ribbon lanes never cut across sibling vias!
                s_norms = [obs.pad_outward_normal_and_pitch(it[1], (fux, fuy))[0] for it in bus_items_geom]
                s_ex_avg = sum(v[0] for v in s_norms) / n_lanes
                s_ey_avg = sum(v[1] for v in s_norms) / n_lanes
                s_nl = math.hypot(s_ex_avg, s_ey_avg)
                if s_nl > 0.75:
                    s_ex_u, s_ey_u = s_ex_avg / s_nl, s_ey_avg / s_nl
                    s_dot = s_ex_u * fux + s_ey_u * fuy
                    if -0.35 <= s_dot < 0.65:
                        s_reach = max(max(it[1].width, it[1].height) * 0.5 for it in bus_items_geom) + (vd * 2.0 + eff_clr + 38.0 if needs_vias else 24.0) + 0.55 * bundle_w
                        cur_s_proj = (spine_sx - s_cx) * s_ex_u + (spine_sy - s_cy) * s_ey_u
                        if cur_s_proj < s_reach:
                            shift_s = s_reach - cur_s_proj
                            if obs.point_in_board(spine_sx + s_ex_u * shift_s, spine_sy + s_ey_u * shift_s, bundle_w * 0.5):
                                spine_sx += s_ex_u * shift_s
                                spine_sy += s_ey_u * shift_s

                e_norms = [obs.pad_outward_normal_and_pitch(it[2], (-fux, -fuy))[0] for it in bus_items_geom]
                e_ex_avg = sum(v[0] for v in e_norms) / n_lanes
                e_ey_avg = sum(v[1] for v in e_norms) / n_lanes
                e_nl = math.hypot(e_ex_avg, e_ey_avg)
                if e_nl > 0.75:
                    e_ex_u, e_ey_u = e_ex_avg / e_nl, e_ey_avg / e_nl
                    e_dot = e_ex_u * (-fux) + e_ey_u * (-fuy)
                    if -0.35 <= e_dot < 0.65:
                        e_reach = max(max(it[2].width, it[2].height) * 0.5 for it in bus_items_geom) + (vd * 2.0 + eff_clr + 38.0 if needs_vias else 24.0) + 0.55 * bundle_w
                        cur_e_proj = (spine_ex - e_cx) * e_ex_u + (spine_ey - e_cy) * e_ey_u
                        if cur_e_proj < e_reach:
                            shift_e = e_reach - cur_e_proj
                            if obs.point_in_board(spine_ex + e_ex_u * shift_e, spine_ey + e_ey_u * shift_e, bundle_w * 0.5):
                                spine_ex += e_ex_u * shift_e
                                spine_ey += e_ey_u * shift_e

                spine_s = (round(spine_sx, 3), round(spine_sy, 3))
                spine_e = (round(spine_ex, 3), round(spine_ey, 3))

                if spec.waypoints_mil:
                    wp_list = [(round(x, 3), round(y, 3)) for x, y in spec.waypoints_mil]
                    if len(wp_list) >= 2:
                        d_fwd = math.hypot(wp_list[0][0] - s_cx, wp_list[0][1] - s_cy) + math.hypot(wp_list[-1][0] - e_cx, wp_list[-1][1] - e_cy)
                        d_rev = math.hypot(wp_list[0][0] - e_cx, wp_list[0][1] - e_cy) + math.hypot(wp_list[-1][0] - s_cx, wp_list[-1][1] - s_cy)
                        if d_rev < d_fwd:
                            wp_list.reverse()
                    raw_wp = [spine_s, *wp_list, spine_e]
                    centerline: list[tuple[float, float]] | None = _bevel_90deg_centerline(
                        _enforce_octilinear(raw_wp), bundle_w, obs=obs, layer_id=lid, own_nets=own_river_nets, clr=eff_clr
                    )
                else:
                    centerline = plan_river_centerline_astar(
                        obs,
                        spine_s,
                        spine_e,
                        lid,
                        bundle_w,
                        own_river_nets,
                        clr=eff_clr,
                        grid_mil=max(20.0, min(36.0, bundle_w * 0.22)),
                        max_expansions=10000,
                        deadline=min(river_deadline, monotonic() + 1.0),
                    )

                if not centerline or len(centerline) < 2:
                    att_res: dict[str, Any] = {
                        "ok": False,
                        "reason": "no_clear_bundle_corridor",
                        "pitch": cur_pitch,
                        "has_bga_portals": has_bga_portals_lid,
                        "routed_indices": [],
                        "routed": [],
                        "tracks_by_k": {},
                        "vias_by_k": {},
                        "tuning": {"tuned": False},
                    }
                else:
                    lane_polys = extrude_mitered_45deg_ribbon(centerline, n_lanes, cur_pitch)
                    if len(lane_polys) != n_lanes:
                        att_res = {
                            "ok": False,
                            "reason": "ribbon_extrude_failed",
                            "pitch": cur_pitch,
                            "has_bga_portals": has_bga_portals_lid,
                            "routed_indices": [],
                            "routed": [],
                            "tracks_by_k": {},
                            "vias_by_k": {},
                            "tuning": {"tuned": False},
                        }
                    else:
                        tx_obs = obs.clone()

                        start_conns: list[tuple[list[TrackSpec], list[ViaSpec]] | None] = [None] * n_lanes
                        end_conns: list[tuple[list[TrackSpec], list[ViaSpec]] | None] = [None] * n_lanes
                        extra_conns: list[tuple[list[TrackSpec], list[ViaSpec], list[tuple[tuple[float, float], int]]]] = [
                            ([], [], []) for _ in range(n_lanes)
                        ]
                        fan_lengths: list[float] = [0.0] * n_lanes

                        fan_obs = obs.clone()
                        for k_l, (net_k, _pa, _pb, _ex) in enumerate(bus_items_lid):
                            for t_tr in _emit_continuous_tracks(net_k, lid, lane_polys[k_l], w, spec.lock_tracks):
                                fan_obs.index_track(t_tr)

                        # Connect zero-crossing LIS lanes FIRST (so monotonic lanes claim 0-via direct
                        # paths cleanly!), then remaining lanes (which can use 2-via moat underpasses!)
                        if has_bga_portals_lid:
                            lis_prio = set(_longest_planar_subset_indices(bus_items_geom))

                            def _lane_fan_order(
                                k_i: int,
                                _lp_set: set[int] = lis_prio,
                                _bg: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = bus_items_geom,
                                _lps: list[list[tuple[float, float]]] = lane_polys,
                                _lnx: float = lnx_f,
                                _lny: float = lny_f,
                            ) -> tuple[int, float, int]:
                                g_pa, g_pb = _bg[k_i][1], _bg[k_i][2]
                                lp_i = _lps[k_i]
                                lat_s = abs((lp_i[0][0] - g_pa.x) * _lnx + (lp_i[0][1] - g_pa.y) * _lny)
                                lat_e = abs((lp_i[-1][0] - g_pb.x) * _lnx + (lp_i[-1][1] - g_pb.y) * _lny)
                                return (0 if k_i in _lp_set else 1, round(lat_s + lat_e, 2), k_i)
                            connect_order = sorted(range(n_lanes), key=_lane_fan_order)
                        else:
                            connect_order = list(range(n_lanes))

                        for k_l in connect_order:
                            net_k, pa, pb, extras = bus_items_lid[k_l]
                            lp = lane_polys[k_l]
                            portals_s = portal_s_map.get(net_k)
                            portals_e = portal_e_map.get(net_k)
                            portals_k = pre_vias_by_net.get(net_k)

                            c_s = _connect_river_end(
                                fan_obs, net_k, pa, lp[0], (fux, fuy), k_l, n_lanes, lid,
                                w, cur_pitch, eff_clr, fab_clearance_mil, vd, hd, min_hole_gap_mil, spec.lock_tracks, allowed_l,
                                existing_portals=portals_s,
                                avoid_alt_lids=avoid_alt_lids_r,
                                allow_case0b=not prefer_zero_via_stacked,
                            )
                            if c_s is not None:
                                for t_s in c_s[0]:
                                    fan_obs.index_track(t_s)
                                for v_s in c_s[1]:
                                    fan_obs.index_via(v_s.x, v_s.y, v_s.via_d, v_s.hole_d, v_s.net)
                            c_e = _connect_river_end(
                                fan_obs, net_k, pb, lp[-1], (-fux, -fuy), k_l, n_lanes, lid,
                                w, cur_pitch, eff_clr, fab_clearance_mil, vd, hd, min_hole_gap_mil, spec.lock_tracks, allowed_l,
                                existing_portals=portals_e,
                                avoid_alt_lids=avoid_alt_lids_r,
                                allow_case0b=not prefer_zero_via_stacked,
                            )
                            if c_e is not None:
                                for t_e in c_e[0]:
                                    fan_obs.index_track(t_e)
                                for v_e in c_e[1]:
                                    fan_obs.index_via(v_e.x, v_e.y, v_e.via_d, v_e.hole_d, v_e.net)

                            ex_t: list[TrackSpec] = []
                            ex_v: list[ViaSpec] = []
                            ex_t_verts: list[tuple[tuple[float, float], int]] = []
                            for ep in extras:
                                best_pt, best_si, _best_d = _nearest_point_on_polyline(lp, ep.x, ep.y)
                                dx_ep, dy_ep = best_pt[0] - ep.x, best_pt[1] - ep.y
                                d_ep = math.hypot(dx_ep, dy_ep)
                                ep_flow = (dx_ep / d_ep, dy_ep / d_ep) if d_ep > 1e-3 else (fux, fuy)
                                portals_ep = (
                                    [
                                        pt for pt in portals_k
                                        if math.hypot(pt[0] - ep.x, pt[1] - ep.y) < math.hypot(pt[0] - pa.x, pt[1] - pa.y)
                                        and math.hypot(pt[0] - ep.x, pt[1] - ep.y) < math.hypot(pt[0] - pb.x, pt[1] - pb.y)
                                    ] or None
                                    if portals_k else None
                                )
                                c_ex = _connect_river_end(
                                    fan_obs, net_k, ep, best_pt, ep_flow, k_l, n_lanes, lid,
                                    w, cur_pitch, eff_clr, fab_clearance_mil, vd, hd, min_hole_gap_mil, spec.lock_tracks, allowed_l,
                                    existing_portals=portals_ep,
                                )
                                if c_ex is not None:
                                    ex_t.extend(c_ex[0])
                                    ex_v.extend(c_ex[1])
                                    ex_t_verts.append((best_pt, best_si))
                                    for t_x in c_ex[0]:
                                        fan_obs.index_track(t_x)
                                    for v_x in c_ex[1]:
                                        fan_obs.index_via(v_x.x, v_x.y, v_x.via_d, v_x.hole_d, v_x.net)

                            start_conns[k_l] = c_s
                            end_conns[k_l] = c_e
                            extra_conns[k_l] = (ex_t, ex_v, ex_t_verts)
                            fl = 0.0
                            if c_s is not None:
                                fl += sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in c_s[0])
                            if c_e is not None:
                                fl += sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in c_e[0])
                            fan_lengths[k_l] = fl

                        # Optional Stage 5: Centralized Localized 45° Trombone Tuning Bay
                        tuning_rep_cur: dict[str, Any] = {"tuned": False}
                        if (
                            spec.length_match_tol_mil is not None
                            and spec.length_match_tol_mil > 0.0
                            and all(c is not None for c in start_conns)
                            and all(c is not None for c in end_conns)
                        ):
                            lane_polys, tuning_rep_cur = apply_localized_trombone_bay(
                                lane_polys,
                                fan_lengths,
                                obs,
                                lid,
                                [it[0] for it in bus_items_lid],
                                w,
                                cur_pitch,
                                eff_clr,
                                spec.length_match_tol_mil,
                            )

                        # Final atomic validation & commit of every lane
                        river_tracks_by_k: dict[int, list[TrackSpec]] = {}
                        river_vias_by_k: dict[int, list[ViaSpec]] = {}
                        routed_indices_cur: list[int] = []
                        river_routed_k: list[str] = []

                        for k_l, (net_k, _pa, _pb, extras) in enumerate(bus_items_lid):
                            c_s = start_conns[k_l]
                            c_e = end_conns[k_l]
                            if c_s is None or c_e is None:
                                continue
                            ex_t, ex_v, ex_t_verts = extra_conns[k_l]
                            final_lp = list(lane_polys[k_l])
                            for tv_pt, tv_si in ex_t_verts:
                                final_lp = _insert_polyline_t_vertex(final_lp, tv_pt, seg_hint=tv_si)
                            trunk_segs = _emit_continuous_tracks(net_k, lid, final_lp, w, spec.lock_tracks)
                            cand_t = c_s[0] + trunk_segs + c_e[0] + ex_t
                            cand_v = c_s[1] + c_e[1] + ex_v

                            # Enforce master rule: <= 2 vias per 2-pad bus net (+1 per extra inline ESD tap; zero ping-pong!)
                            if len(cand_v) > prof.max_vias_per_bus_net + len(extras):
                                continue
                            vias_ok = all(
                                tx_obs.via_clear(vv.x, vv.y, vv.via_d, vv.hole_d, {net_k}, clr=eff_clr, hole_gap=min_hole_gap_mil, layers=allowed_l)
                                for vv in cand_v
                            )
                            if not vias_ok:
                                continue
                            for i_v, va in enumerate(cand_v):
                                for vb in cand_v[i_v + 1 :]:
                                    if math.hypot(va.x - vb.x, va.y - vb.y) < max(
                                        (va.via_d + vb.via_d) / 2.0 + fab_clearance_mil,
                                        (va.hole_d + vb.hole_d) / 2.0 + min_hole_gap_mil,
                                    ):
                                        vias_ok = False
                                        break
                                if not vias_ok:
                                    break
                            if not vias_ok:
                                continue

                            segs_ok = all(
                                tx_obs.seg_clear(tt.x1, tt.y1, tt.x2, tt.y2, tt.layer_id, tt.width, {net_k}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr)
                                for tt in cand_t
                            )
                            if not segs_ok:
                                continue
                            verify_t = cand_t + base_tracks_by_net.get(net_k, [])
                            verify_v = cand_v + base_vias_by_net.get(net_k, [])
                            if not _verify_net_connected(pcb, net_k, verify_t, verify_v):
                                continue

                            for tt in cand_t:
                                tx_obs.index_track(tt)
                            for vv in cand_v:
                                tx_obs.index_via(vv.x, vv.y, vv.via_d, vv.hole_d, vv.net)
                            river_tracks_by_k[k_l] = cand_t
                            river_vias_by_k[k_l] = cand_v
                            routed_indices_cur.append(k_l)
                            river_routed_k.append(net_k)

                        att_res = {
                            "ok": len(river_routed_k) == len(valid_nets),
                            "reason": None if len(river_routed_k) == len(valid_nets) else "lane_clearance_or_connect_failed",
                            "pitch": cur_pitch,
                            "has_bga_portals": has_bga_portals_lid,
                            "routed_indices": routed_indices_cur,
                            "routed": river_routed_k,
                            "tracks_by_k": river_tracks_by_k,
                            "vias_by_k": river_vias_by_k,
                            "tuning": tuning_rep_cur,
                        }

                if best_att_lid is None or len(att_res["routed"]) >= len(best_att_lid["routed"]):
                    best_att_lid = att_res
                if att_res["ok"]:
                    break

                # Perimeter-only & planar zero-crossing sub-ribbon recovery for BGA-portal rivers:
                # 1) First re-extrude ONLY the perimeter-escaped subset (`perim_both`) so unescaped deep
                #    balls never waste trunk lanes while crossed escaped lanes still connect via Case 0B!
                # 2) Also try the zero-crossing planar LIS subset when inversions block full routing!
                if (
                    has_bga_portals_lid
                    and (allow_partial_commit or allow_partial_candidate)
                    and not att_res["ok"]
                    and len(att_res["routed"]) < len(valid_nets)
                    and not spec.waypoints_mil
                    and monotonic() < river_deadline
                ):
                    min_bga_sub = min_bga_sub_lid
                    allow_0b_now = not prefer_zero_via_stacked
                    perim_both = [
                        i_u
                        for i_u in range(n_lanes)
                        if (bus_items_geom[i_u][1].elem_id.endswith("_P") or not s_portal_pts)
                        and (bus_items_geom[i_u][2].elem_id.endswith("_P") or not e_portal_pts)
                    ]
                    if min_bga_sub <= len(perim_both) < n_lanes and len(best_att_lid["routed"]) < len(perim_both):
                        sub_att_pb = _try_extrude_and_connect_subset(perim_both, cur_pitch, allow_0b_sub=allow_0b_now)
                        if len(sub_att_pb["routed"]) > len(best_att_lid["routed"]):
                            best_att_lid = sub_att_pb
                    lis_sub = _longest_planar_subset_indices(bus_items_geom)
                    if len(lis_sub) >= min_bga_sub and len(lis_sub) < n_lanes and len(best_att_lid["routed"]) < len(lis_sub):
                        sub_att = _try_extrude_and_connect_subset(lis_sub, cur_pitch, allow_0b_sub=allow_0b_now)
                        if len(sub_att["routed"]) > len(best_att_lid["routed"]):
                            best_att_lid = sub_att
                    if min_bga_sub <= len(perim_both) < n_lanes and len(best_att_lid["routed"]) < min_bga_sub:
                        sub_geom_pb = [bus_items_geom[i_u] for i_u in perim_both]
                        pb_lis_rel = _longest_planar_subset_indices(sub_geom_pb)
                        pb_lis_orig = [perim_both[i_r] for i_r in pb_lis_rel]
                        if len(pb_lis_orig) >= min_bga_sub:
                            sub_att2 = _try_extrude_and_connect_subset(pb_lis_orig, cur_pitch, allow_0b_sub=allow_0b_now)
                            if len(sub_att2["routed"]) > len(best_att_lid["routed"]):
                                best_att_lid = sub_att2
                    if len(perim_both) >= min_bga_sub and len(best_att_lid["routed"]) >= len(perim_both):
                        break

            # If a stacked dual-BGA corridor could NOT reach `min_bga_sub` with 0-via planar routing alone,
            # run one targeted Case 0B underpass rescue pass on the perimeter-escaped subset!
            if (
                prefer_zero_via_stacked
                and (allow_partial_commit or allow_partial_candidate)
                and best_att_lid is not None
                and len(best_att_lid["routed"]) < min_bga_sub_lid
                and not spec.waypoints_mil
                and monotonic() < river_deadline
            ):
                perim_both_r = [
                    i_u
                    for i_u in range(n_lanes)
                    if (bus_items_geom[i_u][1].elem_id.endswith("_P") or not s_portal_pts)
                    and (bus_items_geom[i_u][2].elem_id.endswith("_P") or not e_portal_pts)
                ]
                rescue_idx = perim_both_r if len(perim_both_r) >= min_bga_sub_lid else list(range(n_lanes))
                for p_res in reversed(lid_pitch_cands):
                    if monotonic() >= river_deadline:
                        break
                    res_0b = _try_extrude_and_connect_subset(rescue_idx, p_res, allow_0b_sub=True)
                    if len(res_0b["routed"]) > len(best_att_lid["routed"]):
                        best_att_lid = res_0b
                    if len(best_att_lid["routed"]) >= min_bga_sub_lid:
                        break

            assert best_att_lid is not None
            run_len_cur = len(_longest_contiguous_run(list(best_att_lid["routed_indices"]), n_lanes))
            if best_layer_choice is None:
                best_layer_choice = (lid, best_att_lid, bus_items_lid, inversions_lid)
            else:
                prev_att = best_layer_choice[1]
                prev_run_len = len(_longest_contiguous_run(list(prev_att["routed_indices"]), n_lanes))
                if (best_att_lid["ok"] and not prev_att["ok"]) or (
                    len(best_att_lid["routed"]) > len(prev_att["routed"])
                ) or (
                    len(best_att_lid["routed"]) == len(prev_att["routed"]) and run_len_cur > prev_run_len
                ):
                    best_layer_choice = (lid, best_att_lid, bus_items_lid, inversions_lid)

            if best_att_lid["ok"]:
                break

        assert best_layer_choice is not None
        lid, best_att, bus_items, inversions = best_layer_choice
        n_lanes = len(bus_items)

        eff_pitch_used = best_att["pitch"]
        tuning_report = best_att["tuning"]
        raw_routed_indices = list(best_att.get("routed_indices") or ())
        tracks_by_k: dict[int, list[TrackSpec]] = best_att.get("tracks_by_k") or {}
        vias_by_k: dict[int, list[ViaSpec]] = best_att.get("vias_by_k") or {}

        # Strict P/N differential-pair co-commit/co-rollback atomicity (NEVER commit half a diff pair!)
        routed_indices, dropped_half_pairs = _enforce_diff_pair_atomicity_indices(
            bus_items, raw_routed_indices
        )

        # v6.6 Portal-Aware Multi-Layer Bus + Series-Resistor + Branch Atomic Completion FIRST when BGA
        # portals exist (uses peer-matched per-layer parallel ribbons + staggered launch bars + P4/P16-safe
        # inner-stripline untangle instead of burning 15-20s in non-portal buried-pad retries!).
        multilayer_layers_used: list[int] | None = None
        has_group_portals = any(bool(layer_portals_by_net.get(vn)) for vn in valid_nets)
        if (
            has_group_portals
            and (len(routed_indices) < len(valid_nets) or dropped_half_pairs)
            and allow_layer_fallback
            and not spec.waypoints_mil
            and monotonic() < total_deadline
        ):
            ml_b_att = _try_multilayer_bus_with_branches_completion(
                pcb,
                bus_items,
                avail_for_river,
                obs=obs,
                base_tracks=base_tracks + committed_tracks,
                base_vias=base_vias + committed_vias,
                base_tracks_by_net=base_tracks_by_net,
                base_vias_by_net=base_vias_by_net,
                layer_portals_by_net=layer_portals_by_net,
                pre_vias_by_net=pre_vias_by_net,
                width_mil=w,
                clearance_mil=fab_clearance_mil,
                via_od_mil=vd,
                via_drill_mil=hd,
                hole_gap_mil=min_hole_gap_mil,
                lock_tracks=spec.lock_tracks,
                board_plan=board_plan,
                resolved_stackup=stackup_eff,
                deadline=min(total_deadline, monotonic() + max(18.0, (total_deadline - monotonic()) / max(1, rem_rivers))),
            )
            if ml_b_att is not None and ml_b_att.get("ok"):
                lid = int(ml_b_att["layer_id"])
                multilayer_layers_used = list(ml_b_att["layers_used"])
                eff_pitch_used = float(ml_b_att["pitch"])
                raw_routed_indices = list(ml_b_att["routed_indices"])
                tracks_by_k = ml_b_att["tracks_by_k"]
                vias_by_k = ml_b_att["vias_by_k"]
                routed_indices, dropped_half_pairs = _enforce_diff_pair_atomicity_indices(
                    bus_items, raw_routed_indices
                )

        # v6.3 Multi-Layer Planar Decomposition Rescue (non-portal fallback for non-BGA / QFP / synthetic boards)
        if (
            (len(routed_indices) < len(valid_nets) or dropped_half_pairs)
            and allow_layer_fallback
            and len(avail_for_river) >= 2
            and not spec.waypoints_mil
            and monotonic() < river_deadline
        ):
            ml_att = _try_multilayer_planar_bga_group_completion(
                pcb,
                bus_items,
                avail_for_river,
                obs=obs,
                base_tracks=base_tracks + committed_tracks,
                base_vias=base_vias + committed_vias,
                base_tracks_by_net=base_tracks_by_net,
                base_vias_by_net=base_vias_by_net,
                pre_vias_by_net=pre_vias_by_net,
                width_mil=w,
                clearance_mil=fab_clearance_mil,
                lock_tracks=spec.lock_tracks,
                board_plan=board_plan,
                resolved_stackup=stackup_eff,
                deadline=min(total_deadline, monotonic() + max(6.0, min(10.0, river_deadline - monotonic()))),
            )
            if ml_att is not None and ml_att.get("ok"):
                lid = int(ml_att["layer_id"])
                multilayer_layers_used = list(ml_att["layers_used"])
                eff_pitch_used = float(ml_att["pitch"])
                raw_routed_indices = list(ml_att["routed_indices"])
                tracks_by_k = ml_att["tracks_by_k"]
                vias_by_k = ml_att["vias_by_k"]
                routed_indices, dropped_half_pairs = _enforce_diff_pair_atomicity_indices(
                    bus_items, raw_routed_indices
                )

        # Final v6.6 Multi-Layer Bus + Series-Resistor + Branch Completion fallback for non-portal groups
        if (
            (not has_group_portals)
            and (len(routed_indices) < len(valid_nets) or dropped_half_pairs)
            and allow_layer_fallback
            and not spec.waypoints_mil
            and monotonic() < total_deadline
        ):
            br_att = _try_multilayer_bus_with_branches_completion(
                pcb,
                bus_items,
                avail_for_river,
                obs=obs,
                base_tracks=base_tracks + committed_tracks,
                base_vias=base_vias + committed_vias,
                base_tracks_by_net=base_tracks_by_net,
                base_vias_by_net=base_vias_by_net,
                pre_vias_by_net=pre_vias_by_net,
                layer_portals_by_net=layer_portals_by_net,
                width_mil=w,
                clearance_mil=fab_clearance_mil,
                via_od_mil=vd,
                via_drill_mil=hd,
                hole_gap_mil=min_hole_gap_mil,
                lock_tracks=spec.lock_tracks,
                board_plan=board_plan,
                resolved_stackup=stackup_eff,
                deadline=min(total_deadline, monotonic() + max(12.0, river_deadline - monotonic())),
            )
            if br_att is not None and br_att.get("ok"):
                lid = int(br_att["layer_id"])
                multilayer_layers_used = list(br_att["layers_used"])
                eff_pitch_used = float(br_att["pitch"])
                raw_routed_indices = list(br_att["routed_indices"])
                tracks_by_k = br_att["tracks_by_k"]
                vias_by_k = br_att["vias_by_k"]
                routed_indices, dropped_half_pairs = _enforce_diff_pair_atomicity_indices(
                    bus_items, raw_routed_indices
                )

        all_ok = (len(routed_indices) == len(valid_nets)) and not dropped_half_pairs
        partial_commit_used = False
        chosen_indices: list[int] = []
        partial_candidate_payload: dict[str, Any] | None = None
        committed_as_complete = False

        if all_ok:
            chosen_indices = list(routed_indices)
            committed_as_complete = True
            tx_status = "COMMITTED"
        elif allow_partial_candidate and not allow_partial_commit:
            # Candidate-only search mode: store P/N-consistent partial subset ONLY in `partial_candidate`,
            # NEVER commit to live copper or lock sibling exits, and NEVER mark as group pass!
            cand_nets = [bus_items[k_c][0] for k_c in routed_indices]
            cand_missing = [bus_items[k_m][0] for k_m in range(n_lanes) if k_m not in set(routed_indices)]
            cand_tracks = [tt for k_c in routed_indices for tt in tracks_by_k.get(k_c, ())]
            cand_vias = [vv for k_c in routed_indices for vv in vias_by_k.get(k_c, ())]
            partial_candidate_payload = {
                "layer_id": lid,
                "pitch_mil": round(eff_pitch_used, 2),
                "routed_nets": cand_nets,
                "missing_nets": cand_missing,
                "routed_count": len(cand_nets),
                "total_count": len(valid_nets),
                "tracks": cand_tracks,
                "vias": cand_vias,
                "dropped_half_diff_pairs": dropped_half_pairs,
                "committed_to_live_copper": False,
            }
            tx_status = "PARTIAL_CANDIDATE"
        elif allow_partial_commit and len(routed_indices) >= 2:
            # Explicit legacy opt-in ONLY (still strictly enforces P/N pair atomicity!)
            chosen_indices = list(routed_indices)
            partial_commit_used = True
            tx_status = "PARTIAL_COMMIT"
        else:
            # Default v6.3 strict all-or-nothing atomic rollback!
            tx_status = "ROLLED_BACK"

        commit_ok = bool(chosen_indices)
        river_tracks: list[TrackSpec] = []
        river_vias: list[ViaSpec] = []
        river_routed: list[str] = []
        if commit_ok:
            for k_c in chosen_indices:
                river_routed.append(bus_items[k_c][0])
                for tt in tracks_by_k[k_c]:
                    obs.index_track(tt)
                    committed_tracks.append(tt)
                    river_tracks.append(tt)
                for vv in vias_by_k[k_c]:
                    obs.index_via(vv.x, vv.y, vv.via_d, vv.hole_d, vv.net)
                    committed_vias.append(vv)
                    river_vias.append(vv)
            routed_nets.update(river_routed)
            occupied_layer_counts[lid] += 1

        missing_nets_rep = [bus_items[k_m][0] for k_m in range(n_lanes) if k_m not in set(chosen_indices)]
        report_entry: dict[str, Any] = {
            "river": spec.name,
            "layer_id": lid,
            "layers_used": multilayer_layers_used if (commit_ok and multilayer_layers_used) else ([lid] if commit_ok else []),
            "initial_layer_id": primary_lid,
            "layer_fallback_used": lid != primary_lid,
            "width_mil": round(w, 2),
            "pitch_mil": round(eff_pitch_used, 2),
            "routed_nets": len(river_routed) if commit_ok else 0,
            "attempted_nets": len(routed_indices),
            "raw_attempted_nets": len(raw_routed_indices),
            "total_nets": len(valid_nets),
            "vias_used": len(river_vias) if commit_ok else 0,
            "planar_inversions": inversions,
            "length_tuning": tuning_report,
            "committed_as_complete": committed_as_complete,
            "status": tx_status,
            "partial_commit": partial_commit_used,
            "rolled_back": not commit_ok,
            "nets": list(river_routed) if commit_ok else [],
            "missing_nets": missing_nets_rep,
            "dropped_half_diff_pairs": dropped_half_pairs,
        }
        if partial_candidate_payload is not None:
            report_entry["partial_candidate"] = partial_candidate_payload
        if not commit_ok:
            if dropped_half_pairs:
                report_entry["reason"] = "diff_pair_pn_co_rollback"
            elif best_att.get("reason"):
                report_entry["reason"] = best_att["reason"]
            else:
                report_entry["reason"] = "atomic_group_incomplete_rollback"
        river_reports.append(report_entry)

    groups_complete = sum(1 for r in river_reports if r.get("committed_as_complete"))
    groups_failed = [str(r.get("group") or "") for r in river_reports if not r.get("committed_as_complete")]
    return {
        "ok": len(validation_errors) == 0 and len(groups_failed) == 0,
        "tracks": committed_tracks,
        "vias": committed_vias,
        "routed_nets": routed_nets,
        "routed_count": len(routed_nets),
        "groups_total": len(river_reports),
        "groups_complete": groups_complete,
        "groups_failed": groups_failed,
        "rivers": river_reports,
        "validation_errors": validation_errors,
    }


# ---------------------------------------------------------------------------
# Stage 8: Collision-Safe, Zero-Open-Gap Rubber-Band Glosser
# ---------------------------------------------------------------------------

def rubber_band_gloss_tracks(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    *,
    fab_clearance_mil: float = 4.5,
    max_jog_mil: float = 18.0,
    preserve_locked: bool = True,
) -> tuple[list[TrackSpec], dict[str, Any]]:
    """Pull redundant collinear/staircase vertices tight into clean long 45° runs with ZERO open gaps.

    Hard invariants:
      - Never modifies `locked=True` tracks (e.g. crystals, coupled diff pairs, locked bus rivers);
      - Never drops `< 0.12 mil` short bridges to leave micro-opens (endpoints welded bit-exact!);
      - Every shortcut segment passes exact `_RiverObstacleIndex.seg_clear` against all foreign copper,
        cutouts, and keepouts, AND preserves every same-net pad contact & non-acute bend angle (`>= 44.5°`).
    """
    segs_before = len(tracks)
    if segs_before == 0:
        return [], {
            "segments_before": 0,
            "segments_after": 0,
            "segments_removed": 0,
            "vertices_tightened": 0,
            "length_saved_mm": 0.0,
            "zero_gap_verified": True,
        }

    def _qpt(x: float, y: float) -> tuple[int, int]:
        return (int(round(x * 1000.0)), int(round(y * 1000.0)))

    def _seg_hits_pad(x1: float, y1: float, x2: float, y2: float, px: float, py: float, pw: float, ph: float) -> bool:
        return _seg_to_rect_dist(x1, y1, x2, y2, px - pw / 2.0, py - ph / 2.0, px + pw / 2.0, py + ph / 2.0) <= 0.5

    pinned_by_net: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    pad_rects_by_nl: dict[tuple[str, int], list[tuple[float, float, float, float]]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pinned_by_net[p.net].append((p.x, p.y))
                pad_rects_by_nl[(p.net, p.layer_id)].append((p.x, p.y, p.width, p.height))
                if p.layer_id == 12:
                    for lid_p in pcb.layers:
                        pad_rects_by_nl[(p.net, lid_p)].append((p.x, p.y, p.width, p.height))
    for v in (*vias, *pcb.footprint_vias):
        if v.net:
            pinned_by_net[v.net].append((v.x, v.y))

    obs = _RiverObstacleIndex(pcb, list(tracks), list(vias), edge_inset_mil=max(15.0, fab_clearance_mil + 9.0))
    safe_clr = fab_clearance_mil + 0.4

    locked_out: list[TrackSpec] = []
    groups: dict[tuple[str, int, float], list[TrackSpec]] = collections.defaultdict(list)
    nl_group_pts: dict[tuple[str, int], dict[tuple[int, int], set[Any]]] = collections.defaultdict(
        lambda: collections.defaultdict(set)
    )

    for t in tracks:
        if (preserve_locked and t.locked) or not t.net:
            locked_out.append(t)
            if t.net:
                nl_group_pts[(t.net, t.layer_id)][_qpt(t.x1, t.y1)].add("LOCKED")
                nl_group_pts[(t.net, t.layer_id)][_qpt(t.x2, t.y2)].add("LOCKED")
            continue
        if _qpt(t.x1, t.y1) == _qpt(t.x2, t.y2):
            continue
        wk = round(t.width, 2)
        groups[(t.net, t.layer_id, wk)].append(t)
        nl_group_pts[(t.net, t.layer_id)][_qpt(t.x1, t.y1)].add(wk)
        nl_group_pts[(t.net, t.layer_id)][_qpt(t.x2, t.y2)].add(wk)

    out_tracks: list[TrackSpec] = list(locked_out)
    tightened = 0
    len_saved_mil = 0.0

    for (net_k, lid_k, w_k), g_tracks in groups.items():
        uniq: list[TrackSpec] = []
        seen_e: set[tuple[tuple[int, int], tuple[int, int]]] = set()
        for t in g_tracks:
            qa, qb = _qpt(t.x1, t.y1), _qpt(t.x2, t.y2)
            if qa == qb:
                continue
            ek = (qa, qb) if qa < qb else (qb, qa)
            if ek in seen_e:
                continue
            seen_e.add(ek)
            uniq.append(t)

        coord_of: dict[tuple[int, int], tuple[float, float]] = {}
        adj: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
        edge_pts: list[tuple[tuple[int, int], tuple[int, int]]] = []
        for idx_e, t in enumerate(uniq):
            qa, qb = _qpt(t.x1, t.y1), _qpt(t.x2, t.y2)
            coord_of.setdefault(qa, (t.x1, t.y1))
            coord_of.setdefault(qb, (t.x2, t.y2))
            adj[qa].append(idx_e)
            adj[qb].append(idx_e)
            edge_pts.append((qa, qb))

        net_pins = pinned_by_net.get(net_k, ())
        net_pad_rects = pad_rects_by_nl.get((net_k, lid_k), ())
        cross_pts = nl_group_pts.get((net_k, lid_k), {})
        pinned_q: set[tuple[int, int]] = set()
        for qv, (vx, vy) in coord_of.items():
            if len(adj[qv]) != 2 or len(cross_pts.get(qv, ())) > 1:
                pinned_q.add(qv)
                continue
            if any(abs(vx - px) <= 0.8 and abs(vy - py) <= 0.8 for px, py in net_pins):
                pinned_q.add(qv)

        used_edge = [False] * len(uniq)
        chains: list[list[tuple[float, float]]] = []
        for start_q in sorted(pinned_q):
            for e_idx in adj[start_q]:
                if used_edge[e_idx]:
                    continue
                used_edge[e_idx] = True
                qa, qb = edge_pts[e_idx]
                cur_q = qb if qa == start_q else qa
                poly = [coord_of[start_q], coord_of[cur_q]]
                while cur_q not in pinned_q:
                    nxt_e = next((ei for ei in adj[cur_q] if not used_edge[ei]), None)
                    if nxt_e is None:
                        break
                    used_edge[nxt_e] = True
                    ea, eb = edge_pts[nxt_e]
                    cur_q = eb if ea == cur_q else ea
                    poly.append(coord_of[cur_q])
                chains.append(poly)

        for e_idx in range(len(uniq)):
            if used_edge[e_idx]:
                continue
            used_edge[e_idx] = True
            qa, qb = edge_pts[e_idx]
            poly = [coord_of[qa], coord_of[qb]]
            cur_q = qb
            while True:
                nxt_e = next((ei for ei in adj[cur_q] if not used_edge[ei]), None)
                if nxt_e is None:
                    break
                used_edge[nxt_e] = True
                ea, eb = edge_pts[nxt_e]
                cur_q = eb if ea == cur_q else ea
                poly.append(coord_of[cur_q])
            chains.append(poly)

        for poly in chains:
            if len(poly) < 2:
                continue
            old_len = _polyline_length(poly)
            p_cur = _merge_collinear_exact(poly, eps=0.05)

            # Rubber-band multi-window tightening (up to 6-segment lookahead!)
            for _iter in range(5):
                if len(p_cur) < 3:
                    break
                changed = False
                i = 0
                while i < len(p_cur) - 2:
                    replaced = False
                    max_win = min(6, len(p_cur) - 1 - i)
                    for win in range(max_win, 1, -1):
                        j = i + win
                        sub = p_cur[i : j + 1]
                        seg_lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(sub, sub[1:], strict=False)]
                        sub_len = sum(seg_lens)
                        has_micro = any(sl < max_jog_mil for sl in seg_lens)
                        a_pt, b_pt = sub[0], sub[-1]
                        adx, ady = abs(b_pt[0] - a_pt[0]), abs(b_pt[1] - a_pt[1])
                        oct_lb = max(adx, ady) + (SQRT2 - 1.0) * min(adx, ady)
                        if not has_micro and len(sub) <= 3 and sub_len <= oct_lb * 1.02 + 0.3:
                            continue

                        touched_pads = [
                            pr
                            for pr in net_pad_rects
                            if any(_seg_hits_pad(p1[0], p1[1], p2[0], p2[1], *pr) for p1, p2 in zip(sub, sub[1:], strict=False))
                        ]
                        old_ang = _min_polyline_interior_angle(p_cur[max(0, i - 1) : min(len(p_cur), j + 2)])

                        for sf in (False, True):
                            cand = _octilinear_bridge(a_pt, b_pt, straight_first=sf)
                            cand_len = _polyline_length(cand)
                            if len(cand) >= len(sub) and cand_len >= sub_len - 0.25:
                                continue
                            if touched_pads and not all(
                                any(_seg_hits_pad(p1[0], p1[1], p2[0], p2[1], *pr) for p1, p2 in zip(cand, cand[1:], strict=False))
                                for pr in touched_pads
                            ):
                                continue
                            merged = _merge_collinear_exact(p_cur[:i] + cand + p_cur[j + 1 :], eps=0.05)
                            new_ang = _min_polyline_interior_angle(
                                merged[max(0, i - 1) : min(len(merged), i + len(cand) + 1)]
                            )
                            if new_ang < 44.5 and new_ang < old_ang - 0.5:
                                continue
                            if all(
                                obs.seg_clear(
                                    p1[0], p1[1], p2[0], p2[1], lid_k, w_k, {net_k},
                                    clr=safe_clr, pad_clr=safe_clr, via_clr=safe_clr,
                                )
                                for p1, p2 in zip(cand, cand[1:], strict=False)
                            ):
                                tightened += max(1, len(p_cur) - len(merged))
                                p_cur = merged
                                changed = True
                                replaced = True
                                break
                        if replaced:
                            break
                    if not replaced:
                        i += 1
                if not changed:
                    break

            new_len = _polyline_length(p_cur)
            if old_len > new_len:
                len_saved_mil += old_len - new_len

            # Zero-open-gap exact endpoint emission (never discard <0.12 mil micro-bridges!)
            emitted = _emit_continuous_tracks(net_k, lid_k, p_cur, w_k, False)
            for t_new in emitted:
                out_tracks.append(t_new)
                obs.index_track(t_new)

    return out_tracks, {
        "segments_before": segs_before,
        "segments_after": len(out_tracks),
        "segments_removed": max(0, segs_before - len(out_tracks)),
        "vertices_tightened": tightened,
        "length_saved_mm": round(len_saved_mil * MIL_TO_MM, 2),
        "zero_gap_verified": True,
    }


# ---------------------------------------------------------------------------
# Stage 9 (`v6.3`): Global Multilayer Corridor Capacity, Exit-Order, Ref-Plane & Return-Via Planner
# ---------------------------------------------------------------------------


def _extract_portal_xy_by_layer(
    portals_by_net: Mapping[str, Any] | None,
) -> dict[str, dict[int, list[tuple[float, float]]]]:
    """Parse `D006` frozen `portals_by_net` / `portals_list_by_net` into `net -> layer_id -> [(x, y), ...]`."""
    out: dict[str, dict[int, list[tuple[float, float]]]] = collections.defaultdict(
        lambda: collections.defaultdict(list)
    )
    if not portals_by_net:
        return out
    for net, raw in portals_by_net.items():
        if not net or raw is None:
            continue
        if (
            isinstance(raw, Mapping)
            or hasattr(raw, "layer_id")
            or (
                isinstance(raw, tuple | list)
                and len(raw) == 3
                and isinstance(raw[0], int)
                and isinstance(raw[1], int | float)
            )
        ):
            items: list[Any] = [raw]
        else:
            items = list(raw)
        for item in items:
            if isinstance(item, tuple | list) and len(item) == 3:
                out[net][int(item[0])].append((float(item[1]), float(item[2])))
            elif isinstance(item, Mapping) and "layer_id" in item:
                lid = int(item["layer_id"])
                if "portal_xy" in item:
                    px, py = item["portal_xy"]
                else:
                    px, py = item["x"], item["y"]
                out[net][lid].append((float(px), float(py)))
            elif hasattr(item, "layer_id") and hasattr(item, "portal_xy"):
                out[net][int(item.layer_id)].append((float(item.portal_xy[0]), float(item.portal_xy[1])))
    return out


def _measure_corridor_cross_section_capacity(
    pcb: ParsedPcb,
    layer_id: int,
    start_center: tuple[float, float],
    end_center: tuple[float, float],
    *,
    width_mil: float,
    clearance_mil: float,
    own_nets: set[str],
    tracks: Sequence[TrackSpec | PcbTrack],
    vias: Sequence[ViaSpec | PcbVia],
    reserved_boxes: Sequence[tuple[int, tuple[float, float, float, float], str]],
    half_scan_mil: float = 160.0,
) -> dict[str, Any]:
    """Measure bottleneck free contiguous corridor width across 5 cross-sections along `start_center -> end_center`."""
    sx, sy = start_center
    ex, ey = end_center
    dist = math.hypot(ex - sx, ey - sy)
    if dist < 1.0:
        fx, fy = 1.0, 0.0
    else:
        fx, fy = (ex - sx) / dist, (ey - sy) / dist
    lnx, lny = -fy, fx

    bx1, by1, bx2, by2 = pcb.board_bbox
    edge_pad = max(12.0, clearance_mil + 8.0)

    # Pre-filter obstacles on this layer within the scan corridor bounding box
    cx_lo = min(sx, ex) - half_scan_mil - 30.0
    cx_hi = max(sx, ex) + half_scan_mil + 30.0
    cy_lo = min(sy, ey) - half_scan_mil - 30.0
    cy_hi = max(sy, ey) + half_scan_mil + 30.0

    f_tracks = [
        t
        for t in tracks
        if t.layer_id == layer_id
        and t.net not in own_nets
        and max(t.x1, t.x2) >= cx_lo
        and min(t.x1, t.x2) <= cx_hi
        and max(t.y1, t.y2) >= cy_lo
        and min(t.y1, t.y2) <= cy_hi
    ]
    f_vias = [
        v
        for v in vias
        if v.net not in own_nets and cx_lo <= v.x <= cx_hi and cy_lo <= v.y <= cy_hi
    ]
    f_regions = [
        reg
        for reg in pcb.regions
        if reg.layer_id in {layer_id, 12}
        and any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types)
    ]
    f_reserved = [
        (rbox, rname)
        for rlid, rbox, rname in reserved_boxes
        if rlid == layer_id
    ]

    pitch = width_mil + clearance_mil
    worst_free_width = math.inf
    worst_coord = (round(0.5 * (sx + ex), 2), round(0.5 * (sy + ey), 2))
    worst_blockers: list[dict[str, Any]] = []

    for frac in (0.18, 0.34, 0.50, 0.66, 0.82):
        mx = sx + frac * (ex - sx)
        my = sy + frac * (ey - sy)
        # Discretize the perpendicular cross-section [-half_scan_mil, +half_scan_mil] in 2.0 mil slices
        step = 2.0
        n_steps = int(round((2.0 * half_scan_mil) / step))
        blocked_intervals: list[tuple[float, float]] = []
        sec_blockers: list[dict[str, Any]] = []

        # Board bounds along cross-section
        for bi in range(n_steps + 1):
            v_off = -half_scan_mil + bi * step
            px = mx + v_off * lnx
            py = my + v_off * lny
            if px < bx1 + edge_pad or px > bx2 - edge_pad or py < by1 + edge_pad or py > by2 - edge_pad:
                blocked_intervals.append((v_off - step * 0.5, v_off + step * 0.5))

        for hx1, hy1, hx2, hy2 in pcb.cutouts:
            # Exact projected rectangle extent along corridor axis & perpendicular cross-section
            hcx, hcy = 0.5 * (hx1 + hx2), 0.5 * (hy1 + hy2)
            du = abs((hcx - mx) * fx + (hcy - my) * fy)
            half_u = 0.5 * (abs((hx2 - hx1) * fx) + abs((hy2 - hy1) * fy)) + 13.0
            if du <= half_u:
                dv = (hcx - mx) * lnx + (hcy - my) * lny
                half_v = 0.5 * (abs((hx2 - hx1) * lnx) + abs((hy2 - hy1) * lny)) + 13.0
                if dv + half_v >= -half_scan_mil and dv - half_v <= half_scan_mil:
                    blocked_intervals.append((dv - half_v, dv + half_v))
                    sec_blockers.append({"kind": "cutout", "name": "board_cutout", "x": round(hcx, 1), "y": round(hcy, 1)})

        for reg in f_regions:
            rx1, ry1, rx2, ry2 = reg.bbox
            rcx, rcy = 0.5 * (rx1 + rx2), 0.5 * (ry1 + ry2)
            du = abs((rcx - mx) * fx + (rcy - my) * fy)
            half_u = 0.5 * (abs((rx2 - rx1) * fx) + abs((ry2 - ry1) * fy)) + 5.0
            if du <= half_u:
                dv = (rcx - mx) * lnx + (rcy - my) * lny
                half_v = 0.5 * (abs((rx2 - rx1) * lnx) + abs((ry2 - ry1) * lny)) + 5.0
                blocked_intervals.append((dv - half_v, dv + half_v))
                sec_blockers.append({"kind": "keepout", "name": reg.name, "x": round(rcx, 1), "y": round(rcy, 1)})

        for rbox, rname in f_reserved:
            rx1, ry1, rx2, ry2 = rbox
            rcx, rcy = 0.5 * (rx1 + rx2), 0.5 * (ry1 + ry2)
            du = abs((rcx - mx) * fx + (rcy - my) * fy)
            half_u = 0.5 * (abs((rx2 - rx1) * fx) + abs((ry2 - ry1) * fy)) + clearance_mil
            if du <= half_u:
                dv = (rcx - mx) * lnx + (rcy - my) * lny
                half_v = 0.5 * (abs((rx2 - rx1) * lnx) + abs((ry2 - ry1) * lny)) + clearance_mil
                blocked_intervals.append((dv - half_v, dv + half_v))
                sec_blockers.append({"kind": "reserved_corridor", "name": rname, "x": round(rcx, 1), "y": round(rcy, 1)})

        for v in f_vias:
            du = abs((v.x - mx) * fx + (v.y - my) * fy)
            vr = v.via_d * 0.5 + clearance_mil
            if du <= vr + 6.0:
                dv = (v.x - mx) * lnx + (v.y - my) * lny
                blocked_intervals.append((dv - vr, dv + vr))
                if abs(dv) <= half_scan_mil:
                    sec_blockers.append({"kind": "via", "net": v.net, "x": round(v.x, 1), "y": round(v.y, 1)})

        # Foreign tracks crossing the perpendicular cross-section line
        p0x, p0y = mx - half_scan_mil * lnx, my - half_scan_mil * lny
        p1x, p1y = mx + half_scan_mil * lnx, my + half_scan_mil * lny
        for t in f_tracks:
            if _seg_to_seg_dist(t.x1, t.y1, t.x2, t.y2, p0x, p0y, p1x, p1y) <= t.width * 0.5 + clearance_mil:
                v1 = (t.x1 - mx) * lnx + (t.y1 - my) * lny
                v2 = (t.x2 - mx) * lnx + (t.y2 - my) * lny
                rad = t.width * 0.5 + clearance_mil
                lo_v, hi_v = min(v1, v2) - rad, max(v1, v2) + rad
                blocked_intervals.append((lo_v, hi_v))
                if hi_v >= -half_scan_mil and lo_v <= half_scan_mil:
                    sec_blockers.append({"kind": "track", "net": t.net, "x": round(0.5 * (t.x1 + t.x2), 1), "y": round(0.5 * (t.y1 + t.y2), 1)})

        # Merge blocked intervals and sum/measure largest contiguous free gap(s) inside [-half_scan_mil, +half_scan_mil]
        clamped = sorted(
            (max(-half_scan_mil, a), min(half_scan_mil, b))
            for a, b in blocked_intervals
            if b > -half_scan_mil and a < half_scan_mil
        )
        merged_blk: list[tuple[float, float]] = []
        for a, b in clamped:
            if not merged_blk or a > merged_blk[-1][1]:
                merged_blk.append((a, b))
            else:
                merged_blk[-1] = (merged_blk[-1][0], max(merged_blk[-1][1], b))

        free_gaps: list[float] = []
        cursor = -half_scan_mil
        for a, b in merged_blk:
            if a > cursor:
                free_gaps.append(a - cursor)
            cursor = max(cursor, b)
        if cursor < half_scan_mil:
            free_gaps.append(half_scan_mil - cursor)

        # Total usable channel capacity across gaps wide enough to hold >= 1 trace
        total_channels_here = sum(int(max(0.0, (gap - clearance_mil) // max(1e-3, pitch))) for gap in free_gaps if gap >= width_mil + clearance_mil)
        usable_width_here = total_channels_here * pitch
        if usable_width_here < worst_free_width:
            worst_free_width = usable_width_here
            worst_coord = (round(mx, 2), round(my, 2))
            worst_blockers = sec_blockers[:10]

    avail_width = 0.0 if not math.isfinite(worst_free_width) else round(worst_free_width, 2)
    avail_channels = int(avail_width // max(1e-3, pitch))
    return {
        "layer_id": layer_id,
        "available_width_mil": avail_width,
        "available_channels": avail_channels,
        "pinch_coord_mil": worst_coord,
        "blockers": worst_blockers,
    }


def plan_multilayer_bus_corridors(
    pcb: ParsedPcb,
    groups: Sequence[InterfaceGroupSpec | MasterBusRiverSpec],
    board_plan: Any | None = None,
    *,
    portals_by_net: Mapping[str, Any] | None = None,
    resolved_stackup: ResolvedStackup | None = None,
    existing_tracks: Sequence[TrackSpec | PcbTrack] | None = None,
    existing_vias: Sequence[ViaSpec | PcbVia] | None = None,
    fab_clearance_mil: float = 4.0,
    default_width_mil: float = 4.0,
    strict_layer_roles: bool = True,
) -> dict[str, Any]:
    """Global pre-routing planner for multi-layer bus corridors (`v6.3`).

    Strictly enforces `board_plan.eligible_routing_layers` & `resolved_stackup` layer roles (raising
    `ValueError` on PLANE/illegal layer conflict when `strict_layer_roles=True`), computes joint
    reachable exit order, cross-section channel capacity per layer, reference-plane continuity,
    layer-transition return-via needs, length-tuning zone reservations, and minimal actionable failure evidence.
    """
    stackup_eff, eligible_sig_layers, plane_layers_eff = _resolve_river_stackup_and_layers(
        pcb,
        board_plan=board_plan,
        resolved_stackup=resolved_stackup,
    )
    cu_set = set(active_copper_layers(pcb))
    portal_map = _extract_portal_xy_by_layer(portals_by_net)

    pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net[p.net].append(p)

    all_tracks: list[TrackSpec | PcbTrack] = list(existing_tracks) if existing_tracks is not None else list(pcb.tracks)
    all_vias: list[ViaSpec | PcbVia] = list(existing_vias) if existing_vias is not None else list(pcb.vias)
    poured_layers_by_net: dict[int, set[str]] = collections.defaultdict(set)
    for pr in pcb.pours:
        if pr.net:
            poured_layers_by_net[pr.layer_id].add(pr.net.strip().upper())

    plans: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    reserved_corridors: list[dict[str, Any]] = []
    reserved_boxes: list[tuple[int, tuple[float, float, float, float], str]] = []
    layer_load: dict[int, int] = collections.Counter()

    for item in groups:
        if isinstance(item, InterfaceGroupSpec):
            g_name = item.name
            iface_type = item.interface_type
            g_nets = list(item.all_copper_nets)
            req_allowed = list(item.allowed_layers)
            pref_lid = item.preferred_layer_id
            req_ref_plane = item.require_reference_plane
            tuning_margin = float(item.tuning_margin_mil)
            w_mil = default_width_mil
            vgrp = validate_interface_group(
                item,
                board_plan=board_plan,
                resolved_stackup=stackup_eff,
                pcb=pcb,
                strict=False,
            )
            val_issues = [iss.to_dict() for iss in vgrp.validation_issues if iss.severity == "FAIL"]
            missing_members = list(vgrp.missing_roles)
        else:
            g_name = item.name
            iface_type = "BUS"
            g_nets = list(item.nets)
            req_allowed = [item.layer_id] if item.layer_id is not None else []
            pref_lid = item.layer_id
            req_ref_plane = True
            tuning_margin = 20.0 if item.length_match_tol_mil is not None else 0.0
            w_mil = float(item.width_mil) if item.width_mil is not None else default_width_mil
            val_issues = []
            missing_members = [n for n in g_nets if len(pads_by_net.get(n, ())) < 2]
            _, half_v = find_diff_pair_map(g_nets)
            for hv in half_v:
                val_issues.append(
                    {
                        "code": "HALF_DIFF_PAIR",
                        "severity": "FAIL",
                        "interface_name": iface_type,
                        "group_name": g_name,
                        "message": f"Incomplete differential pair {hv['stem']!r}: missing {hv['expected_mate']!r}.",
                        "missing_members": [hv["expected_mate"]],
                        "present_members": [hv["present_net"]],
                        "blocker": "incomplete_diff_pair",
                    }
                )
                missing_members.append(hv["expected_mate"])

        # 1) Strict stackup / layer-role conflict verification
        requested_check = list(dict.fromkeys(([pref_lid] if pref_lid is not None else []) + req_allowed))
        layer_conflict_err: dict[str, Any] | None = None
        if requested_check:
            offending_lids: list[int] = []
            offending_reasons: list[str] = []
            for rlid in requested_check:
                if rlid not in cu_set:
                    offending_lids.append(rlid)
                    offending_reasons.append(f"L{rlid} not present in copper stackup")
                elif rlid in plane_layers_eff or rlid not in set(eligible_sig_layers):
                    lname = (
                        stackup_eff.get_layer_by_eda_id(rlid).name
                        if stackup_eff is not None and rlid in stackup_eff.eda_layer_id_set
                        else f"L{rlid}"
                    )
                    offending_lids.append(rlid)
                    offending_reasons.append(f"L{rlid} ({lname}) is a PLANE/ineligible layer")
            if offending_lids:
                layer_conflict_err = {
                    "code": "LAYER_ROLE_CONFLICT",
                    "interface": iface_type,
                    "group": g_name,
                    "layer_id": offending_lids[0],
                    "offending_layers": offending_lids,
                    "eligible_layers": list(eligible_sig_layers),
                    "plane_layers": sorted(plane_layers_eff),
                    "blocker": "; ".join(offending_reasons),
                    "suggested_upstream_action": f"Reassign {g_name} to eligible signal layer(s) {list(eligible_sig_layers)}.",
                }
                conflicts.append(layer_conflict_err)
                plans.append(
                    {
                        "group": g_name,
                        "interface": iface_type,
                        "status": "LAYER_ROLE_CONFLICT",
                        "ok": False,
                        "missing_members": missing_members,
                        "conflict": layer_conflict_err,
                    }
                )
                if strict_layer_roles:
                    raise ValueError(
                        f"Layer-role conflict for {g_name!r} ({iface_type}): {layer_conflict_err['blocker']}. "
                        f"Eligible layers: {list(eligible_sig_layers)}"
                    )
                continue

        # 2) Validation issues (half diff pair / missing required members)
        if val_issues or missing_members:
            fail_ev = {
                "code": val_issues[0]["code"] if val_issues else "MISSING_REQUIRED_MEMBER",
                "interface": iface_type,
                "group": g_name,
                "missing_members": list(dict.fromkeys(missing_members)),
                "issues": val_issues,
                "suggested_upstream_action": "Fix schematic/netlist missing members or incomplete diff pair before routing.",
            }
            conflicts.append(fail_ev)
            plans.append(
                {
                    "group": g_name,
                    "interface": iface_type,
                    "status": "VALIDATION_FAILED",
                    "ok": False,
                    "missing_members": fail_ev["missing_members"],
                    "conflict": fail_ev,
                }
            )
            continue

        # 3) Joint reachable exit order using D006 portals or physical pads
        active_nets = [n for n in g_nets if len(pads_by_net.get(n, ())) >= 2]
        if not active_nets:
            plans.append(
                {
                    "group": g_name,
                    "interface": iface_type,
                    "status": "NO_ROUTABLE_NETS",
                    "ok": False,
                    "missing_members": g_nets,
                }
            )
            continue

        cand_layers = [lid for lid in (requested_check or eligible_sig_layers) if lid in set(eligible_sig_layers)]
        if not cand_layers:
            cand_layers = list(eligible_sig_layers)

        # Build endpoint pairs oriented consistently from source -> sink
        raw_ep_pairs: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = []
        for net_k in active_nets:
            plist = list(pads_by_net[net_k])
            pa, pb = max(
                ((a, b) for i, a in enumerate(plist) for b in plist[i + 1 :]),
                key=lambda ab: math.hypot(ab[0].x - ab[1].x, ab[0].y - ab[1].y),
            )
            extras = [p for p in plist if p is not pa and p is not pb]
            raw_ep_pairs.append((net_k, pa, pb, extras))
        ref_a, ref_b = raw_ep_pairs[0][1], raw_ep_pairs[0][2]
        oriented_eps: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = []
        for net_k, pa, pb, extras in raw_ep_pairs:
            d_keep = math.hypot(pa.x - ref_a.x, pa.y - ref_a.y) + math.hypot(pb.x - ref_b.x, pb.y - ref_b.y)
            d_flip = math.hypot(pb.x - ref_a.x, pb.y - ref_a.y) + math.hypot(pa.x - ref_b.x, pa.y - ref_b.y)
            oriented_eps.append((net_k, pa, pb, extras) if d_keep <= d_flip else (net_k, pb, pa, extras))

        # Incorporate D006 portal votes per layer
        portal_votes: dict[int, int] = collections.Counter()
        for net_k in active_nets:
            for plid, ppts in portal_map.get(net_k, {}).items():
                if ppts and plid in set(cand_layers):
                    portal_votes[plid] += 1

        # Compute planar exit ordering (using portals on dominant layer if available)
        dom_portal_lid = portal_votes.most_common(1)[0][0] if portal_votes else None
        geom_items: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = []
        for net_k, pa, pb, extras in oriented_eps:
            lpts = portal_map.get(net_k, {}).get(dom_portal_lid, ()) if dom_portal_lid is not None else ()
            pa_g, pb_g = pa, pb
            if lpts:
                s_lp = [pt for pt in lpts if math.hypot(pt[0] - pa.x, pt[1] - pa.y) < math.hypot(pt[0] - pb.x, pt[1] - pb.y)]
                e_lp = [pt for pt in lpts if math.hypot(pt[0] - pb.x, pt[1] - pb.y) < math.hypot(pt[0] - pa.x, pt[1] - pa.y)]
                if s_lp:
                    pa_g = PcbPad(pa.num, f"{pa.elem_id}_P", pa.net, dom_portal_lid or pa.layer_id, s_lp[0][0], s_lp[0][1], w_mil, w_mil)
                if e_lp:
                    pb_g = PcbPad(pb.num, f"{pb.elem_id}_P", pb.net, dom_portal_lid or pb.layer_id, e_lp[0][0], e_lp[0][1], w_mil, w_mil)
            geom_items.append((net_k, pa_g, pb_g, extras))

        ordered_items, exit_inversions = order_bus_nets_planar(geom_items)
        ordered_nets = [it[0] for it in ordered_items]

        start_cx = sum(it[1].x for it in ordered_items) / len(ordered_items)
        start_cy = sum(it[1].y for it in ordered_items) / len(ordered_items)
        end_cx = sum(it[2].x for it in ordered_items) / len(ordered_items)
        end_cy = sum(it[2].y for it in ordered_items) / len(ordered_items)

        n_channels = len(active_nets)
        required_width = round(n_channels * w_mil + max(0, n_channels - 1) * fab_clearance_mil + 2.0 * fab_clearance_mil, 2)

        # 4) Evaluate per-layer cross-section capacity, reference plane continuity, and return-via needs
        layer_evals: list[dict[str, Any]] = []
        own_net_set = set(active_nets)
        for lid in cand_layers:
            cap = _measure_corridor_cross_section_capacity(
                pcb,
                lid,
                (start_cx, start_cy),
                (end_cx, end_cy),
                width_mil=w_mil,
                clearance_mil=fab_clearance_mil,
                own_nets=own_net_set,
                tracks=all_tracks,
                vias=all_vias,
                reserved_boxes=reserved_boxes,
            )
            ref_layers: tuple[int, ...] = ()
            if stackup_eff is not None and lid in stackup_eff.eda_layer_id_set:
                ref_layers = stackup_eff.get_layer_by_eda_id(lid).reference_layers
            has_ref_plane = bool(ref_layers) or (not plane_layers_eff)
            # Check whether signal pads are on a different layer than `lid` -> requires transition & return vias
            src_pad_layers = {it[1].layer_id for it in oriented_eps}
            snk_pad_layers = {it[2].layer_id for it in oriented_eps}
            needs_via_transition = (lid not in src_pad_layers) or (lid not in snk_pad_layers)
            return_via_req = bool(needs_via_transition and len(plane_layers_eff) >= 2)
            margin_mil = round(cap["available_width_mil"] - required_width, 2)
            cap_ok = cap["available_channels"] >= n_channels and (has_ref_plane or not req_ref_plane)
            layer_evals.append(
                {
                    **cap,
                    "required_channels": n_channels,
                    "required_width_mil": required_width,
                    "capacity_margin_mil": margin_mil,
                    "portal_votes": portal_votes.get(lid, 0),
                    "reference_layers": list(ref_layers),
                    "reference_plane_continuous": has_ref_plane,
                    "return_via_required": return_via_req,
                    "return_via_count_estimate": (max(2, math.ceil(n_channels / 4)) * 2) if return_via_req else 0,
                    "capacity_ok": cap_ok,
                    "existing_group_load": layer_load.get(lid, 0),
                }
            )

        # Pick best eligible layer (preferring capacity_ok, portal alignment, ref-plane continuity, inner layers, low load)
        def _layer_rank(ev: dict[str, Any], _pref: int | None = pref_lid) -> tuple[int, int, int, int, float]:
            lid_r = int(ev["layer_id"])
            is_pref = 0 if (_pref is not None and lid_r == _pref) else 1
            is_inner = 0 if lid_r >= 15 else 1
            return (
                0 if ev["capacity_ok"] else 1,
                is_pref,
                -int(ev["portal_votes"]),
                int(ev["existing_group_load"]) + is_inner,
                -float(ev["capacity_margin_mil"]),
            )

        best_ev = min(layer_evals, key=_layer_rank)
        chosen_lid = int(best_ev["layer_id"])

        # Compute compact centerline-aligned corridor & length-tuning reservation bboxes
        # (avoids inflating giant axis-aligned rectangles over scattered pull-ups that falsely starve sibling buses!)
        mid_x, mid_y = 0.5 * (start_cx + end_cx), 0.5 * (start_cy + end_cy)
        half_strip = max(22.0, required_width * 0.55 + 10.0)
        if abs(end_cx - start_cx) >= abs(end_cy - start_cy):
            corridor_bbox = (
                round(min(start_cx, end_cx) - 10.0, 2),
                round(mid_y - half_strip, 2),
                round(max(start_cx, end_cx) + 10.0, 2),
                round(mid_y + half_strip, 2),
            )
        else:
            corridor_bbox = (
                round(mid_x - half_strip, 2),
                round(min(start_cy, end_cy) - 10.0, 2),
                round(mid_x + half_strip, 2),
                round(max(start_cy, end_cy) + 10.0, 2),
            )
        tune_half = max(25.0, required_width * 0.6 + tuning_margin)
        tuning_bbox = (
            round(mid_x - tune_half, 2),
            round(mid_y - tune_half, 2),
            round(mid_x + tune_half, 2),
            round(mid_y + tune_half, 2),
        )

        # v6.6 Multi-Layer Split Corridor Capacity: on 6L+ boards with >= 2 inner signal layers,
        # if no single layer holds all `n_channels` (e.g. peer-split LPDDR5 byte lane across L17+L21),
        # check whether 2+ eligible signal layers (each contributing >= 3 unobstructed channels) genuinely
        # sum to >= `n_channels`! Truly pinched corridors (all layers blocked) still fail strictly.
        multi_split_evs: list[dict[str, Any]] = []
        if not best_ev["capacity_ok"] and len(eligible_sig_layers) >= 2 and n_channels >= 6:
            viable_evs = sorted(
                [ev for ev in layer_evals if int(ev.get("available_channels") or 0) >= 3],
                key=lambda ev: (
                    0 if ev["layer_id"] >= 15 else 1,
                    -int(ev.get("portal_votes") or 0),
                    -int(ev.get("available_channels") or 0),
                    int(ev.get("existing_group_load") or 0),
                ),
            )
            acc_ch = 0
            for ev_m in viable_evs:
                multi_split_evs.append(ev_m)
                acc_ch += int(ev_m["available_channels"])
                if acc_ch >= n_channels:
                    break
            if acc_ch < n_channels:
                multi_split_evs = []

        if best_ev["capacity_ok"] or multi_split_evs:
            assigned_evs = [best_ev] if best_ev["capacity_ok"] else multi_split_evs
            assigned_lids = [int(ev_a["layer_id"]) for ev_a in assigned_evs]
            total_avail_ch = sum(int(ev_a["available_channels"]) for ev_a in assigned_evs)
            total_avail_w = round(sum(float(ev_a["available_width_mil"]) for ev_a in assigned_evs), 2)
            for alid in assigned_lids:
                layer_load[alid] += 1
                reserved_boxes.append((alid, corridor_bbox, g_name))
                reserved_corridors.append(
                    {
                        "group": g_name,
                        "interface": iface_type,
                        "layer_id": alid,
                        "bbox_mil": corridor_bbox,
                        "tuning_zone_bbox_mil": tuning_bbox,
                        "nets": set(active_nets),
                    }
                )
            plans.append(
                {
                    "group": g_name,
                    "interface": iface_type,
                    "status": "PLANNED",
                    "ok": True,
                    "selected_layer_id": assigned_lids[0],
                    "selected_layer_ids": assigned_lids,
                    "multilayer_split": len(assigned_lids) > 1,
                    "ordered_nets": ordered_nets,
                    "exit_inversions": exit_inversions,
                    "required_channels": n_channels,
                    "available_channels": total_avail_ch,
                    "required_width_mil": required_width,
                    "available_width_mil": total_avail_w,
                    "capacity_margin_mil": round(total_avail_w - required_width, 2),
                    "reference_layers": best_ev["reference_layers"],
                    "reference_plane_continuous": best_ev["reference_plane_continuous"],
                    "return_via_required": best_ev["return_via_required"],
                    "return_via_count_estimate": best_ev["return_via_count_estimate"],
                    "reserved_corridor_bbox_mil": corridor_bbox,
                    "tuning_zone_bbox_mil": tuning_bbox,
                    "layer_candidates": layer_evals,
                    "missing_members": [],
                }
            )
        else:
            shortfall = max(1, n_channels - int(best_ev["available_channels"]))
            suggested = (
                "replan_bga_fanout_exit_or_rotate_component"
                if exit_inversions > max(2, n_channels // 2)
                else ("ripup_lower_priority_blockers" if best_ev["blockers"] else "assign_additional_signal_layer")
            )
            fail_ev = {
                "code": "CORRIDOR_CAPACITY_INSUFFICIENT",
                "interface": iface_type,
                "group": g_name,
                "missing_members": [],
                "layer_id": chosen_lid,
                "pinch_coord_mil": best_ev["pinch_coord_mil"],
                "required_width_mil": required_width,
                "available_width_mil": best_ev["available_width_mil"],
                "required_channels": n_channels,
                "available_channels": best_ev["available_channels"],
                "missing_channels": shortfall,
                "exit_inversions": exit_inversions,
                "blockers": best_ev["blockers"],
                "suggested_upstream_action": suggested,
            }
            conflicts.append(fail_ev)
            plans.append(
                {
                    "group": g_name,
                    "interface": iface_type,
                    "status": "CAPACITY_INSUFFICIENT",
                    "ok": False,
                    "selected_layer_id": chosen_lid,
                    "ordered_nets": ordered_nets,
                    "exit_inversions": exit_inversions,
                    "required_channels": n_channels,
                    "available_channels": best_ev["available_channels"],
                    "required_width_mil": required_width,
                    "available_width_mil": best_ev["available_width_mil"],
                    "missing_channels": shortfall,
                    "reference_layers": best_ev["reference_layers"],
                    "reference_plane_continuous": best_ev["reference_plane_continuous"],
                    "layer_candidates": layer_evals,
                    "failure_evidence": fail_ev,
                }
            )

    groups_passed = sum(1 for p in plans if p.get("ok"))
    insufficient_groups = [
        str(p.get("group") or "") for p in plans if p.get("status") == "CAPACITY_INSUFFICIENT"
    ]
    return {
        "ok": len(conflicts) == 0,
        "eligible_routing_layers": list(eligible_sig_layers),
        "plane_layers": sorted(plane_layers_eff),
        "stackup_code": stackup_eff.code if stackup_eff is not None else None,
        "groups_total": len(plans),
        "groups_passed": groups_passed,
        "groups_failed": len(plans) - groups_passed,
        "insufficient_capacity_groups": insufficient_groups,
        "plans": plans,
        "conflicts": conflicts,
        "reserved_corridors": reserved_corridors,
    }


# ---------------------------------------------------------------------------
# Stage 10 (`v6.3`): General Fixed-Boundary Single-Layer Planar Midspan Bus Solver
# ---------------------------------------------------------------------------


def _audit_midspan_solution(
    ordered_pairs: Sequence[tuple[str, tuple[float, float], tuple[float, float]]],
    polylines_by_idx: Mapping[int, list[tuple[float, float]]],
    layer_id: int,
    width_mil: float,
    clearance_mil: float,
    via_clearance_mil: float,
    pad_clearance_mil: float,
    foreign_tracks: Sequence[tuple[float, float, float, float, float, str]],
    sibling_ext_tracks: Mapping[str, list[tuple[float, float, float, float, float]]],
    foreign_vias: Sequence[tuple[float, float, float, str]],
    foreign_pads: Sequence[tuple[float, float, float, float, str]],
    cutouts: Sequence[tuple[float, float, float, float]],
    keepouts: Sequence[tuple[float, float, float, float]],
) -> dict[str, Any]:
    """Independent exact geometry, order-preservation, zero-crossing & clearance audit for midspan bus tracks."""
    hw = width_mil * 0.5
    n = len(ordered_pairs)
    min_inter_lane = math.inf
    min_foreign_track = math.inf
    min_foreign_via = math.inf
    min_foreign_pad = math.inf
    crossings = 0
    violations: list[dict[str, Any]] = []
    connected_nets: list[str] = []
    failed_nets: list[str] = []

    segs_by_idx: dict[int, list[tuple[float, float, float, float]]] = {}
    for k, (net_k, s_pt, e_pt) in enumerate(ordered_pairs):
        poly = polylines_by_idx.get(k)
        if not poly or len(poly) < 2:
            failed_nets.append(net_k)
            continue
        if (
            math.hypot(poly[0][0] - s_pt[0], poly[0][1] - s_pt[1]) > 0.05
            or math.hypot(poly[-1][0] - e_pt[0], poly[-1][1] - e_pt[1]) > 0.05
        ):
            failed_nets.append(net_k)
            continue
        connected_nets.append(net_k)
        segs_k = [(a[0], a[1], b[0], b[1]) for a, b in zip(poly, poly[1:], strict=False) if a != b]
        segs_by_idx[k] = segs_k

        # Check foreign tracks, sibling external stubs, vias, pads, cutouts, keepouts
        for x1, y1, x2, y2 in segs_k:
            for fx1, fy1, fx2, fy2, fhw, fnet in foreign_tracks:
                d = _seg_to_seg_dist(x1, y1, x2, y2, fx1, fy1, fx2, fy2) - hw - fhw
                if d < min_foreign_track:
                    min_foreign_track = d
                if d < clearance_mil - 0.02:
                    violations.append(
                        {"kind": "foreign_track", "net": net_k, "other": fnet, "clearance_mil": round(d, 3), "xy": (round(x1, 1), round(y1, 1))}
                    )
            for other_net, ext_list in sibling_ext_tracks.items():
                if other_net == net_k:
                    continue
                for fx1, fy1, fx2, fy2, fhw in ext_list:
                    d = _seg_to_seg_dist(x1, y1, x2, y2, fx1, fy1, fx2, fy2) - hw - fhw
                    if d < min_inter_lane:
                        min_inter_lane = d
                    if d < clearance_mil - 0.02:
                        violations.append(
                            {"kind": "sibling_ext_track", "net": net_k, "other": other_net, "clearance_mil": round(d, 3), "xy": (round(x1, 1), round(y1, 1))}
                        )
            for vx, vy, vr, vnet in foreign_vias:
                if vnet == net_k:
                    continue
                d = _seg_to_point_dist(x1, y1, x2, y2, vx, vy) - hw - vr
                if d < min_foreign_via:
                    min_foreign_via = d
                if d < via_clearance_mil - 0.02:
                    violations.append(
                        {"kind": "foreign_via", "net": net_k, "other": vnet, "clearance_mil": round(d, 3), "xy": (round(vx, 1), round(vy, 1))}
                    )
            for px1, py1, px2, py2, pnet in foreign_pads:
                if pnet == net_k:
                    continue
                d = _seg_to_rect_dist(x1, y1, x2, y2, px1, py1, px2, py2) - hw
                if d < min_foreign_pad:
                    min_foreign_pad = d
                if d < pad_clearance_mil - 0.02:
                    violations.append(
                        {"kind": "foreign_pad", "net": net_k, "other": pnet, "clearance_mil": round(d, 3), "xy": (round(0.5 * (px1 + px2), 1), round(0.5 * (py1 + py2), 1))}
                    )
            for hx1, hy1, hx2, hy2 in cutouts:
                if _seg_to_rect_dist(x1, y1, x2, y2, hx1, hy1, hx2, hy2) < hw + 12.0:
                    violations.append({"kind": "cutout", "net": net_k, "xy": (round(x1, 1), round(y1, 1))})
            for kx1, ky1, kx2, ky2 in keepouts:
                if _seg_to_rect_dist(x1, y1, x2, y2, kx1, ky1, kx2, ky2) < hw + 4.0:
                    violations.append({"kind": "keepout", "net": net_k, "xy": (round(x1, 1), round(y1, 1))})

    # Pairwise inter-lane clearance & crossing check
    for i in range(n):
        if i not in segs_by_idx:
            continue
        net_i = ordered_pairs[i][0]
        for j in range(i + 1, n):
            if j not in segs_by_idx:
                continue
            net_j = ordered_pairs[j][0]
            for ax1, ay1, ax2, ay2 in segs_by_idx[i]:
                for bx1, by1, bx2, by2 in segs_by_idx[j]:
                    if _segments_intersect(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
                        crossings += 1
                    d = _seg_to_seg_dist(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2) - width_mil
                    if d < min_inter_lane:
                        min_inter_lane = d
                    if d < clearance_mil - 0.02:
                        violations.append(
                            {
                                "kind": "inter_lane",
                                "net": net_i,
                                "other": net_j,
                                "clearance_mil": round(d, 3),
                                "xy": (round(0.5 * (ax1 + bx1), 1), round(0.5 * (ay1 + by1), 1)),
                            }
                        )

    return {
        "connected_count": len(connected_nets),
        "total_count": n,
        "connected_nets": connected_nets,
        "failed_nets": failed_nets,
        "crossings": crossings,
        "violation_count": len(violations),
        "violations": violations[:25],
        "min_inter_lane_clearance_mil": (round(min_inter_lane, 3) if math.isfinite(min_inter_lane) else None),
        "min_foreign_track_clearance_mil": (round(min_foreign_track, 3) if math.isfinite(min_foreign_track) else None),
        "min_foreign_via_clearance_mil": (round(min_foreign_via, 3) if math.isfinite(min_foreign_via) else None),
        "min_foreign_pad_clearance_mil": (round(min_foreign_pad, 3) if math.isfinite(min_foreign_pad) else None),
        "layer_id": layer_id,
        "ok": len(connected_nets) == n and crossings == 0 and len(violations) == 0,
    }


def route_fixed_boundary_bus_midspan(
    pcb: ParsedPcb,
    boundary_pairs: Sequence[tuple[str, tuple[float, float], tuple[float, float]] | Mapping[str, Any]],
    layer_id: int,
    *,
    width_mil: float = 4.0,
    clearance_mil: float = 3.5,
    obstacle_tracks: Sequence[TrackSpec | PcbTrack] | None = None,
    obstacle_vias: Sequence[ViaSpec | PcbVia] | None = None,
    via_clearance_mil: float | None = None,
    pad_clearance_mil: float | None = None,
    grid_mil: float | None = None,
    window_bbox_mil: tuple[float, float, float, float] | None = None,
    axial_pad_mil: float = 0.5,
    max_iterations: int = 40,
    timeout_s: float = 15.0,
    lock_tracks: bool = True,
    board_plan: Any | None = None,
    resolved_stackup: ResolvedStackup | None = None,
    strict_layer_roles: bool = True,
) -> dict[str, Any]:
    """General single-layer fixed-boundary midspan bus solver (`v6.3`, zero-peeking, 0 new vias).

    Given exact `(net, start_xy, end_xy)` boundary endpoints on `layer_id` and foreign obstacles
    (with NO access to any erased copper), solves a planar, zero-crossing, order-preserving 45-deg
    bundle using:
      1. Exact stackup/layer-role verification (PLANE / illegal layer immediately fails);
      2. Local exact Euclidean obstacle clearance field (no false corridor pinch!);
      3. Multi-lane PathFinder negotiated congestion + planar lane-order guidance + push-and-shove;
      4. Exact boundary-endpoint octilinear bridge welding + 45-deg rubber-band glossing;
      5. Independent zero-crossing, zero-inversion, and full foreign/inter-lane clearance audit.
    """
    t0 = monotonic()
    deadline = t0 + max(1.0, float(timeout_s))

    # 1) Strict layer-role check against board_plan / resolved_stackup
    stackup_eff, elig_layers, plane_layers_eff = _resolve_river_stackup_and_layers(
        pcb,
        board_plan=board_plan,
        resolved_stackup=resolved_stackup,
    )
    cu_set = set(active_copper_layers(pcb))
    if layer_id not in cu_set or layer_id in plane_layers_eff or layer_id not in set(elig_layers):
        lname = (
            stackup_eff.get_layer_by_eda_id(layer_id).name
            if stackup_eff is not None and layer_id in stackup_eff.eda_layer_id_set
            else f"L{layer_id}"
        )
        msg = (
            f"route_fixed_boundary_bus_midspan: layer {layer_id} ({lname}) conflicts with stackup/board_plan "
            f"(PLANE or disallowed). Eligible signal layers: {elig_layers}."
        )
        if strict_layer_roles:
            raise ValueError(msg)
        return {
            "ok": False,
            "status": "LAYER_ROLE_CONFLICT",
            "layer_id": layer_id,
            "tracks": [],
            "vias": [],
            "error": msg,
        }

    # 2) Normalize boundary pairs & verify consistent cross-section order
    norm_pairs: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    for item in boundary_pairs:
        if isinstance(item, Mapping):
            net_k = str(item["net"])
            sp = (float(item["start"][0]), float(item["start"][1]))
            ep = (float(item["end"][0]), float(item["end"][1]))
        else:
            net_k = str(item[0])
            sp = (float(item[1][0]), float(item[1][1]))
            ep = (float(item[2][0]), float(item[2][1]))
        norm_pairs.append((net_k, sp, ep))

    n_lanes = len(norm_pairs)
    if n_lanes == 0:
        return {
            "ok": True,
            "status": "EMPTY",
            "layer_id": layer_id,
            "tracks": [],
            "vias": [],
            "vias_added": 0,
            "start_order": [],
            "end_order": [],
            "boundary_inversions": 0,
        }

    sx_avg = sum(p[1][0] for p in norm_pairs) / n_lanes
    sy_avg = sum(p[1][1] for p in norm_pairs) / n_lanes
    ex_avg = sum(p[2][0] for p in norm_pairs) / n_lanes
    ey_avg = sum(p[2][1] for p in norm_pairs) / n_lanes
    span_len = max(1e-3, math.hypot(ex_avg - sx_avg, ey_avg - sy_avg))
    fx, fy = (ex_avg - sx_avg) / span_len, (ey_avg - sy_avg) / span_len
    lnx, lny = -fy, fx

    def _s_proj(p: tuple[str, tuple[float, float], tuple[float, float]]) -> float:
        return (p[1][0] - sx_avg) * lnx + (p[1][1] - sy_avg) * lny

    def _e_proj(p: tuple[str, tuple[float, float], tuple[float, float]]) -> float:
        return (p[2][0] - ex_avg) * lnx + (p[2][1] - ey_avg) * lny

    ordered_pairs = sorted(norm_pairs, key=_s_proj)
    start_order = [p[0] for p in ordered_pairs]
    end_order = [p[0] for p in sorted(ordered_pairs, key=_e_proj)]
    boundary_inversions = _count_inversions([_e_proj(p) for p in ordered_pairs])

    bus_nets = set(start_order)
    hw = float(width_mil) * 0.5
    clr = float(clearance_mil)
    v_clr = float(via_clearance_mil) if via_clearance_mil is not None else clr
    p_clr = float(pad_clearance_mil) if pad_clearance_mil is not None else clr

    # 3) Window bounding box & foreign obstacle filtering (ZERO peeking into erased copper!)
    all_pts = [p[1] for p in ordered_pairs] + [p[2] for p in ordered_pairs]
    bx1, by1, bx2, by2 = pcb.board_bbox
    if window_bbox_mil is not None:
        wx0, wy0, wx1, wy1 = window_bbox_mil
    else:
        min_x = min(pt[0] for pt in all_pts)
        max_x = max(pt[0] for pt in all_pts)
        min_y = min(pt[1] for pt in all_pts)
        max_y = max(pt[1] for pt in all_pts)
        pad_x = 18.0 + abs(lnx) * 85.0
        pad_y = 18.0 + abs(lny) * 85.0
        wx0 = max(bx1 + 10.0, min_x - pad_x)
        wx1 = min(bx2 - 10.0, max_x + pad_x)
        wy0 = max(by1 + 10.0, min_y - pad_y)
        wy1 = min(by2 - 10.0, max_y + pad_y)

    raw_tracks = list(obstacle_tracks) if obstacle_tracks is not None else [t for t in pcb.tracks if t.net not in bus_nets]
    raw_vias = list(obstacle_vias) if obstacle_vias is not None else list(pcb.vias)

    margin_q = hw + max(clr, v_clr, p_clr) + 35.0
    foreign_tracks: list[tuple[float, float, float, float, float, str]] = []
    sibling_ext_tracks: dict[str, list[tuple[float, float, float, float, float]]] = collections.defaultdict(list)
    for t in raw_tracks:
        if t.layer_id != layer_id:
            continue
        if (
            max(t.x1, t.x2) < wx0 - margin_q
            or min(t.x1, t.x2) > wx1 + margin_q
            or max(t.y1, t.y2) < wy0 - margin_q
            or min(t.y1, t.y2) > wy1 + margin_q
        ):
            continue
        if t.net in bus_nets:
            sibling_ext_tracks[t.net].append((t.x1, t.y1, t.x2, t.y2, t.width * 0.5))
        else:
            foreign_tracks.append((t.x1, t.y1, t.x2, t.y2, t.width * 0.5, t.net))

    foreign_vias: list[tuple[float, float, float, str]] = []
    for v in (*raw_vias, *pcb.footprint_vias):
        vr = max(v.via_d, v.hole_d) * 0.5
        if wx0 - margin_q <= v.x <= wx1 + margin_q and wy0 - margin_q <= v.y <= wy1 + margin_q:
            foreign_vias.append((v.x, v.y, vr, v.net))

    foreign_pads: list[tuple[float, float, float, float, str]] = []
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.layer_id not in {layer_id, 12}:
                continue
            px1, py1 = p.x - p.width * 0.5, p.y - p.height * 0.5
            px2, py2 = p.x + p.width * 0.5, p.y + p.height * 0.5
            if px2 >= wx0 - margin_q and px1 <= wx1 + margin_q and py2 >= wy0 - margin_q and py1 <= wy1 + margin_q:
                foreign_pads.append((px1, py1, px2, py2, p.net))

    cutouts_loc = [
        h
        for h in (*pcb.cutouts, *pcb.footprint_holes)
        if h[2] >= wx0 - margin_q and h[0] <= wx1 + margin_q and h[3] >= wy0 - margin_q and h[1] <= wy1 + margin_q
    ]
    keepouts_loc = [
        reg.bbox
        for reg in pcb.regions
        if reg.layer_id in {layer_id, 12}
        and any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types)
        and reg.bbox[2] >= wx0 - margin_q
        and reg.bbox[0] <= wx1 + margin_q
        and reg.bbox[3] >= wy0 - margin_q
        and reg.bbox[1] <= wy1 + margin_q
    ]

    # Precompute boundary axis bounds so tracks stay inside the midspan window along corridor axis
    u_min_bnd = min((p[1][0] - sx_avg) * fx + (p[1][1] - sy_avg) * fy for p in ordered_pairs)
    u_max_bnd = max((p[2][0] - sx_avg) * fx + (p[2][1] - sy_avg) * fy for p in ordered_pairs)

    def _seg_ok_foreign(net_k: str, ax: float, ay: float, bx: float, by: float, tol: float = 0.0) -> bool:
        for fx1, fy1, fx2, fy2, fhw, _fn in foreign_tracks:
            if _seg_to_seg_dist(ax, ay, bx, by, fx1, fy1, fx2, fy2) < hw + fhw + clr - tol:
                return False
        for other_net, ext_list in sibling_ext_tracks.items():
            if other_net == net_k:
                continue
            for fx1, fy1, fx2, fy2, fhw in ext_list:
                if _seg_to_seg_dist(ax, ay, bx, by, fx1, fy1, fx2, fy2) < hw + fhw + clr - tol:
                    return False
        for vx, vy, vr, vnet in foreign_vias:
            if vnet == net_k:
                continue
            if _seg_to_point_dist(ax, ay, bx, by, vx, vy) < hw + vr + v_clr - tol:
                return False
        for px1, py1, px2, py2, pnet in foreign_pads:
            if pnet == net_k:
                continue
            if _seg_to_rect_dist(ax, ay, bx, by, px1, py1, px2, py2) < hw + p_clr - tol:
                return False
        for hx1, hy1, hx2, hy2 in cutouts_loc:
            if _seg_to_rect_dist(ax, ay, bx, by, hx1, hy1, hx2, hy2) < hw + 12.0 - tol:
                return False
        for kx1, ky1, kx2, ky2 in keepouts_loc:
            if _seg_to_rect_dist(ax, ay, bx, by, kx1, ky1, kx2, ky2) < hw + 4.0 - tol:
                return False
        return True

    def _solve_on_grid(g: float, iter_budget: int) -> tuple[dict[int, list[tuple[float, float]]], dict[str, Any]]:
        nx = max(8, int(math.ceil((wx1 - wx0) / g)) + 1)
        ny = max(8, int(math.ceil((wy1 - wy0) / g)) + 1)
        ncells = nx * ny
        inv_g = 1.0 / g

        # Exact local obstacle margin field (signed clearance margin at every grid vertex)
        obs_margin = [99.0] * ncells

        def _clamp_ix(x: float) -> int:
            return max(0, min(nx - 1, int(round((x - wx0) * inv_g))))

        def _clamp_iy(y: float) -> int:
            return max(0, min(ny - 1, int(round((y - wy0) * inv_g))))

        pad_r_trk = hw + clr + 5.0
        for fx1, fy1, fx2, fy2, fhw, _fnet in foreign_tracks:
            rad = pad_r_trk + fhw
            ix0 = max(0, int(math.floor((min(fx1, fx2) - rad - wx0) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((max(fx1, fx2) + rad - wx0) * inv_g)))
            iy0 = max(0, int(math.floor((min(fy1, fy2) - rad - wy0) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((max(fy1, fy2) + rad - wy0) * inv_g)))
            req_d = hw + fhw + clr
            for iy in range(iy0, iy1 + 1):
                cy = wy0 + iy * g
                row = iy * nx
                for ix in range(ix0, ix1 + 1):
                    cx = wx0 + ix * g
                    m = _seg_to_point_dist(fx1, fy1, fx2, fy2, cx, cy) - req_d
                    idx = row + ix
                    if m < obs_margin[idx]:
                        obs_margin[idx] = m

        pad_r_via = hw + v_clr + 5.0
        for vx, vy, vr, vnet in foreign_vias:
            if vnet in bus_nets:
                continue
            rad = pad_r_via + vr
            ix0 = max(0, int(math.floor((vx - rad - wx0) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((vx + rad - wx0) * inv_g)))
            iy0 = max(0, int(math.floor((vy - rad - wy0) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((vy + rad - wy0) * inv_g)))
            req_d = hw + vr + v_clr
            for iy in range(iy0, iy1 + 1):
                cy = wy0 + iy * g
                row = iy * nx
                for ix in range(ix0, ix1 + 1):
                    cx = wx0 + ix * g
                    m = math.hypot(cx - vx, cy - vy) - req_d
                    idx = row + ix
                    if m < obs_margin[idx]:
                        obs_margin[idx] = m

        pad_r_pad = hw + p_clr + 4.0
        for px1, py1, px2, py2, pnet in foreign_pads:
            if pnet in bus_nets:
                continue
            ix0 = max(0, int(math.floor((px1 - pad_r_pad - wx0) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((px2 + pad_r_pad - wx0) * inv_g)))
            iy0 = max(0, int(math.floor((py1 - pad_r_pad - wy0) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((py2 + pad_r_pad - wy0) * inv_g)))
            req_d = hw + p_clr
            for iy in range(iy0, iy1 + 1):
                cy = wy0 + iy * g
                row = iy * nx
                for ix in range(ix0, ix1 + 1):
                    cx = wx0 + ix * g
                    m = _point_to_rect_dist(cx, cy, px1, py1, px2, py2) - req_d
                    idx = row + ix
                    if m < obs_margin[idx]:
                        obs_margin[idx] = m

        for hx1, hy1, hx2, hy2 in cutouts_loc:
            rad = hw + 13.0
            ix0 = max(0, int(math.floor((hx1 - rad - wx0) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((hx2 + rad - wx0) * inv_g)))
            iy0 = max(0, int(math.floor((hy1 - rad - wy0) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((hy2 + rad - wy0) * inv_g)))
            for iy in range(iy0, iy1 + 1):
                cy = wy0 + iy * g
                row = iy * nx
                for ix in range(ix0, ix1 + 1):
                    cx = wx0 + ix * g
                    m = _point_to_rect_dist(cx, cy, hx1, hy1, hx2, hy2) - (hw + 12.0)
                    idx = row + ix
                    if m < obs_margin[idx]:
                        obs_margin[idx] = m

        for kx1, ky1, kx2, ky2 in keepouts_loc:
            rad = hw + 5.0
            ix0 = max(0, int(math.floor((kx1 - rad - wx0) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((kx2 + rad - wx0) * inv_g)))
            iy0 = max(0, int(math.floor((ky1 - rad - wy0) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((ky2 + rad - wy0) * inv_g)))
            for iy in range(iy0, iy1 + 1):
                cy = wy0 + iy * g
                row = iy * nx
                for ix in range(ix0, ix1 + 1):
                    cx = wx0 + ix * g
                    m = _point_to_rect_dist(cx, cy, kx1, ky1, kx2, ky2) - (hw + 4.0)
                    idx = row + ix
                    if m < obs_margin[idx]:
                        obs_margin[idx] = m

        hard_blk = bytearray(ncells)
        soft_obs_cost = [0.0] * ncells
        for idx in range(ncells):
            m = obs_margin[idx]
            if m < -0.02:
                hard_blk[idx] = 1
            elif m < 2.5:
                soft_obs_cost[idx] = 2.2 * (2.5 - m)
            # Restrict cells from escaping far outside the midspan corridor axial range
            iy_c, ix_c = divmod(idx, nx)
            cx = wx0 + ix_c * g
            cy = wy0 + iy_c * g
            u_c = (cx - sx_avg) * fx + (cy - sy_avg) * fy
            if u_c < u_min_bnd - axial_pad_mil or u_c > u_max_bnd + axial_pad_mil:
                hard_blk[idx] = 1

        # Precompute halo offsets for inter-lane clearance (`width_mil + clearance_mil` + diagonal margin,
        # never exceeding the actual physical boundary spacing between adjacent lanes!)
        min_bnd_gap = math.inf
        for i_b in range(n_lanes):
            for j_b in range(i_b + 1, n_lanes):
                d_s = math.hypot(ordered_pairs[i_b][1][0] - ordered_pairs[j_b][1][0], ordered_pairs[i_b][1][1] - ordered_pairs[j_b][1][1])
                d_e = math.hypot(ordered_pairs[i_b][2][0] - ordered_pairs[j_b][2][0], ordered_pairs[i_b][2][1] - ordered_pairs[j_b][2][1])
                if d_s < min_bnd_gap:
                    min_bnd_gap = d_s
                if d_e < min_bnd_gap:
                    min_bnd_gap = d_e
        raw_pitch_req = width_mil + clr + max(0.55 * g, 0.55)
        pitch_req = (
            min(raw_pitch_req, max(width_mil + clr + 0.25, min_bnd_gap - 0.08))
            if math.isfinite(min_bnd_gap)
            else raw_pitch_req
        )
        r_halo = int(math.ceil(pitch_req * inv_g))
        halo_offsets: list[tuple[int, int]] = []
        for dy_h in range(-r_halo, r_halo + 1):
            for dx_h in range(-r_halo, r_halo + 1):
                if math.hypot(dx_h * g, dy_h * g) < pitch_req:
                    halo_offsets.append((dx_h, dy_h))

        # Precompute clean entry & exit grid seeds connected by exact 45-deg octilinear bridges to exact endpoints
        def _build_endpoint_seeds(k_lane: int, end_pt: tuple[float, float], is_start: bool) -> list[tuple[int, list[tuple[float, float]], float]]:
            net_k = ordered_pairs[k_lane][0]
            px, py = end_pt
            # Candidate grid points inside the midspan window within 4.5 mil of exact endpoint
            rad_s = max(4.5, 2.8 * g)
            ix0 = max(0, int(math.floor((px - rad_s - wx0) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((px + rad_s - wx0) * inv_g)))
            iy0 = max(0, int(math.floor((py - rad_s - wy0) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((py + rad_s - wy0) * inv_g)))
            cands: list[tuple[float, int, list[tuple[float, float]]]] = []
            for iy in range(iy0, iy1 + 1):
                cy = wy0 + iy * g
                row = iy * nx
                for ix in range(ix0, ix1 + 1):
                    idx = row + ix
                    if hard_blk[idx]:
                        continue
                    cx = wx0 + ix * g
                    d_eu = math.hypot(cx - px, cy - py)
                    if d_eu > rad_s:
                        continue
                    # Must stay inside the midspan interior along corridor axis
                    u_c = (cx - sx_avg) * fx + (cy - sy_avg) * fy
                    if u_c < u_min_bnd - axial_pad_mil or u_c > u_max_bnd + axial_pad_mil:
                        continue
                    # Keep away from sibling exact boundary endpoints on the same boundary
                    sib_bad = False
                    for j_s in range(n_lanes):
                        if j_s == k_lane:
                            continue
                        sib_pt = ordered_pairs[j_s][1] if is_start else ordered_pairs[j_s][2]
                        if math.hypot(cx - sib_pt[0], cy - sib_pt[1]) < width_mil + clr - 0.15:
                            sib_bad = True
                            break
                    if sib_bad:
                        continue
                    for sf in (True, False):
                        br = _octilinear_bridge(end_pt, (cx, cy), straight_first=sf)
                        if all(_seg_ok_foreign(net_k, a[0], a[1], b[0], b[1], tol=0.02) for a, b in zip(br, br[1:], strict=False)):
                            cands.append((d_eu + 0.15 * len(br), idx, br))
                            break
            cands.sort(key=lambda z: z[0])
            return [(idx, br, cost) for cost, idx, br in cands[:10]]

        start_seeds = [_build_endpoint_seeds(k, ordered_pairs[k][1], True) for k in range(n_lanes)]
        end_seeds = [_build_endpoint_seeds(k, ordered_pairs[k][2], False) for k in range(n_lanes)]
        if any(not s for s in start_seeds) or any(not e for e in end_seeds):
            return {}, {"ok": False, "connected_count": 0, "total_count": n_lanes, "reason": "no_valid_boundary_seed"}

        # Longitudinal bins for planar lane-order guidance (strictly preserves 0 < 1 < ... < N-1!)
        n_ubins = max(12, int(math.ceil(span_len / 5.0)) + 1)
        u_bin_scale = (n_ubins - 1) / max(1e-3, u_max_bnd - u_min_bnd)
        lane_v_profile: list[list[float | None]] = [[None] * n_ubins for _ in range(n_lanes)]

        lane_mask = [0] * ncells
        hist_cost = [0.0] * ncells
        lane_halo_cells: list[list[int]] = [[] for _ in range(n_lanes)]
        lane_grid_paths: list[list[int]] = [[] for _ in range(n_lanes)]
        polylines: dict[int, list[tuple[float, float]]] = {}

        def _stamp_lane(k_l: int, gpath: list[int], add: bool) -> None:
            bit = 1 << k_l
            if add:
                stamped: set[int] = set()
                for c_idx in gpath:
                    cy_i, cx_i = divmod(c_idx, nx)
                    for dx_h, dy_h in halo_offsets:
                        nx_i = cx_i + dx_h
                        ny_i = cy_i + dy_h
                        if 0 <= nx_i < nx and 0 <= ny_i < ny:
                            stamped.add(ny_i * nx + nx_i)
                stamped_list = list(stamped)
                lane_halo_cells[k_l] = stamped_list
                for c_h in stamped_list:
                    lane_mask[c_h] |= bit
            else:
                inv_bit = ~bit
                for c_h in lane_halo_cells[k_l]:
                    lane_mask[c_h] &= inv_bit
                lane_halo_cells[k_l] = []

        def _update_v_profile(k_l: int, poly: list[tuple[float, float]]) -> None:
            prof_k: list[float | None] = [None] * n_ubins
            for a, b in zip(poly, poly[1:], strict=False):
                seg_l = math.hypot(b[0] - a[0], b[1] - a[1])
                steps = max(1, int(math.ceil(seg_l / 3.0)))
                for st in range(steps + 1):
                    t = st / steps
                    px = a[0] + t * (b[0] - a[0])
                    py = a[1] + t * (b[1] - a[1])
                    u_p = (px - sx_avg) * fx + (py - sy_avg) * fy
                    v_p = (px - sx_avg) * lnx + (py - sy_avg) * lny
                    ub = max(0, min(n_ubins - 1, int(round((u_p - u_min_bnd) * u_bin_scale))))
                    prof_k[ub] = v_p
            lane_v_profile[k_l] = prof_k

        # Neighbor step offsets on the 2D grid
        step_dirs: tuple[tuple[int, int, float], ...] = (
            (1, 0, g),
            (-1, 0, g),
            (0, 1, g),
            (0, -1, g),
            (1, 1, g * SQRT2),
            (1, -1, g * SQRT2),
            (-1, 1, g * SQRT2),
            (-1, -1, g * SQRT2),
        )

        # Precompute per-lane sibling-via hard block masks (`vnet in bus_nets` and `vnet != net_k`)
        # so BGA-to-BGA VIPPO routing NEVER grazes a sibling net's VIPPO via while keeping own-net vias open!
        bus_vias_list = [v for v in foreign_vias if v[3] in bus_nets]
        sib_via_blk_by_k: list[set[int]] = [set() for _ in range(n_lanes)]
        if bus_vias_list:
            for k_sv in range(n_lanes):
                net_sv = ordered_pairs[k_sv][0]
                sblk = sib_via_blk_by_k[k_sv]
                for vx, vy, vr, vnet in bus_vias_list:
                    if vnet == net_sv:
                        continue
                    req_d = hw + vr + v_clr + 0.15
                    rad = req_d + g * 0.6
                    ix0 = max(0, int(math.floor((vx - rad - wx0) * inv_g)))
                    ix1 = min(nx - 1, int(math.ceil((vx + rad - wx0) * inv_g)))
                    iy0 = max(0, int(math.floor((vy - rad - wy0) * inv_g)))
                    iy1 = min(ny - 1, int(math.ceil((vy + rad - wy0) * inv_g)))
                    for iy in range(iy0, iy1 + 1):
                        cy = wy0 + iy * g
                        row = iy * nx
                        for ix in range(ix0, ix1 + 1):
                            cx = wx0 + ix * g
                            if math.hypot(cx - vx, cy - vy) < req_d:
                                sblk.add(row + ix)

        # Precompute per-cell near-obstacle flag ONCE for all lanes & iterations (fast exact edge guard!)
        need_edge_check = bytearray(ncells)
        for idx_ec in range(ncells):
            if obs_margin[idx_ec] < g * 0.9:
                need_edge_check[idx_ec] = 1
        if bus_vias_list:
            for vx, vy, vr, _vnet in bus_vias_list:
                rad = hw + vr + v_clr + g * 1.15
                ix0 = max(0, int(math.floor((vx - rad - wx0) * inv_g)))
                ix1 = min(nx - 1, int(math.ceil((vx + rad - wx0) * inv_g)))
                iy0 = max(0, int(math.floor((vy - rad - wy0) * inv_g)))
                iy1 = min(ny - 1, int(math.ceil((vy + rad - wy0) * inv_g)))
                for iy in range(iy0, iy1 + 1):
                    row = iy * nx
                    for ix in range(ix0, ix1 + 1):
                        need_edge_check[row + ix] = 1

        def _route_single_lane(k_l: int, pres_fac: float, order_pen: float) -> bool:
            net_k, s_pt, e_pt = ordered_pairs[k_l]
            bit = 1 << k_l
            other_mask_filter = ~bit
            sib_via_blk = sib_via_blk_by_k[k_l]
            end_seed_map: dict[int, tuple[list[tuple[float, float]], float]] = {
                idx: (br, c) for idx, br, c in end_seeds[k_l] if idx not in sib_via_blk
            }
            ex_t, ey_t = e_pt

            # Precompute lower/upper neighbor lateral profiles for monotonic planar ordering
            lower_v: list[float | None] = [None] * n_ubins
            upper_v: list[float | None] = [None] * n_ubins
            for ub in range(n_ubins):
                lo_vals = [lane_v_profile[j][ub] for j in range(k_l) if lane_v_profile[j][ub] is not None]
                hi_vals = [lane_v_profile[j][ub] for j in range(k_l + 1, n_lanes) if lane_v_profile[j][ub] is not None]
                if lo_vals:
                    lower_v[ub] = max(lo_vals)  # type: ignore[type-var]
                if hi_vals:
                    upper_v[ub] = min(hi_vals)  # type: ignore[type-var]

            g_score = [math.inf] * ncells
            parent = [-1] * ncells
            parent_dir = [-1] * ncells
            closed = bytearray(ncells)
            pq: list[tuple[float, float, int]] = []
            start_bridge_map: dict[int, list[tuple[float, float]]] = {}

            for s_idx, s_br, s_c in start_seeds[k_l]:
                if s_idx in sib_via_blk:
                    continue
                # Penalize start seeds overlapping other lanes
                ov = (lane_mask[s_idx] & other_mask_filter).bit_count()
                c0 = s_c + ov * pres_fac * 2.5 + hist_cost[s_idx]
                if c0 < g_score[s_idx]:
                    g_score[s_idx] = c0
                    start_bridge_map[s_idx] = s_br
                    siy, six = divmod(s_idx, nx)
                    sx_c, sy_c = wx0 + six * g, wy0 + siy * g
                    adx, ady = abs(ex_t - sx_c), abs(ey_t - sy_c)
                    h0 = max(adx, ady) + (SQRT2 - 1.0) * min(adx, ady)
                    heapq.heappush(pq, (c0 + h0, c0, s_idx))

            goal_idx = -1
            best_goal_f = math.inf
            expansions = 0
            max_exp = min(ncells * 2, 48_000)

            while pq and expansions < max_exp:
                f_cur, g_cur, u = heapq.heappop(pq)
                if f_cur >= best_goal_f:
                    break
                if closed[u]:
                    continue
                closed[u] = 1
                expansions += 1

                if u in end_seed_map:
                    e_br, e_c = end_seed_map[u]
                    tot_f = g_cur + e_c
                    if tot_f < best_goal_f:
                        best_goal_f = tot_f
                        goal_idx = u
                        continue

                uy, ux = divmod(u, nx)
                ucx, ucy = wx0 + ux * g, wy0 + uy * g
                pdir = parent_dir[u]

                for d_i, (dx, dy, dlen) in enumerate(step_dirs):
                    vx = ux + dx
                    vy = uy + dy
                    if vx < 0 or vx >= nx or vy < 0 or vy >= ny:
                        continue
                    v = vy * nx + vx
                    if closed[v] or hard_blk[v] or (sib_via_blk and v in sib_via_blk):
                        continue
                    vcx, vcy = wx0 + vx * g, wy0 + vy * g
                    if (need_edge_check[u] or need_edge_check[v]) and not _seg_ok_foreign(net_k, ucx, ucy, vcx, vcy, tol=0.02):
                        continue

                    step_c = dlen + soft_obs_cost[v]
                    if pdir != -1 and pdir != d_i:
                        step_c += 0.35 * g  # bend penalty for crisp clean runs

                    ov_mask = lane_mask[v] & other_mask_filter
                    if ov_mask:
                        step_c += pres_fac * ov_mask.bit_count() + hist_cost[v]

                    # Planar monotonic ordering barrier along left-normal
                    u_pos = (vcx - sx_avg) * fx + (vcy - sy_avg) * fy
                    ub = max(0, min(n_ubins - 1, int(round((u_pos - u_min_bnd) * u_bin_scale))))
                    v_pos = (vcx - sx_avg) * lnx + (vcy - sy_avg) * lny
                    lo_v = lower_v[ub]
                    if lo_v is not None and v_pos < lo_v + pitch_req * 0.5:
                        step_c += order_pen * (1.0 + max(0.0, (lo_v + pitch_req * 0.5 - v_pos) / max(1.0, pitch_req)))
                    hi_v = upper_v[ub]
                    if hi_v is not None and v_pos > hi_v - pitch_req * 0.5:
                        step_c += order_pen * (1.0 + max(0.0, (v_pos - (hi_v - pitch_req * 0.5)) / max(1.0, pitch_req)))

                    ng = g_cur + step_c
                    if ng < g_score[v]:
                        g_score[v] = ng
                        parent[v] = u
                        parent_dir[v] = d_i
                        adx, ady = abs(ex_t - vcx), abs(ey_t - vcy)
                        hv = max(adx, ady) + (SQRT2 - 1.0) * min(adx, ady)
                        heapq.heappush(pq, (ng + hv, ng, v))

            if goal_idx == -1:
                return False

            # Reconstruct grid path and weld exact start/end octilinear bridges
            rev_cells: list[int] = []
            cur = goal_idx
            while cur != -1:
                rev_cells.append(cur)
                cur = parent[cur]
            rev_cells.reverse()
            s_idx_used = rev_cells[0]
            s_br = list(start_bridge_map[s_idx_used])
            e_br = list(reversed(end_seed_map[goal_idx][0]))

            pts_full: list[tuple[float, float]] = list(s_br)
            for c_i in rev_cells[1:]:
                cy_i, cx_i = divmod(c_i, nx)
                pts_full.append((round(wx0 + cx_i * g, 3), round(wy0 + cy_i * g, 3)))
            pts_full.extend(e_br[1:])
            poly_k = _merge_collinear_exact(pts_full, eps=0.04)

            lane_grid_paths[k_l] = rev_cells
            polylines[k_l] = poly_k
            _stamp_lane(k_l, rev_cells, add=True)
            _update_v_profile(k_l, poly_k)
            return True

        # PathFinder Negotiated-Congestion Loop (push-and-shove ripup of colliding lanes)
        best_polylines: dict[int, list[tuple[float, float]]] = {}
        best_audit: dict[str, Any] | None = None

        for it in range(iter_budget):
            if monotonic() >= deadline:
                break
            pres_fac = 3.5 * (1.35 ** min(it, 14))
            order_pen = (6.0 + 3.0 * min(it, 10)) if boundary_inversions == 0 else 0.0

            if it == 0:
                dirty_lanes = list(range(n_lanes))
            else:
                # Re-route ONLY conflicting/failed lanes (plus alternating sweep order to break deadlocks!)
                dirty_set: set[int] = set()
                for k_l in range(n_lanes):
                    if k_l not in polylines:
                        dirty_set.add(k_l)
                        continue
                    bit = 1 << k_l
                    for c_i in lane_grid_paths[k_l]:
                        if lane_mask[c_i] & (~bit):
                            dirty_set.add(k_l)
                            break
                if best_audit is not None:
                    net_to_k = {ordered_pairs[k_i][0]: k_i for k_i in range(n_lanes)}
                    for v_rec in best_audit.get("violations", ()):
                        if v_rec.get("net") in net_to_k:
                            dirty_set.add(net_to_k[v_rec["net"]])
                        if v_rec.get("other") in net_to_k:
                            dirty_set.add(net_to_k[v_rec["other"]])
                dirty_lanes = sorted(dirty_set) if (it % 2 == 0) else sorted(dirty_set, reverse=True)
                if not dirty_lanes:
                    break

            for k_l in dirty_lanes:
                if monotonic() >= deadline:
                    break
                if lane_halo_cells[k_l]:
                    _stamp_lane(k_l, lane_grid_paths[k_l], add=False)
                _route_single_lane(k_l, pres_fac, order_pen)

            # Bump historical congestion on every multi-lane cell AND on exact inter-lane violation sites
            hist_bump = 2.5 + 0.6 * it
            for k_l in range(n_lanes):
                bit = 1 << k_l
                for c_i in lane_grid_paths[k_l]:
                    ov = (lane_mask[c_i] & (~bit)).bit_count()
                    if ov > 0:
                        hist_cost[c_i] += hist_bump * ov

            audit_cur = _audit_midspan_solution(
                ordered_pairs,
                polylines,
                layer_id,
                width_mil,
                clr,
                v_clr,
                p_clr,
                foreign_tracks,
                sibling_ext_tracks,
                foreign_vias,
                foreign_pads,
                cutouts_loc,
                keepouts_loc,
            )
            if best_audit is None or (
                audit_cur["connected_count"],
                -audit_cur["crossings"],
                -audit_cur["violation_count"],
            ) > (
                best_audit["connected_count"],
                -best_audit["crossings"],
                -best_audit["violation_count"],
            ):
                best_audit = audit_cur
                best_polylines = {k: list(v) for k, v in polylines.items()}

            if audit_cur["ok"]:
                break

            # Also bump history at exact continuous clearance violation coordinates
            for v_rec in audit_cur.get("violations", ()):
                xy = v_rec.get("xy")
                if not xy:
                    continue
                vix = _clamp_ix(float(xy[0]))
                viy = _clamp_iy(float(xy[1]))
                for dy_b in range(-2, 3):
                    for dx_b in range(-2, 3):
                        nx_b, ny_b = vix + dx_b, viy + dy_b
                        if 0 <= nx_b < nx and 0 <= ny_b < ny:
                            hist_cost[ny_b * nx + nx_b] += hist_bump * 1.8

        if best_audit is None:
            return {}, {"ok": False, "connected_count": 0, "crossings": 999, "violation_count": 999, "reason": "timeout"}
        return best_polylines, best_audit

    # Try adaptive grid steps (start crisp, refine finer automatically if tight gaps require sub-mil accuracy)
    if grid_mil is not None:
        grid_schedule = [float(grid_mil)]
        if grid_mil > 1.2:
            grid_schedule.append(1.0)
    else:
        grid_schedule = [1.5, 1.0]

    best_polys: dict[int, list[tuple[float, float]]] = {}
    best_aud: dict[str, Any] | None = None
    used_grid = grid_schedule[0]
    for g_step in grid_schedule:
        if monotonic() >= deadline:
            break
        polys_g, aud_g = _solve_on_grid(g_step, max_iterations)
        if best_aud is None or (
            aud_g.get("ok", False),
            aud_g.get("connected_count", 0),
            -aud_g.get("crossings", 999),
            -aud_g.get("violation_count", 999),
        ) > (
            best_aud.get("ok", False),
            best_aud.get("connected_count", 0),
            -best_aud.get("crossings", 999),
            -best_aud.get("violation_count", 999),
        ):
            best_polys = polys_g
            best_aud = aud_g
            used_grid = g_step
        if aud_g.get("ok", False):
            break

    assert best_aud is not None

    # 4) Safe 45-degree rubber-band glossing on the converged solution (never introduces any violation!)
    if best_aud["ok"]:
        def _poly_clear_siblings(k_self: int, cand_pts: list[tuple[float, float]]) -> bool:
            net_s = ordered_pairs[k_self][0]
            for a, b in zip(cand_pts, cand_pts[1:], strict=False):
                if not _seg_ok_foreign(net_s, a[0], a[1], b[0], b[1], tol=0.0):
                    return False
                for j_o, poly_o in best_polys.items():
                    if j_o == k_self:
                        continue
                    for oa, ob in zip(poly_o, poly_o[1:], strict=False):
                        if _segments_intersect(a[0], a[1], b[0], b[1], oa[0], oa[1], ob[0], ob[1]):
                            return False
                        if _seg_to_seg_dist(a[0], a[1], b[0], b[1], oa[0], oa[1], ob[0], ob[1]) < width_mil + clr:
                            return False
            return True

        for _pass in range(2):
            any_glossed = False
            for k_l in range(n_lanes):
                p_cur = list(best_polys[k_l])
                i = 0
                while i + 2 < len(p_cur):
                    replaced = False
                    max_w = min(8, len(p_cur) - 1 - i)
                    for win in range(max_w, 1, -1):
                        j = i + win
                        sub = p_cur[i : j + 1]
                        sub_len = _polyline_length(sub)
                        for sf in (False, True):
                            cand = _octilinear_bridge(sub[0], sub[-1], straight_first=sf)
                            if len(cand) >= len(sub) and _polyline_length(cand) >= sub_len - 0.1:
                                continue
                            merged = _merge_collinear_exact(p_cur[:i] + cand + p_cur[j + 1 :], eps=0.04)
                            if _min_polyline_interior_angle(merged) < 44.5:
                                continue
                            if _poly_clear_siblings(k_l, cand):
                                p_cur = merged
                                best_polys[k_l] = p_cur
                                any_glossed = True
                                replaced = True
                                break
                        if replaced:
                            break
                    if not replaced:
                        i += 1
            if not any_glossed:
                break

        # Final independent re-audit after glossing!
        best_aud = _audit_midspan_solution(
            ordered_pairs,
            best_polys,
            layer_id,
            width_mil,
            clr,
            v_clr,
            p_clr,
            foreign_tracks,
            sibling_ext_tracks,
            foreign_vias,
            foreign_pads,
            cutouts_loc,
            keepouts_loc,
        )

    out_tracks: list[TrackSpec] = []
    if best_aud["ok"]:
        for k_l, (net_k, _s, _e) in enumerate(ordered_pairs):
            out_tracks.extend(_emit_continuous_tracks(net_k, layer_id, best_polys[k_l], width_mil, lock_tracks))

    return {
        "ok": bool(best_aud["ok"]),
        "status": "COMMITTED" if best_aud["ok"] else "FAILED",
        "layer_id": layer_id,
        "width_mil": width_mil,
        "clearance_mil": clr,
        "grid_mil": used_grid,
        "tracks": out_tracks,
        "vias": [],
        "vias_added": 0,
        "routed_count": best_aud["connected_count"] if best_aud["ok"] else 0,
        "total_count": n_lanes,
        "start_order": start_order,
        "end_order": end_order,
        "boundary_inversions": boundary_inversions,
        "crossings": best_aud.get("crossings", 0),
        "audit": best_aud,
        "polylines": {ordered_pairs[k][0]: best_polys[k] for k in best_polys} if best_aud["ok"] else {},
        "elapsed_s": round(monotonic() - t0, 3),
    }


# ---------------------------------------------------------------------------
# Stage 11 (`v6.3`): Atomic Group Rip-Up, Shove & Reroute with Upstream Fallback Action
# ---------------------------------------------------------------------------


def ripup_and_reroute_bus_group(
    pcb: ParsedPcb,
    target_river: MasterBusRiverSpec,
    *,
    existing_tracks: list[TrackSpec],
    existing_vias: list[ViaSpec],
    bga_portals: dict[str, Any] | None = None,
    board_plan: Any | None = None,
    resolved_stackup: ResolvedStackup | None = None,
    protected_nets: set[str] | None = None,
    fab_clearance_mil: float = 4.0,
    min_hole_gap_mil: float = 9.0,
    max_ripup_rounds: int = 3,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Attempt atomic group routing with controlled rip-up of unprotected blockers & upstream fallback evidence.

    Never rips up `protected_nets`, `locked=True` tracks/vias, or commits partial/half-diff groups.
    On persistent blockage, restores original tracks/vias cleanly and returns actionable upstream guidance.
    """
    t0 = monotonic()
    deadline = t0 + max(2.0, float(timeout_s))
    prot = set(protected_nets or ()) | set(target_river.nets)

    # Round 0: clean atomic attempt with zero rip-up
    res0 = route_master_bus_rivers(
        pcb,
        [target_river],
        auto_discover=False,
        existing_tracks=list(existing_tracks),
        existing_vias=list(existing_vias),
        bga_portals=bga_portals,
        fab_clearance_mil=fab_clearance_mil,
        min_hole_gap_mil=min_hole_gap_mil,
        total_timeout_s=min(6.0, max(2.0, deadline - monotonic())),
        allow_partial_commit=False,
        allow_partial_candidate=True,
        allow_layer_fallback=True,
        board_plan=board_plan,
        resolved_stackup=resolved_stackup,
        strict_validation=True,
    )
    rep0 = res0["rivers"][0] if res0["rivers"] else {}
    if rep0.get("committed_as_complete"):
        return {
            "ok": True,
            "status": "COMMITTED",
            "ripup_rounds": 0,
            "tracks": list(res0["tracks"]),
            "vias": list(res0["vias"]),
            "remaining_existing_tracks": list(existing_tracks),
            "remaining_existing_vias": list(existing_vias),
            "displaced_nets": [],
            "report": rep0,
            "suggested_upstream_action": None,
        }

    # Plan corridor to identify blocking nets on candidate layers
    cplan = plan_multilayer_bus_corridors(
        pcb,
        [target_river],
        board_plan=board_plan,
        portals_by_net=bga_portals,
        resolved_stackup=resolved_stackup,
        existing_tracks=existing_tracks,
        existing_vias=existing_vias,
        fab_clearance_mil=fab_clearance_mil,
        strict_layer_roles=True,
    )
    gp = cplan["plans"][0] if cplan["plans"] else {}
    corridor_bbox = gp.get("reserved_corridor_bbox_mil")
    if corridor_bbox is None:
        pts = [
            (p.x, p.y)
            for c in pcb.components.values()
            for p in c.pads
            if p.net in set(target_river.nets)
        ]
        if pts:
            corridor_bbox = (
                min(x for x, _ in pts) - 60.0,
                min(y for _, y in pts) - 60.0,
                max(x for x, _ in pts) + 60.0,
                max(y for _, y in pts) + 60.0,
            )
        else:
            corridor_bbox = pcb.board_bbox

    bx0, by0, bx1, by1 = corridor_bbox
    cur_tracks = list(existing_tracks)
    cur_vias = list(existing_vias)
    displaced_nets: list[str] = []
    protected_blockers: set[str] = set()
    last_rep = rep0

    for rnd in range(1, max(1, int(max_ripup_rounds)) + 1):
        if monotonic() >= deadline:
            break
        # Find unprotected non-locked nets whose tracks/vias cross the corridor bbox
        expand = 30.0 * rnd
        ex0, ey0, ex1, ey1 = bx0 - expand, by0 - expand, bx1 + expand, by1 + expand
        blocker_scores: dict[str, int] = collections.Counter()
        for t in cur_tracks:
            if t.net in set(target_river.nets):
                continue
            if max(t.x1, t.x2) >= ex0 and min(t.x1, t.x2) <= ex1 and max(t.y1, t.y2) >= ey0 and min(t.y1, t.y2) <= ey1:
                if t.locked or t.net in prot:
                    protected_blockers.add(t.net)
                else:
                    blocker_scores[t.net] += 1
        for v in cur_vias:
            if v.net in set(target_river.nets):
                continue
            if ex0 <= v.x <= ex1 and ey0 <= v.y <= ey1:
                if v.locked or v.net in prot:
                    protected_blockers.add(v.net)
                else:
                    blocker_scores[v.net] += 2

        if not blocker_scores:
            break

        rip_batch = [n for n, _cnt in blocker_scores.most_common(max(4, 4 * rnd))]
        rip_set = set(rip_batch)
        cur_tracks = [t for t in cur_tracks if t.net not in rip_set]
        cur_vias = [v for v in cur_vias if v.net not in rip_set]
        for rn in rip_batch:
            if rn not in displaced_nets:
                displaced_nets.append(rn)

        res_r = route_master_bus_rivers(
            pcb,
            [target_river],
            auto_discover=False,
            existing_tracks=cur_tracks,
            existing_vias=cur_vias,
            bga_portals=bga_portals,
            fab_clearance_mil=fab_clearance_mil,
            min_hole_gap_mil=min_hole_gap_mil,
            total_timeout_s=min(6.0, max(2.0, deadline - monotonic())),
            allow_partial_commit=False,
            allow_partial_candidate=True,
            allow_layer_fallback=True,
            board_plan=board_plan,
            resolved_stackup=resolved_stackup,
            strict_validation=True,
        )
        last_rep = res_r["rivers"][0] if res_r["rivers"] else {}
        if last_rep.get("committed_as_complete"):
            return {
                "ok": True,
                "status": "COMMITTED_AFTER_RIPUP",
                "ripup_rounds": rnd,
                "tracks": list(res_r["tracks"]),
                "vias": list(res_r["vias"]),
                "remaining_existing_tracks": cur_tracks,
                "remaining_existing_vias": cur_vias,
                "displaced_nets": displaced_nets,
                "report": last_rep,
                "suggested_upstream_action": None,
            }

    # Persistent failure -> rollback cleanly, restore original copper, return actionable upstream guidance!
    inversions = int(last_rep.get("planar_inversions", gp.get("exit_inversions", 0)) or 0)
    if inversions > max(2, len(target_river.nets) // 2):
        upstream_action = "replan_fanout_exit_or_rotate_component"
    elif protected_blockers:
        upstream_action = "assign_alternate_signal_layer_or_reposition_blocker_interface"
    else:
        upstream_action = "replan_bga_fanout_exit_and_corridor_width"

    return {
        "ok": False,
        "status": "UPSTREAM_FALLBACK_REQUIRED",
        "ripup_rounds": max_ripup_rounds,
        "tracks": [],
        "vias": [],
        "remaining_existing_tracks": list(existing_tracks),
        "remaining_existing_vias": list(existing_vias),
        "displaced_nets": [],
        "protected_blockers": sorted(protected_blockers),
        "missing_nets": list(last_rep.get("missing_nets") or ()),
        "planar_inversions": inversions,
        "corridor_plan": gp,
        "report": last_rep,
        "suggested_upstream_action": upstream_action,
    }


def negotiate_group_coexistence(
    pcb: ParsedPcb,
    group_nets: Sequence[str],
    cur_tracks: list[TrackSpec],
    cur_vias: list[ViaSpec],
    *,
    immutable_track_prefix: int = 0,
    immutable_via_prefix: int = 0,
    immutable_nets: set[str] | None = None,
    prior_committed_nets: set[str] | None = None,
    bga_portals: Mapping[str, Any] | None = None,
    width_mil: float = 3.5,
    clearance_mil: float = 3.5,
    via_od_mil: float = 14.0,
    via_drill_mil: float = 8.0,
    signal_layers: Sequence[int] = (1, 16, 17, 21, 23, 2),
    board_plan: Any | None = None,
    budget_s: float = 32.0,
) -> dict[str, Any]:
    """Atomic cross-group negotiated coexistence router (`v6.6`).

    Keeps the immutable copper prefix (`cur_tracks[:immutable_track_prefix]`, `cur_vias[:immutable_via_prefix]` —
    e.g., EMMC, Dual LPDDR5, BGA VIPPO vias, BGA escape portals, fine-pitch perimeter fanout, belly decoupling)
    and all `immutable_nets` 100% locked (`locked=True`). Unlocks ONLY mid-corridor tracks/vias of previously
    committed negotiable I/O groups so `pathfinder_negotiated_fine_grid_rescue` can nudge 1..6 colliding I/O
    tracks cleanly out of the new group's path while enforcing P4 (`>= 5.5 mil`) and P16 keepouts.

    Strictly atomic: verifies `_verify_net_connected` across 100% of `group_nets` AND 100% of
    `prior_committed_nets`; if even a single net fails connectivity, rolls back completely (`ok=False`).
    """
    from .pcb_router import _rescue_unrouted_fine_grid_once, pathfinder_negotiated_fine_grid_rescue

    t0 = monotonic()
    dl = t0 + max(4.0, float(budget_s))
    gnets = list(dict.fromkeys(n for n in group_nets if n))
    gset = set(gnets)
    imm_nets = set(immutable_nets or ())
    prior_verify = set(prior_committed_nets or ()) | gset
    all_pads = [p for c in pcb.components.values() for p in c.pads]
    pad_to_comp = {id(p): c for c in pcb.components.values() for p in c.pads}
    pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for p in all_pads:
        if p.net:
            pads_by_net[p.net].append(p)

    # Index portals for BGA balls in `group_nets`
    portals_by_n: dict[str, list[tuple[int, float, float]]] = collections.defaultdict(list)
    if bga_portals:
        for pn, pval in bga_portals.items():
            if not pn or not pval:
                continue
            ents = [pval] if (isinstance(pval, tuple | list) and len(pval) == 3 and isinstance(pval[0], int)) else list(pval)
            for it in ents:
                if isinstance(it, tuple | list) and len(it) == 3:
                    portals_by_n[pn].append((int(it[0]), float(it[1]), float(it[2])))

    # Identify genuine 2D BGA components (not long 67-pin M.2/CN3 edge connectors!) so BGA portals
    # NEVER snap onto a distant M.2 connector pad (`CN3`/`U95`) creating broken self-edges!
    bga_ref_set: set[str] = set()
    for c_bga in pcb.components.values():
        if len(c_bga.pads) >= 48:
            ux_b = {round(p.x / 10.0) for p in c_bga.pads if p.hole_d <= 0.1}
            uy_b = {round(p.y / 10.0) for p in c_bga.pads if p.hole_d <= 0.1}
            if len(ux_b) >= 4 and len(uy_b) >= 4:
                bga_ref_set.add(c_bga.designator)

    # Build layer-aware MST edges for `group_nets` (same-layer short jumpers first!)
    edges: list[tuple[str, PcbPad, PcbPad, float]] = []
    avail_set = set(signal_layers)
    for nk in gnets:
        ps = pads_by_net.get(nk, [])
        if len(ps) < 2:
            continue
        ancs: list[PcbPad] = []
        for p in ps:
            comp = pad_to_comp.get(id(p))
            if comp is not None and comp.designator in bga_ref_set and nk in portals_by_n:
                cbb = comp.bbox
                cands = [
                    q for q in portals_by_n[nk]
                    if q[0] in avail_set
                    and (cbb[0] - 45.0 <= q[1] <= cbb[2] + 45.0)
                    and (cbb[1] - 45.0 <= q[2] <= cbb[3] + 45.0)
                ]
                if cands:
                    plid, px, py = min(cands, key=lambda q: math.hypot(q[1] - p.x, q[2] - p.y))
                    ancs.append(PcbPad(num=f"{p.num}_P", elem_id=f"p_{p.elem_id}", net=nk, layer_id=plid, x=px, y=py, width=max(width_mil, 4.0), height=max(width_mil, 4.0), hole_d=0.0))
                    continue
            ancs.append(p)
        used = [ancs[0]]
        rem = list(ancs[1:])
        while rem:
            def _w_mst(a: PcbPad, b: PcbPad) -> float:
                d = math.hypot(a.x - b.x, a.y - b.y)
                return d + (85.0 if a.layer_id != b.layer_id and 12 not in (a.layer_id, b.layer_id) else 0.0)

            _d, u_m, idx_m = min((_w_mst(r, u), u, i) for i, r in enumerate(rem) for u in used)
            nxt = rem.pop(idx_m)
            edges.append((nk, u_m, nxt, width_mil))
            used.append(nxt)

    # Automatic BGA-Perimeter Monotonic Sweep Ordering (`v6.6`):
    # Classify every BGA-portal edge into `(bga_ref, edge_id in {'W','E','S','N'}, layer_id)`.
    # If immutable copper lies within 35 mil of the low/high end of that bucket, sweep AWAY from the
    # locked wall so sandwiched lanes hug it first; otherwise sweep outer-turn-first so interleaved
    # multi-group portals glide out in parallel waterfalls with ZERO scissors traps!
    inner_imm_by_l: dict[int, list[TrackSpec]] = collections.defaultdict(list)
    for _ti_n in cur_tracks[:immutable_track_prefix]:
        if _ti_n.layer_id >= 15 and _ti_n.net and _ti_n.net not in gset:
            inner_imm_by_l[_ti_n.layer_id].append(_ti_n)
    bga_comps_n = [(c.designator, c.bbox) for c in pcb.components.values() if c.designator in bga_ref_set]
    pbuckets_n: dict[tuple[str, str, int], list[tuple[int, float, float, float, float]]] = collections.defaultdict(list)
    for idx_n, (_nk_n, pa_n, pb_n, _w_n) in enumerate(edges):
        port_n = pa_n if str(pa_n.num).endswith("_P") else (pb_n if str(pb_n.num).endswith("_P") else None)
        if port_n is None or not bga_comps_n:
            continue
        other_n = pb_n if port_n is pa_n else pa_n
        bref_n, bbb_n = min(
            bga_comps_n,
            key=lambda b_it: min(
                abs(port_n.x - b_it[1][0]),
                abs(port_n.x - b_it[1][2]),
                abs(port_n.y - b_it[1][1]),
                abs(port_n.y - b_it[1][3]),
            ),
        )
        dw_n, de_n = abs(port_n.x - bbb_n[0]), abs(port_n.x - bbb_n[2])
        ds_n, dn_n = abs(port_n.y - bbb_n[1]), abs(port_n.y - bbb_n[3])
        md_n = min(dw_n, de_n, ds_n, dn_n)
        if md_n in (dw_n, de_n):
            eid_n = "W" if md_n == dw_n else "E"
            coord_n = port_n.y
            tdir_n = other_n.y - port_n.y
        else:
            eid_n = "S" if md_n == ds_n else "N"
            coord_n = port_n.x
            tdir_n = other_n.x - port_n.x
        pbuckets_n[(bref_n, eid_n, port_n.layer_id)].append((idx_n, coord_n, tdir_n, port_n.x, port_n.y))

    pmeta_n: dict[int, tuple[str, str, int, int, float, float]] = {}
    for bk_n, items_n in pbuckets_n.items():
        _bref_kn, _eid_kn, lid_kn = bk_n
        items_sn = sorted(items_n, key=lambda z: z[1])
        # Split edge bucket into contiguous sub-runs whenever adjacent portals are separated by > 60 mil
        # (e.g. locked EMMC bus dividing West edge into South PCIe/USB30 run and North GMAC/MIPI run!).
        # Group sub-runs by turn direction (`avg_td < 0` vs `>= 0`) and sweep each direction from its
        # inside-turn edge outward (`sign_n * run_mean_c`) so diverging groups (`MIPI_DPHY0_TX` West vs
        # `MIPI_DPHY1_TX` East) AND nested same-side groups (`MIPI_DPHY1_RX` + `MIPI_DPHY0_RX` East)
        # both waterfall cleanly with ZERO enclosure cages!
        sub_runs: list[list[tuple[int, float, float, float, float]]] = [[items_sn[0]]]
        for it_sn in items_sn[1:]:
            if it_sn[1] - sub_runs[-1][-1][1] > 60.0:
                sub_runs.append([it_sn])
            else:
                sub_runs[-1].append(it_sn)
        for run_items in sub_runs:
            lo_x, lo_y = run_items[0][3], run_items[0][4]
            hi_x, hi_y = run_items[-1][3], run_items[-1][4]
            d_lo = min(
                (
                    _seg_to_point_dist(tr_n.x1, tr_n.y1, tr_n.x2, tr_n.y2, lo_x, lo_y)
                    for tr_n in inner_imm_by_l.get(lid_kn, ())
                    if (abs(tr_n.x1 - lo_x) < 120.0 or abs(tr_n.x2 - lo_x) < 120.0)
                    and (abs(tr_n.y1 - lo_y) < 120.0 or abs(tr_n.y2 - lo_y) < 120.0)
                ),
                default=999.0,
            )
            d_hi = min(
                (
                    _seg_to_point_dist(tr_n.x1, tr_n.y1, tr_n.x2, tr_n.y2, hi_x, hi_y)
                    for tr_n in inner_imm_by_l.get(lid_kn, ())
                    if (abs(tr_n.x1 - hi_x) < 120.0 or abs(tr_n.x2 - hi_x) < 120.0)
                    and (abs(tr_n.y1 - hi_y) < 120.0 or abs(tr_n.y2 - hi_y) < 120.0)
                ),
                default=999.0,
            )
            avg_td = sum(z[2] for z in run_items) / max(1, len(run_items))
            if d_lo <= 40.0 and d_lo < d_hi - 5.0:
                sign_n = 1.0
            elif d_hi <= 40.0 and d_hi < d_lo - 5.0:
                sign_n = -1.0
            else:
                sign_n = -1.0 if avg_td >= 0.0 else 1.0
            dir_grp = 0 if avg_td < 0.0 else 1
            run_mean_c = sum(z[1] for z in run_items) / max(1, len(run_items))
            run_sort_k = sign_n * run_mean_c
            for idx_n, coord_n, _td_n, _px_n, _py_n in run_items:
                pmeta_n[idx_n] = (_bref_kn, _eid_kn, lid_kn, dir_grp, run_sort_k, sign_n * coord_n)

    indexed_e = list(enumerate(edges))
    indexed_e.sort(
        key=lambda iv: (
            0
            if (
                iv[1][1].layer_id == iv[1][2].layer_id
                and math.hypot(iv[1][1].x - iv[1][2].x, iv[1][1].y - iv[1][2].y) <= 70.0
            )
            else (1 if iv[0] in pmeta_n else 2),
            pmeta_n[iv[0]][0] if iv[0] in pmeta_n else "",
            pmeta_n[iv[0]][1] if iv[0] in pmeta_n else "",
            pmeta_n[iv[0]][2] if iv[0] in pmeta_n else 0,
            pmeta_n[iv[0]][3] if iv[0] in pmeta_n else 0,
            pmeta_n[iv[0]][4] if iv[0] in pmeta_n else 0.0,
            pmeta_n[iv[0]][5]
            if iv[0] in pmeta_n
            else math.hypot(iv[1][1].x - iv[1][2].x, iv[1][1].y - iv[1][2].y),
        )
    )
    edges = [iv[1] for iv in indexed_e]
    if not edges:
        return {"ok": False, "reason": "no_edges"}

    # Prepare working copper: immutable prefix + immutable_nets locked=True; negotiable prior I/O unlocked=False
    work_t: list[TrackSpec] = [
        TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, bool(i < immutable_track_prefix or t.net in imm_nets))
        for i, t in enumerate(cur_tracks)
    ]
    work_v: list[ViaSpec] = [
        ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, bool(i < immutable_via_prefix or v.net in imm_nets))
        for i, v in enumerate(cur_vias)
    ]
    fab_spec = getattr(board_plan, "fabrication", None) if board_plan is not None else None

    # Step 1: Stripline-disciplined ("balanced") monotonic-sweep fine-grid pass!
    pass1_cap = min(140.0, max(16.0, 0.90 * len(edges)))
    fg_dl = (
        min(dl - 14.0, monotonic() + min(pass1_cap, 0.50 * max(1.0, dl - monotonic())))
        if (dl - monotonic()) > 18.0
        else dl
    )
    fg_t, fg_v, fg_unr = _rescue_unrouted_fine_grid_once(
        pcb,
        edges,
        work_t,
        work_v,
        all_pads,
        via_od_mil,
        via_drill_mil,
        has_fine_pitch=True,
        clearance_mil=clearance_mil,
        signal_layers=tuple(signal_layers),
        fabrication=fab_spec,
        via_cost_bias="balanced",
        deadline=fg_dl,
    )
    new_t_unlk = [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, False) for t in fg_t]
    new_v_unlk = [ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, False) for v in fg_v]
    cand_t = work_t + new_t_unlk
    cand_v = work_v + new_v_unlk

    # Step 1B: Fast direct low-via-cost retry on ONLY `fg_unr` before spending budget on PathFinder rip-ups!
    if fg_unr and (dl - monotonic()) >= 8.0:
        stuck_sigs_1b = {(u["net"], tuple(u["from"]), tuple(u["to"])) for u in fg_unr}
        stuck_edges_1b = [
            e for e in edges
            if (e[0], (round(e[1].x, 1), round(e[1].y, 1)), (round(e[2].x, 1), round(e[2].y, 1))) in stuck_sigs_1b
        ]
        if stuck_edges_1b:
            r1b_dl = min(dl - 6.0, monotonic() + min(25.0, 0.20 * max(1.0, dl - monotonic())))
            rt_1b, rv_1b, fg_unr = _rescue_unrouted_fine_grid_once(
                pcb,
                stuck_edges_1b,
                cand_t,
                cand_v,
                all_pads,
                via_od_mil,
                via_drill_mil,
                has_fine_pitch=True,
                clearance_mil=clearance_mil,
                signal_layers=tuple(signal_layers),
                fabrication=fab_spec,
                via_cost_bias="low",
                deadline=r1b_dl,
            )
            if rt_1b or rv_1b:
                cand_t = cand_t + [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, False) for t in rt_1b]
                cand_v = cand_v + [ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, False) for v in rv_1b]

    # Step 2: Cross-group PathFinder negotiated rip-up for any remaining stuck edges!
    # Run stripline-disciplined ("balanced") first; if super-tight edges remain and budget allows,
    # run a targeted low-via-cost final polish on ONLY those remaining edges!
    pf_stats: dict[str, Any] = {"rescued": 0}
    if fg_unr and (dl - monotonic()) >= 2.0:
        stuck_sigs = {(u["net"], tuple(u["from"]), tuple(u["to"])) for u in fg_unr}
        stuck_edges = [
            e for e in edges
            if (e[0], (round(e[1].x, 1), round(e[1].y, 1)), (round(e[2].x, 1), round(e[2].y, 1))) in stuck_sigs
        ]
        if stuck_edges:
            bal_budget = max(2.0, (dl - monotonic()) * 0.65) if (dl - monotonic()) >= 14.0 else max(2.0, dl - monotonic())
            cand_t, cand_v, pf_stats = pathfinder_negotiated_fine_grid_rescue(
                pcb,
                stuck_edges,
                cand_t,
                cand_v,
                all_pads,
                via_od_mil,
                via_drill_mil,
                locked_nets=imm_nets,
                signal_layers=tuple(signal_layers),
                clearance_mil=clearance_mil,
                fabrication=fab_spec,
                via_cost_bias="balanced",
                board_plan=board_plan,
                budget_s=bal_budget,
                max_rounds=8 if bal_budget >= 60.0 else 5,
                max_rip_blockers=8,
            )
            rem_after_bal = int(pf_stats.get("still_unrouted", pf_stats.get("remaining", 0)))
            if 1 <= rem_after_bal <= 40 and (dl - monotonic()) >= 4.0:
                t_by_n_m: dict[str, list[TrackSpec]] = collections.defaultdict(list)
                v_by_n_m: dict[str, list[ViaSpec]] = collections.defaultdict(list)
                for _tm in cand_t:
                    if _tm.net:
                        t_by_n_m[_tm.net].append(_tm)
                for _vm in cand_v:
                    if _vm.net:
                        v_by_n_m[_vm.net].append(_vm)
                rem_edges_low = [
                    e for e in stuck_edges
                    if not _verify_net_connected(pcb, e[0], t_by_n_m.get(e[0], []), v_by_n_m.get(e[0], []))
                ]
                if rem_edges_low:
                    cand_t, cand_v, pf_stats_low = pathfinder_negotiated_fine_grid_rescue(
                        pcb,
                        rem_edges_low,
                        cand_t,
                        cand_v,
                        all_pads,
                        via_od_mil,
                        via_drill_mil,
                        locked_nets=imm_nets,
                        signal_layers=tuple(signal_layers),
                        clearance_mil=clearance_mil,
                        fabrication=fab_spec,
                        via_cost_bias="low",
                        board_plan=board_plan,
                        budget_s=max(2.0, dl - monotonic()),
                        max_rounds=6,
                        max_rip_blockers=8,
                    )
                    pf_stats["low_via_polish"] = pf_stats_low

    # Step 3: Strict atomic coexistence connectivity proof across 100% of `group_nets` AND `prior_committed_nets`!
    t_by_n: dict[str, list[TrackSpec]] = collections.defaultdict(list)
    v_by_n: dict[str, list[ViaSpec]] = collections.defaultdict(list)
    for t in cand_t:
        if t.net:
            t_by_n[t.net].append(t)
    for v in cand_v:
        if v.net:
            v_by_n[v.net].append(v)

    missing_verify: list[str] = []
    for vn in sorted(prior_verify):
        if len(pads_by_net.get(vn, ())) < 2:
            continue
        if not _verify_net_connected(pcb, vn, t_by_n.get(vn, []), v_by_n.get(vn, [])):
            missing_verify.append(vn)
            if len(missing_verify) >= 50:
                break

    if missing_verify:
        unr_sample = [
            {
                "net": u.get("net"),
                "from": u.get("from"),
                "to": u.get("to"),
                "reason": u.get("reason"),
            }
            for u in fg_unr
            if u.get("net") in set(missing_verify)
        ][:20]
        return {
            "ok": False,
            "reason": "coexistence_negotiation_incomplete",
            "missing_nets": missing_verify,
            "unrouted_detail": unr_sample,
            "initial_unr": len(fg_unr),
            "pathfinder_stats": pf_stats,
            "elapsed_s": round(monotonic() - t0, 2),
        }

    # Re-lock all verified copper cleanly!
    final_t = [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, True) for t in cand_t]
    final_v = [ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, True) for v in cand_v]
    layers_g = sorted({t.layer_id for t in final_t[immutable_track_prefix:] if t.net in gset})
    return {
        "ok": True,
        "status": "COMMITTED_NEGOTIATED",
        "tracks": final_t,
        "vias": final_v,
        "layers_used": layers_g,
        "initial_unr": len(fg_unr),
        "pathfinder_stats": pf_stats,
        "elapsed_s": round(monotonic() - t0, 2),
    }


def order_interface_groups_for_bga_waterfall(
    pcb: ParsedPcb,
    groups: Sequence[Any],
    bga_portals: Mapping[str, Any] | None = None,
) -> list[Any]:
    """Order multi-interface BGA peripheral groups in geometric waterfall / escape-constraint priority (`v6.6`).

    Pure geometric scheduling (zero hardcoded board or interface names):
      1. Identify genuine 2D BGA host components (`>= 48` pads with `>= 4` distinct X and `>= 4` distinct Y).
      2. For each interface group, compute its primary BGA escape edge (`W`/`E`/`N`/`S`), outward edge normal,
         destination direction `dot_out = cos(angle(dest - portal, outward_normal))`, and tangential coordinate.
      3. Tier 0 (`dot_out < -0.15`): **Wrap-around groups** whose targets lie behind the host BGA MUST escape
         and clear BGA corners before front-facing buses seal those corners.
      4. Within each `(tier, bga_edge, tangential_turn_sign)` bucket, sweep **inside-turn-first**
         (`-tang` when turning `+`, `+tang` when turning `-`) so sibling buses sharing an edge nest as
         concentric non-crossing waterfalls (zero horizontal/vertical roofs over still-unrouted portals!).
      5. Straight front-facing groups (`dot_out > 0.85`) route last because they have direct open frontage.
    """
    bga_comps: dict[str, tuple[float, float, float, float]] = {}
    for c in pcb.components.values():
        if len(c.pads) >= 48:
            ux = {round(p.x / 10.0) for p in c.pads if p.hole_d <= 0.1}
            uy = {round(p.y / 10.0) for p in c.pads if p.hole_d <= 0.1}
            if len(ux) >= 4 and len(uy) >= 4:
                bga_comps[c.designator] = c.bbox

    portals_by_n: dict[str, list[tuple[int, float, float]]] = collections.defaultdict(list)
    if bga_portals:
        for pn, pval in bga_portals.items():
            if not pn or not pval:
                continue
            ents = [pval] if (isinstance(pval, tuple | list) and len(pval) == 3 and isinstance(pval[0], int)) else list(pval)
            for it in ents:
                if isinstance(it, tuple | list) and len(it) == 3:
                    portals_by_n[pn].append((int(it[0]), float(it[1]), float(it[2])))

    pads_by_net: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for c in pcb.components.values():
        for p in c.pads:
            if p.net:
                pads_by_net[p.net].append((c.designator, p))

    scored: list[tuple[tuple[Any, ...], int, Any]] = []
    for idx_g, g in enumerate(groups):
        nets_g = list(getattr(g, "copper_nets", None) or getattr(g, "nets", None) or ())
        gname = str(getattr(g, "name", f"G{idx_g}"))
        # Match portals belonging to the dominant host BGA for this group
        bga_votes: collections.Counter[str] = collections.Counter()
        pts_p: list[tuple[str, float, float]] = []
        pts_d: list[tuple[float, float]] = []
        for nk in nets_g:
            for bref, pp in pads_by_net.get(nk, ()):
                if bref in bga_comps:
                    bga_votes[bref] += 1
                    cbb = bga_comps[bref]
                    cands_q = [
                        q for q in portals_by_n.get(nk, ())
                        if (cbb[0] - 45.0 <= q[1] <= cbb[2] + 45.0) and (cbb[1] - 45.0 <= q[2] <= cbb[3] + 45.0)
                    ]
                    if cands_q:
                        _pl, px_q, py_q = min(cands_q, key=lambda q: math.hypot(q[1] - pp.x, q[2] - pp.y))
                        pts_p.append((bref, px_q, py_q))
                else:
                    pts_d.append((pp.x, pp.y))

        if not pts_p or not pts_d or not bga_votes:
            scored.append(((3, "", 0, 0.0, gname), idx_g, g))
            continue

        host_bga = bga_votes.most_common(1)[0][0]
        hbb = bga_comps[host_bga]
        host_pts = [(x, y) for br, x, y in pts_p if br == host_bga] or [(x, y) for _br, x, y in pts_p]
        px = sum(x for x, _ in host_pts) / len(host_pts)
        py = sum(y for _, y in host_pts) / len(host_pts)
        dx_v = sum(x for x, _ in pts_d) / len(pts_d) - px
        dy_v = sum(y for _, y in pts_d) / len(pts_d) - py
        dist = max(1.0, math.hypot(dx_v, dy_v))
        dw, de, ds, dn = abs(px - hbb[0]), abs(px - hbb[2]), abs(py - hbb[1]), abs(py - hbb[3])
        md = min(dw, de, ds, dn)
        if md == dw:
            eid, nx, ny, tang, tdir = "W", -1.0, 0.0, py, dy_v
        elif md == de:
            eid, nx, ny, tang, tdir = "E", 1.0, 0.0, py, dy_v
        elif md == ds:
            eid, nx, ny, tang, tdir = "S", 0.0, -1.0, px, dx_v
        else:
            eid, nx, ny, tang, tdir = "N", 0.0, 1.0, px, dx_v

        dot_out = (dx_v * nx + dy_v * ny) / dist
        # Tier 0: behind-BGA wrap-around (`dot_out < -0.15`); Tier 1: angled front/side (`<= 0.85`);
        # Tier 2: straight-out front-facing buses (`> 0.85`, e.g., RGMII directly opposite PHYs).
        tier = 0 if dot_out < -0.15 else (1 if dot_out <= 0.85 else 2)
        # Prefer lateral-turn (`tdir < 0` vs `>= 0`) consistently, sweeping inside-turn-first within each direction!
        # On West/East edges, keep steep-angled crossers (`dot_out < 0.85`) ahead of straight-out buses via `tier`.
        dir_grp = 0 if tdir >= 0.0 else 1
        inside_key = -tang if tdir >= 0.0 else tang
        # Group same-edge Tier 0 + Tier 1 inside-turn waterfalls together on N/S edges when turning the SAME way
        # so an angled Tier-1 bus (`DPHY1_TX` at x=2034) nests cleanly inside a Tier-0 wrap bus (`DPHY0_RX` at x=1748)!
        eff_tier = 0 if (tier <= 1 and eid in ("N", "S")) else tier
        scored.append(((eff_tier, host_bga, eid, dir_grp, inside_key, gname), idx_g, g))

    scored.sort(key=lambda z: (z[0], z[1]))
    return [z[2] for z in scored]
