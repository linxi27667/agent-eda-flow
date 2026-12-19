"""High-Speed Commercial-Grade SI Routing Engine (`v3.20`).

Provides deterministic physical SI primitives designed to empower AI Agents rather than restrict them:
  1. `route_coupled_diff_pairs`: True edge-coupled differential-pair pre-router using an octilinear
     centerline A* solver, exact analytical mitered twin-offset polylines (constant `gap_mil`),
     symmetric paired vias (`via_count_P == via_count_N`), and automatic `135°` intra-pair skew matching.
     Outputs `locked=True` tracks & vias so Freerouting protects them with `3W` guard halos.
  2. `route_priority_short_nets`: Direct multi-layer `45°` pre-router for latency/detour-sensitive
     clocks (`SAI1_MCLK`, `SDCLK`, `QSPI_CLK`, etc.) declaring `max_length_mil`.
  3. `tune_length_groups`: Multi-net high-speed bus length matching (`FMC SDRAM`, `DDR`, `QUADSPI`,
     `SDMMC`, `RMII`) using collision-free multi-wave `135°` octilinear meanders.
  4. `plan_hs_companion_return_vias`: Places stackup-matched `GND` companion return vias within
     `<= 55 mil` of every high-speed signal layer-transition via (`hs_vias_missing_return -> 0`).
  5. `audit_pcb_timing_and_diff_pairs`: Zero-guesswork quantitative SI & timing X-ray (`--view timing`).
"""

from __future__ import annotations

import collections
import heapq
import math
import re
from dataclasses import dataclass
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbPad,
    active_copper_layers,
    inset_board_polygon,
    point_in_polygon,
)
from .pcb_audit import DIFF_SUFFIX_PAIRS
from .pcb_writer import TrackSpec, ViaSpec
from .signoff_engine import HIGH_SPEED_NET_RE


def _seg_to_point_dist(x1: float, y1: float, x2: float, y2: float, px: float, py: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _seg_to_seg_dist(
    ax1: float, ay1: float, ax2: float, ay2: float,
    bx1: float, by1: float, bx2: float, by2: float,
) -> float:
    # Check proper intersection first
    def _orient(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    o1 = _orient(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient(bx1, by1, bx2, by2, ax2, ay2)
    if (o1 * o2 < 0.0) and (o3 * o4 < 0.0):
        return 0.0
    return min(
        _seg_to_point_dist(ax1, ay1, ax2, ay2, bx1, by1),
        _seg_to_point_dist(ax1, ay1, ax2, ay2, bx2, by2),
        _seg_to_point_dist(bx1, by1, bx2, by2, ax1, ay1),
        _seg_to_point_dist(bx1, by1, bx2, by2, ax2, ay2),
    )


def _seg_to_rect_dist(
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
    return min(_seg_to_seg_dist(x1, y1, x2, y2, ex1, ey1, ex2, ey2) for ex1, ey1, ex2, ey2 in edges)

MIL_TO_MM = 0.0254
DIRS_8: tuple[tuple[int, int, float], ...] = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, 1.41421356),
    (1, -1, 1.41421356),
    (-1, 1, 1.41421356),
    (-1, -1, 1.41421356),
)


@dataclass(frozen=True)
class DiffPairSpec:
    pos_net: str
    neg_net: str
    width_mil: float
    gap_mil: float
    layers: tuple[int, ...] = (1, 16, 2)
    max_skew_mil: float = 12.0
    clearance_mil: float = 15.0
    via_od_mil: float | None = None
    via_drill_mil: float | None = None


@dataclass(frozen=True)
class LengthGroupSpec:
    name: str
    nets: tuple[str, ...]
    max_skew_mil: float = 150.0
    max_length_mil: float | None = None
    ref_net: str | None = None


def _point_to_rect_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx = max(0.0, x1 - px, px - x2)
    dy = max(0.0, y1 - py, py - y2)
    return math.hypot(dx, dy)


def _merge_collinear(pts: list[tuple[float, float]], eps: float = 0.08) -> list[tuple[float, float]]:
    if len(pts) <= 2:
        return pts
    out = [pts[0]]
    for pt in pts[1:]:
        if math.hypot(pt[0] - out[-1][0], pt[1] - out[-1][1]) < eps:
            continue
        while len(out) >= 2:
            ax, ay = out[-2]
            bx, by = out[-1]
            cx, cy = pt
            v1x, v1y = bx - ax, by - ay
            v2x, v2y = cx - bx, cy - by
            l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if l1 < eps or l2 < eps:
                out.pop()
                continue
            cross = abs(v1x * v2y - v1y * v2x) / (l1 * l2)
            dot = (v1x * v2x + v1y * v2y) / (l1 * l2)
            if cross < 1e-3 and dot > 0.0:
                out.pop()
            else:
                break
        out.append(pt)
    return out


def _octilinear_bridge(
    a: tuple[float, float],
    b: tuple[float, float],
    *,
    straight_first: bool = False,
) -> list[tuple[float, float]]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    adx, ady = abs(dx), abs(dy)
    if adx < 0.05 or ady < 0.05 or abs(adx - ady) < 0.05:
        return [a, b]
    diag = min(adx, ady)
    if straight_first:
        if adx >= ady:
            mx = round(b[0] - math.copysign(diag, dx), 3)
            my = round(a[1], 3)
        else:
            mx = round(a[0], 3)
            my = round(b[1] - math.copysign(diag, dy), 3)
    else:
        mx = round(a[0] + math.copysign(diag, dx), 3)
        my = round(a[1] + math.copysign(diag, dy), 3)
    return _merge_collinear([a, (mx, my), b])


def _pad_outward_axis(pad: PcbPad, host_xy: tuple[float, float], toward: tuple[float, float] | None = None) -> tuple[float, float, float]:
    """Return `(ux, uy, half_extent)` pointing strictly perpendicular out of an elongated SMD IC pad."""
    dx_c, dy_c = pad.x - host_xy[0], pad.y - host_xy[1]
    if pad.width > pad.height * 1.25:
        ux = (1.0 if dx_c >= 0 else -1.0) if abs(dx_c) >= 3.0 else (1.0 if (toward and toward[0] >= pad.x) else -1.0)
        return (ux, 0.0, pad.width * 0.5)
    if pad.height > pad.width * 1.25:
        uy = (1.0 if dy_c >= 0 else -1.0) if abs(dy_c) >= 3.0 else (1.0 if (toward and toward[1] >= pad.y) else -1.0)
        return (0.0, uy, pad.height * 0.5)
    if toward is not None:
        L = max(1e-3, math.hypot(toward[0] - pad.x, toward[1] - pad.y))
        return ((toward[0] - pad.x) / L, (toward[1] - pad.y) / L, max(pad.width, pad.height) * 0.5)
    return (0.0, 0.0, max(pad.width, pad.height) * 0.5)


def _pad_tip_point(pad: PcbPad, host_xy: tuple[float, float], clearance_beyond: float = 6.5, toward: tuple[float, float] | None = None) -> tuple[float, float]:
    """Return point straight past an elongated SMD pad tip so 45-deg bends never clip adjacent IC pins."""
    if pad.layer_id == 12 or (abs(pad.width - pad.height) <= min(pad.width, pad.height) * 0.25):
        return (pad.x, pad.y)
    ux, uy, ext = _pad_outward_axis(pad, host_xy, toward)
    if abs(ux) < 1e-3 and abs(uy) < 1e-3:
        return (pad.x, pad.y)
    return (round(pad.x + ux * (ext + clearance_beyond), 2), round(pad.y + uy * (ext + clearance_beyond), 2))


def _remove_short_knees(pts: list[tuple[float, float]], min_len: float) -> list[tuple[float, float]]:
    """Eliminate sub-pitch stairstep knees before normal offsetting so inner miters never fold backward."""
    clean = _merge_collinear(pts)
    if len(clean) <= 2:
        return clean
    changed = True
    while changed and len(clean) > 2:
        changed = False
        for i in range(1, len(clean) - 1):
            d_prev = math.hypot(clean[i][0] - clean[i - 1][0], clean[i][1] - clean[i - 1][1])
            d_next = math.hypot(clean[i + 1][0] - clean[i][0], clean[i + 1][1] - clean[i][1])
            if d_prev < min_len and d_next < min_len:
                clean.pop(i)
                changed = True
                break
            if i + 2 < len(clean):
                d_mid = math.hypot(clean[i + 1][0] - clean[i][0], clean[i + 1][1] - clean[i][1])
                if d_mid < min_len:
                    # Check if removing this tiny jog avoids an acute/reversing fold
                    v1x, v1y = clean[i][0] - clean[i - 1][0], clean[i][1] - clean[i - 1][1]
                    v2x, v2y = clean[i + 2][0] - clean[i + 1][0], clean[i + 2][1] - clean[i + 1][1]
                    if v1x * v2x + v1y * v2y < 0.0:
                        clean.pop(i + 1)
                        clean.pop(i)
                        changed = True
                        break
    return _merge_collinear(clean)


def _offset_polyline(pts: list[tuple[float, float]], offset: float) -> list[tuple[float, float]]:
    """Compute an exact analytical mitered parallel polyline at signed normal `offset`."""
    clean = _remove_short_knees(pts, abs(offset) * 2.1)
    if len(clean) < 2:
        return list(clean)

    # Unit tangents & left normals per segment
    seg_info: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]] = []
    for a, b in zip(clean, clean[1:], strict=False):
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dy)
        if L < 1e-4:
            continue
        ux, uy = dx / L, dy / L
        nx, ny = -uy, ux
        seg_info.append(((a[0] + nx * offset, a[1] + ny * offset), (b[0] + nx * offset, b[1] + ny * offset), (ux, uy), (nx, ny)))

    if not seg_info:
        return list(clean)

    out: list[tuple[float, float]] = [(round(seg_info[0][0][0], 3), round(seg_info[0][0][1], 3))]
    for k in range(len(seg_info) - 1):
        p1, p2, (u1x, u1y), _ = seg_info[k]
        q1, _q2, (u2x, u2y), _ = seg_info[k + 1]
        denom = u1x * u2y - u1y * u2x
        if abs(denom) < 1e-4:
            out.append((round(p2[0], 3), round(p2[1], 3)))
            continue
        # Intersect line p1 + t*u1 with line q1 + s*u2
        t = ((q1[0] - p1[0]) * u2y - (q1[1] - p1[1]) * u2x) / denom
        ix = p1[0] + t * u1x
        iy = p1[1] + t * u1y
        # Clamp extreme acute miters safely
        vx, vy = clean[k + 1]
        if math.hypot(ix - vx, iy - vy) > abs(offset) * 3.0:
            out.append((round(p2[0], 3), round(p2[1], 3)))
            out.append((round(q1[0], 3), round(q1[1], 3)))
        else:
            out.append((round(ix, 3), round(iy, 3)))
    out.append((round(seg_info[-1][1][0], 3), round(seg_info[-1][1][1], 3)))
    return _merge_collinear(out)


def _polyline_length(pts: list[tuple[float, float]]) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:], strict=False))


