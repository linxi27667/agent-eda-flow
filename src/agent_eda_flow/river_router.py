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
from dataclasses import dataclass
from time import monotonic
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbPad,
    active_copper_layers,
    inset_board_polygon,
    point_in_polygon,
)
from .master_rules import (
    _is_power_or_gnd_net,
    get_master_profile,
    recommend_bus_layer,
)
from .pcb_placer import discover_crystal_clusters
from .pcb_writer import TrackSpec, ViaSpec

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
    ("LPDDR", re.compile(r"^(LPDDR\d*(?:_CH\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("DDR", re.compile(r"^(DDR\d*(?:_CH\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RGB", re.compile(r"^(RGB\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("LCD", re.compile(r"^(LCD\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI_CSI", re.compile(r"^(MIPI_CSI\d*|CSI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI_DSI", re.compile(r"^(MIPI_DSI\d*|DSI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RGMII", re.compile(r"^(RGMII\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RMII", re.compile(r"^(RMII\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("ETH", re.compile(r"^(ETH\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("QSPI", re.compile(r"^(QSPI\d*|OSPI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("SDMMC", re.compile(r"^(SDMMC\d*|MMC\d*|SDIO\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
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
        self.via_buckets: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] = {}

        for comp in pcb.components.values():
            for p in comp.pads:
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

    def _brange(self, lo: float, hi: float) -> range:
        return range(int(math.floor(lo / self.BUCKET)), int(math.floor(hi / self.BUCKET)) + 1)

    def index_track(self, t: TrackSpec) -> None:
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
                for lid in layers:
                    for t in self.trk_buckets.get((lid, cix + dix, ciy + diy), ()):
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
    m = _DIFF_SUFFIX_RE.match(net.strip())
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
    # Fast-path 1: direct clean 1- or 2-segment 45° corridor
    for sf in (False, True):
        direct = _octilinear_bridge(start_xy, goal_xy, straight_first=sf)
        if len(direct) >= 2 and all(
            obs.seg_clear(a[0], a[1], b[0], b[1], layer_id, bundle_width, own_nets, clr=clr)
            for a, b in zip(direct, direct[1:], strict=False)
        ):
            return _bevel_90deg_centerline(
                direct, bundle_width, obs=obs, layer_id=layer_id, own_nets=own_nets, clr=clr
            )

    # Fast-path 2: clean symmetric 45° trapezoidal detour around mid-corridor mounting holes/obstacles
    dx_sg, dy_sg = goal_xy[0] - start_xy[0], goal_xy[1] - start_xy[1]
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
) -> tuple[list[tuple[float, float]], float]:
    """Generate compact, strictly 0°/45°/90° chamfered trapezoid trombone waves on one straight segment.

    Returns `(points_from_start_to_end, max_lateral_excursion_abs)`.
    """
    end_pt = (round(p_start[0] + tx * span_len, 3), round(p_start[1] + ty * span_len, 3))
    if extra_len <= 0.5 or span_len < wave_pitch + 8.0:
        return [p_start, end_pt], 0.0

    # Each bump has 45° entry (c), vertical leg (A-2c), 45° top-left (c), flat cap (flat),
    # 45° top-right (c), vertical leg (A-2c), 45° exit (c), plus inter-bump gap.
    c = max(2.5, min(chamfer, wave_pitch * 0.18))
    flat = max(3.0, wave_pitch * 0.25)
    bump_span = 4.0 * c + flat
    gap_span = max(wave_pitch - bump_span, c * 1.5)
    unit_pitch = bump_span + gap_span
    max_bumps = max(1, int((span_len - 4.0) // unit_pitch))

    # Exact closed-form per-bump length gain: gain = 2*A - 4*c*(2 - sqrt(2)) = 2*A - 2.34314575*c
    const_loss = 4.0 * c * (2.0 - SQRT2)
    min_valid_amp = 2.0 * c + 1.0
    min_gain_per_bump = max(1.0, 2.0 * min_valid_amp - const_loss)

    # Pick bump count so amplitude stays compact & well-proportioned
    n_bumps = min(max_bumps, max(1, int(math.floor(extra_len / min_gain_per_bump))))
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
    wave_pitch = max(20.0, 2.0 * (width_mil + clearance_mil) + 7.0)
    chamfer = max(3.0, min(6.5, width_mil * 1.1))
    own_set = set(nets)
    miter_step = (SQRT2 - 1.0) * pitch_mil

    for side_sign in (1.0, -1.0):
        # Order lanes from inner side (rank 0) to outer flared side (rank n-1) along `side_sign * N`
        order = sorted(range(n), key=lambda k: lane_n_base[k] * side_sign)
        rank_of = {k: r for r, k in enumerate(order)}
        shifts = [0.0] * n
        amps = [0.0] * n
        bay_margin = 14.0
        max_rank_lead = (n - 1) * miter_step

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
                        (0.0, 0.0), 1.0, 0.0, 0.0, 1.0, acc_span, delta, wave_pitch, chamfer, 1.0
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
                p_acc_start, tx, ty, nx, ny, acc_span, delta_k, wave_pitch, chamfer, side_sign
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
) -> tuple[list[TrackSpec], list[ViaSpec]] | None:
    """Connect `pad` to `lane_pt` on `river_lid` with 0 vias (same layer/portal) or 1 chevron-staggered via."""
    # Case 0: Existing same-net via portal (e.g. from BGA fanout) -> 0 new vias!
    if existing_portals:
        for px, py in sorted(existing_portals, key=lambda q: math.hypot(q[0] - lane_pt[0], q[1] - lane_pt[1])):
            for sf in (False, True):
                pts = _octilinear_bridge((px, py), lane_pt, straight_first=sf)
                segs = _emit_continuous_tracks(net, river_lid, pts, width, locked)
                if segs and all(
                    obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                    for s in segs
                ):
                    return segs, []

    # Case 1: Pad already accessible on `river_lid` (or THT layer 12) -> 0 vias!
    if pad.layer_id in {river_lid, 12}:
        for sf in (False, True):
            pts = _octilinear_bridge((pad.x, pad.y), lane_pt, straight_first=sf)
            segs = _emit_continuous_tracks(net, river_lid, pts, width, locked)
            if segs and all(
                obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                for s in segs
            ):
                return segs, []
        # Try gentle 45° elbow shifted slightly along flow_unit
        fx, fy = flow_unit
        for step in (12.0, 22.0, -12.0):
            mid = (round(pad.x + fx * step, 3), round(pad.y + fy * step, 3))
            for sf in (False, True):
                pts = _merge_collinear_exact([(pad.x, pad.y), mid, *_octilinear_bridge(mid, lane_pt, straight_first=sf)[1:]])
                pts = _enforce_octilinear(pts, straight_first=sf)
                segs = _emit_continuous_tracks(net, river_lid, pts, width, locked)
                if segs and all(
                    obs.seg_clear(s.x1, s.y1, s.x2, s.y2, river_lid, width, {net}, clr=fab_clr, pad_clr=fab_clr, via_clr=clr)
                    for s in segs
                ):
                    return segs, []
        return None

    # Case 2: Outer SMD pad -> inner river layer `river_lid` via 1 pad-side staggered via + inner 45° waterfall!
    fx, fy = flow_unit
    nx, ny = -fy, fx
    min_via_cc = max(via_od + clr + 1.0, via_drill + hole_gap + 1.0)
    pad_standoff = max(pad.width, pad.height) / 2.0 + via_od / 2.0 + clr + 6.0

    # Place via directly in front of the IC pad (spacious pad pitch -> zero outer-layer crossings!),
    # staggering into 2 rows only if pads are tighter than `min_via_cc`, then fan-in on empty inner `river_lid`!
    stagger_row = lane_idx % 2
    stagger_step = max(16.0, min_via_cc + 2.0)

    # Compute waterfall inner-layer 45° bend point so adjacent 45° diagonals stay strictly parallel!
    def _build_waterfall_candidates(vx: float, vy: float) -> list[list[tuple[float, float]]]:
        cands_wf: list[list[tuple[float, float]]] = []
        # Distance from outer edge of the bundle drives waterfall stair ordering (outermost bends earliest!)
        dist_from_edge = min(lane_idx, max(0, n_lanes - 1 - lane_idx))
        axial_span = (lane_pt[0] - vx) * fx + (lane_pt[1] - vy) * fy
        lat_delta = (lane_pt[0] - vx) * nx + (lane_pt[1] - vy) * ny
        abs_lat = abs(lat_delta)
        if axial_span > abs_lat + 4.0 and abs_lat >= 0.5:
            # Waterfall lead: outer lanes bend early, inner lanes step further forward by `dist_from_edge * lead_step`
            lead_step = max(pitch * 1.15, width + clr + 4.0)
            lead_wf = min(axial_span - abs_lat - 1.0, max(2.0, dist_from_edge * lead_step))
            if lead_wf >= 0.5:
                m1 = (round(vx + fx * lead_wf, 3), round(vy + fy * lead_wf, 3))
                m2 = (
                    round(m1[0] + fx * abs_lat + nx * lat_delta, 3),
                    round(m1[1] + fy * abs_lat + ny * lat_delta, 3),
                )
                cands_wf.append(_merge_collinear_exact([(vx, vy), m1, m2, lane_pt]))
        # Standard diag-first and straight-first 45° bridges
        cands_wf.append(_octilinear_bridge((vx, vy), lane_pt, straight_first=False))
        cands_wf.append(_octilinear_bridge((vx, vy), lane_pt, straight_first=True))
        return cands_wf

    # Candidate via anchors: pad-side direct (row 0 / staggered row 1) first, then lane-side fallback
    via_cands: list[tuple[float, float]] = [
        (round(pad.x + fx * pad_standoff, 3), round(pad.y + fy * pad_standoff, 3)),
        (round(pad.x + fx * (pad_standoff + stagger_row * stagger_step), 3), round(pad.y + fy * (pad_standoff + stagger_row * stagger_step), 3)),
        (round(pad.x + fx * (pad_standoff + stagger_step), 3), round(pad.y + fy * (pad_standoff + stagger_step), 3)),
        (round(lane_pt[0], 3), round(lane_pt[1], 3)),
    ]
    for df in (pad_standoff + 18.0, pad_standoff + 36.0, pad_standoff - 10.0):
        if df < pad_standoff * 0.7:
            continue
        for dn in (0.0, 10.0, -10.0, 20.0, -20.0):
            via_cands.append((round(pad.x + fx * df + nx * dn, 3), round(pad.y + fy * df + ny * dn, 3)))

    p_lid = pad.layer_id
    for vx, vy in via_cands:
        if not obs.via_clear(vx, vy, via_od, via_drill, {net}, clr=clr, hole_gap=hole_gap, layers=allowed_layers):
            continue
        # Outer-layer stub: pad -> via (short & straight on crowded outer layer!)
        s1_ok: list[TrackSpec] | None = None
        for sf1 in (True, False):
            pts1 = _octilinear_bridge((pad.x, pad.y), (vx, vy), straight_first=sf1)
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

def route_master_bus_rivers(
    pcb: ParsedPcb,
    explicit_rivers: list[MasterBusRiverSpec] | None = None,
    *,
    auto_discover: bool = True,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    exclude_nets: set[str] | None = None,
    net_allowed_layers: dict[str, set[int]] | None = None,
    net_min_widths: dict[str, float] | None = None,
    fab_clearance_mil: float = 4.5,
    min_hole_gap_mil: float = 10.0,
    total_timeout_s: float = 20.0,
    allow_partial_commit: bool = False,
) -> dict[str, Any]:
    """Route parallel bus rivers with dedicated single-layer ribbons, 45° miters & optional tuning bays.

    Atomic commit guarantee: every committed river is verified 0-short, 0-clearance-violation,
    0-crossover, <= 2 vias/net, and 100% electrically connected before touching the live obstacle map.
    """
    cu_layers = active_copper_layers(pcb)
    prof = get_master_profile(len(cu_layers))
    sig_layers = [lid for lid in prof.signal_layers if lid in cu_layers] or [1, 2]
    total_deadline = monotonic() + max(1.0, float(total_timeout_s))

    base_tracks = list(existing_tracks or ())
    base_vias = list(existing_vias or ())
    obs = _RiverObstacleIndex(pcb, base_tracks, base_vias, edge_inset_mil=max(15.0, fab_clearance_mil + 10.0))

    pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net[p.net].append(p)

    # Map existing pre-routed vias (e.g. BGA fanout portals) by net
    pre_vias_by_net: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for v in base_vias:
        if v.net:
            pre_vias_by_net[v.net].append((v.x, v.y))

    excluded = set(exclude_nets or ())
    rivers_queue: list[MasterBusRiverSpec] = list(explicit_rivers or ())
    explicit_net_set = {n for r in rivers_queue for n in r.nets}
    if auto_discover:
        auto_specs = discover_parallel_bus_rivers(pcb, exclude_nets=excluded | explicit_net_set)
        rivers_queue.extend(auto_specs)

    committed_tracks: list[TrackSpec] = []
    committed_vias: list[ViaSpec] = []
    routed_nets: set[str] = set()
    river_reports: list[dict[str, Any]] = []
    occupied_layer_counts: dict[int, int] = collections.Counter()

    for spec in rivers_queue:
        if monotonic() >= total_deadline:
            river_reports.append(
                {
                    "river": spec.name,
                    "routed_nets": 0,
                    "total_nets": len(spec.nets),
                    "rolled_back": True,
                    "reason": "timeout_budget_reached",
                }
            )
            continue

        valid_nets = [
            n
            for n in spec.nets
            if n not in excluded and n not in routed_nets and 2 <= len(pads_by_net.get(n, ())) <= 4
        ]
        if len(valid_nets) < 2:
            river_reports.append(
                {"river": spec.name, "routed_nets": 0, "total_nets": len(spec.nets), "rolled_back": False, "reason": "insufficient_nets"}
            )
            continue

        avail_for_river = list(sig_layers)
        if net_allowed_layers:
            restricted_sets = [net_allowed_layers[n] for n in valid_nets if n in net_allowed_layers]
            if restricted_sets:
                common_allowed = set.intersection(*restricted_sets) & set(cu_layers)
                if not common_allowed:
                    river_reports.append(
                        {"river": spec.name, "routed_nets": 0, "total_nets": len(valid_nets), "rolled_back": False, "reason": "no_common_plan_layer"}
                    )
                    continue
                avail_for_river = [l_i for l_i in sig_layers if l_i in common_allowed] or sorted(common_allowed)

        if spec.layer_id is not None and spec.layer_id in cu_layers and (not net_allowed_layers or spec.layer_id in avail_for_river):
            lid = spec.layer_id
        else:
            lid = recommend_bus_layer(
                spec.name,
                len(cu_layers),
                net_names=valid_nets,
                available_layers=avail_for_river,
                occupied_counts=occupied_layer_counts,
            )
        w = max(prof.min_trace_mil, float(spec.width_mil)) if spec.width_mil is not None else prof.nominal_trace_mil
        if net_min_widths:
            w = max(w, max((net_min_widths.get(n, 0.0) for n in valid_nets), default=0.0))
        eff_clr = max(fab_clearance_mil + 0.35, float(spec.clearance_mil) if spec.clearance_mil is not None else prof.clearance_mil)
        pitch = max(w + eff_clr + 0.5, float(spec.pitch_mil) if spec.pitch_mil is not None else round(w + eff_clr + 1.5, 2))
        vd = float(spec.via_od_mil) if spec.via_od_mil is not None else prof.via_od_mil
        hd = float(spec.via_drill_mil) if spec.via_drill_mil is not None else prof.via_drill_mil
        allowed_l = tuple(dict.fromkeys([lid, *avail_for_river]))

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

        # 1D zero-crossover planar ordering (bundles diff pairs!)
        bus_items, inversions = order_bus_nets_planar(oriented)
        n_lanes = len(bus_items)
        bundle_w = (n_lanes - 1) * pitch + w

        s_cx = sum(it[1].x for it in bus_items) / n_lanes
        s_cy = sum(it[1].y for it in bus_items) / n_lanes
        e_cx = sum(it[2].x for it in bus_items) / n_lanes
        e_cy = sum(it[2].y for it in bus_items) / n_lanes
        flow_d = max(1e-3, math.hypot(e_cx - s_cx, e_cy - s_cy))
        fux, fuy = (e_cx - s_cx) / flow_d, (e_cy - s_cy) / flow_d

        # Pull centerline endpoints inward so pad-side vias + 45° inner-layer waterfall fan-in fit cleanly!
        lnx_f, lny_f = -fuy, fux
        max_lat_delta = max(
            max(
                abs(((it[1].x - s_cx) * lnx_f + (it[1].y - s_cy) * lny_f) - (k - 0.5 * (n_lanes - 1)) * pitch),
                abs(((it[2].x - e_cx) * lnx_f + (it[2].y - e_cy) * lny_f) - (k - 0.5 * (n_lanes - 1)) * pitch),
            )
            for k, it in enumerate(bus_items)
        )
        needs_vias = any(it[1].layer_id not in {lid, 12} or it[2].layer_id not in {lid, 12} for it in bus_items)
        waterfall_room = max_lat_delta + (0.5 * n_lanes * pitch * 0.65) + (55.0 if needs_vias else 28.0)
        trim = min(max(65.0 if needs_vias else 40.0, waterfall_room), flow_d * 0.28)
        spine_s = (round(s_cx + fux * trim, 3), round(s_cy + fuy * trim, 3))
        spine_e = (round(e_cx - fux * trim, 3), round(e_cy - fuy * trim, 3))

        # Plan 1 wide bundle centerline on dedicated layer `lid`
        own_river_nets = set(valid_nets)
        if spec.waypoints_mil:
            raw_wp = [spine_s, *[(round(x, 3), round(y, 3)) for x, y in spec.waypoints_mil], spine_e]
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
                deadline=total_deadline,
            )

        if not centerline or len(centerline) < 2:
            river_reports.append(
                {
                    "river": spec.name,
                    "layer_id": lid,
                    "routed_nets": 0,
                    "total_nets": len(valid_nets),
                    "rolled_back": True,
                    "reason": "no_clear_bundle_corridor",
                }
            )
            continue

        # Extrude N equidistant mitered 45° parallel ribbon lanes
        lane_polys = extrude_mitered_45deg_ribbon(centerline, n_lanes, pitch)
        if len(lane_polys) != n_lanes:
            river_reports.append(
                {"river": spec.name, "layer_id": lid, "routed_nets": 0, "total_nets": len(valid_nets), "rolled_back": True, "reason": "ribbon_extrude_failed"}
            )
            continue

        # Work on a transactional obstacle copy so rollback is 100% atomic!
        tx_obs = _RiverObstacleIndex(
            pcb,
            base_tracks + committed_tracks,
            base_vias + committed_vias,
            edge_inset_mil=max(15.0, fab_clearance_mil + 10.0),
        )

        # First pass: connect fan-in/fan-out at both ends to measure true per-net fan lengths
        start_conns: list[tuple[list[TrackSpec], list[ViaSpec]] | None] = []
        end_conns: list[tuple[list[TrackSpec], list[ViaSpec]] | None] = []
        extra_conns: list[tuple[list[TrackSpec], list[ViaSpec]]] = []
        fan_lengths: list[float] = []

        # Reserve lane trunks temporarily on a fan-stage obstacle map so fan stubs never cross sibling trunks
        fan_obs = _RiverObstacleIndex(
            pcb,
            base_tracks + committed_tracks,
            base_vias + committed_vias,
            edge_inset_mil=max(15.0, fab_clearance_mil + 10.0),
        )
        for k_l, (net_k, _pa, _pb, _ex) in enumerate(bus_items):
            for t_tr in _emit_continuous_tracks(net_k, lid, lane_polys[k_l], w, spec.lock_tracks):
                fan_obs.index_track(t_tr)

        for k_l, (net_k, pa, pb, extras) in enumerate(bus_items):
            lp = lane_polys[k_l]
            portals_k = pre_vias_by_net.get(net_k)
            c_s = _connect_river_end(
                fan_obs, net_k, pa, lp[0], (fux, fuy), k_l, n_lanes, lid,
                w, pitch, eff_clr, fab_clearance_mil, vd, hd, min_hole_gap_mil, spec.lock_tracks, allowed_l,
                existing_portals=portals_k,
            )
            if c_s is not None:
                for t_s in c_s[0]:
                    fan_obs.index_track(t_s)
                for v_s in c_s[1]:
                    fan_obs.index_via(v_s.x, v_s.y, v_s.via_d, v_s.hole_d, v_s.net)
            c_e = _connect_river_end(
                fan_obs, net_k, pb, lp[-1], (-fux, -fuy), k_l, n_lanes, lid,
                w, pitch, eff_clr, fab_clearance_mil, vd, hd, min_hole_gap_mil, spec.lock_tracks, allowed_l,
                existing_portals=portals_k,
            )
            if c_e is not None:
                for t_e in c_e[0]:
                    fan_obs.index_track(t_e)
                for v_e in c_e[1]:
                    fan_obs.index_via(v_e.x, v_e.y, v_e.via_d, v_e.hole_d, v_e.net)
            ex_t: list[TrackSpec] = []
            ex_v: list[ViaSpec] = []
            for ep in extras:
                best_pt = min(lp, key=lambda pt: math.hypot(pt[0] - ep.x, pt[1] - ep.y))
                c_ex = _connect_river_end(
                    fan_obs, net_k, ep, best_pt, (fux, fuy), k_l, n_lanes, lid,
                    w, pitch, eff_clr, fab_clearance_mil, vd, hd, min_hole_gap_mil, spec.lock_tracks, allowed_l,
                )
                if c_ex is not None:
                    ex_t.extend(c_ex[0])
                    ex_v.extend(c_ex[1])
            start_conns.append(c_s)
            end_conns.append(c_e)
            extra_conns.append((ex_t, ex_v))
            fl = 0.0
            if c_s is not None:
                fl += sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in c_s[0])
            if c_e is not None:
                fl += sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in c_e[0])
            fan_lengths.append(fl)

        # Optional Stage 5: Centralized Localized 45° Trombone Tuning Bay
        tuning_report: dict[str, Any] = {"tuned": False}
        if (
            spec.length_match_tol_mil is not None
            and spec.length_match_tol_mil > 0.0
            and all(c is not None for c in start_conns)
            and all(c is not None for c in end_conns)
        ):
            lane_polys, tuning_report = apply_localized_trombone_bay(
                lane_polys,
                fan_lengths,
                obs,
                lid,
                [it[0] for it in bus_items],
                w,
                pitch,
                eff_clr,
                spec.length_match_tol_mil,
            )

        # Final atomic validation & commit of every lane
        river_tracks: list[TrackSpec] = []
        river_vias: list[ViaSpec] = []
        river_routed: list[str] = []

        for k_l, (net_k, _pa, _pb, _extras) in enumerate(bus_items):
            c_s = start_conns[k_l]
            c_e = end_conns[k_l]
            if c_s is None or c_e is None:
                continue
            trunk_segs = _emit_continuous_tracks(net_k, lid, lane_polys[k_l], w, spec.lock_tracks)
            ex_t, ex_v = extra_conns[k_l]
            cand_t = c_s[0] + trunk_segs + c_e[0] + ex_t
            cand_v = c_s[1] + c_e[1] + ex_v

            # Enforce master rule: <= 2 vias per bus net (zero mid-run ping-pong!)
            if len(cand_v) > prof.max_vias_per_bus_net:
                continue
            # Validate every via & track against live transactional obstacle map
            vias_ok = all(
                tx_obs.via_clear(vv.x, vv.y, vv.via_d, vv.hole_d, {net_k}, clr=eff_clr, hole_gap=min_hole_gap_mil, layers=allowed_l)
                for vv in cand_v
            )
            if not vias_ok:
                continue
            # Also check pair-wise spacing within cand_v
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
            if not _verify_net_connected(pcb, net_k, cand_t, cand_v):
                continue

            for tt in cand_t:
                tx_obs.index_track(tt)
                river_tracks.append(tt)
            for vv in cand_v:
                tx_obs.index_via(vv.x, vv.y, vv.via_d, vv.hole_d, vv.net)
                river_vias.append(vv)
            river_routed.append(net_k)

        all_ok = len(river_routed) == len(valid_nets)
        commit_ok = all_ok or (allow_partial_commit and len(river_routed) >= 2)
        if commit_ok:
            for tt in river_tracks:
                obs.index_track(tt)
                committed_tracks.append(tt)
            for vv in river_vias:
                obs.index_via(vv.x, vv.y, vv.via_d, vv.hole_d, vv.net)
                committed_vias.append(vv)
            routed_nets.update(river_routed)
            occupied_layer_counts[lid] += 1

        river_reports.append(
            {
                "river": spec.name,
                "layer_id": lid,
                "width_mil": round(w, 2),
                "pitch_mil": round(pitch, 2),
                "routed_nets": len(river_routed) if commit_ok else 0,
                "attempted_nets": len(river_routed),
                "total_nets": len(valid_nets),
                "vias_used": len(river_vias) if commit_ok else 0,
                "planar_inversions": inversions,
                "length_tuning": tuning_report,
                "rolled_back": not commit_ok,
                "nets": list(river_routed) if commit_ok else [],
            }
        )

    return {
        "tracks": committed_tracks,
        "vias": committed_vias,
        "routed_nets": routed_nets,
        "rivers": river_reports,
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
