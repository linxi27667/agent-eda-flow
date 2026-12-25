"""High-Speed Commercial-Grade SI & Aesthetics Routing Engine (`v3.21`).

Provides deterministic physical SI & craftsmanship primitives designed to empower AI Agents:
  1. `route_coupled_diff_pairs`: True edge-coupled differential-pair pre-router using an octilinear
     centerline A* solver, exact analytical mitered twin-offset polylines (constant `gap_mil`),
     symmetric paired vias (`via_count_P == via_count_N`), strict `0°/45°/90°` entries, and `135°`
     intra-pair skew matching. Outputs `locked=True` tracks & vias protected with `3W` guard halos.
  2. `route_priority_short_nets`: Direct multi-layer strict-`45°` pre-router for latency/detour-sensitive
     clocks (`SAI1_MCLK`, `SDCLK`, `QSPI_CLK`, etc.) declaring `max_length_mil`.
  3. `route_bus_rivers`: AI-directed parallel bus ribbon router (`parallel_river` shoulder-to-shoulder
     lanes with zero-crossover pin sorting & mitered 45° corners) AND straight matrix trunk router
     (`matrix_hv` for key/LED row/column grids).
  4. `tune_length_groups`: Multi-net high-speed bus length matching (`FMC SDRAM`, `DDR`, `QUADSPI`,
     `SDMMC`, `RMII`) using collision-free multi-wave `135°` octilinear meanders.
  5. `gloss_pcb_tracks`: Post-route commercial glosser that merges split collinear segments and
     straightens sub-pitch staircases / micro-jogs into crisp `0°/45°/90°` runs (0-DRC guaranteed).
  6. `plan_hs_companion_return_vias`: Places stackup-matched `GND` companion return vias within
     `<= 55 mil` of every high-speed signal layer-transition via (`hs_vias_missing_return -> 0`).
  7. `audit_pcb_timing_and_diff_pairs` (`--view timing`) & `audit_pcb_routing_aesthetics` (`--view aesthetics`).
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


@dataclass(frozen=True)
class BusRiverSpec:
    name: str
    nets: tuple[str, ...]
    layer_id: int = 16
    width_mil: float = 5.0
    pitch_mil: float = 11.0
    waypoints_mil: tuple[tuple[float, float], ...] = ()
    clearance_mil: float = 5.0
    grid_trunk_mode: str = "parallel_river"
    lock_tracks: bool = True
    via_od_mil: float | None = None
    via_drill_mil: float | None = None


_OCT_UNITS: tuple[tuple[float, float], ...] = (
    (1.0, 0.0),
    (-1.0, 0.0),
    (0.0, 1.0),
    (0.0, -1.0),
    (0.70710678, 0.70710678),
    (0.70710678, -0.70710678),
    (-0.70710678, 0.70710678),
    (-0.70710678, -0.70710678),
)


def _snap_octilinear_unit(dx: float, dy: float, *, cardinal_only: bool = False) -> tuple[float, float]:
    """Snap an arbitrary 2D direction vector to the closest exact `0°/45°/90°` unit direction."""
    L = math.hypot(dx, dy)
    if L < 1e-6:
        return (1.0, 0.0)
    vx, vy = dx / L, dy / L
    cands = _OCT_UNITS[:4] if cardinal_only else _OCT_UNITS
    return max(cands, key=lambda u: u[0] * vx + u[1] * vy)


def _is_octilinear_seg(a: tuple[float, float], b: tuple[float, float], tol_deg: float = 1.5) -> bool:
    dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
    if math.hypot(dx, dy) < 0.15:
        return True
    ang = math.degrees(math.atan2(dy, dx)) % 45.0
    return min(ang, 45.0 - ang) <= tol_deg


def _enforce_octilinear_poly(pts: list[tuple[float, float]], *, straight_first: bool = False) -> list[tuple[float, float]]:
    """Ensure every segment in `pts` is strictly `0°/45°/90°` by bridging any off-angle chord."""
    clean = _merge_collinear(pts)
    if len(clean) < 2:
        return clean
    out: list[tuple[float, float]] = [clean[0]]
    for nxt in clean[1:]:
        prev = out[-1]
        if math.hypot(nxt[0] - prev[0], nxt[1] - prev[1]) < 0.08:
            continue
        if _is_octilinear_seg(prev, nxt, tol_deg=0.8):
            out.append(nxt)
        else:
            out.extend(_octilinear_bridge(prev, nxt, straight_first=straight_first)[1:])
    return _merge_collinear(out)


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
        ux, uy = _snap_octilinear_unit(toward[0] - pad.x, toward[1] - pad.y)
        return (ux, uy, max(pad.width, pad.height) * 0.5)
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
    return _enforce_octilinear_poly(clean)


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
    max_expansions: int = 8000,
    prefer_layer: int | None = None,
    deadline: float = math.inf,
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
    win_pad = max(36, int(math.hypot(gx - sx, gy - sy) * 0.55) + 24)
    w_x0 = max(1, min(sx, gx) - win_pad)
    w_x1 = min(max_ix - 1, max(sx, gx) + win_pad)
    w_y0 = max(1, min(sy, gy) - win_pad)
    w_y1 = min(max_iy - 1, max(sy, gy) + win_pad)
    l_list = tuple(lid for lid in allowed_layers if lid in {1, 2} or 15 <= lid <= 46) or (1, 2)
    s_lid = start_layer if start_layer in l_list else l_list[0]
    g_lid = goal_layer if goal_layer in l_list else l_list[0]

    cell_cache: dict[tuple[int, int, int], bool] = {}
    mid_cache: dict[tuple[int, int, int], bool] = {}

    def cell_ok(lid: int, ix: int, iy: int) -> bool:
        if ix < w_x0 or iy < w_y0 or ix > w_x1 or iy > w_y1:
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
        if exp % 128 == 0 and monotonic() >= deadline:
            break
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

    # Try single or multi-wave accordion along this segment (up to 16 waves for dense LPDDR4 byte lanes)
    for n_waves in (1, 2, 3, 4, 6, 8, 12, 16):
        per_wave_delta = delta_mil / n_waves
        # A 45-deg trapezoid of height h adds 2 * h * (sqrt(2) - 1) = 0.828427 * h
        h_ideal = per_wave_delta / (2.0 * (math.sqrt(2.0) - 1.0))
        if h_ideal < min_amp and n_waves > 1:
            # Skip excessive wave counts whose amplitude drops below min_amp (prevents overshoot!)
            continue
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
            flat_top = max(4.0, seg.width + clr)
            gap_w = max(4.0, seg.width + clr)
            wave_pitch = 2.0 * h_cand + flat_top + gap_w
            total_span = n_waves * wave_pitch - gap_w
            if total_span >= slen - 10.0:
                continue
            slack = slen - total_span - 10.0
            for frac in (0.5, 0.25, 0.75, 0.12, 0.88):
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
                        added = _polyline_length(pts) - slen
                        if added > delta_mil + max(4.0, delta_mil * 0.2):
                            continue
                        out_segs = [
                            TrackSpec(own_net, seg.layer_id, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), seg.width, seg.locked)
                            for a, b in zip(pts, pts[1:], strict=False)
                        ]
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
        ux, uy = _snap_octilinear_unit(dx_c, dy_c)
        ext = max(pad.width, pad.height) * 0.5
    elif toward is not None:
        ux, uy = _snap_octilinear_unit(toward[0] - pad.x, toward[1] - pad.y)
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
    pair_timeout_s: float = 5.0,
    total_timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Pre-route declared differential pairs as true tight-coupled parallel traces with symmetric vias & skew tuning."""
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    def_vd = via_od_mil if via_od_mil is not None else (14.0 if is_6plus else 24.2)
    def_hd = via_drill_mil if via_drill_mil is not None else (8.0 if is_6plus else 12.1)
    obs = _ObstacleContext(pcb, list(existing_tracks or ()), list(existing_vias or ()), edge_inset_mil=max(16.0, fab_clearance_mil + 10.0))
    total_deadline = monotonic() + max(1.0, float(total_timeout_s))

    # Index existing BGA fanout vias & track tips per net so diff pairs can launch directly from BGA fanout portals!
    ex_vias_by_net: dict[str, list[ViaSpec]] = collections.defaultdict(list)
    for ev in existing_vias or ():
        if ev.net:
            ex_vias_by_net[ev.net].append(ev)
    ex_tracks_by_net: dict[str, list[TrackSpec]] = collections.defaultdict(list)
    for et in existing_tracks or ():
        if et.net:
            ex_tracks_by_net[et.net].append(et)

    def _resolve_bga_portal_pad(pad: PcbPad, net: str, allowed_l_set: set[int]) -> PcbPad:
        """If `pad` already has a BGA fanout via or outer escape tip in `existing_tracks`/`existing_vias`, use it."""
        # Prefer an existing same-net outer-escape track tip (furthest endpoint of track touching this pad)
        best_tip: tuple[float, int, float, float] | None = None
        for et in ex_tracks_by_net.get(net, ()):
            if et.layer_id != pad.layer_id or et.layer_id not in allowed_l_set:
                continue
            d1 = math.hypot(et.x1 - pad.x, et.y1 - pad.y)
            d2 = math.hypot(et.x2 - pad.x, et.y2 - pad.y)
            if d1 <= 2.5 or d2 <= 2.5:
                tx, ty = (et.x2, et.y2) if d1 <= d2 else (et.x1, et.y1)
                # Walk 1 extra hop for 2-segment Ring-1 staggered escapes
                for et2 in ex_tracks_by_net.get(net, ()):
                    if et2 is et or et2.layer_id != et.layer_id:
                        continue
                    if math.hypot(et2.x1 - tx, et2.y1 - ty) <= 1.0:
                        tx, ty = et2.x2, et2.y2
                    elif math.hypot(et2.x2 - tx, et2.y2 - ty) <= 1.0:
                        tx, ty = et2.x1, et2.y1
                dist_p = math.hypot(tx - pad.x, ty - pad.y)
                if dist_p >= 12.0 and (best_tip is None or dist_p > best_tip[0]):
                    best_tip = (dist_p, et.layer_id, tx, ty)
        # Check if an existing BGA fanout via sits within 32 mil of this pad (e.g., Ring 1+ dogbone/VIPPO via!)
        near_vias = sorted(
            (
                (math.hypot(v.x - pad.x, v.y - pad.y), v)
                for v in ex_vias_by_net.get(net, ())
                if math.hypot(v.x - pad.x, v.y - pad.y) <= 32.0
            ),
            key=lambda kv: kv[0],
        )
        if near_vias:
            vv = near_vias[0][1]
            return PcbPad(
                num=f"{pad.num}_V",
                elem_id=f"{pad.elem_id}_V",
                net=net,
                layer_id=12,
                x=vv.x,
                y=vv.y,
                width=vv.via_d,
                height=vv.via_d,
                hole_d=vv.hole_d,
            )
        if best_tip is not None:
            _d, t_lid, tx, ty = best_tip
            return PcbPad(
                num=f"{pad.num}_E",
                elem_id=f"{pad.elem_id}_E",
                net=net,
                layer_id=t_lid,
                x=tx,
                y=ty,
                width=pad.width,
                height=pad.height,
                hole_d=0.0,
            )
        return pad

    new_tracks: list[TrackSpec] = []
    new_vias: list[ViaSpec] = []
    routed_nets: set[str] = set()
    pair_reports: list[dict[str, Any]] = []

    for spec in pairs:
        if monotonic() >= total_deadline:
            pair_reports.append({"pair": f"{spec.pos_net}/{spec.neg_net}", "routed": False, "reason": "total_timeout_budget_reached"})
            continue
        pair_deadline = min(total_deadline, monotonic() + max(0.5, float(pair_timeout_s)))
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
        eff_clr = max(fab_clearance_mil + 0.35, 3.85 if is_6plus else 6.4)
        pad_lids = {p.layer_id for p in (*all_pos_pads, *all_neg_pads) if p.layer_id in cu_layers}
        allowed_l = tuple(dict.fromkeys([*(lid for lid in spec.layers if lid in cu_layers), *sorted(pad_lids)])) or (1, 16, 2)
        allowed_l_set = set(allowed_l)
        inner_allowed_l = tuple(lid for lid in allowed_l if 15 <= lid <= 46)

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
                    ux, uy = _snap_octilinear_unit(nx1, ny1)
                else:
                    ux, uy = _snap_octilinear_unit(toward[0] - mx, toward[1] - my)
                pad_ext = max(pp.width, pp.height, np_.width, np_.height) * 0.5
            else:
                ux, uy, pad_ext = _pad_outward_axis(pp, (hc_x, hc_y), toward)
                if abs(ux) < 1e-3 and abs(uy) < 1e-3:
                    ux, uy = _snap_octilinear_unit(toward[0] - mx, toward[1] - my)
                pdx, pdy = np_.x - pp.x, np_.y - pp.y
                pL = math.hypot(pdx, pdy)
                if pL >= 10.0 and abs(ux * pdx + uy * pdy) > 0.7 * pL:
                    nx1, ny1 = -pdy / pL, pdx / pL
                    if nx1 * (toward[0] - mx) + ny1 * (toward[1] - my) < 0.0:
                        nx1, ny1 = -nx1, -ny1
                    ux, uy = _snap_octilinear_unit(nx1, ny1)
                    pad_ext = max(pp.width, pp.height, np_.width, np_.height) * 0.5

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
                pa_pos = _resolve_bga_portal_pad(nd_a.pos_out, spec.pos_net, allowed_l_set)
                pa_neg = _resolve_bga_portal_pad(nd_a.neg_out, spec.neg_net, allowed_l_set)
                pb_pos = _resolve_bga_portal_pad(nd_b.pos_in, spec.pos_net, allowed_l_set)
                pb_neg = _resolve_bga_portal_pad(nd_b.neg_in, spec.neg_net, allowed_l_set)

                # Pick compatible starting/ending layers (if both pads are BGA via portals on layer 12, prefer an open inner signal layer!)
                pref_inner = inner_allowed_l[0] if inner_allowed_l else allowed_l[0]
                sa_lid = (
                    pref_inner
                    if (pa_pos.layer_id == 12 and pa_neg.layer_id == 12)
                    else (pa_pos.layer_id if pa_pos.layer_id in allowed_l else (pa_neg.layer_id if pa_neg.layer_id in allowed_l else allowed_l[0]))
                )
                sb_lid = (
                    pref_inner
                    if (pb_pos.layer_id == 12 and pb_neg.layer_id == 12)
                    else (pb_pos.layer_id if pb_pos.layer_id in allowed_l else (pb_neg.layer_id if pb_neg.layer_id in allowed_l else allowed_l[0]))
                )
                mid_b = (0.5 * (pb_pos.x + pb_neg.x), 0.5 * (pb_pos.y + pb_neg.y))
                mid_a = (0.5 * (pa_pos.x + pa_neg.x), 0.5 * (pa_pos.y + pa_neg.y))
                s_neck, s_xy, (s_ux, s_uy) = _gather_point(nd_a, pa_pos, pa_neg, mid_b, sa_lid)
                t_neck, t_xy, (t_ux, t_uy) = _gather_point(nd_b, pb_pos, pb_neg, mid_a, sb_lid)

                # Honor Agent's declared inner layers (L3=16, L4=17, L6=19, etc.) as clean stripline highways!
                layer_attempts: list[tuple[tuple[int, ...], float, int | None]] = []
                pref_inner_first = bool(spec.layers and spec.layers[0] >= 15 and spec.layers[0] in allowed_l)
                if pref_inner_first:
                    l_in = spec.layers[0]
                    layer_attempts.append((tuple(dict.fromkeys([sa_lid, l_in, sb_lid])), 55.0, l_in))
                    if sa_lid == sb_lid:
                        layer_attempts.append(((sa_lid,), 220.0, None))
                else:
                    if sa_lid == sb_lid:
                        layer_attempts.append(((sa_lid,), 220.0, None))
                    for l_in in inner_allowed_l[:2]:
                        layer_attempts.append((tuple(dict.fromkeys([sa_lid, l_in, sb_lid])), 55.0, l_in))
                layer_attempts.append((allowed_l, 140.0, None))

                hop_accepted: tuple[list[TrackSpec], list[ViaSpec]] | None = None
                for l_try, v_pen, pref_l in layer_attempts:
                    if monotonic() >= pair_deadline:
                        last_fail_reason = "pair_timeout_budget_reached"
                        break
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
                        max_expansions=5000,
                        prefer_layer=pref_l,
                        deadline=pair_deadline,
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
                                strict_pts = _enforce_octilinear_poly(pts_e)
                                for a, b in zip(strict_pts, strict_pts[1:], strict=False):
                                    if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1:
                                        _ht.append(TrackSpec(net_e, lid_e, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), width_e, True))

                            tip_clr = w * 0.5 + fab_clearance_mil + 3.0

                            def _safe_pair_tip(
                                pad_t: PcbPad,
                                mate_t: PcbPad,
                                host_t: tuple[float, float],
                                gx_u: float,
                                gy_u: float,
                                tw_t: tuple[float, float],
                                _tc: float = tip_clr,
                            ) -> tuple[float, float]:
                                cand = _pad_tip_point(pad_t, host_t, _tc, tw_t)
                                mdx, mdy = mate_t.x - pad_t.x, mate_t.y - pad_t.y
                                mlen = math.hypot(mdx, mdy)
                                cdx, cdy = cand[0] - pad_t.x, cand[1] - pad_t.y
                                clen = math.hypot(cdx, cdy)
                                if mlen >= 8.0 and clen >= 1.0 and abs((cdx * mdx + cdy * mdy) / (clen * mlen)) > 0.7:
                                    ext_u = (pad_t.width * 0.5) if abs(gx_u) >= abs(gy_u) else (pad_t.height * 0.5)
                                    return (round(pad_t.x + gx_u * (ext_u + _tc), 2), round(pad_t.y + gy_u * (ext_u + _tc), 2))
                                return cand

                            pa_pos_tip = _safe_pair_tip(pa_pos, pa_neg, nd_a.pos_host_xy, s_ux, s_uy, mid_b)
                            pa_neg_tip = _safe_pair_tip(pa_neg, pa_pos, nd_a.neg_host_xy, s_ux, s_uy, mid_b)
                            pb_pos_tip = _safe_pair_tip(pb_pos, pb_neg, nd_b.pos_host_xy, t_ux, t_uy, mid_a)
                            pb_neg_tip = _safe_pair_tip(pb_neg, pb_pos, nd_b.neg_host_xy, t_ux, t_uy, mid_a)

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

        # Exact 100% electrical connectivity proof across EVERY pad of BOTH pos_net and neg_net
        # (including any pre-existing BGA fanout tracks/vias connected to the pair!)
        if all_hops_ok and pair_tracks_cand:
            check_tracks_p = list(ex_tracks_by_net.get(spec.pos_net, ())) + pair_tracks_cand
            check_vias_p = list(ex_vias_by_net.get(spec.pos_net, ())) + pair_vias_cand
            check_tracks_n = list(ex_tracks_by_net.get(spec.neg_net, ())) + pair_tracks_cand
            check_vias_n = list(ex_vias_by_net.get(spec.neg_net, ())) + pair_vias_cand
            if not (
                _verify_net_connected(pcb, spec.pos_net, check_tracks_p, check_vias_p)
                and _verify_net_connected(pcb, spec.neg_net, check_tracks_n, check_vias_n)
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
    total_timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Pre-route latency/detour-critical 2-pin/3-pin clocks (`(net, width, layers, clr, max_len_mil)`)."""
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    vd = via_od_mil if via_od_mil is not None else (14.0 if is_6plus else 24.2)
    hd = via_drill_mil if via_drill_mil is not None else (8.0 if is_6plus else 12.1)
    obs = _ObstacleContext(pcb, list(existing_tracks or ()), list(existing_vias or ()), edge_inset_mil=max(16.0, fab_clearance_mil + 10.0))
    total_deadline = monotonic() + max(1.0, float(total_timeout_s))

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
        if monotonic() >= total_deadline:
            reports.append({"net": net, "routed": False, "reason": "timeout_budget_reached"})
            continue
        net_deadline = min(total_deadline, monotonic() + 4.0)
        plist = pads_by_net.get(net, [])
        if len(plist) < 2 or len(plist) > 4:
            continue
        allowed_l = tuple(lid for lid in layers if lid in cu_layers) or (1, 16, 2)
        eff_clr = max(fab_clearance_mil + 0.35, 3.85 if is_6plus else 6.4)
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
        inner_l_clk = next((lid for lid in allowed_l if 15 <= lid <= 46), None)
        for pa, pb in zip(ordered_p, ordered_p[1:], strict=False):
            sa = pa.layer_id if pa.layer_id in allowed_l else allowed_l[0]
            sb = pb.layer_id if pb.layer_id in allowed_l else allowed_l[0]
            esc_a = _pad_escape_point(pcb, pa, obs, w, {net}, fab_clearance_mil, toward=(pb.x, pb.y))
            esc_b = _pad_escape_point(pcb, pb, obs, w, {net}, fab_clearance_mil, toward=(pa.x, pa.y))
            hop_dist = math.hypot(pb.x - pa.x, pb.y - pa.y)
            use_inner_stripline = is_6plus and inner_l_clk is not None and hop_dist >= 600.0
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
                via_penalty=45.0 if use_inner_stripline else 95.0,
                max_expansions=5000,
                prefer_layer=inner_l_clk if use_inner_stripline else None,
                deadline=net_deadline,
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
                clean_r = _enforce_octilinear_poly(rpts)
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


def build_lpddr4_length_groups(
    net_names: list[str] | set[str],
    *,
    byte_skew_mil: float = 25.0,
    ca_skew_mil: float = 25.0,
) -> list[LengthGroupSpec]:
    """Auto-partition 16-bit (or 32-bit) LPDDR4 nets into Byte-lane and CLK+CA length-matching groups."""
    byte_buckets: dict[tuple[str, int], list[str]] = collections.defaultdict(list)
    ca_buckets: dict[str, list[str]] = collections.defaultdict(list)
    dq_re = re.compile(r"^((?:LP)?DDR\d*_(?:CH\d+_)?)DQ(\d+)$", re.IGNORECASE)
    dqs_re = re.compile(r"^((?:LP)?DDR\d*_(?:CH\d+_)?)DQS(\d*)(?:_[PNTC]|[PNTC])$", re.IGNORECASE)
    dm_re = re.compile(r"^((?:LP)?DDR\d*_(?:CH\d+_)?)DM[I]?(\d*)$", re.IGNORECASE)
    ca_re = re.compile(r"^((?:LP)?DDR\d*_(?:CH\d+_)?)((?:CL?K\d*(?:_[PNTC]|[PNTC])?)|(?:CA\d+))$", re.IGNORECASE)

    for raw in sorted(set(net_names)):
        s = (raw or "").strip()
        if not s:
            continue
        m_dq = dq_re.match(s)
        if m_dq:
            pref = m_dq.group(1).upper().rstrip("_")
            byte_buckets[(pref, int(m_dq.group(2)) // 8)].append(s)
            continue
        m_dqs = dqs_re.match(s)
        if m_dqs:
            pref = m_dqs.group(1).upper().rstrip("_")
            b_idx = int(m_dqs.group(2)) if m_dqs.group(2) else 0
            byte_buckets[(pref, b_idx)].append(s)
            continue
        m_dm = dm_re.match(s)
        if m_dm:
            pref = m_dm.group(1).upper().rstrip("_")
            b_idx = int(m_dm.group(2)) if m_dm.group(2) else 0
            byte_buckets[(pref, b_idx)].append(s)
            continue
        m_ca = ca_re.match(s)
        if m_ca:
            pref = m_ca.group(1).upper().rstrip("_")
            ca_buckets[pref].append(s)

    groups: list[LengthGroupSpec] = []
    for (pref, b_idx), bnets in sorted(byte_buckets.items()):
        if len(bnets) >= 2:
            dqs_ref = next((n for n in bnets if "DQS" in n.upper() and (n.upper().endswith(("_P", "_T", "P", "T")))), None)
            groups.append(
                LengthGroupSpec(
                    name=f"{pref}_BYTE{b_idx}",
                    nets=tuple(bnets),
                    max_skew_mil=byte_skew_mil,
                    ref_net=dqs_ref,
                )
            )
    for pref, cnets in sorted(ca_buckets.items()):
        if len(cnets) >= 2:
            clk_ref = next((n for n in cnets if ("CLK" in n.upper() or "CK" in n.upper()) and (n.upper().endswith(("_P", "_T", "P", "T")))), None)
            groups.append(
                LengthGroupSpec(
                    name=f"{pref}_CA_CLK",
                    nets=tuple(cnets),
                    max_skew_mil=ca_skew_mil,
                    ref_net=clk_ref,
                )
            )
    return groups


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
                    "new_spread_mil": round(old_spread, 2),
                    "converged": True,
                    "tuned_nets": 0,
                }
            )
            continue

        # Standard meander tuning can only lengthen traces; never clamp target below the longest trace in the lane
        # unless max_length_mil forces an upper bound.
        max_len_now = max(lens_before.values())
        if grp.ref_net and grp.ref_net in lens_before and lens_before[grp.ref_net] >= max_len_now - grp.max_skew_mil:
            target_len = max(lens_before[grp.ref_net], max_len_now)
        else:
            target_len = max_len_now
        if grp.max_length_mil is not None:
            target_len = min(target_len, grp.max_length_mil)

        tuned_cnt = 0
        obs = _ObstacleContext(pcb, cur_tracks, vias, edge_inset_mil=18.0)
        eff_tol = min(grp.max_skew_mil * 0.75, max(2.5, grp.max_skew_mil * 0.5))
        eff_min_amp = 4.0 if grp.max_skew_mil <= 35.0 else 7.0
        for net_k in sorted(grp_nets, key=lambda n: lens_before[n]):
            deficit = target_len - _net_len(cur_tracks, net_k)
            if deficit <= eff_tol:
                continue
            net_added = 0.0
            for _pass in range(16):
                cur_def = target_len - _net_len(cur_tracks, net_k)
                if cur_def <= eff_tol:
                    break
                idxs = sorted(
                    (i for i, t in enumerate(cur_tracks) if t.net == net_k and not t.locked),
                    key=lambda i: -math.hypot(cur_tracks[i].x2 - cur_tracks[i].x1, cur_tracks[i].y2 - cur_tracks[i].y1),
                )
                did_add = False
                for idx_s in idxs:
                    seg = cur_tracks[idx_s]
                    m_segs, added = _meander_segment_chain(
                        seg, cur_def, obs, net_k, clr=clearance_mil, max_amp=42.0, min_amp=eff_min_amp
                    )
                    if added > 1.0:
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
                "new_spread_mil": round(new_spread, 2),
                "converged": new_spread <= grp.max_skew_mil,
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
    clr = clearance_mil if clearance_mil is not None else (4.7 if is_6plus else 6.6)
    hole_gap = 9.2 if is_6plus else 12.2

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
    radii = (20.0, 24.0, 29.0, 35.0, 42.0, 50.0, 60.0, 75.0, 95.0, 115.0) if is_6plus else (34.0, 44.0, 56.0, 72.0, 92.0, 115.0)
    angles = tuple(k * (math.pi / 12.0) for k in range(24))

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


def route_bus_rivers(
    pcb: ParsedPcb,
    rivers: list[BusRiverSpec],
    *,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    fab_clearance_mil: float = 4.5,
    via_od_mil: float | None = None,
    via_drill_mil: float | None = None,
    total_timeout_s: float = 20.0,
) -> dict[str, Any]:
    """AI-directed parallel bus ribbon router (`parallel_river`) & matrix grid spine router (`matrix_hv`).

    Allows the Agent to specify ordered buses (`FADER_CH0..7`, `SDMMC1_*`, `QUADSPI_*`, `KEY_ROW0..3`)
    so related nets flow shoulder-to-shoulder on one layer with strict `0°/45°/90°` corners instead of
    scattering across layers in greedy autorouter spaghetti.
    """
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    def_vd = via_od_mil if via_od_mil is not None else (14.0 if is_6plus else 24.2)
    def_hd = via_drill_mil if via_drill_mil is not None else (8.0 if is_6plus else 12.1)
    total_deadline = monotonic() + max(1.0, float(total_timeout_s))
    obs = _ObstacleContext(
        pcb,
        list(existing_tracks or ()),
        list(existing_vias or ()),
        edge_inset_mil=max(16.0, fab_clearance_mil + 10.0),
    )

    pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net[p.net].append(p)

    new_tracks: list[TrackSpec] = []
    new_vias: list[ViaSpec] = []
    routed_nets: set[str] = set()
    river_reports: list[dict[str, Any]] = []

    def _emit_strict(
        net_k: str,
        lid_k: int,
        pts_k: list[tuple[float, float]],
        w_k: float,
        locked_k: bool,
    ) -> list[TrackSpec]:
        strict = _enforce_octilinear_poly(pts_k)
        return [
            TrackSpec(net_k, lid_k, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_k, locked_k)
            for a, b in zip(strict, strict[1:], strict=False)
            if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.15
        ]

    def _validate_lane(
        net_k: str,
        lane_t: list[TrackSpec],
        lane_v: list[ViaSpec],
        clr_k: float,
        allowed_l: tuple[int, ...],
    ) -> bool:
        if not lane_t:
            return False
        for vv in lane_v:
            if not obs.via_clear(vv.x, vv.y, vv.via_d, vv.hole_d, {net_k}, clr=clr_k, layers=allowed_l):
                return False
        for i_v, va in enumerate(lane_v):
            for vb in lane_v[i_v + 1 :]:
                if math.hypot(va.x - vb.x, va.y - vb.y) < max((va.via_d + vb.via_d) / 2.0 + fab_clearance_mil, (va.hole_d + vb.hole_d) / 2.0 + 10.0):
                    return False
        for tt in lane_t:
            if not obs.seg_clear(tt.x1, tt.y1, tt.x2, tt.y2, tt.layer_id, tt.width, {net_k}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=clr_k):
                return False
        return _verify_net_connected(pcb, net_k, lane_t, lane_v)

    def _connect_pad_to_layer_pt(
        net_k: str,
        pad: PcbPad,
        target_xy: tuple[float, float],
        target_lid: int,
        w_k: float,
        clr_k: float,
        vd_k: float,
        hd_k: float,
        locked_k: bool,
        allowed_l: tuple[int, ...],
    ) -> tuple[list[TrackSpec], list[ViaSpec]] | None:
        """Connect a pad cleanly to `target_xy` on `target_lid` with 0 vias if same-layer/THT or 1 via otherwise."""
        p_lid = pad.layer_id
        if p_lid == 12 or p_lid == target_lid:
            esc = _pad_escape_point(pcb, pad, obs, w_k, {net_k}, fab_clearance_mil, toward=target_xy)
            for sf in (False, True):
                pts = _merge_collinear([(pad.x, pad.y), esc, *_octilinear_bridge(esc, target_xy, straight_first=sf)[1:]])
                segs = _emit_strict(net_k, target_lid, pts, w_k, locked_k)
                if segs and all(
                    obs.seg_clear(s.x1, s.y1, s.x2, s.y2, target_lid, w_k, {net_k}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=clr_k)
                    for s in segs
                ):
                    return (segs, [])
            # Fallback: try direct bridge without escape stub (e.g. THT pad or open passive)
            for sf in (False, True):
                segs = _emit_strict(net_k, target_lid, _octilinear_bridge((pad.x, pad.y), target_xy, straight_first=sf), w_k, locked_k)
                if segs and all(
                    obs.seg_clear(s.x1, s.y1, s.x2, s.y2, target_lid, w_k, {net_k}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=clr_k)
                    for s in segs
                ):
                    return (segs, [])
            return None

        # SMD pad on another layer: escape short on `p_lid`, drop 1 clean via, bridge on `target_lid`
        esc = _pad_escape_point(pcb, pad, obs, w_k, {net_k}, fab_clearance_mil, toward=target_xy)
        dx_t, dy_t = target_xy[0] - esc[0], target_xy[1] - esc[1]
        ux, uy = _snap_octilinear_unit(dx_t, dy_t)
        nx, ny = -uy, ux
        via_cands: list[tuple[float, float]] = [
            target_xy,
            esc,
            (round(esc[0] + ux * 18.0, 2), round(esc[1] + uy * 18.0, 2)),
            (round(esc[0] + ux * 30.0, 2), round(esc[1] + uy * 30.0, 2)),
            (round(esc[0] + ux * 18.0 + nx * 16.0, 2), round(esc[1] + uy * 18.0 + ny * 16.0, 2)),
            (round(esc[0] + ux * 18.0 - nx * 16.0, 2), round(esc[1] + uy * 18.0 - ny * 16.0, 2)),
            (round(target_xy[0] - ux * 18.0, 2), round(target_xy[1] - uy * 18.0, 2)),
            (round(target_xy[0] + nx * 18.0, 2), round(target_xy[1] + ny * 18.0, 2)),
            (round(target_xy[0] - nx * 18.0, 2), round(target_xy[1] - ny * 18.0, 2)),
        ]
        for vx, vy in via_cands:
            if not obs.via_clear(vx, vy, vd_k, hd_k, {net_k}, clr=clr_k, layers=allowed_l):
                continue
            for sf1 in (False, True):
                s1 = _emit_strict(net_k, p_lid, _merge_collinear([(pad.x, pad.y), esc, *_octilinear_bridge(esc, (vx, vy), straight_first=sf1)[1:]]), w_k, locked_k)
                if not all(obs.seg_clear(s.x1, s.y1, s.x2, s.y2, p_lid, w_k, {net_k}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=clr_k) for s in s1):
                    continue
                for sf2 in (False, True):
                    s2 = _emit_strict(net_k, target_lid, _octilinear_bridge((vx, vy), target_xy, straight_first=sf2), w_k, locked_k)
                    if all(obs.seg_clear(s.x1, s.y1, s.x2, s.y2, target_lid, w_k, {net_k}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=clr_k) for s in s2):
                        return (s1 + s2, [ViaSpec(net_k, vx, vy, vd_k, hd_k, locked_k)])
        return None

    for spec in rivers:
        if monotonic() >= total_deadline:
            river_reports.append({"river": spec.name, "mode": spec.grid_trunk_mode, "routed_nets": 0, "total_nets": len(spec.nets), "rolled_back": True, "reason": "timeout_budget_reached"})
            continue
        lid = spec.layer_id if spec.layer_id in cu_layers else (16 if 16 in cu_layers else 1)
        w = max(3.5, float(spec.width_mil))
        pitch = max(w + fab_clearance_mil + 0.5, float(spec.pitch_mil))
        eff_clr = max(fab_clearance_mil + 0.35, float(spec.clearance_mil))
        vd = float(spec.via_od_mil) if spec.via_od_mil is not None else def_vd
        hd = float(spec.via_drill_mil) if spec.via_drill_mil is not None else def_hd
        allowed_l = tuple(dict.fromkeys([lid, 1, 2, *(l_i for l_i in cu_layers if 15 <= l_i <= 46)]))
        valid_nets = [n for n in spec.nets if n not in routed_nets and len(pads_by_net.get(n, ())) >= 2]
        if not valid_nets:
            river_reports.append({"river": spec.name, "mode": spec.grid_trunk_mode, "routed_nets": 0, "total_nets": len(spec.nets)})
            continue

        river_routed: list[str] = []
        river_tracks: list[TrackSpec] = []
        river_vias: list[ViaSpec] = []
        saved_obs = obs
        obs = _ObstacleContext(
            pcb,
            list(existing_tracks or ()) + new_tracks,
            list(existing_vias or ()) + new_vias,
            edge_inset_mil=max(16.0, fab_clearance_mil + 10.0),
        )

        if spec.grid_trunk_mode == "matrix_hv":
            # Crisp straight row/column spine with perpendicular taps for switch/LED matrices!
            for net_k in valid_nets:
                plist = list(pads_by_net[net_k])
                # Discover largest tightly collinear pad cluster (<= 45 mil minor spread) across H vs V!
                best_h = max(
                    ([p for p in plist if abs(p.y - ref_p.y) <= 45.0] for ref_p in plist),
                    key=lambda g: (len(g), (max(p.x for p in g) - min(p.x for p in g)) if g else 0.0),
                )
                best_v = max(
                    ([p for p in plist if abs(p.x - ref_p.x) <= 45.0] for ref_p in plist),
                    key=lambda g: (len(g), (max(p.y for p in g) - min(p.y for p in g)) if g else 0.0),
                )
                h_span = (max(p.x for p in best_h) - min(p.x for p in best_h)) if len(best_h) >= 2 else 0.0
                v_span = (max(p.y for p in best_v) - min(p.y for p in best_v)) if len(best_v) >= 2 else 0.0
                horiz = (len(best_h), h_span) >= (len(best_v), v_span)
                if horiz and len(best_h) >= 2:
                    spine_pads = sorted(best_h, key=lambda p: p.x)
                    spine_ids = {id(p) for p in spine_pads}
                    tail_pads = [p for p in plist if id(p) not in spine_ids]
                    med_minor = sum(p.y for p in spine_pads) / len(spine_pads)
                    min_m, max_m = spine_pads[0].x, spine_pads[-1].x
                elif (not horiz) and len(best_v) >= 2:
                    spine_pads = sorted(best_v, key=lambda p: p.y)
                    spine_ids = {id(p) for p in spine_pads}
                    tail_pads = [p for p in plist if id(p) not in spine_ids]
                    med_minor = sum(p.x for p in spine_pads) / len(spine_pads)
                    min_m, max_m = spine_pads[0].y, spine_pads[-1].y
                else:
                    continue

                lane_committed = False
                for off in (0.0, 14.0, -14.0, 26.0, -26.0, 38.0, -38.0, 52.0, -52.0):
                    spine_c = round(med_minor + off, 2)
                    p_start = (round(min_m, 2), spine_c) if horiz else (spine_c, round(min_m, 2))
                    p_end = (round(max_m, 2), spine_c) if horiz else (spine_c, round(max_m, 2))
                    if not obs.seg_clear(p_start[0], p_start[1], p_end[0], p_end[1], lid, w, {net_k}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr):
                        continue
                    cand_t: list[TrackSpec] = _emit_strict(net_k, lid, [p_start, p_end], w, spec.lock_tracks)
                    cand_v: list[ViaSpec] = []
                    taps_ok = True
                    spine_anchors: list[tuple[float, float]] = [p_start, p_end]
                    for sp in spine_pads:
                        tap_pt = (round(sp.x, 2), spine_c) if horiz else (spine_c, round(sp.y, 2))
                        spine_anchors.append(tap_pt)
                        conn = _connect_pad_to_layer_pt(net_k, sp, tap_pt, lid, w, eff_clr, vd, hd, spec.lock_tracks, allowed_l)
                        if conn is None:
                            taps_ok = False
                            break
                        cand_t.extend(conn[0])
                        cand_v.extend(conn[1])
                    if not taps_ok:
                        continue
                    # Connect distant tail pads (MCU pin + pull-ups) via clean multi-layer A* to closest spine point!
                    for tp in tail_pads:
                        anchor_pt = min(spine_anchors, key=lambda pt: math.hypot(pt[0] - tp.x, pt[1] - tp.y))
                        tp_lid = tp.layer_id if tp.layer_id in allowed_l else allowed_l[0]
                        esc_tp = _pad_escape_point(pcb, tp, obs, w, {net_k}, fab_clearance_mil, toward=anchor_pt)
                        ch_t = _route_bundle_centerline_astar(
                            obs, esc_tp, anchor_pt, tp_lid, lid,
                            allowed_layers=allowed_l, bundle_width=w + 1.0, own_nets={net_k},
                            clr=eff_clr, via_od=vd, via_drill=hd, grid_mil=12.0 if is_6plus else 16.0, via_penalty=110.0, prefer_layer=lid,
                        )
                        if not ch_t or len(ch_t) < 2:
                            taps_ok = False
                            break
                        runs_t: list[tuple[int, list[tuple[float, float]]]] = []
                        for l_c, wx, wy in ch_t:
                            if not runs_t or runs_t[-1][0] != l_c:
                                runs_t.append((l_c, [(wx, wy)]))
                            else:
                                runs_t[-1][1].append((wx, wy))
                        runs_t[0] = (runs_t[0][0], _merge_collinear([(tp.x, tp.y), esc_tp, *_octilinear_bridge(esc_tp, runs_t[0][1][0])[1:], *runs_t[0][1][1:]]))
                        runs_t[-1] = (runs_t[-1][0], _merge_collinear([*runs_t[-1][1][:-1], *_octilinear_bridge(runs_t[-1][1][-1], anchor_pt)]))
                        for ri, (l_r, rpts) in enumerate(runs_t):
                            cand_t.extend(_emit_strict(net_k, l_r, rpts, w, spec.lock_tracks))
                            if ri + 1 < len(runs_t):
                                vx, vy = _enforce_octilinear_poly(rpts)[-1]
                                cand_v.append(ViaSpec(net_k, round(vx, 2), round(vy, 2), vd, hd, spec.lock_tracks))
                    if taps_ok and _validate_lane(net_k, cand_t, cand_v, eff_clr, allowed_l):
                        for tt in cand_t:
                            obs.add_track(tt)
                            river_tracks.append(tt)
                        for vv in cand_v:
                            obs.add_via(vv)
                            river_vias.append(vv)
                        river_routed.append(net_k)
                        lane_committed = True
                        break
                if not lane_committed:
                    continue
        else:
            # Parallel Bus Ribbon (`parallel_river`): route a shared octilinear spine, sort lanes cleanly to
            # avoid crossovers, and offset N shoulder-to-shoulder lanes on `lid`!
            bus_items: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = []
            # Discover global start/end clusters from the pair of furthest pads on each net
            raw_pairs: list[tuple[str, PcbPad, PcbPad, list[PcbPad]]] = []
            for net_k in valid_nets:
                plist = list(pads_by_net[net_k])
                if len(plist) > 4:
                    continue
                pa, pb = max(((a, b) for i, a in enumerate(plist) for b in plist[i + 1 :]), key=lambda ab: math.hypot(ab[0].x - ab[1].x, ab[0].y - ab[1].y))
                extras = [p for p in plist if p is not pa and p is not pb]
                raw_pairs.append((net_k, pa, pb, extras))
            if not raw_pairs:
                river_reports.append({"river": spec.name, "mode": "parallel_river", "routed_nets": 0, "total_nets": len(spec.nets)})
                continue
            # Consistently orient (start -> end) along the first net's direction
            ref_a, ref_b = raw_pairs[0][1], raw_pairs[0][2]
            for net_k, pa, pb, extras in raw_pairs:
                d_keep = math.hypot(pa.x - ref_a.x, pa.y - ref_a.y) + math.hypot(pb.x - ref_b.x, pb.y - ref_b.y)
                d_flip = math.hypot(pb.x - ref_a.x, pb.y - ref_a.y) + math.hypot(pa.x - ref_b.x, pa.y - ref_b.y)
                bus_items.append((net_k, pa, pb, extras) if d_keep <= d_flip else (net_k, pb, pa, extras))

            n_lanes = len(bus_items)
            s_cx = sum(it[1].x for it in bus_items) / n_lanes
            s_cy = sum(it[1].y for it in bus_items) / n_lanes
            e_cx = sum(it[2].x for it in bus_items) / n_lanes
            e_cy = sum(it[2].y for it in bus_items) / n_lanes

            # Pull start/end spine anchors ~45 mil inward toward each other so pad fan-ins have clean breathing room
            flow_d = max(1e-3, math.hypot(e_cx - s_cx, e_cy - s_cy))
            fux, fuy = (e_cx - s_cx) / flow_d, (e_cy - s_cy) / flow_d
            trim = min(55.0, flow_d * 0.16)
            spine_s = (round(s_cx + fux * trim, 2), round(s_cy + fuy * trim, 2))
            spine_e = (round(e_cx - fux * trim, 2), round(e_cy - fuy * trim, 2))

            spine_pts: list[tuple[float, float]] | None = None
            if spec.waypoints_mil:
                raw_wp = [spine_s, *[(round(x, 2), round(y, 2)) for x, y in spec.waypoints_mil], spine_e]
                spine_pts = _enforce_octilinear_poly(raw_wp)
            else:
                bundle_w = max(w + 2.0, (n_lanes - 1) * pitch + w + 2.0)
                ch_sp = _route_bundle_centerline_astar(
                    obs,
                    spine_s,
                    spine_e,
                    lid,
                    lid,
                    allowed_layers=(lid,),
                    bundle_width=bundle_w,
                    own_nets=set(valid_nets),
                    clr=eff_clr,
                    via_od=vd,
                    via_drill=hd,
                    grid_mil=16.0 if is_6plus else 20.0,
                    via_penalty=500.0,
                    max_expansions=6000,
                    deadline=total_deadline,
                )
                if ch_sp and len(ch_sp) >= 2:
                    spine_pts = _enforce_octilinear_poly([(wx, wy) for _l, wx, wy in ch_sp])

            if spine_pts and len(spine_pts) >= 2:
                # Zero-crossover lane sort by left-normal projection of start/end pads
                sdx = spine_pts[1][0] - spine_pts[0][0]
                sdy = spine_pts[1][1] - spine_pts[0][1]
                sL = max(1e-3, math.hypot(sdx, sdy))
                lnx, lny = -sdy / sL, sdx / sL
                bus_items.sort(key=lambda it: (it[1].x - s_cx) * lnx + (it[1].y - s_cy) * lny)

                for k_lane, (net_k, pa, pb, extras) in enumerate(bus_items):
                    off_k = (k_lane - 0.5 * (n_lanes - 1)) * pitch
                    lane_poly = _enforce_octilinear_poly(_offset_polyline(spine_pts, off_k))
                    if len(lane_poly) < 2:
                        continue
                    trunk_segs = _emit_strict(net_k, lid, lane_poly, w, spec.lock_tracks)
                    if not trunk_segs or not all(
                        obs.seg_clear(s.x1, s.y1, s.x2, s.y2, lid, w, {net_k}, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr)
                        for s in trunk_segs
                    ):
                        continue
                    c_start = _connect_pad_to_layer_pt(net_k, pa, lane_poly[0], lid, w, eff_clr, vd, hd, spec.lock_tracks, allowed_l)
                    if c_start is None:
                        pa_lid = pa.layer_id if pa.layer_id in allowed_l else allowed_l[0]
                        esc_pa = _pad_escape_point(pcb, pa, obs, w, {net_k}, fab_clearance_mil, toward=lane_poly[0])
                        ch_s = _route_bundle_centerline_astar(
                            obs, esc_pa, lane_poly[0], pa_lid, lid,
                            allowed_layers=allowed_l, bundle_width=w + 0.8, own_nets={net_k},
                            clr=eff_clr, via_od=vd, via_drill=hd, grid_mil=12.0 if is_6plus else 16.0, via_penalty=110.0, prefer_layer=lid,
                        )
                        if ch_s and len(ch_s) >= 2:
                            rs: list[tuple[int, list[tuple[float, float]]]] = []
                            for l_c, wx, wy in ch_s:
                                if not rs or rs[-1][0] != l_c:
                                    rs.append((l_c, [(wx, wy)]))
                                else:
                                    rs[-1][1].append((wx, wy))
                            rs[0] = (rs[0][0], _merge_collinear([(pa.x, pa.y), esc_pa, *_octilinear_bridge(esc_pa, rs[0][1][0])[1:], *rs[0][1][1:]]))
                            rs[-1] = (rs[-1][0], _merge_collinear([*rs[-1][1][:-1], *_octilinear_bridge(rs[-1][1][-1], lane_poly[0])]))
                            st_l, sv_l = [], []
                            for ri, (l_r, rpts) in enumerate(rs):
                                st_l.extend(_emit_strict(net_k, l_r, rpts, w, spec.lock_tracks))
                                if ri + 1 < len(rs):
                                    vx, vy = _enforce_octilinear_poly(rpts)[-1]
                                    sv_l.append(ViaSpec(net_k, round(vx, 2), round(vy, 2), vd, hd, spec.lock_tracks))
                            c_start = (st_l, sv_l)
                    if c_start is None:
                        continue
                    c_end = _connect_pad_to_layer_pt(net_k, pb, lane_poly[-1], lid, w, eff_clr, vd, hd, spec.lock_tracks, allowed_l)
                    if c_end is None:
                        pb_lid = pb.layer_id if pb.layer_id in allowed_l else allowed_l[0]
                        esc_pb = _pad_escape_point(pcb, pb, obs, w, {net_k}, fab_clearance_mil, toward=lane_poly[-1])
                        ch_e = _route_bundle_centerline_astar(
                            obs, esc_pb, lane_poly[-1], pb_lid, lid,
                            allowed_layers=allowed_l, bundle_width=w + 0.8, own_nets={net_k},
                            clr=eff_clr, via_od=vd, via_drill=hd, grid_mil=12.0 if is_6plus else 16.0, via_penalty=110.0, prefer_layer=lid,
                        )
                        if ch_e and len(ch_e) >= 2:
                            re_l: list[tuple[int, list[tuple[float, float]]]] = []
                            for l_c, wx, wy in ch_e:
                                if not re_l or re_l[-1][0] != l_c:
                                    re_l.append((l_c, [(wx, wy)]))
                                else:
                                    re_l[-1][1].append((wx, wy))
                            re_l[0] = (re_l[0][0], _merge_collinear([(pb.x, pb.y), esc_pb, *_octilinear_bridge(esc_pb, re_l[0][1][0])[1:], *re_l[0][1][1:]]))
                            re_l[-1] = (re_l[-1][0], _merge_collinear([*re_l[-1][1][:-1], *_octilinear_bridge(re_l[-1][1][-1], lane_poly[-1])]))
                            et_l, ev_l = [], []
                            for ri, (l_r, rpts) in enumerate(re_l):
                                et_l.extend(_emit_strict(net_k, l_r, rpts, w, spec.lock_tracks))
                                if ri + 1 < len(re_l):
                                    vx, vy = _enforce_octilinear_poly(rpts)[-1]
                                    ev_l.append(ViaSpec(net_k, round(vx, 2), round(vy, 2), vd, hd, spec.lock_tracks))
                            c_end = (et_l, ev_l)
                    if c_end is None:
                        continue
                    cand_t = c_start[0] + trunk_segs + c_end[0]
                    cand_v = c_start[1] + c_end[1]
                    extras_ok = True
                    for ep in extras:
                        # Tap extra pad to nearest point on the parallel lane
                        best_pt = min(lane_poly, key=lambda pt: math.hypot(pt[0] - ep.x, pt[1] - ep.y))
                        c_ex = _connect_pad_to_layer_pt(net_k, ep, best_pt, lid, w, eff_clr, vd, hd, spec.lock_tracks, allowed_l)
                        if c_ex is None:
                            extras_ok = False
                            break
                        cand_t.extend(c_ex[0])
                        cand_v.extend(c_ex[1])
                    if extras_ok and _validate_lane(net_k, cand_t, cand_v, eff_clr, allowed_l):
                        for tt in cand_t:
                            obs.add_track(tt)
                            river_tracks.append(tt)
                        for vv in cand_v:
                            obs.add_via(vv)
                            river_vias.append(vv)
                        river_routed.append(net_k)

        # Atomic river commit: either ALL valid nets in the river succeed and lock,
        # or roll back the entire river so partial traces never block interleaved pins.
        obs = saved_obs
        rolled_back = len(river_routed) != len(valid_nets)
        if not rolled_back:
            for tt in river_tracks:
                obs.add_track(tt)
                new_tracks.append(tt)
            for vv in river_vias:
                obs.add_via(vv)
                new_vias.append(vv)
            routed_nets.update(river_routed)
        river_reports.append(
            {
                "river": spec.name,
                "mode": spec.grid_trunk_mode,
                "layer_id": lid,
                "routed_nets": 0 if rolled_back else len(river_routed),
                "attempted_nets": len(river_routed),
                "total_nets": len(spec.nets),
                "rolled_back": rolled_back,
                "nets": [] if rolled_back else river_routed,
            }
        )

    return {
        "tracks": new_tracks,
        "vias": new_vias,
        "routed_nets": routed_nets,
        "rivers": river_reports,
    }


def gloss_pcb_tracks(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    *,
    fab_clearance_mil: float = 4.5,
    max_jog_mil: float = 16.0,
    preserve_locked: bool = True,
) -> tuple[list[TrackSpec], dict[str, Any]]:
    """Post-route commercial glosser: merges split collinear tracks & straightens micro-jogs / staircases.

    Guarantees 0 new DRC collisions by validating every replacement segment against ALL foreign pads,
    tracks, vias, board cutouts, NPTH holes, and footprint outline lines via `_ObstacleContext`.
    """
    segs_before = len(tracks)
    if segs_before == 0:
        return list(tracks), {
            "segments_before": 0,
            "segments_after": 0,
            "segments_removed": 0,
            "micro_jogs_straightened": 0,
            "length_saved_mm": 0.0,
        }

    def _qpt(x: float, y: float) -> tuple[int, int]:
        return (int(round(x * 1000.0)), int(round(y * 1000.0)))

    def _seg_hits_pad(x1: float, y1: float, x2: float, y2: float, px: float, py: float, pw: float, ph: float) -> bool:
        return _seg_to_rect_dist(x1, y1, x2, y2, px - pw / 2.0, py - ph / 2.0, px + pw / 2.0, py + ph / 2.0) <= 0.5

    def _min_poly_angle(pts: list[tuple[float, float]]) -> float:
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

    # Index pad/via pin coordinates per (net, layer) so glosser NEVER detaches a trace from a pad, via, or T-junction!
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
    for v in vias:
        if v.net:
            pinned_by_net[v.net].append((v.x, v.y))
    for fv in pcb.footprint_vias:
        if fv.net:
            pinned_by_net[fv.net].append((fv.x, fv.y))

    obs = _ObstacleContext(pcb, list(tracks), list(vias), edge_inset_mil=max(15.0, fab_clearance_mil + 9.0))
    safe_clr = fab_clearance_mil + 0.4

    locked_out: list[TrackSpec] = []
    groups: dict[tuple[str, int, float], list[TrackSpec]] = collections.defaultdict(list)
    # Track endpoints belonging to locked tracks or other width groups on the same (net, layer)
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
        wk_r = round(t.width, 2)
        groups[(t.net, t.layer_id, wk_r)].append(t)
        nl_group_pts[(t.net, t.layer_id)][_qpt(t.x1, t.y1)].add(wk_r)
        nl_group_pts[(t.net, t.layer_id)][_qpt(t.x2, t.y2)].add(wk_r)

    glossed_out: list[TrackSpec] = list(locked_out)
    jogs_fixed = 0
    len_saved_mil = 0.0

    for (net_k, lid_k, w_k), g_tracks in groups.items():
        # Deduplicate exact undirected segments within this (net, layer, width)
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

        # Build vertex graph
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

        # Mark vertices pinned to pads/vias, cross-group T-junctions, or degree != 2
        net_pins = pinned_by_net.get(net_k, ())
        net_pad_rects = pad_rects_by_nl.get((net_k, lid_k), ())
        cross_pts = nl_group_pts.get((net_k, lid_k), {})
        pinned_q: set[tuple[int, int]] = set()
        for qv, (vx, vy) in coord_of.items():
            if len(adj[qv]) != 2:
                pinned_q.add(qv)
                continue
            if len(cross_pts.get(qv, ())) > 1:
                pinned_q.add(qv)
                continue
            if any(abs(vx - px) <= 0.6 and abs(vy - py) <= 0.6 for px, py in net_pins):
                pinned_q.add(qv)

        used_edge = [False] * len(uniq)
        chains: list[list[tuple[float, float]]] = []

        # Extract chains starting at pinned vertices first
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

        # Any closed loops without pinned vertices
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
            # Pass 1: Collinear merge (zero geometric change, collapses split segments!)
            p_cur = _merge_collinear(poly, eps=0.08)

            # Pass 2: Sliding-window micro-jog & staircase straightening (strict 0°/45°/90° + 0-DRC + no acute bends!)
            if len(p_cur) >= 3:
                changed = True
                iters = 0
                while changed and iters < 6 and len(p_cur) >= 3:
                    changed = False
                    iters += 1
                    i = 0
                    while i < len(p_cur) - 2:
                        replaced = False
                        # Try larger window first (4 segs -> 3 segs -> 2 segs)
                        for win in (4, 3, 2):
                            j = i + win
                            if j >= len(p_cur):
                                continue
                            sub = p_cur[i : j + 1]
                            seg_lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(sub, sub[1:], strict=False)]
                            has_micro = any(sl < max_jog_mil for sl in seg_lens)
                            sub_len = sum(seg_lens)
                            a_pt, b_pt = sub[0], sub[-1]
                            # Direct octilinear distance lower bound
                            adx, ady = abs(b_pt[0] - a_pt[0]), abs(b_pt[1] - a_pt[1])
                            oct_lb = max(adx, ady) + (math.sqrt(2.0) - 1.0) * min(adx, ady)
                            if not has_micro and sub_len <= oct_lb * 1.04 + 0.5:
                                continue
                            # Check which same-net pads the replaced sub-chain currently touches
                            touched_pads = [
                                pr
                                for pr in net_pad_rects
                                if any(_seg_hits_pad(p1[0], p1[1], p2[0], p2[1], *pr) for p1, p2 in zip(sub, sub[1:], strict=False))
                            ]
                            old_min_ang = _min_poly_angle(p_cur[max(0, i - 1) : min(len(p_cur), j + 2)])
                            # Try replacing sub-chain with 1- or 2-segment strict octilinear bridge
                            for sf in (False, True):
                                cand = _octilinear_bridge(a_pt, b_pt, straight_first=sf)
                                if len(cand) >= len(sub) and _polyline_length(cand) >= sub_len - 0.5:
                                    continue
                                if touched_pads and not all(
                                    any(_seg_hits_pad(p1[0], p1[1], p2[0], p2[1], *pr) for p1, p2 in zip(cand, cand[1:], strict=False))
                                    for pr in touched_pads
                                ):
                                    continue
                                merged_cand = _merge_collinear(p_cur[:i] + cand + p_cur[j + 1 :], eps=0.08)
                                new_min_ang = _min_poly_angle(
                                    merged_cand[max(0, i - 1) : min(len(merged_cand), i + len(cand) + 1)]
                                )
                                if new_min_ang < 44.5 and new_min_ang < old_min_ang - 0.5:
                                    continue
                                if all(
                                    obs.seg_clear(
                                        p1[0], p1[1], p2[0], p2[1], lid_k, w_k, {net_k},
                                        clr=safe_clr, pad_clr=safe_clr, via_clr=safe_clr,
                                    )
                                    for p1, p2 in zip(cand, cand[1:], strict=False)
                                ):
                                    p_cur = merged_cand
                                    jogs_fixed += 1
                                    changed = True
                                    replaced = True
                                    break
                            if replaced:
                                break
                        if not replaced:
                            i += 1

            new_len = _polyline_length(p_cur)
            if old_len > new_len:
                len_saved_mil += old_len - new_len
            # Emit endpoint-exact continuous polyline (never drop micro-segments and leave an open gap!)
            rpts: list[tuple[float, float]] = [(round(p_cur[0][0], 3), round(p_cur[0][1], 3))]
            for pt in p_cur[1:-1]:
                rp = (round(pt[0], 3), round(pt[1], 3))
                if math.hypot(rp[0] - rpts[-1][0], rp[1] - rpts[-1][1]) >= 0.05:
                    rpts.append(rp)
            end_rp = (round(p_cur[-1][0], 3), round(p_cur[-1][1], 3))
            if math.hypot(end_rp[0] - rpts[-1][0], end_rp[1] - rpts[-1][1]) >= 0.005:
                rpts.append(end_rp)
            elif len(rpts) >= 2:
                rpts[-1] = end_rp
            for a, b in zip(rpts, rpts[1:], strict=False):
                if a != b:
                    t_new = TrackSpec(net_k, lid_k, a[0], a[1], b[0], b[1], w_k, False)
                    glossed_out.append(t_new)
                    obs.index_track(t_new)

    return glossed_out, {
        "segments_before": segs_before,
        "segments_after": len(glossed_out),
        "segments_removed": max(0, segs_before - len(glossed_out)),
        "micro_jogs_straightened": jogs_fixed,
        "length_saved_mm": round(len_saved_mil * MIL_TO_MM, 2),
    }


def audit_pcb_routing_aesthetics(pcb: ParsedPcb) -> dict[str, Any]:
    """Quantitative PCB Routing Aesthetics & Craftsmanship X-Ray (`--view aesthetics`).

    Benchmarks routing cleanliness against commercial senior-engineer boards (`Candis-ESP32S31` 6L
    & `TaishanPi-RK3588` 12L): via efficiency, via ping-pong rate, layer load balance, power-plane
    spiderweb ratio, micro-jitter density, and strict `0°/45°/90°` angle discipline.
    """
    cu_layers = active_copper_layers(pcb)
    poured_nets = {pr.net.upper() for pr in pcb.pours if pr.net}
    gnd_pwr_re = re.compile(r"^(GND|AGND|PGND|DGND|VSS|VDD|VCC|VBUS|AVCC|AVDD|VDDA|VSYS|VBAT|3V3|5V)", re.IGNORECASE)

    sig_tracks_by_net: dict[str, int] = collections.Counter()
    pwr_tracks_by_net: dict[str, int] = collections.Counter()
    layer_counts: dict[int, int] = collections.Counter()
    micro_jitter = 0
    off_45 = 0
    total_len_mil = 0.0

    for t in pcb.tracks:
        sl = math.hypot(t.x2 - t.x1, t.y2 - t.y1)
        total_len_mil += sl
        layer_counts[t.layer_id] += 1
        if sl < 10.0:
            micro_jitter += 1
        if sl >= 5.0 and not _is_octilinear_seg((t.x1, t.y1), (t.x2, t.y2), tol_deg=2.5):
            off_45 += 1
        nu = (t.net or "").upper()
        if nu in poured_nets or gnd_pwr_re.match(nu):
            pwr_tracks_by_net[t.net] += 1
        elif t.net:
            sig_tracks_by_net[t.net] += 1

    sig_vias_by_net: dict[str, int] = collections.Counter()
    for v in pcb.vias:
        nu = (v.net or "").upper()
        if v.net and nu not in poured_nets and not gnd_pwr_re.match(nu):
            sig_vias_by_net[v.net] += 1

    sig_nets = set(sig_tracks_by_net) | set(sig_vias_by_net)
    n_sig = max(1, len(sig_nets))
    tot_t = max(1, len(pcb.tracks))
    tot_sig_vias = sum(sig_vias_by_net.values())
    avg_vias = tot_sig_vias / n_sig
    ping_pong = sorted(
        [(n, c) for n, c in sig_vias_by_net.items() if c >= 4],
        key=lambda kv: (-kv[1], kv[0]),
    )
    ping_pong_pct = 100.0 * len(ping_pong) / n_sig
    pwr_tracks = sum(pwr_tracks_by_net.values())
    pwr_pct = 100.0 * pwr_tracks / tot_t
    jitter_pct = 100.0 * micro_jitter / tot_t
    layer_dist = {str(lid): round(100.0 * cnt / tot_t, 1) for lid, cnt in sorted(layer_counts.items())}
    max_layer_pct = max((100.0 * cnt / tot_t for cnt in layer_counts.values()), default=0.0)

    # Transparent 0–100 craftsmanship score calibrated to Candis-ESP32S31 (~92) & TaishanPi-RK3588 (~95)
    score = 100.0
    if avg_vias > 1.25:
        score -= min(28.0, (avg_vias - 1.25) * 24.0)
    if ping_pong_pct > 5.0:
        score -= min(20.0, (ping_pong_pct - 5.0) * 1.1)
    if len(cu_layers) >= 6 and max_layer_pct > 48.0:
        score -= min(18.0, (max_layer_pct - 48.0) * 0.9)
    elif len(cu_layers) == 4 and max_layer_pct > 68.0:
        score -= min(15.0, (max_layer_pct - 68.0) * 0.8)
    if pwr_pct > 8.0:
        score -= min(16.0, (pwr_pct - 8.0) * 0.9)
    if jitter_pct > 18.0:
        score -= min(10.0, (jitter_pct - 18.0) * 0.5)
    if off_45 > 0:
        score -= min(10.0, off_45 * 0.6)
    score = round(max(0.0, min(100.0, score)), 1)

    recs: list[str] = []
    if avg_vias > 1.45 or ping_pong_pct > 8.0:
        recs.append("Set `layer_directions: free` and `via_cost_bias: high` in board-plan.json to stop H/V via ping-pong.")
    if len(cu_layers) >= 6 and max_layer_pct > 50.0:
        recs.append("Declare `bus_rivers` on InnerLayer2 (layer 16) / TopLayer (layer 1) to rebalance load off BottomLayer.")
    if pwr_pct > 10.0:
        recs.append("Enable `skip_poured_power_nets: true` and cover split power/AGND rails with inner pours to eliminate power spiderweb tracks.")
    if off_45 > 0:
        recs.append(f"Found {off_45} off-45° segments; route with strict octilinear entries and run `gloss_tracks: true`.")
    if jitter_pct > 22.0:
        recs.append("Enable `gloss_tracks: true` to straighten sub-10mil micro-jogs and merge collinear splits.")

    return {
        "view": "aesthetics",
        "aesthetics_score": score,
        "tracks_total": len(pcb.tracks),
        "vias_total": len(pcb.vias),
        "total_trace_length_mm": round(total_len_mil * MIL_TO_MM, 1),
        "signal_nets_count": len(sig_nets),
        "tracks_per_signal_net": round(sum(sig_tracks_by_net.values()) / n_sig, 2),
        "avg_vias_per_signal_net": round(avg_vias, 2),
        "max_vias_per_signal_net": max(sig_vias_by_net.values(), default=0),
        "via_ping_pong_nets_count": len(ping_pong),
        "via_ping_pong_pct": round(ping_pong_pct, 1),
        "top_via_nets": [{"net": n, "vias": c} for n, c in ping_pong[:10]],
        "layer_distribution_pct": layer_dist,
        "max_single_layer_pct": round(max_layer_pct, 1),
        "power_spiderweb_tracks": pwr_tracks,
        "power_spiderweb_pct": round(pwr_pct, 1),
        "top_power_track_nets": [
            {"net": n, "tracks": c}
            for n, c in sorted(pwr_tracks_by_net.items(), key=lambda kv: -kv[1])[:8]
        ],
        "micro_jitter_tracks": micro_jitter,
        "micro_jitter_pct": round(jitter_pct, 1),
        "off_45_deg_count": off_45,
        "benchmark_reference": {
            "commercial_6l_target": {
                "avg_vias_per_signal_net": "<= 1.35 (Candis-ESP32S31: 1.12)",
                "via_ping_pong_pct": "<= 6.0% (Candis-ESP32S31: 4.4%)",
                "max_single_layer_pct": "<= 48.0% (Candis-ESP32S31: 45.9%)",
                "off_45_deg_count": "0",
            }
        },
        "recommendations": recs,
    }