class _ObstacleContext:
    """Fast spatial obstacle checker shared across diff-pair pre-routing, clock pre-routing & bus tuning."""

    def __init__(
        self,
        pcb: ParsedPcb,
        tracks: list[TrackSpec],
        vias: list[ViaSpec],
        *,
        edge_inset_mil: float = 18.0,
    ) -> None:
        self.pcb = pcb
        self.all_pads: list[PcbPad] = [p for c in pcb.components.values() for p in c.pads]
        self.tracks: list[TrackSpec] = list(tracks)
        self.vias: list[ViaSpec] = list(vias)
        self.fp_vias = list(pcb.footprint_vias)
        self.bx1, self.by1, self.bx2, self.by2 = pcb.board_bbox
        self.edge_inset = edge_inset_mil
        self.safe_poly = inset_board_polygon(pcb.board_outline, edge_inset_mil, bbox=pcb.board_bbox) if len(pcb.board_outline) >= 3 else []
        self.holes = list(pcb.cutouts) + list(pcb.footprint_holes)
        self.fp_outline_lines = list(getattr(pcb, "footprint_outline_lines", ()))
        self.BUCKET = 150.0
        self.pad_buckets: dict[tuple[int, int], list[PcbPad]] = {}
        self.trk_buckets: dict[tuple[int, int, int], list[TrackSpec]] = {}
        self.via_buckets: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] = {}
        self._build_index()

    def _brange(self, lo: float, hi: float) -> range:
        return range(int(math.floor(lo / self.BUCKET)), int(math.floor(hi / self.BUCKET)) + 1)

    def _build_index(self) -> None:
        for p in self.all_pads:
            m = 35.0
            for ix in self._brange(p.x - p.width / 2 - m, p.x + p.width / 2 + m):
                for iy in self._brange(p.y - p.height / 2 - m, p.y + p.height / 2 + m):
                    self.pad_buckets.setdefault((ix, iy), []).append(p)
        for t in self.tracks:
            self.index_track(t)
        for v in self.vias:
            self.index_via(v.x, v.y, v.via_d, v.hole_d, v.net)
        for fv in self.fp_vias:
            self.index_via(fv.x, fv.y, max(fv.via_d, fv.hole_d), fv.hole_d, fv.net)

    def index_track(self, t: TrackSpec) -> None:
        m = t.width / 2.0 + 30.0
        for ix in self._brange(min(t.x1, t.x2) - m, max(t.x1, t.x2) + m):
            for iy in self._brange(min(t.y1, t.y2) - m, max(t.y1, t.y2) + m):
                self.trk_buckets.setdefault((t.layer_id, ix, iy), []).append(t)

    def index_via(self, x: float, y: float, via_d: float, hole_d: float, net: str) -> None:
        ix, iy = int(math.floor(x / self.BUCKET)), int(math.floor(y / self.BUCKET))
        self.via_buckets.setdefault((ix, iy), []).append((x, y, via_d / 2.0, hole_d, net))

    def add_track(self, t: TrackSpec) -> None:
        self.tracks.append(t)
        self.index_track(t)

    def add_via(self, v: ViaSpec) -> None:
        self.vias.append(v)
        self.index_via(v.x, v.y, v.via_d, v.hole_d, v.net)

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
        clr: float = 5.0,
        pad_clr: float | None = None,
        via_clr: float | None = None,
        ignore_pads: set[int] | None = None,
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
            if reg.layer_id in {layer_id, 12} and any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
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
                    if pid in seen_p or (ignore_pads and pid in ignore_pads):
                        continue
                    seen_p.add(pid)
                    if p.net in own_nets or p.layer_id not in {layer_id, 12}:
                        continue
                    if _seg_to_rect_dist(
                        x1, y1, x2, y2,
                        p.x - p.width / 2.0, p.y - p.height / 2.0,
                        p.x + p.width / 2.0, p.y + p.height / 2.0,
                    ) < hw + p_clr:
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
        clr: float = 5.5,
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
            if reg.layer_id in {*layers, 12} and any(pt.upper() in {"TRACK", "VIA", "ALL"} for pt in reg.prohibit_types):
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
                    if onet in own_nets and d < max(via_od + 2.0, (via_drill + ohd) / 2.0 + hole_gap):
                        return False
                for p in self.pad_buckets.get((cix + dix, ciy + diy), ()):
                    if p.hole_d > 0 and math.hypot(vx - p.x, vy - p.y) < (via_drill + p.hole_d) / 2.0 + hole_gap:
                        return False
                    d_edge = _point_to_rect_dist(vx, vy, p.x - p.width / 2.0, p.y - p.height / 2.0, p.x + p.width / 2.0, p.y + p.height / 2.0) - vr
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


def _route_bundle_centerline_astar(
    obs: _ObstacleContext,
    start_xy: tuple[float, float],
    goal_xy: tuple[float, float],
    start_layer: int,
    goal_layer: int,
    *,
    allowed_layers: tuple[int, ...],
    bundle_width: float,
    own_nets: set[str],
    clr: float,
    via_od: float,
    via_drill: float,
    grid_mil: float = 12.0,
    via_penalty: float = 180.0,
    max_expansions: int = 10000,
    prefer_layer: int | None = None,
) -> list[tuple[int, float, float]] | None:
    """Multi-layer octilinear A* routing a coupled bundle (or single priority clock) from start to goal."""
    bx1, by1, bx2, by2 = obs.bx1, obs.by1, obs.bx2, obs.by2
    g = float(grid_mil)
    sx = int(round((start_xy[0] - bx1) / g))
    sy = int(round((start_xy[1] - by1) / g))
    gx = int(round((goal_xy[0] - bx1) / g))
    gy = int(round((goal_xy[1] - by1) / g))

    def to_world(ix: int, iy: int) -> tuple[float, float]:
        return (round(bx1 + ix * g, 2), round(by1 + iy * g, 2))

    max_ix = int((bx2 - bx1) / g)
    max_iy = int((by2 - by1) / g)
    l_list = tuple(lid for lid in allowed_layers if lid in {1, 2, 16, 17, 18}) or (1, 2)
    s_lid = start_layer if start_layer in l_list else l_list[0]
    g_lid = goal_layer if goal_layer in l_list else l_list[0]

    cell_cache: dict[tuple[int, int, int], bool] = {}
    mid_cache: dict[tuple[int, int, int], bool] = {}

    def cell_ok(lid: int, ix: int, iy: int) -> bool:
        if ix < 1 or iy < 1 or ix >= max_ix or iy >= max_iy:
            return False
        if (ix, iy) == (sx, sy) or (ix, iy) == (gx, gy):
            return True
        key = (lid, ix, iy)
        cached = cell_cache.get(key)
        if cached is not None:
            return cached
        wx, wy = to_world(ix, iy)
        ok = obs.seg_clear(wx, wy, wx + 0.1, wy, lid, bundle_width, own_nets, clr=clr, pad_clr=clr, via_clr=clr)
        cell_cache[key] = ok
        return ok

    def diag_mid_ok(lid: int, ix: int, iy: int, nx: int, ny: int) -> bool:
        key = (lid, ix + nx, iy + ny)
        cached = mid_cache.get(key)
        if cached is not None:
            return cached
        wx = round(bx1 + 0.5 * (ix + nx) * g, 2)
        wy = round(by1 + 0.5 * (iy + ny) * g, 2)
        ok = obs.seg_clear(wx, wy, wx + 0.1, wy, lid, bundle_width, own_nets, clr=clr, pad_clr=clr, via_clr=clr)
        mid_cache[key] = ok
        return ok

    start_state = (s_lid, sx, sy)
    pq: list[tuple[float, float, tuple[int, int, int]]] = [(math.hypot(gx - sx, gy - sy) * g, 0.0, start_state)]
    g_score: dict[tuple[int, int, int], float] = {start_state: 0.0}
    parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {start_state: None}

    exp = 0
    best_near: tuple[float, tuple[int, int, int]] | None = None
    while pq and exp < max_expansions:
        _f, cur_g, state = heapq.heappop(pq)
        if cur_g > g_score.get(state, math.inf) + 1e-6:
            continue
        exp += 1
        lid, ix, iy = state
        dist_g = math.hypot(gx - ix, gy - iy) * g
        if lid == g_lid and dist_g <= g * 1.5:
            best_near = (0.0, state)
            break
        if lid == g_lid and (best_near is None or dist_g < best_near[0]):
            best_near = (dist_g, state)

        # 8-direction planar moves (diagonal moves also verify cached midpoint so traces never clip pad corners!)
        for dx, dy, step_c in DIRS_8:
            nx, ny = ix + dx, iy + dy
            if not cell_ok(lid, nx, ny):
                continue
            if dx != 0 and dy != 0 and not diag_mid_ok(lid, ix, iy, nx, ny):
                continue
            nxt = (lid, nx, ny)
            # Small bend penalty encourages straight crisp runs; prefer_layer gently guides long trunks onto open inner stripline (L3)
            bend = 0.0
            prev = parent.get(state)
            if prev is not None and prev[0] == lid:
                pdx, pdy = ix - prev[1], iy - prev[2]
                if (pdx, pdy) != (dx, dy):
                    bend = 4.0
            layer_pen = 1.65 if (prefer_layer is not None and lid != prefer_layer) else 1.0
            ng = cur_g + step_c * g * layer_pen + bend
            if ng < g_score.get(nxt, math.inf):
                g_score[nxt] = ng
                parent[nxt] = state
                h = math.hypot(gx - nx, gy - ny) * g + (via_penalty if lid != g_lid else 0.0)
                heapq.heappush(pq, (ng + h * 1.15, ng, nxt))

        # Layer switch (only if pair-wide symmetric via cluster fits cleanly)
        if len(l_list) > 1 and dist_g > g * 2.5 and math.hypot(ix - sx, iy - sy) * g > g * 2.5:
            wx, wy = to_world(ix, iy)
            if obs.via_clear(wx, wy, via_od + bundle_width * 0.5, via_drill, own_nets, clr=clr, layers=l_list):
                for olid in l_list:
                    if olid == lid or not cell_ok(olid, ix, iy):
                        continue
                    nxt = (olid, ix, iy)
                    ng = cur_g + via_penalty
                    if ng < g_score.get(nxt, math.inf):
                        g_score[nxt] = ng
                        parent[nxt] = state
                        h = math.hypot(gx - ix, gy - iy) * g + (via_penalty if olid != g_lid else 0.0)
                        heapq.heappush(pq, (ng + h * 1.15, ng, nxt))

    if best_near is None or best_near[0] > g * 1.6:
        return None

    chain: list[tuple[int, float, float]] = []
    cur: tuple[int, int, int] | None = best_near[1]
    while cur is not None:
        wx, wy = to_world(cur[1], cur[2])
        chain.append((cur[0], wx, wy))
        cur = parent[cur]
    chain.reverse()
    # Keep trunk strictly octilinear (`0/45/90 deg`): only snap endpoints when chain has < 3 points;
    # otherwise the breakout/landing stubs connect exact pad tips cleanly to the pure octilinear trunk!
    if len(chain) <= 2:
        chain[0] = (chain[0][0], start_xy[0], start_xy[1])
        chain[-1] = (chain[-1][0], goal_xy[0], goal_xy[1])
    return chain


def _meander_segment_chain(
    seg: TrackSpec,
    delta_mil: float,
    obs: _ObstacleContext,
    own_net: str,
    *,
    clr: float = 5.0,
    max_amp: float = 48.0,
    min_amp: float = 7.0,
) -> tuple[list[TrackSpec], float]:
    """Insert one or more clean `135°` octilinear trapezoid waves along a straight H/V/45° segment."""
    dx, dy = seg.x2 - seg.x1, seg.y2 - seg.y1
    slen = math.hypot(dx, dy)
    if slen < 26.0 or delta_mil <= 2.0:
        return [seg], 0.0
    ux, uy = dx / slen, dy / slen
    nx, ny = -uy, ux

    # Try single or multi-wave accordion along this segment
    for n_waves in (1, 2, 3, 4):
        per_wave_delta = delta_mil / n_waves
        # A 45-deg trapezoid of height h adds 2 * h * (sqrt(2) - 1) = 0.828427 * h
        h_ideal = per_wave_delta / (2.0 * (math.sqrt(2.0) - 1.0))
        for h_cand in (
            min(max_amp, max(min_amp, h_ideal)),
            min(max_amp, max(min_amp, h_ideal * 0.7)),
            24.0,
            16.0,
            11.0,
            min_amp,
        ):
            if h_cand < min_amp:
                continue
            flat_top = max(6.0, seg.width + clr)
            wave_pitch = 2.0 * h_cand + flat_top + max(6.0, seg.width + clr)
            total_span = n_waves * wave_pitch - max(6.0, seg.width + clr)
            if total_span >= slen - 10.0:
                continue
            slack = slen - total_span - 10.0
            for frac in (0.5, 0.25, 0.75, 0.15, 0.85):
                lead = 5.0 + slack * frac
                for side in (1.0, -1.0):
                    pts: list[tuple[float, float]] = [(seg.x1, seg.y1)]
                    cur_s = lead
                    for _w in range(n_waves):
                        p1 = (seg.x1 + ux * cur_s, seg.y1 + uy * cur_s)
                        p2 = (p1[0] + ux * h_cand + nx * side * h_cand, p1[1] + uy * h_cand + ny * side * h_cand)
                        p3 = (p2[0] + ux * flat_top, p2[1] + uy * flat_top)
                        p4 = (p1[0] + ux * (2.0 * h_cand + flat_top), p1[1] + uy * (2.0 * h_cand + flat_top))
                        pts.extend([p1, p2, p3, p4])
                        cur_s += wave_pitch
                    pts.append((seg.x2, seg.y2))
                    pts = _merge_collinear(pts)
                    # Check exact legality of every meander leg against ALL foreign copper & board edges
                    ok = True
                    for a, b in zip(pts[1:-1], pts[2:-1], strict=False):
                        if not obs.seg_clear(a[0], a[1], b[0], b[1], seg.layer_id, seg.width, {own_net}, clr=clr, pad_clr=clr + 0.4, via_clr=clr + 0.4):
                            ok = False
                            break
                    if ok:
                        out_segs = [
                            TrackSpec(own_net, seg.layer_id, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), seg.width, seg.locked)
                            for a, b in zip(pts, pts[1:], strict=False)
                        ]
                        added = _polyline_length(pts) - slen
                        return out_segs, max(0.0, added)
    return [seg], 0.0


def _verify_net_connected(
    pcb: ParsedPcb,
    net: str,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
) -> bool:
    """Exact union-find electrical connectivity check confirming EVERY pad on `net` is unified."""
    pads = [p for c in pcb.components.values() for p in c.pads if p.net == net]
    if len(pads) <= 1:
        return True
    nt = [t for t in tracks if t.net == net]
    nv = [v for v in vias if v.net == net]
    if not nt:
        return False
    n_nodes = len(pads) + 2 * len(nt) + len(nv)
    par = list(range(n_nodes))

    def _f(a: int) -> int:
        while par[a] != a:
            par[a] = par[par[a]]
            a = par[a]
        return a

    def _u(a: int, b: int) -> None:
        ra, rb = _f(a), _f(b)
        if ra != rb:
            par[ra] = rb

    t_off = len(pads)
    v_off = t_off + 2 * len(nt)
    for ti in range(len(nt)):
        _u(t_off + 2 * ti, t_off + 2 * ti + 1)

    # Connect coincident track endpoints on same layer
    for i, ta in enumerate(nt):
        pts_a = ((t_off + 2 * i, ta.x1, ta.y1), (t_off + 2 * i + 1, ta.x2, ta.y2))
        for j in range(i + 1, len(nt)):
            tb = nt[j]
            if tb.layer_id != ta.layer_id:
                continue
            pts_b = ((t_off + 2 * j, tb.x1, tb.y1), (t_off + 2 * j + 1, tb.x2, tb.y2))
            for na, ax, ay in pts_a:
                for nb, bx, by in pts_b:
                    if math.hypot(ax - bx, ay - by) <= 2.0:
                        _u(na, nb)
        # Connect track endpoints/segments to vias
        for vi, vv in enumerate(nv):
            if _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, vv.x, vv.y) <= max(2.0, vv.via_d * 0.5 + ta.width * 0.25):
                _u(t_off + 2 * i, v_off + vi)
        # Connect tracks to pads
        for pi, pp in enumerate(pads):
            if pp.layer_id not in {ta.layer_id, 12}:
                continue
            if _seg_to_rect_dist(
                ta.x1, ta.y1, ta.x2, ta.y2,
                pp.x - pp.width / 2.0, pp.y - pp.height / 2.0,
                pp.x + pp.width / 2.0, pp.y + pp.height / 2.0,
            ) <= 1.5:
                _u(pi, t_off + 2 * i)
    for pi, pp in enumerate(pads):
        for vi, vv in enumerate(nv):
            if _point_to_rect_dist(vv.x, vv.y, pp.x - pp.width / 2.0, pp.y - pp.height / 2.0, pp.x + pp.width / 2.0, pp.y + pp.height / 2.0) <= vv.via_d * 0.5 + 1.0:
                _u(pi, v_off + vi)

    r0 = _f(0)
    return all(_f(i) == r0 for i in range(1, len(pads)))


def _pad_escape_point(
    pcb: ParsedPcb,
    pad: PcbPad,
    obs: _ObstacleContext,
    width: float,
    own_nets: set[str],
    clr: float,
    toward: tuple[float, float] | None = None,
) -> tuple[float, float]:
    """Compute a clean perpendicular outward breakout point from a fine-pitch SMD pad."""
    host_comp = None
    for comp in pcb.components.values():
        if pad in comp.pads:
            host_comp = comp
            break
    if host_comp is None or pad.layer_id == 12:
        return (pad.x, pad.y)
    # Determine dominant outward axis of the pad relative to component center
    dx_c, dy_c = pad.x - host_comp.x, pad.y - host_comp.y
    if pad.width > pad.height * 1.25:
        ux, uy = (1.0 if dx_c >= 0 else -1.0), 0.0
        ext = pad.width * 0.5
    elif pad.height > pad.width * 1.25:
        ux, uy = 0.0, (1.0 if dy_c >= 0 else -1.0)
        ext = pad.height * 0.5
    elif math.hypot(dx_c, dy_c) >= 5.0:
        L = math.hypot(dx_c, dy_c)
        ux, uy = dx_c / L, dy_c / L
        ext = max(pad.width, pad.height) * 0.5
    elif toward is not None:
        L = max(1e-3, math.hypot(toward[0] - pad.x, toward[1] - pad.y))
        ux, uy = (toward[0] - pad.x) / L, (toward[1] - pad.y) / L
        ext = max(pad.width, pad.height) * 0.5
    else:
        return (pad.x, pad.y)

    for d_out in (ext + 14.0, ext + 22.0, ext + 10.0, ext + 30.0):
        ex = round(pad.x + ux * d_out, 2)
        ey = round(pad.y + uy * d_out, 2)
        if obs.seg_clear(pad.x, pad.y, ex, ey, pad.layer_id, width, own_nets, clr=clr, pad_clr=clr, via_clr=clr):
            return (ex, ey)
    return (pad.x, pad.y)


@dataclass
class _DiffNode:
    """One endpoint or pass-through node along a differential pair chain."""

    label: str
    pos_in: PcbPad
    neg_in: PcbPad
    pos_out: PcbPad
    neg_out: PcbPad
    pos_host_xy: tuple[float, float]
    neg_host_xy: tuple[float, float]
    extra_pos: list[PcbPad]
    extra_neg: list[PcbPad]
    is_passthrough: bool = False
    alt_pairs: list[tuple[PcbPad, PcbPad, list[PcbPad], list[PcbPad]]] | None = None

    @property
    def center(self) -> tuple[float, float]:
        return (
            0.25 * (self.pos_in.x + self.neg_in.x + self.pos_out.x + self.neg_out.x),
            0.25 * (self.pos_in.y + self.neg_in.y + self.pos_out.y + self.neg_out.y),
        )


def _discover_diff_chain_nodes(pcb: ParsedPcb, pos_net: str, neg_net: str) -> list[_DiffNode]:
    """Discover ordered differential-pair chain nodes across BOTH shared ICs/connectors AND discrete passive pairs (`R_P/R_N`, `C_P/C_N`) and pass-through ESD arrays."""
    nodes: list[_DiffNode] = []
    unpaired_pos: list[tuple[str, tuple[float, float], PcbPad]] = []
    unpaired_neg: list[tuple[str, tuple[float, float], PcbPad]] = []

    for ref, comp in sorted(pcb.components.items()):
        p_pads = [p for p in comp.pads if p.net == pos_net]
        n_pads = [p for p in comp.pads if p.net == neg_net]
        if p_pads and n_pads:
            # Check for 2-port pass-through ESD/choke array (e.g. USBLC6-2SC6: pins 1&6 on DP, pins 3&4 on DM)
            if len(p_pads) == 2 and len(n_pads) == 2:
                d00_11 = math.hypot(p_pads[0].x - n_pads[0].x, p_pads[0].y - n_pads[0].y) + math.hypot(p_pads[1].x - n_pads[1].x, p_pads[1].y - n_pads[1].y)
                d01_10 = math.hypot(p_pads[0].x - n_pads[1].x, p_pads[0].y - n_pads[1].y) + math.hypot(p_pads[1].x - n_pads[0].x, p_pads[1].y - n_pads[0].y)
                pair_a = (p_pads[0], n_pads[0]) if d00_11 <= d01_10 else (p_pads[0], n_pads[1])
                pair_b = (p_pads[1], n_pads[1]) if d00_11 <= d01_10 else (p_pads[1], n_pads[0])
                sep_ports = math.hypot(
                    0.5 * (pair_a[0].x + pair_a[1].x) - 0.5 * (pair_b[0].x + pair_b[1].x),
                    0.5 * (pair_a[0].y + pair_a[1].y) - 0.5 * (pair_b[0].y + pair_b[1].y),
                )
                if sep_ports >= 55.0:
                    nodes.append(
                        _DiffNode(
                            label=ref,
                            pos_in=pair_a[0],
                            neg_in=pair_a[1],
                            pos_out=pair_b[0],
                            neg_out=pair_b[1],
                            pos_host_xy=(comp.x, comp.y),
                            neg_host_xy=(comp.x, comp.y),
                            extra_pos=[],
                            extra_neg=[],
                            is_passthrough=True,
                        )
                    )
                    continue
            # Collect all close `(p, n)` candidate pairings (handles interleaved USB-C B6/A7 vs A6/B7 polarity!)
            cand_pn = sorted(
                ((math.hypot(pp.x - np_.x, pp.y - np_.y), pp, np_) for pp in p_pads for np_ in n_pads),
                key=lambda item: item[0],
            )
            min_d = cand_pn[0][0]
            alts = [
                (pp, np_, [p for p in p_pads if p is not pp], [n for n in n_pads if n is not np_])
                for d_c, pp, np_ in cand_pn
                if d_c <= min_d + 8.0
            ]
            bp0, bn0, ep0, en0 = alts[0]
            nodes.append(
                _DiffNode(
                    label=ref,
                    pos_in=bp0,
                    neg_in=bn0,
                    pos_out=bp0,
                    neg_out=bn0,
                    pos_host_xy=(comp.x, comp.y),
                    neg_host_xy=(comp.x, comp.y),
                    extra_pos=ep0,
                    extra_neg=en0,
                    alt_pairs=alts if len(alts) > 1 else None,
                )
            )
        elif p_pads:
            for pp in p_pads:
                unpaired_pos.append((ref, (comp.x, comp.y), pp))
        elif n_pads:
            for np_ in n_pads:
                unpaired_neg.append((ref, (comp.x, comp.y), np_))

    # Geometrically match discrete paired passives (`C67/C68`, `R27/R28`, `R33/R35`, `C81/C82`) — same prefix FIRST!
    def _ref_prefix(r: str) -> str:
        m = re.match(r"^([A-Za-z]+)", r)
        return m.group(1).upper() if m else r.upper()

    used_pos: set[int] = set()
    used_neg: set[int] = set()
    for same_prefix_only in (True, False):
        for i_p, (p_ref, p_cxy, pp) in enumerate(unpaired_pos):
            if i_p in used_pos:
                continue
            p_pre = _ref_prefix(p_ref)
            best_j = -1
            best_d = 380.0
            for j, (n_ref, _n_cxy, np_) in enumerate(unpaired_neg):
                if j in used_neg:
                    continue
                if same_prefix_only and _ref_prefix(n_ref) != p_pre:
                    continue
                if pp.layer_id != np_.layer_id and 12 not in {pp.layer_id, np_.layer_id}:
                    continue
                d = math.hypot(pp.x - np_.x, pp.y - np_.y)
                if d < best_d:
                    best_d = d
                    best_j = j
            if best_j >= 0:
                used_pos.add(i_p)
                used_neg.add(best_j)
                n_ref, n_cxy, np_ = unpaired_neg[best_j]
                nodes.append(
                    _DiffNode(
                        label=f"{p_ref}/{n_ref}",
                        pos_in=pp,
                        neg_in=np_,
                        pos_out=pp,
                        neg_out=np_,
                        pos_host_xy=p_cxy,
                        neg_host_xy=n_cxy,
                        extra_pos=[],
                        extra_neg=[],
                    )
                )

    if len(nodes) >= 3:
        cx = sum(nd.center[0] for nd in nodes) / len(nodes)
        cy = sum(nd.center[1] for nd in nodes) / len(nodes)
        start_idx = max(range(len(nodes)), key=lambda i: math.hypot(nodes[i].center[0] - cx, nodes[i].center[1] - cy))
        ordered = [nodes[start_idx]]
        rem = [nd for i, nd in enumerate(nodes) if i != start_idx]
        while rem:
            lx, ly = ordered[-1].center
            nxt_i = min(range(len(rem)), key=lambda i: math.hypot(rem[i].center[0] - lx, rem[i].center[1] - ly))
            ordered.append(rem.pop(nxt_i))
        nodes = ordered

    # Orient pass-through ESD nodes (in faces prev, out faces next) AND dual-pin connectors (align P->N polarity!)
    for idx_n, nd in enumerate(nodes):
        if nd.is_passthrough:
            prev_c = nodes[idx_n - 1].center if idx_n > 0 else None
            next_c = nodes[idx_n + 1].center if idx_n + 1 < len(nodes) else None
            in_c = (0.5 * (nd.pos_in.x + nd.neg_in.x), 0.5 * (nd.pos_in.y + nd.neg_in.y))
            out_c = (0.5 * (nd.pos_out.x + nd.neg_out.x), 0.5 * (nd.pos_out.y + nd.neg_out.y))
            cost_keep = (math.hypot(in_c[0] - prev_c[0], in_c[1] - prev_c[1]) if prev_c else 0.0) + (math.hypot(out_c[0] - next_c[0], out_c[1] - next_c[1]) if next_c else 0.0)
            cost_flip = (math.hypot(out_c[0] - prev_c[0], out_c[1] - prev_c[1]) if prev_c else 0.0) + (math.hypot(in_c[0] - next_c[0], in_c[1] - next_c[1]) if next_c else 0.0)
            if cost_flip < cost_keep:
                nd.pos_in, nd.pos_out = nd.pos_out, nd.pos_in
                nd.neg_in, nd.neg_out = nd.neg_out, nd.neg_in

    for idx_n, nd in enumerate(nodes):
        if nd.alt_pairs:
            nbr = nodes[idx_n - 1] if idx_n > 0 else (nodes[idx_n + 1] if idx_n + 1 < len(nodes) else None)
            if nbr is not None:
                nvx = nbr.pos_out.x - nbr.neg_out.x
                nvy = nbr.pos_out.y - nbr.neg_out.y

                def _alt_score(
                    alt: tuple[PcbPad, PcbPad, list[PcbPad], list[PcbPad]],
                    _nvx: float = nvx,
                    _nvy: float = nvy,
                ) -> tuple[int, float]:
                    ap, an, ep, en = alt
                    dot_p = (ap.x - an.x) * _nvx + (ap.y - an.y) * _nvy
                    # Prefer non-interleaved main pair where `ap` does NOT lie strictly between `an` and `en`
                    # (e.g. on USB-C `B6/A7/A6/B7`, picking `(B6, A7)` lets `A6->B6` bridge behind `+Y` and
                    # `B7->A7` bridge in front `-Y` completely clear of the incoming `B6/A7` diff pair!)
                    ap_trapped = any(
                        min(an.x, e.x) + 1.0 < ap.x < max(an.x, e.x) - 1.0 or min(an.y, e.y) + 1.0 < ap.y < max(an.y, e.y) - 1.0
                        for e in en
                    )
                    an_trapped = any(
                        min(ap.x, e.x) + 1.0 < an.x < max(ap.x, e.x) - 1.0 or min(ap.y, e.y) + 1.0 < an.y < max(ap.y, e.y) - 1.0
                        for e in ep
                    )
                    return (1 if dot_p > 0.0 else 0, -(int(ap_trapped) * 1000.0 + int(an_trapped) * 100.0) + dot_p * 0.01)

                best_alt = max(nd.alt_pairs, key=_alt_score)
                nd.pos_in, nd.neg_in = best_alt[0], best_alt[1]
                nd.pos_out, nd.neg_out = best_alt[0], best_alt[1]
                nd.extra_pos, nd.extra_neg = best_alt[2], best_alt[3]
    return nodes


def _bridge_sibling_pad_clean(
    pcb: ParsedPcb,
    obs: _ObstacleContext,
    sp: PcbPad,
    main_p: PcbPad,
    net_c: str,
    partner_pads: list[PcbPad],
    partner_tracks: list[TrackSpec],
    w_br: float,
    clr: float,
    allowed_l: tuple[int, ...],
    vd: float,
    hd: float,
) -> tuple[list[TrackSpec], list[ViaSpec]] | None:
    """Bridge duplicate same-net pads on a component (including interleaved USB-C A6/B6 & A7/B7!) with zero shorts."""
    lid = main_p.layer_id if main_p.layer_id in {1, 2} else allowed_l[0]

    def _poly_ok(pts: list[tuple[float, float]], seg_lid: int) -> bool:
        for a, b in zip(pts, pts[1:], strict=False):
            if not obs.seg_clear(a[0], a[1], b[0], b[1], seg_lid, w_br, {net_c}, clr=clr, pad_clr=clr, via_clr=clr):
                return False
            for pp in partner_pads:
                if pp.layer_id in {seg_lid, 12}:
                    if _seg_to_rect_dist(a[0], a[1], b[0], b[1], pp.x - pp.width / 2.0, pp.y - pp.height / 2.0, pp.x + pp.width / 2.0, pp.y + pp.height / 2.0) < w_br / 2.0 + clr:
                        return False
            for pt in partner_tracks:
                if pt.layer_id == seg_lid:
                    if _seg_to_seg_dist(a[0], a[1], b[0], b[1], pt.x1, pt.y1, pt.x2, pt.y2) < (w_br + pt.width) / 2.0 + clr:
                        return False
        return True

    # 1. Direct octilinear bridge (non-interleaved adjacent pads)
    if sp.layer_id in {lid, 12}:
        br0 = _octilinear_bridge((sp.x, sp.y), (main_p.x, main_p.y))
        if _poly_ok(br0, lid):
            return ([TrackSpec(net_c, lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_br, True) for a, b in zip(br0, br0[1:], strict=False)], [])

        # 2. Clean U-shaped tip-wrap bridge on +normal or -normal side (preferring the side AWAY from board center!)
        dx, dy = main_p.x - sp.x, main_p.y - sp.y
        L = max(1e-3, math.hypot(dx, dy))
        nx, ny = -dy / L, dx / L
        pad_ext = max(sp.width, sp.height, main_p.width, main_p.height) * 0.5
        bx_mid = 0.5 * (obs.bx1 + obs.bx2)
        by_mid = 0.5 * (obs.by1 + obs.by2)
        mid_x, mid_y = 0.5 * (sp.x + main_p.x), 0.5 * (sp.y + main_p.y)
        out_dot = nx * (mid_x - bx_mid) + ny * (mid_y - by_mid)
        sides_ord = (1.0, -1.0) if out_dot >= 0.0 else (-1.0, 1.0)
        for side in sides_ord:
            for offset in (pad_ext + 9.5, pad_ext + 16.0, pad_ext + 23.0, pad_ext + 32.0):
                p1 = (round(sp.x + nx * side * offset, 2), round(sp.y + ny * side * offset, 2))
                p2 = (round(main_p.x + nx * side * offset, 2), round(main_p.y + ny * side * offset, 2))
                pts_u = _merge_collinear([(sp.x, sp.y), p1, p2, (main_p.x, main_p.y)])
                if _poly_ok(pts_u, lid):
                    return ([TrackSpec(net_c, lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_br, True) for a, b in zip(pts_u, pts_u[1:], strict=False)], [])

    # 3. Fallback: short multi-layer A* bridge (e.g. via L3 inner layer!)
    s_lid = sp.layer_id if sp.layer_id in allowed_l else allowed_l[0]
    m_lid = main_p.layer_id if main_p.layer_id in allowed_l else allowed_l[0]
    ch = _route_bundle_centerline_astar(
        obs,
        (sp.x, sp.y),
        (main_p.x, main_p.y),
        s_lid,
        m_lid,
        allowed_layers=allowed_l,
        bundle_width=w_br + 0.5,
        own_nets={net_c},
        clr=clr,
        via_od=vd,
        via_drill=hd,
        grid_mil=8.0,
        via_penalty=80.0,
        max_expansions=8000,
    )
    if ch and len(ch) >= 2:
        ts_out: list[TrackSpec] = []
        vs_out: list[ViaSpec] = []
        runs: list[tuple[int, list[tuple[float, float]]]] = []
        for l_c, wx, wy in ch:
            if not runs or runs[-1][0] != l_c:
                runs.append((l_c, [(wx, wy)]))
            else:
                runs[-1][1].append((wx, wy))
        for ri, (l_r, rpts) in enumerate(runs):
            clean_r = _merge_collinear(rpts)
            if not _poly_ok(clean_r, l_r):
                return None
            for a, b in zip(clean_r, clean_r[1:], strict=False):
                ts_out.append(TrackSpec(net_c, l_r, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_br, True))
            if ri + 1 < len(runs):
                vx, vy = clean_r[-1]
                if not obs.via_clear(vx, vy, vd, hd, {net_c}, clr=clr, layers=allowed_l):
                    return None
                vs_out.append(ViaSpec(net_c, round(vx, 2), round(vy, 2), vd, hd, True))
        return (ts_out, vs_out)
    return None


def route_coupled_diff_pairs(
    pcb: ParsedPcb,
    pairs: list[DiffPairSpec],
    *,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    fab_clearance_mil: float = 4.5,
    via_od_mil: float | None = None,
    via_drill_mil: float | None = None,
) -> dict[str, Any]:
    """Pre-route declared differential pairs as true tight-coupled parallel traces with symmetric vias & skew tuning."""
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    def_vd = via_od_mil if via_od_mil is not None else (14.0 if is_6plus else 24.2)
    def_hd = via_drill_mil if via_drill_mil is not None else (8.0 if is_6plus else 12.1)
    obs = _ObstacleContext(pcb, list(existing_tracks or ()), list(existing_vias or ()), edge_inset_mil=max(16.0, fab_clearance_mil + 10.0))

    new_tracks: list[TrackSpec] = []
    new_vias: list[ViaSpec] = []
    routed_nets: set[str] = set()
    pair_reports: list[dict[str, Any]] = []

    for spec in pairs:
        chain_nodes = _discover_diff_chain_nodes(pcb, spec.pos_net, spec.neg_net)
        if len(chain_nodes) < 2:
            pair_reports.append({"pair": f"{spec.pos_net}/{spec.neg_net}", "routed": False, "reason": "fewer than 2 matched endpoint pairs"})
            continue

        all_pos_pads = [p for c in pcb.components.values() for p in c.pads if p.net == spec.pos_net]
        all_neg_pads = [p for c in pcb.components.values() for p in c.pads if p.net == spec.neg_net]

        w = float(spec.width_mil)
        gap = max(fab_clearance_mil, float(spec.gap_mil))
        pitch = w + gap
        hp = pitch / 2.0
        vd = float(spec.via_od_mil) if spec.via_od_mil is not None else def_vd
        hd = float(spec.via_drill_mil) if spec.via_drill_mil is not None else def_hd
        own_pair = {spec.pos_net, spec.neg_net}
        eff_clr = max(fab_clearance_mil + 0.4, 4.9 if is_6plus else 6.4)
        pad_lids = {p.layer_id for p in (*all_pos_pads, *all_neg_pads) if p.layer_id in cu_layers}
        allowed_l = tuple(dict.fromkeys([*(lid for lid in spec.layers if lid in cu_layers), *sorted(pad_lids)])) or (1, 16, 2)

        pair_tracks_cand: list[TrackSpec] = []
        pair_vias_cand: list[ViaSpec] = []
        all_hops_ok = True

        # Step A: Bridge pass-through ESD pads (e.g. D2.1->6, D2.3->4) & duplicate component pins (e.g. USB-C A6/B6, A7/B7)
        for nd in chain_nodes:
            if nd.is_passthrough:
                for net_pt, p_a, p_b in (
                    (spec.pos_net, nd.pos_in, nd.pos_out),
                    (spec.neg_net, nd.neg_in, nd.neg_out),
                ):
                    pt_lid = p_a.layer_id if p_a.layer_id in cu_layers else allowed_l[0]
                    br_pt = _octilinear_bridge((p_a.x, p_a.y), (p_b.x, p_b.y))
                    pt_ok = all(
                        obs.seg_clear(a[0], a[1], b[0], b[1], pt_lid, w, own_pair, clr=fab_clearance_mil)
                        for a, b in zip(br_pt, br_pt[1:], strict=False)
                    )
                    if pt_ok:
                        for a, b in zip(br_pt, br_pt[1:], strict=False):
                            pair_tracks_cand.append(TrackSpec(net_pt, pt_lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w, True))
                    else:
                        all_hops_ok = False
                        break
            if not all_hops_ok:
                break
            for net_c, main_p, extras, partner_pads in (
                (spec.pos_net, nd.pos_in, nd.extra_pos, all_neg_pads),
                (spec.neg_net, nd.neg_in, nd.extra_neg, all_pos_pads),
            ):
                for sp in extras:
                    partner_trks = [t for t in pair_tracks_cand if t.net != net_c]
                    br_res = _bridge_sibling_pad_clean(
                        pcb, obs, sp, main_p, net_c, partner_pads, partner_trks,
                        w, fab_clearance_mil, allowed_l, vd, hd,
                    )
                    if br_res is None and w > 6.0:
                        br_res = _bridge_sibling_pad_clean(
                            pcb, obs, sp, main_p, net_c, partner_pads, partner_trks,
                            6.0, fab_clearance_mil, allowed_l, vd, hd,
                        )
                    if br_res is None:
                        all_hops_ok = False
                        break
                    pair_tracks_cand.extend(br_res[0])
                    pair_vias_cand.extend(br_res[1])
                if not all_hops_ok:
                    break
            if not all_hops_ok:
                break

        def _gather_point(
            nd_c: _DiffNode,
            pp: PcbPad,
            np_: PcbPad,
            toward: tuple[float, float],
            lid: int,
            *,
            _w: float = w,
            _gap: float = gap,
            _own: set[str] = own_pair,
            _clr: float = eff_clr,
            _tip_clr: float = w * 0.5 + fab_clearance_mil + 3.0,
        ) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
            """Return `(gather_mid, launch_xy, (ux, uy))` so `gather_mid -> launch_xy` forms an exact symmetric 45° neckdown funnel."""
            mx, my = 0.5 * (pp.x + np_.x), 0.5 * (pp.y + np_.y)
            hc_x = 0.5 * (nd_c.pos_host_xy[0] + nd_c.neg_host_xy[0])
            hc_y = 0.5 * (nd_c.pos_host_xy[1] + nd_c.neg_host_xy[1])
            if "/" in nd_c.label:
                pdx, pdy = np_.x - pp.x, np_.y - pp.y
                pL = math.hypot(pdx, pdy)
                if pL >= 15.0:
                    nx1, ny1 = -pdy / pL, pdx / pL
                    if nx1 * (toward[0] - mx) + ny1 * (toward[1] - my) < 0.0:
                        nx1, ny1 = -nx1, -ny1
                    ux, uy = nx1, ny1
                else:
                    L = max(1e-3, math.hypot(toward[0] - mx, toward[1] - my))
                    ux, uy = (toward[0] - mx) / L, (toward[1] - my) / L
                pad_ext = max(pp.width, pp.height, np_.width, np_.height) * 0.5
            else:
                ux, uy, pad_ext = _pad_outward_axis(pp, (hc_x, hc_y), toward)
                if abs(ux) < 1e-3 and abs(uy) < 1e-3:
                    L = max(1e-3, math.hypot(toward[0] - mx, toward[1] - my))
                    ux, uy = (toward[0] - mx) / L, (toward[1] - my) / L

            # Exact symmetric neckdown distance past pad tip (capped so dense 45-mil passive corridors aren't overshot!)
            p_sep = math.hypot(pp.x - np_.x, pp.y - np_.y)
            shift_45 = min(14.0, max(4.0, abs(p_sep - (_w + _gap)) * 0.5))
            d_neck = pad_ext + _tip_clr + shift_45
            g_mid = (round(mx + ux * d_neck, 2), round(my + uy * d_neck, 2))
            tx, ty = -uy, ux
            # Place A* launch point straight ahead of `g_mid` first (never shift laterally near pad tips!)
            for extra in (14.0, 22.0, 8.0, 32.0, 44.0, 60.0):
                lx = round(g_mid[0] + ux * extra, 2)
                ly = round(g_mid[1] + uy * extra, 2)
                if obs.seg_clear(lx, ly, lx + 0.1, ly, lid, 2.0 * _w + _gap, _own, clr=_clr):
                    return (g_mid, (lx, ly), (ux, uy))
            for extra in (28.0, 40.0, 56.0):
                for lat in (16.0, -16.0, 32.0, -32.0):
                    lx = round(g_mid[0] + ux * extra + tx * lat, 2)
                    ly = round(g_mid[1] + uy * extra + ty * lat, 2)
                    if obs.seg_clear(lx, ly, lx + 0.1, ly, lid, 2.0 * _w + _gap, _own, clr=_clr):
                        return (g_mid, (lx, ly), (ux, uy))
            return (g_mid, (round(g_mid[0] + ux * 14.0, 2), round(g_mid[1] + uy * 14.0, 2)), (ux, uy))

        def _validate_hop(
            hop_tracks: list[TrackSpec],
            hop_vias: list[ViaSpec],
            *,
            _spec: DiffPairSpec = spec,
            _own: set[str] = own_pair,
            _clr: float = eff_clr,
            _al: tuple[int, ...] = allowed_l,
            _pos_p: list[PcbPad] = all_pos_pads,
            _neg_p: list[PcbPad] = all_neg_pads,
            _cand_t: list[TrackSpec] = pair_tracks_cand,
            _gap: float = gap,
        ) -> tuple[bool, str]:
            for v_h in hop_vias:
                if not obs.via_clear(v_h.x, v_h.y, v_h.via_d, v_h.hole_d, _own, clr=_clr, layers=_al):
                    return (False, f"via_clear({v_h.net}@{v_h.x:.1f},{v_h.y:.1f})")
            for i_v, va in enumerate(hop_vias):
                for vb in hop_vias[i_v + 1 :]:
                    d_vv = math.hypot(va.x - vb.x, va.y - vb.y)
                    if d_vv < max((va.via_d + vb.via_d) / 2.0 + fab_clearance_mil, (va.hole_d + vb.hole_d) / 2.0 + 10.0):
                        return (False, f"via_sep({d_vv:.1f})")
            for t_h in hop_tracks:
                if not obs.seg_clear(t_h.x1, t_h.y1, t_h.x2, t_h.y2, t_h.layer_id, t_h.width, _own, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=_clr):
                    return (False, f"seg_clear({t_h.net} L{t_h.layer_id} {t_h.x1:.0f},{t_h.y1:.0f}->{t_h.x2:.0f},{t_h.y2:.0f})")
                opp_pads = _neg_p if t_h.net == _spec.pos_net else _pos_p
                for op in opp_pads:
                    if op.layer_id in {t_h.layer_id, 12}:
                        if _seg_to_rect_dist(t_h.x1, t_h.y1, t_h.x2, t_h.y2, op.x - op.width / 2.0, op.y - op.height / 2.0, op.x + op.width / 2.0, op.y + op.height / 2.0) < t_h.width / 2.0 + fab_clearance_mil - 0.1:
                            return (False, f"opp_pad({t_h.net}->{op.net}.{op.num} L{t_h.layer_id})")
            pos_segs = [t for t in hop_tracks if t.net == _spec.pos_net] + [t for t in _cand_t if t.net == _spec.pos_net]
            neg_segs = [t for t in hop_tracks if t.net == _spec.neg_net] + [t for t in _cand_t if t.net == _spec.neg_net]
            min_pair_clr = max(fab_clearance_mil - 0.1, min(_gap - 0.6, fab_clearance_mil + 0.1))
            for ps in pos_segs:
                for ns in neg_segs:
                    if ps.layer_id == ns.layer_id:
                        d_pn = _seg_to_seg_dist(ps.x1, ps.y1, ps.x2, ps.y2, ns.x1, ns.y1, ns.x2, ns.y2)
                        if d_pn < (ps.width + ns.width) / 2.0 + min_pair_clr:
                            return (False, f"pair_sep(L{ps.layer_id} d={d_pn:.1f} {ps.x1:.0f},{ps.y1:.0f}->{ps.x2:.0f},{ps.y2:.0f} vs {ns.x1:.0f},{ns.y1:.0f}->{ns.x2:.0f},{ns.y2:.0f})")
            return (True, "ok")

        # Step B: Route coupled trunk for each hop in the chain!
        last_fail_reason = "unknown"
        if all_hops_ok:
            for hop_idx in range(len(chain_nodes) - 1):
                nd_a = chain_nodes[hop_idx]
                nd_b = chain_nodes[hop_idx + 1]
                pa_pos, pa_neg = nd_a.pos_out, nd_a.neg_out
                pb_pos, pb_neg = nd_b.pos_in, nd_b.neg_in

                sa_lid = pa_pos.layer_id if pa_pos.layer_id in allowed_l else allowed_l[0]
                sb_lid = pb_pos.layer_id if pb_pos.layer_id in allowed_l else allowed_l[0]
                mid_b = (0.5 * (pb_pos.x + pb_neg.x), 0.5 * (pb_pos.y + pb_neg.y))
                mid_a = (0.5 * (pa_pos.x + pa_neg.x), 0.5 * (pa_pos.y + pa_neg.y))
                s_neck, s_xy, (s_ux, s_uy) = _gather_point(nd_a, pa_pos, pa_neg, mid_b, sa_lid)
                t_neck, t_xy, (t_ux, t_uy) = _gather_point(nd_b, pb_pos, pb_neg, mid_a, sb_lid)

                # Honor Agent's first declared layer (`spec.layers[0] == 16` prefers L3 stripline highway first!),
                # otherwise try clean 0-via single layer first, then L3 stripline highway, then full allowed_l!
                layer_attempts: list[tuple[tuple[int, ...], float, int | None]] = []
                pref_inner_first = bool(spec.layers and spec.layers[0] == 16 and 16 in allowed_l)
                if pref_inner_first:
                    l3_set = tuple(dict.fromkeys([sa_lid, 16, sb_lid]))
                    layer_attempts.append((l3_set, 55.0, 16))
                    if sa_lid == sb_lid:
                        layer_attempts.append(((sa_lid,), 220.0, None))
                else:
                    if sa_lid == sb_lid:
                        layer_attempts.append(((sa_lid,), 220.0, None))
                    if 16 in allowed_l:
                        l3_set = tuple(dict.fromkeys([sa_lid, 16, sb_lid]))
                        layer_attempts.append((l3_set, 55.0, 16))
                layer_attempts.append((allowed_l, 140.0, None))

                hop_accepted: tuple[list[TrackSpec], list[ViaSpec]] | None = None
                for l_try, v_pen, pref_l in layer_attempts:
                    chain = _route_bundle_centerline_astar(
                        obs,
                        s_xy,
                        t_xy,
                        sa_lid,
                        sb_lid,
                        allowed_layers=l_try,
                        bundle_width=2.0 * w + gap + 3.0,
                        own_nets=own_pair,
                        clr=eff_clr,
                        via_od=vd,
                        via_drill=hd,
                        grid_mil=12.0 if is_6plus else 18.0,
                        via_penalty=v_pen,
                        prefer_layer=pref_l,
                    )
                    if not chain or len(chain) < 2:
                        last_fail_reason = f"astar_none({nd_a.label}->{nd_b.label} L{l_try})"
                        continue

                    layer_runs: list[tuple[int, list[tuple[float, float]]]] = []
                    for lid_c, wx, wy in chain:
                        if not layer_runs or layer_runs[-1][0] != lid_c:
                            layer_runs.append((lid_c, [(wx, wy)]))
                        else:
                            layer_runs[-1][1].append((wx, wy))

                    # Prepend exact straight neckdown anchor onto run 0 (even if A* immediately drops a via onto L3 after 1 point!)
                    if layer_runs and layer_runs[0][0] == sa_lid and (abs(s_ux) > 0.5 or abs(s_uy) > 0.5):
                        s_run1 = (round(s_neck[0] + s_ux * 8.0, 2), round(s_neck[1] + s_uy * 8.0, 2))
                        r0_pts = list(layer_runs[0][1])
                        if len(r0_pts) == 1:
                            layer_runs[0] = (sa_lid, _merge_collinear([s_neck, s_run1, *_octilinear_bridge(s_run1, r0_pts[0])[1:]]))
                        elif len(r0_pts) >= 2:
                            f_dx, f_dy = r0_pts[1][0] - r0_pts[0][0], r0_pts[1][1] - r0_pts[0][1]
                            f_L = max(1e-3, math.hypot(f_dx, f_dy))
                            if (f_dx * s_ux + f_dy * s_uy) / f_L > -0.35 and obs.seg_clear(s_neck[0], s_neck[1], s_run1[0], s_run1[1], sa_lid, 2.0 * w + gap, own_pair, clr=fab_clearance_mil):
                                while len(r0_pts) > 2 and ((r0_pts[0][0] - s_run1[0]) * s_ux + (r0_pts[0][1] - s_run1[1]) * s_uy) < 2.0:
                                    r0_pts.pop(0)
                                layer_runs[0] = (sa_lid, _merge_collinear([s_neck, s_run1, *_octilinear_bridge(s_run1, r0_pts[0])[1:], *r0_pts[1:]]))
                    if layer_runs and layer_runs[-1][0] == sb_lid and (abs(t_ux) > 0.5 or abs(t_uy) > 0.5):
                        t_run1 = (round(t_neck[0] + t_ux * 8.0, 2), round(t_neck[1] + t_uy * 8.0, 2))
                        rl_pts = list(layer_runs[-1][1])
                        if len(rl_pts) == 1:
                            layer_runs[-1] = (sb_lid, _merge_collinear([*_octilinear_bridge(rl_pts[0], t_run1), t_neck]))
                        elif len(rl_pts) >= 2:
                            b_dx, b_dy = rl_pts[-2][0] - rl_pts[-1][0], rl_pts[-2][1] - rl_pts[-1][1]
                            b_L = max(1e-3, math.hypot(b_dx, b_dy))
                            if (b_dx * t_ux + b_dy * t_uy) / b_L > -0.35 and obs.seg_clear(t_neck[0], t_neck[1], t_run1[0], t_run1[1], sb_lid, 2.0 * w + gap, own_pair, clr=fab_clearance_mil):
                                while len(rl_pts) > 2 and ((rl_pts[-1][0] - t_run1[0]) * t_ux + (rl_pts[-1][1] - t_run1[1]) * t_uy) < 2.0:
                                    rl_pts.pop()
                                layer_runs[-1] = (sb_lid, _merge_collinear([*rl_pts[:-1], *_octilinear_bridge(rl_pts[-1], t_run1), t_neck]))

                    run_twins: list[tuple[int, list[tuple[float, float]], list[tuple[float, float]]]] = []
                    for lid_r, rpts in layer_runs:
                        r_clean = _merge_collinear(rpts)
                        if len(r_clean) < 2:
                            continue
                        run_twins.append((lid_r, _offset_polyline(r_clean, +hp), _offset_polyline(r_clean, -hp)))
                    if not run_twins or run_twins[0][0] != sa_lid or run_twins[-1][0] != sb_lid:
                        continue

                    # Test natural polarity first, then swapped polarity if natural creates an end-stub cross
                    l0, pL0, pR0 = run_twins[0]
                    d_direct = math.hypot(pa_pos.x - pL0[0][0], pa_pos.y - pL0[0][1]) + math.hypot(pa_neg.x - pR0[0][0], pa_neg.y - pR0[0][1])
                    d_swap = math.hypot(pa_pos.x - pR0[0][0], pa_pos.y - pR0[0][1]) + math.hypot(pa_neg.x - pL0[0][0], pa_neg.y - pL0[0][1])
                    pol_order = (True, False) if d_direct <= d_swap else (False, True)

                    # Check if destination polarity requires a clean zero-extra-via lane swap at an existing via transition!
                    l_end, pL_e, pR_e = run_twins[-1]
                    de_direct = math.hypot(pb_pos.x - pL_e[-1][0], pb_pos.y - pL_e[-1][1]) + math.hypot(pb_neg.x - pR_e[-1][0], pb_neg.y - pR_e[-1][1])
                    de_swap = math.hypot(pb_pos.x - pR_e[-1][0], pb_pos.y - pR_e[-1][1]) + math.hypot(pb_neg.x - pL_e[-1][0], pb_neg.y - pL_e[-1][1])
                    end_prefers_left = de_direct <= de_swap
                    pol_combos: list[tuple[bool, bool]] = [(pol_order[0], pol_order[0])]
                    if len(run_twins) >= 2 and end_prefers_left != pol_order[0]:
                        pol_combos.append((pol_order[0], end_prefers_left))
                    pol_combos.append((pol_order[1], pol_order[1]))

                    for start_left, end_left in pol_combos:
                        for start_sf, end_sf in ((False, False), (True, False), (False, True), (True, True)):
                            hop_tracks: list[TrackSpec] = []
                            hop_vias: list[ViaSpec] = []

                            def _emit_poly(net_e: str, lid_e: int, pts_e: list[tuple[float, float]], width_e: float, _ht: list[TrackSpec] = hop_tracks) -> None:
                                for a, b in zip(pts_e, pts_e[1:], strict=False):
                                    if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1:
                                        _ht.append(TrackSpec(net_e, lid_e, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), width_e, True))

                            tip_clr = w * 0.5 + fab_clearance_mil + 3.0
                            pa_pos_tip = _pad_tip_point(pa_pos, nd_a.pos_host_xy, tip_clr, mid_b)
                            pa_neg_tip = _pad_tip_point(pa_neg, nd_a.neg_host_xy, tip_clr, mid_b)
                            pb_pos_tip = _pad_tip_point(pb_pos, nd_b.pos_host_xy, tip_clr, mid_a)
                            pb_neg_tip = _pad_tip_point(pb_neg, nd_b.neg_host_xy, tip_clr, mid_a)

                            prev_pos_end = (pa_pos.x, pa_pos.y)
                            prev_neg_end = (pa_neg.x, pa_neg.y)
                            for r_idx, (lid_r, pL, pR) in enumerate(run_twins):
                                cur_left = start_left if r_idx == 0 else end_left
                                pts_pos = pL if cur_left else pR
                                pts_neg = pR if cur_left else pL
                                if r_idx == 0:
                                    _emit_poly(spec.pos_net, lid_r, _merge_collinear([prev_pos_end, pa_pos_tip, *_octilinear_bridge(pa_pos_tip, pts_pos[0], straight_first=start_sf)[1:]]), w)
                                    _emit_poly(spec.neg_net, lid_r, _merge_collinear([prev_neg_end, pa_neg_tip, *_octilinear_bridge(pa_neg_tip, pts_neg[0], straight_first=start_sf)[1:]]), w)
                                else:
                                    v_sep_min = max(vd + eff_clr + 1.5, hd + 10.5)
                                    vx_p, vy_p = prev_pos_end
                                    vx_n, vy_n = prev_neg_end
                                    cur_d = math.hypot(vx_p - vx_n, vy_p - vy_n)
                                    mx_v, my_v = 0.5 * (vx_p + vx_n), 0.5 * (vy_p + vy_n)
                                    nx_v = (vx_p - vx_n) / max(1e-3, cur_d)
                                    ny_v = (vy_p - vy_n) / max(1e-3, cur_d)
                                    tx_v, ty_v = -ny_v, nx_v
                                    half_s = max(cur_d * 0.5, v_sep_min * 0.55)
                                    # Keep symmetric via-pair centered on the trunk centerline & verify stub separation!
                                    prev_lid = run_twins[r_idx - 1][0]
                                    # When swapping lanes across layers (start_left != end_left on r_idx==1), stagger via pair
                                    # along the trunk tangent (`±half_s` along `t`) so L2 enters straight and L3 exits swapped cleanly!
                                    swap_here = r_idx == 1 and start_left != end_left
                                    ax_x, ax_y = (tx_v, ty_v) if swap_here else (nx_v, ny_v)
                                    chosen_vp = (round(mx_v + ax_x * half_s, 2), round(my_v + ax_y * half_s, 2))
                                    chosen_vn = (round(mx_v - ax_x * half_s, 2), round(my_v - ax_y * half_s, 2))
                                    for d_tan in (0.0, 14.0, -14.0, 24.0, -24.0, 36.0, -36.0):
                                        cm_x = mx_v + tx_v * d_tan
                                        cm_y = my_v + ty_v * d_tan
                                        cp = (round(cm_x + ax_x * half_s, 2), round(cm_y + ax_y * half_s, 2))
                                        cn = (round(cm_x - ax_x * half_s, 2), round(cm_y - ax_y * half_s, 2))
                                        if not (
                                            obs.via_clear(cp[0], cp[1], vd, hd, own_pair, clr=eff_clr, layers=allowed_l)
                                            and obs.via_clear(cn[0], cn[1], vd, hd, own_pair, clr=eff_clr, layers=allowed_l)
                                        ):
                                            continue
                                        bp1, bn1 = _octilinear_bridge(prev_pos_end, cp), _octilinear_bridge(prev_neg_end, cn)
                                        bp2, bn2 = _octilinear_bridge(cp, pts_pos[0]), _octilinear_bridge(cn, pts_neg[0])
                                        stubs_ok = True
                                        for pa_s, pb_s in ((bp1, bn1), (bp2, bn2)):
                                            for a1, b1 in zip(pa_s, pa_s[1:], strict=False):
                                                for a2, b2 in zip(pb_s, pb_s[1:], strict=False):
                                                    if _seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], a2[0], a2[1], b2[0], b2[1]) < w + fab_clearance_mil - 0.1:
                                                        stubs_ok = False
                                                        break
                                                if not stubs_ok:
                                                    break
                                            if not stubs_ok:
                                                break
                                        if stubs_ok:
                                            chosen_vp, chosen_vn = cp, cn
                                            break
                                    vx_p, vy_p = chosen_vp
                                    vx_n, vy_n = chosen_vn
                                    _emit_poly(spec.pos_net, prev_lid, _octilinear_bridge(prev_pos_end, (vx_p, vy_p)), w)
                                    _emit_poly(spec.neg_net, prev_lid, _octilinear_bridge(prev_neg_end, (vx_n, vy_n)), w)
                                    hop_vias.append(ViaSpec(spec.pos_net, vx_p, vy_p, vd, hd, True))
                                    hop_vias.append(ViaSpec(spec.neg_net, vx_n, vy_n, vd, hd, True))
                                    _emit_poly(spec.pos_net, lid_r, _octilinear_bridge((vx_p, vy_p), pts_pos[0]), w)
                                    _emit_poly(spec.neg_net, lid_r, _octilinear_bridge((vx_n, vy_n), pts_neg[0]), w)
                                _emit_poly(spec.pos_net, lid_r, pts_pos, w)
                                _emit_poly(spec.neg_net, lid_r, pts_neg, w)
                                prev_pos_end = pts_pos[-1]
                                prev_neg_end = pts_neg[-1]

                            last_lid = run_twins[-1][0]
                            _emit_poly(spec.pos_net, last_lid, _merge_collinear([*_octilinear_bridge(prev_pos_end, pb_pos_tip, straight_first=end_sf), (pb_pos.x, pb_pos.y)]), w)
                            _emit_poly(spec.neg_net, last_lid, _merge_collinear([*_octilinear_bridge(prev_neg_end, pb_neg_tip, straight_first=end_sf), (pb_neg.x, pb_neg.y)]), w)

                            ok_v, rsn_v = _validate_hop(hop_tracks, hop_vias)
                            if ok_v:
                                hop_accepted = (hop_tracks, hop_vias)
                                break
                            if last_fail_reason == "unknown" or (start_left == pol_order[0] and not start_sf and not end_sf):
                                last_fail_reason = f"{nd_a.label}->{nd_b.label}[L{l_try}]:{rsn_v}"
                        if hop_accepted is not None:
                            break
                    if hop_accepted is not None:
                        break

                if hop_accepted is None:
                    all_hops_ok = False
                    break
                pair_tracks_cand.extend(hop_accepted[0])
                pair_vias_cand.extend(hop_accepted[1])

        # Exact 100% electrical connectivity proof across EVERY pad of BOTH pos_net and neg_net!
        if all_hops_ok and pair_tracks_cand:
            if not (
                _verify_net_connected(pcb, spec.pos_net, pair_tracks_cand, pair_vias_cand)
                and _verify_net_connected(pcb, spec.neg_net, pair_tracks_cand, pair_vias_cand)
            ):
                all_hops_ok = False
                last_fail_reason = "connectivity_proof_failed"

        if not all_hops_ok or not pair_tracks_cand:
            pair_reports.append({"pair": f"{spec.pos_net}/{spec.neg_net}", "routed": False, "reason": last_fail_reason})
            continue

        # Intra-pair skew matching on the newly routed locked pair!
        pos_len = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in pair_tracks_cand if t.net == spec.pos_net)
        neg_len = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in pair_tracks_cand if t.net == spec.neg_net)
        skew = abs(pos_len - neg_len)
        if skew > spec.max_skew_mil:
            short_net = spec.pos_net if pos_len < neg_len else spec.neg_net
            # Temporarily index partner tracks so meanders never clip partner leg
            tmp_obs = _ObstacleContext(pcb, obs.tracks + [t for t in pair_tracks_cand if t.net != short_net], obs.vias + pair_vias_cand, edge_inset_mil=obs.edge_inset)
            rem_delta = skew
            updated_cand: list[TrackSpec] = []
            for t_c in pair_tracks_cand:
                if t_c.net == short_net and rem_delta > spec.max_skew_mil * 0.5:
                    m_segs, added = _meander_segment_chain(t_c, rem_delta, tmp_obs, short_net, clr=eff_clr, max_amp=34.0, min_amp=6.0)
                    updated_cand.extend(m_segs)
                    rem_delta = max(0.0, rem_delta - added)
                else:
                    updated_cand.append(t_c)
            pair_tracks_cand = updated_cand

        # Commit to obstacle context and outputs!
        for t_c in pair_tracks_cand:
            obs.add_track(t_c)
            new_tracks.append(t_c)
        for v_c in pair_vias_cand:
            obs.add_via(v_c)
            new_vias.append(v_c)
        routed_nets.update(own_pair)

        pos_len_f = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in pair_tracks_cand if t.net == spec.pos_net)
        neg_len_f = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in pair_tracks_cand if t.net == spec.neg_net)
        pair_reports.append(
            {
                "pair": f"{spec.pos_net}/{spec.neg_net}",
                "routed": True,
                "width_mil": w,
                "gap_mil": gap,
                "len_pos_mm": round(pos_len_f * MIL_TO_MM, 2),
                "len_neg_mm": round(neg_len_f * MIL_TO_MM, 2),
                "skew_mm": round(abs(pos_len_f - neg_len_f) * MIL_TO_MM, 3),
                "skew_mil": round(abs(pos_len_f - neg_len_f), 1),
                "vias_pos": sum(1 for v in pair_vias_cand if v.net == spec.pos_net),
                "vias_neg": sum(1 for v in pair_vias_cand if v.net == spec.neg_net),
                "tracks": len(pair_tracks_cand),
            }
        )

    return {
        "tracks": new_tracks,
        "vias": new_vias,
        "routed_nets": routed_nets,
        "pairs": pair_reports,
    }


def route_priority_short_nets(
    pcb: ParsedPcb,
    net_specs: list[tuple[str, float, tuple[int, ...], float, float | None]],
    *,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    fab_clearance_mil: float = 4.5,
    via_od_mil: float | None = None,
    via_drill_mil: float | None = None,
) -> dict[str, Any]:
    """Pre-route latency/detour-critical 2-pin/3-pin clocks (`(net, width, layers, clr, max_len_mil)`)."""
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    vd = via_od_mil if via_od_mil is not None else (14.0 if is_6plus else 24.2)
    hd = via_drill_mil if via_drill_mil is not None else (8.0 if is_6plus else 12.1)
    obs = _ObstacleContext(pcb, list(existing_tracks or ()), list(existing_vias or ()), edge_inset_mil=max(16.0, fab_clearance_mil + 10.0))

    new_tracks: list[TrackSpec] = []
    new_vias: list[ViaSpec] = []
    routed_nets: set[str] = set()
    reports: list[dict[str, Any]] = []

    pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net[p.net].append(p)

    for net, w, layers, _clr_req, max_len_mil in net_specs:
        plist = pads_by_net.get(net, [])
        if len(plist) < 2 or len(plist) > 4:
            continue
        allowed_l = tuple(lid for lid in layers if lid in cu_layers) or (1, 16, 2)
        eff_clr = max(fab_clearance_mil + 0.4, 5.0 if is_6plus else 6.4)
        # Order pins along MST chain starting from an extreme endpoint (never backtrack through the middle!)
        cx_p = sum(p.x for p in plist) / len(plist)
        cy_p = sum(p.y for p in plist) / len(plist)
        start_i = max(range(len(plist)), key=lambda i: math.hypot(plist[i].x - cx_p, plist[i].y - cy_p))
        ordered_p = [plist[start_i]]
        rem_p = [p for i, p in enumerate(plist) if i != start_i]
        while rem_p:
            last = ordered_p[-1]
            idx_n = min(range(len(rem_p)), key=lambda i: math.hypot(rem_p[i].x - last.x, rem_p[i].y - last.y))
            ordered_p.append(rem_p.pop(idx_n))

        cand_t: list[TrackSpec] = []
        cand_v: list[ViaSpec] = []
        ok_all = True
        for pa, pb in zip(ordered_p, ordered_p[1:], strict=False):
            sa = pa.layer_id if pa.layer_id in allowed_l else allowed_l[0]
            sb = pb.layer_id if pb.layer_id in allowed_l else allowed_l[0]
            esc_a = _pad_escape_point(pcb, pa, obs, w, {net}, fab_clearance_mil, toward=(pb.x, pb.y))
            esc_b = _pad_escape_point(pcb, pb, obs, w, {net}, fab_clearance_mil, toward=(pa.x, pa.y))
            hop_dist = math.hypot(pb.x - pa.x, pb.y - pa.y)
            use_l3_stripline = is_6plus and 16 in allowed_l and hop_dist >= 600.0
            chain = _route_bundle_centerline_astar(
                obs,
                esc_a,
                esc_b,
                sa,
                sb,
                allowed_layers=allowed_l,
                bundle_width=w + 1.5,
                own_nets={net},
                clr=eff_clr,
                via_od=vd,
                via_drill=hd,
                grid_mil=10.0 if is_6plus else 15.0,
                via_penalty=45.0 if use_l3_stripline else 95.0,
                prefer_layer=16 if use_l3_stripline else None,
            )
            if not chain or len(chain) < 2:
                ok_all = False
                break
            # Partition into merged collinear layer runs + exact perpendicular pad escapes (never cut across adjacent IC pins!)
            runs: list[tuple[int, list[tuple[float, float]]]] = []
            for l_c, wx, wy in chain:
                if not runs or runs[-1][0] != l_c:
                    runs.append((l_c, [(wx, wy)]))
                else:
                    runs[-1][1].append((wx, wy))
            runs[0] = (runs[0][0], _merge_collinear([(pa.x, pa.y), esc_a, *_octilinear_bridge(esc_a, runs[0][1][0])[1:], *runs[0][1][1:]]))
            runs[-1] = (runs[-1][0], _merge_collinear([*runs[-1][1][:-1], *_octilinear_bridge(runs[-1][1][-1], esc_b), (pb.x, pb.y)]))
            for ri, (l_r, rpts) in enumerate(runs):
                clean_r = _merge_collinear(rpts)
                for a, b in zip(clean_r, clean_r[1:], strict=False):
                    if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1:
                        cand_t.append(TrackSpec(net, l_r, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w, True))
                if ri + 1 < len(runs):
                    vx, vy = clean_r[-1]
                    cand_v.append(ViaSpec(net, round(vx, 2), round(vy, 2), vd, hd, True))

        # Exact DRC & connectivity check
        if ok_all:
            for vv in cand_v:
                if not obs.via_clear(vv.x, vv.y, vv.via_d, vv.hole_d, {net}, clr=eff_clr, layers=allowed_l):
                    ok_all = False
                    break
        if ok_all:
            for tt in cand_t:
                if not obs.seg_clear(tt.x1, tt.y1, tt.x2, tt.y2, tt.layer_id, tt.width, {net}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr):
                    ok_all = False
                    break
        if ok_all and not _verify_net_connected(pcb, net, cand_t, cand_v):
            ok_all = False

        tot_mil = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in cand_t)
        if not ok_all or (max_len_mil is not None and tot_mil > max_len_mil * 1.15):
            reports.append({"net": net, "routed": False, "reason": "delegated to main router"})
            continue

        for tt in cand_t:
            obs.add_track(tt)
            new_tracks.append(tt)
        for vv in cand_v:
            obs.add_via(vv)
            new_vias.append(vv)
        routed_nets.add(net)
        reports.append({"net": net, "routed": True, "length_mm": round(tot_mil * MIL_TO_MM, 2), "vias": len(cand_v)})

    return {"tracks": new_tracks, "vias": new_vias, "routed_nets": routed_nets, "nets": reports}


def tune_length_groups(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    groups: list[LengthGroupSpec],
    *,
    clearance_mil: float = 5.0,
) -> tuple[list[TrackSpec], list[dict[str, Any]]]:
    """Insert collision-free `135°` multi-wave meanders to equalize high-speed parallel bus length groups."""
    if not groups:
        return tracks, []

    cur_tracks = list(tracks)
    reports: list[dict[str, Any]] = []

    def _net_len(tracks_list: list[TrackSpec], net_k: str) -> float:
        return sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_list if t.net == net_k)

    for grp in groups:
        grp_nets = [n for n in grp.nets if any(t.net == n for t in cur_tracks)]
        if len(grp_nets) < 2:
            continue

        lens_before = {n: _net_len(cur_tracks, n) for n in grp_nets}
        old_spread = max(lens_before.values()) - min(lens_before.values())
        if old_spread <= grp.max_skew_mil:
            reports.append(
                {
                    "group": grp.name,
                    "net_count": len(grp_nets),
                    "old_spread_mm": round(old_spread * MIL_TO_MM, 2),
                    "new_spread_mm": round(old_spread * MIL_TO_MM, 2),
                    "tuned_nets": 0,
                }
            )
            continue

        target_len = lens_before[grp.ref_net] if (grp.ref_net and grp.ref_net in lens_before) else max(lens_before.values())
        if grp.max_length_mil is not None:
            target_len = min(target_len, grp.max_length_mil)

        tuned_cnt = 0
        obs = _ObstacleContext(pcb, cur_tracks, vias, edge_inset_mil=18.0)
        for net_k in sorted(grp_nets, key=lambda n: lens_before[n]):
            deficit = target_len - _net_len(cur_tracks, net_k)
            if deficit <= grp.max_skew_mil * 0.85:
                continue
            net_added = 0.0
            for _pass in range(6):
                cur_def = target_len - _net_len(cur_tracks, net_k)
                if cur_def <= grp.max_skew_mil * 0.85:
                    break
                # Find longest unlocked segments on net_k
                idxs = sorted(
                    (i for i, t in enumerate(cur_tracks) if t.net == net_k and not t.locked),
                    key=lambda i: -math.hypot(cur_tracks[i].x2 - cur_tracks[i].x1, cur_tracks[i].y2 - cur_tracks[i].y1),
                )
                did_add = False
                for idx_s in idxs[:10]:
                    seg = cur_tracks[idx_s]
                    m_segs, added = _meander_segment_chain(seg, cur_def, obs, net_k, clr=clearance_mil, max_amp=42.0, min_amp=7.0)
                    if added > 1.5:
                        cur_tracks = cur_tracks[:idx_s] + m_segs + cur_tracks[idx_s + 1 :]
                        for ms in m_segs:
                            obs.add_track(ms)
                        net_added += added
                        did_add = True
                        break
                if not did_add:
                    break
            if net_added > 0.0:
                tuned_cnt += 1

        lens_after = {n: _net_len(cur_tracks, n) for n in grp_nets}
        new_spread = max(lens_after.values()) - min(lens_after.values())
        reports.append(
            {
                "group": grp.name,
                "net_count": len(grp_nets),
                "old_spread_mm": round(old_spread * MIL_TO_MM, 2),
                "new_spread_mm": round(new_spread * MIL_TO_MM, 2),
                "min_mm": round(min(lens_after.values()) * MIL_TO_MM, 2),
                "max_mm": round(max(lens_after.values()) * MIL_TO_MM, 2),
                "tuned_nets": tuned_cnt,
            }
        )

    return cur_tracks, reports


def plan_hs_companion_return_vias(
    pcb: ParsedPcb,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    *,
    gnd_net: str = "GND",
    max_return_dist_mil: float = 55.0,
    via_od_mil: float | None = None,
    via_drill_mil: float | None = None,
    clearance_mil: float | None = None,
) -> dict[str, Any]:
    """Drop stackup-matched `GND` companion return vias within `<= 55 mil` of every high-speed transition via."""
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    vd = via_od_mil if via_od_mil is not None else (14.0 if is_6plus else 24.2)
    hd = via_drill_mil if via_drill_mil is not None else (8.0 if is_6plus else 12.1)
    clr = clearance_mil if clearance_mil is not None else (5.2 if is_6plus else 7.0)
    hole_gap = 10.0 if is_6plus else 12.5

    tracks = list(existing_tracks) if existing_tracks is not None else [
        TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width) for t in pcb.tracks
    ]
    vias = list(existing_vias) if existing_vias is not None else [
        ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d) for v in pcb.vias
    ]
    obs = _ObstacleContext(pcb, tracks, vias, edge_inset_mil=max(20.0, vd / 2.0 + 14.0))

    gnd_u = gnd_net.upper()
    gnd_pts: list[tuple[float, float]] = [
        (v.x, v.y) for v in vias if (v.net or "").upper() == gnd_u
    ] + [
        (fv.x, fv.y) for fv in pcb.footprint_vias if (fv.net or "").upper() == gnd_u
    ] + [
        (p.x, p.y) for c in pcb.components.values() for p in c.pads if p.layer_id == 12 and (p.net or "").upper() == gnd_u
    ]

    added_vias: list[ViaSpec] = []
    checked = 0
    still_missing = 0
    radii = (24.0, 32.0, 42.0, 52.0, 65.0, 80.0, 95.0, 115.0) if is_6plus else (36.0, 48.0, 62.0, 78.0, 96.0, 120.0)
    angles = tuple(k * (math.pi / 8.0) for k in range(16))

    for v in vias:
        if not v.net or v.net.upper() in {"GND", "AGND", "PGND"} or not HIGH_SPEED_NET_RE.search(v.net):
            continue
        checked += 1
        if any(math.hypot(v.x - gx, v.y - gy) <= max_return_dist_mil for gx, gy in gnd_pts):
            continue
        placed = False
        for r in radii:
            for ang in angles:
                cx = round(v.x + r * math.cos(ang), 2)
                cy = round(v.y + r * math.sin(ang), 2)
                if obs.via_clear(cx, cy, vd, hd, {gnd_net}, clr=clr, hole_gap=hole_gap, layers=tuple(cu_layers)):
                    nv = ViaSpec(gnd_net, cx, cy, vd, hd, False)
                    obs.add_via(nv)
                    added_vias.append(nv)
                    gnd_pts.append((cx, cy))
                    placed = True
                    break
            if placed:
                break
        if not placed:
            still_missing += 1

    return {
        "vias": added_vias,
        "hs_vias_checked": checked,
        "companion_vias_added": len(added_vias),
        "still_missing_return": still_missing,
    }


def _pt_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 < 1e-9 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def audit_pcb_timing_and_diff_pairs(pcb: ParsedPcb) -> dict[str, Any]:
    """Quantitative SI/Timing X-ray: diff-pair true coupling & skew, bus length spread, clock detours & 3W summary."""
    len_mil: dict[str, float] = collections.defaultdict(float)
    min_w: dict[str, float] = collections.defaultdict(lambda: 999.0)
    layers_by_net: dict[str, set[int]] = collections.defaultdict(set)
    tracks_by_net: dict[str, list[Any]] = collections.defaultdict(list)
    vias_by_net = collections.Counter(v.net for v in pcb.vias if v.net)
    pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for c in pcb.components.values():
        for p in c.pads:
            if p.net:
                pads_by_net[p.net].append(p)
    for t in pcb.tracks:
        if not t.net:
            continue
        len_mil[t.net] += math.hypot(t.x2 - t.x1, t.y2 - t.y1)
        min_w[t.net] = min(min_w[t.net], t.width)
        layers_by_net[t.net].add(t.layer_id)
        tracks_by_net[t.net].append(t)

    # 1. Differential pairs (auto-discovered across USB / MIPI / ETH / PCIE / Audio ADC/DAC)
    diff_reports: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for net in sorted(tracks_by_net):
        for s_pos, s_neg in DIFF_SUFFIX_PAIRS:
            if net.upper().endswith(s_pos):
                mate_cand = net[: len(net) - len(s_pos)] + s_neg
                mate = next((m for m in tracks_by_net if m.upper() == mate_cand.upper() and m != net), None)
                if not mate:
                    continue
                pk = (min(net, mate), max(net, mate))
                if pk in seen_pairs:
                    continue
                seen_pairs.add(pk)
                ta, tb = tracks_by_net[net], tracks_by_net[mate]
                same_cnt, tot_cnt = 0, 0
                gaps_any: list[float] = []
                for a in ta:
                    sl = math.hypot(a.x2 - a.x1, a.y2 - a.y1)
                    steps = max(1, int(sl / 15.0))
                    for k in range(steps + 1):
                        f = k / steps
                        px, py = a.x1 + (a.x2 - a.x1) * f, a.y1 + (a.y2 - a.y1) * f
                        da = min(_pt_seg_dist(px, py, b.x1, b.y1, b.x2, b.y2) for b in tb)
                        gaps_any.append(da)
                        tot_cnt += 1
                        same = [b for b in tb if b.layer_id == a.layer_id]
                        if same and min(_pt_seg_dist(px, py, b.x1, b.y1, b.x2, b.y2) for b in same) <= 22.0:
                            same_cnt += 1
                gaps_any.sort()
                skew_mil = abs(len_mil[net] - len_mil[mate])
                diff_reports.append(
                    {
                        "pair": f"{net} / {mate}",
                        "len_pos_mm": round(len_mil[net] * MIL_TO_MM, 2),
                        "len_neg_mm": round(len_mil[mate] * MIL_TO_MM, 2),
                        "skew_mm": round(skew_mil * MIL_TO_MM, 3),
                        "skew_mil": round(skew_mil, 1),
                        "vias_pos": vias_by_net[net],
                        "vias_neg": vias_by_net[mate],
                        "min_width_mil": round(min(min_w[net], min_w[mate]), 2),
                        "same_layer_coupled_pct": round(100.0 * same_cnt / max(1, tot_cnt), 1),
                        "median_center_gap_mil": round(gaps_any[len(gaps_any) // 2], 1) if gaps_any else 0.0,
                        "max_center_gap_mil": round(max(gaps_any), 1) if gaps_any else 0.0,
                    }
                )
                break

    # 2. High-speed parallel buses & clocks
    bus_patterns = [
        ("FMC_DATA", re.compile(r"^FMC_D\d+$", re.I)),
        ("FMC_ADDR_CTRL", re.compile(r"^FMC_(A\d+|BA\d+|SD|NBL)", re.I)),
        ("DDR_BUS", re.compile(r"^(DDR|LPDDR)\d*_", re.I)),
        ("QUADSPI", re.compile(r"^(Q|QUAD)SPI_", re.I)),
        ("SDMMC", re.compile(r"^(SDMMC|SDIO)\d*_", re.I)),
        ("RMII_ETH", re.compile(r"^(RMII|ETH)_", re.I)),
        ("SAI_I2S", re.compile(r"^(SAI|I2S)\d*_", re.I)),
        ("SPI_BUS", re.compile(r"^SPI\d*_", re.I)),
    ]
    bus_reports: list[dict[str, Any]] = []
    for bname, pat in bus_patterns:
        bnets = sorted(n for n in len_mil if pat.search(n))
        if len(bnets) < 2:
            continue
        lens = [len_mil[n] * MIL_TO_MM for n in bnets]
        bus_reports.append(
            {
                "bus": bname,
                "net_count": len(bnets),
                "min_mm": round(min(lens), 2),
                "max_mm": round(max(lens), 2),
                "spread_mm": round(max(lens) - min(lens), 2),
                "max_vias": max(vias_by_net[n] for n in bnets),
                "longest_net": max(bnets, key=lambda n: len_mil[n]),
                "shortest_net": min(bnets, key=lambda n: len_mil[n]),
            }
        )

    # 3. Clocks & detour ratios
    clk_re = re.compile(r"(OSC|HSE|XTAL|CLK|SCK|MCLK|SCKI|SDCLK)", re.I)
    clock_reports: list[dict[str, Any]] = []
    for net in sorted(n for n in len_mil if clk_re.search(n)):
        pl = pads_by_net.get(net, [])
        manhattan_mm = 0.0
        if len(pl) >= 2:
            manhattan_mm = max(abs(a.x - b.x) + abs(a.y - b.y) for a in pl for b in pl) * MIL_TO_MM
        act_mm = len_mil[net] * MIL_TO_MM
        detour = round(act_mm / max(1.0, manhattan_mm), 2) if manhattan_mm > 0 else 1.0
        clock_reports.append(
            {
                "net": net,
                "length_mm": round(act_mm, 2),
                "manhattan_mm": round(manhattan_mm, 2),
                "detour_ratio": detour,
                "width_mil": round(min_w[net], 2),
                "vias": vias_by_net[net],
                "layers": sorted(layers_by_net[net]),
            }
        )

    return {
        "view": "timing",
        "diff_pairs": diff_reports,
        "buses": bus_reports,
        "clocks": clock_reports,
    }
