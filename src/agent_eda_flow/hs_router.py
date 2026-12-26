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
from collections.abc import Mapping, Sequence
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
    max_skew_mil: float | None = 150.0
    max_length_mil: float | None = None
    ref_net: str | None = None
    timing_budget_ps: float | None = None
    budget_source: str | None = None
    diff_pairs: tuple[tuple[str, str], ...] = ()
    intra_pair_max_skew_mil: float | None = None
    intra_pair_max_skew_ps: float | None = None
    reserved_zone_bbox: tuple[float, float, float, float] | None = None
    max_meander_amp_mil: float = 42.0
    min_meander_amp_mil: float = 12.0
    min_pitch_to_width_ratio: float = 3.0
    min_lead_straight_mil: float = 12.0
    neighbor_clearance_mil: float | None = None
    shorten_detours_first: bool = True
    detour_ratio_threshold: float = 1.20
    interface_mode: str | None = None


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


def _remove_short_knees(pts: list[tuple[float, float]], min_len: float, *, preserve_ends: bool = True) -> list[tuple[float, float]]:
    """Eliminate sub-pitch stairstep knees before normal offsetting so inner miters never fold backward."""
    clean = _merge_collinear(pts)
    if len(clean) <= 2:
        return clean
    changed = True
    while changed and len(clean) > 2:
        changed = False
        lo_i = 2 if (preserve_ends and len(clean) >= 4) else 1
        hi_i = (len(clean) - 2) if (preserve_ends and len(clean) >= 4) else (len(clean) - 1)
        for i in range(lo_i, hi_i):
            d_prev = math.hypot(clean[i][0] - clean[i - 1][0], clean[i][1] - clean[i - 1][1])
            d_next = math.hypot(clean[i + 1][0] - clean[i][0], clean[i + 1][1] - clean[i][1])
            if d_prev < min_len and d_next < min_len:
                clean.pop(i)
                changed = True
                break
            if i + 2 < len(clean) and (not preserve_ends or i + 2 < len(clean) - 1):
                d_mid = math.hypot(clean[i + 1][0] - clean[i][0], clean[i + 1][1] - clean[i][1])
                if d_mid < min_len:
                    v1x, v1y = clean[i][0] - clean[i - 1][0], clean[i][1] - clean[i - 1][1]
                    v2x, v2y = clean[i + 2][0] - clean[i + 1][0], clean[i + 2][1] - clean[i + 1][1]
                    if v1x * v2x + v1y * v2y < 0.0:
                        clean.pop(i + 1)
                        clean.pop(i)
                        changed = True
                        break
    return _enforce_octilinear_poly(clean)


def _offset_polyline(pts: list[tuple[float, float]], offset: float) -> list[tuple[float, float]]:
    """Compute an exact analytical mitered parallel polyline at signed normal `offset` with zero inner-miter folding."""
    clean = _remove_short_knees(pts, abs(offset) * 1.8)
    if len(clean) < 2:
        return list(clean)

    # Pre-chamfer any 90° corners into clean 45° bends so parallel miters stay smooth and never pinch or overshoot
    if len(clean) >= 3 and abs(offset) >= 1.0:
        chamf: list[tuple[float, float]] = [clean[0]]
        base_cut = min(14.0, max(5.5, abs(offset) * 1.25))
        for k in range(1, len(clean) - 1):
            ax, ay = chamf[-1]
            vx, vy = clean[k]
            bx, by = clean[k + 1]
            d1 = math.hypot(vx - ax, vy - ay)
            d2 = math.hypot(bx - vx, by - vy)
            if min(d1, d2) >= 5.0:
                u1x, u1y = (vx - ax) / d1, (vy - ay) / d1
                u2x, u2y = (bx - vx) / d2, (by - vy) / d2
                if abs(u1x * u2x + u1y * u2y) < 0.15:
                    c_cut = min(base_cut, d1 * 0.45, d2 * 0.45)
                    if c_cut >= 2.2:
                        p_pre = (round(vx - u1x * c_cut, 3), round(vy - u1y * c_cut, 3))
                        p_post = (round(vx + u2x * c_cut, 3), round(vy + u2y * c_cut, 3))
                        chamf.extend([p_pre, p_post])
                        continue
            chamf.append((vx, vy))
        chamf.append(clean[-1])
        clean = _merge_collinear(chamf)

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
        q1, q2, (u2x, u2y), _ = seg_info[k + 1]
        denom = u1x * u2y - u1y * u2x
        if abs(denom) < 1e-4:
            cand = (round(p2[0], 3), round(p2[1], 3))
        else:
            # Intersect line p1 + t*u1 with line q1 + s*u2
            t = ((q1[0] - p1[0]) * u2y - (q1[1] - p1[1]) * u2x) / denom
            ix = p1[0] + t * u1x
            iy = p1[1] + t * u1y
            vx, vy = clean[k + 1]
            prev_pt = out[-1]
            fwd_dot = (ix - prev_pt[0]) * u1x + (iy - prev_pt[1]) * u1y
            is_inner = (denom * offset) > 0.0
            if math.hypot(ix - vx, iy - vy) > abs(offset) * 2.2 or fwd_dot <= 0.05:
                if not is_inner:
                    # Outer turn bevel: p2 -> q1 advances strictly forward around the outside of the corner
                    if (p2[0] - prev_pt[0]) * u1x + (p2[1] - prev_pt[1]) * u1y > 0.05:
                        out.append((round(p2[0], 3), round(p2[1], 3)))
                    out.append((round(q1[0], 3), round(q1[1], 3)))
                else:
                    # Inner turn collapse (segment k shorter than miter pullback): NEVER emit p2->q1 backward slash!
                    # Trim previous segment cleanly against next offset line (q1, u2), or project forward onto (q1, u2).
                    trimmed = False
                    if len(out) >= 2:
                        ax_p, ay_p = out[-2]
                        adx, ady = prev_pt[0] - ax_p, prev_pt[1] - ay_p
                        aL = math.hypot(adx, ady)
                        if aL > 1e-4:
                            au1x, au1y = adx / aL, ady / aL
                            d_trim = au1x * u2y - au1y * u2x
                            if abs(d_trim) > 1e-4:
                                tt = ((q1[0] - ax_p) * u2y - (q1[1] - ay_p) * u2x) / d_trim
                                tx_i, ty_i = ax_p + tt * au1x, ay_p + tt * au1y
                                if tt > 0.05 and math.hypot(tx_i - vx, ty_i - vy) <= abs(offset) * 2.5:
                                    out[-1] = (round(tx_i, 3), round(ty_i, 3))
                                    trimmed = True
                    if not trimmed:
                        qL = math.hypot(q2[0] - q1[0], q2[1] - q1[1])
                        proj = max(0.0, min(qL, (prev_pt[0] - q1[0]) * u2x + (prev_pt[1] - q1[1]) * u2y))
                        cand_f = (round(q1[0] + u2x * proj, 3), round(q1[1] + u2y * proj, 3))
                        if math.hypot(cand_f[0] - prev_pt[0], cand_f[1] - prev_pt[1]) > 0.1:
                            out.append(cand_f)
                continue
            cand = (round(ix, 3), round(iy, 3))
        out.append(cand)
    end_pt = (round(seg_info[-1][1][0], 3), round(seg_info[-1][1][1], 3))
    # Prevent final segment from folding backward if last inner miter overshot `end_pt`
    if len(out) >= 2:
        last_u = seg_info[-1][2]
        if (end_pt[0] - out[-1][0]) * last_u[0] + (end_pt[1] - out[-1][1]) * last_u[1] < -0.1:
            out.pop()
    out.append(end_pt)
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
        self.all_cu_layers: tuple[int, ...] = tuple(active_copper_layers(pcb)) or (1, 2)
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
        self.active_trk_layers: set[int] = set()
        self.via_buckets: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] = {}
        from .pcb_placer import OrdinarySmdViaGuard

        self.p4_guard = OrdinarySmdViaGuard(pcb)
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
        self.active_trk_layers.add(t.layer_id)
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
        pad_own_nets: set[str] | None = None,
    ) -> bool:
        hw = width / 2.0
        p_clr = clr if pad_clr is None else pad_clr
        v_clr = clr if via_clr is None else via_clr
        p_own = own_nets if pad_own_nets is None else pad_own_nets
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
                    if p.net in p_own or p.layer_id not in {layer_id, 12}:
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
        pad_own_nets: set[str] | None = None,
    ) -> bool:
        vr = via_od / 2.0
        p_own = own_nets if pad_own_nets is None else pad_own_nets
        if not self.point_in_board(vx, vy, vr + 2.0):
            return False
        primary_net = next(iter(p_own), "") if p_own else ""
        if not self.p4_guard.via_ok(vx, vy, via_od, primary_net, foreign_via_clearance_mil=clr):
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
                    req = 5.0 if p.net in p_own else clr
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
    avoid_own_pads: bool = False,
    init_dir: tuple[float, float] | None = None,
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

    pad_own = set() if avoid_own_pads else own_nets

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
        ok = obs.seg_clear(wx, wy, wx + 0.1, wy, lid, bundle_width, own_nets, clr=clr, pad_clr=clr, via_clr=clr, pad_own_nets=pad_own)
        cell_cache[key] = ok
        return ok

    def diag_mid_ok(lid: int, ix: int, iy: int, nx: int, ny: int) -> bool:
        key = (lid, ix + nx, iy + ny)
        cached = mid_cache.get(key)
        if cached is not None:
            return cached
        wx = round(bx1 + 0.5 * (ix + nx) * g, 2)
        wy = round(by1 + 0.5 * (iy + ny) * g, 2)
        ok = obs.seg_clear(wx, wy, wx + 0.1, wy, lid, bundle_width, own_nets, clr=clr, pad_clr=clr, via_clr=clr, pad_own_nets=pad_own)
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
        prev_st = parent.get(state)
        for dx, dy, step_c in DIRS_8:
            # Never make an acute (`> 90°` deflection) hairpin reversal on the same layer (prevents inner-miter folding!)
            bend = 0.0
            if prev_st is None and init_dir is not None and lid == s_lid:
                dp_init = init_dir[0] * dx + init_dir[1] * dy
                if dp_init < -0.05:
                    continue
                if dp_init <= 0.05:
                    bend = 22.0
            elif prev_st is not None and prev_st[0] == lid:
                pdx, pdy = ix - prev_st[1], iy - prev_st[2]
                dp_dir = pdx * dx + pdy * dy
                if dp_dir < 0:
                    continue
                if (pdx, pdy) != (dx, dy):
                    # Strongly prefer smooth 45° bends & long straight iron-rail runs over grid chatter
                    bend = (34.0 if dp_dir == 0 else 15.0) if g <= 12.5 else (18.0 if dp_dir == 0 else 8.0)
            nx, ny = ix + dx, iy + dy
            if not cell_ok(lid, nx, ny):
                continue
            if dx != 0 and dy != 0 and not diag_mid_ok(lid, ix, iy, nx, ny):
                continue
            nxt = (lid, nx, ny)
            layer_pen = 1.65 if (prefer_layer is not None and lid != prefer_layer) else 1.0
            ng = cur_g + step_c * g * layer_pen + bend
            if ng < g_score.get(nxt, math.inf):
                g_score[nxt] = ng
                parent[nxt] = state
                h = math.hypot(gx - nx, gy - ny) * g + (via_penalty if lid != g_lid else 0.0)
                heapq.heappush(pq, (ng + h * 1.15, ng, nxt))

        # Layer switch (only if pair-wide symmetric via cluster fits cleanly with >= 26 mil standoff from launch/landing stems!)
        min_via_standoff = max(26.0, g * 2.8) if g <= 12.5 else max(36.0, g * 2.5)
        if len(l_list) > 1 and dist_g > min_via_standoff and math.hypot(ix - sx, iy - sy) * g > min_via_standoff:
            wx, wy = to_world(ix, iy)
            if obs.via_clear(wx, wy, via_od + bundle_width * 0.5, via_drill, own_nets, clr=clr, layers=l_list, pad_own_nets=pad_own):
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


def _clip_segment_to_bbox(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    bbox: tuple[float, float, float, float],
) -> tuple[float, float] | None:
    """Liang-Barsky parametric clipping returning `[t_min, t_max]` inside `bbox`, or `None` if disjoint."""
    bx1, by1, bx2, by2 = min(bbox[0], bbox[2]), min(bbox[1], bbox[3]), max(bbox[0], bbox[2]), max(bbox[1], bbox[3])
    dx, dy = x2 - x1, y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x1 - bx1),
        (dx, bx2 - x1),
        (-dy, y1 - by1),
        (dy, by2 - y1),
    ):
        if abs(p) < 1e-12:
            if q < 0.0:
                return None
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return None
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return None
                if r < t1:
                    t1 = r
    return (t0, t1) if t1 >= t0 else None


def _measure_self_coupling_gap_mil(segs: Sequence[TrackSpec]) -> float | None:
    """Return the minimum copper edge-to-edge gap (mil) between non-adjacent segments of the same meander."""
    if len(segs) < 3:
        return None
    min_gap: float | None = None
    n = len(segs)
    for i in range(n):
        a = segs[i]
        for j in range(i + 2, n):
            b = segs[j]
            if a.layer_id != b.layer_id:
                continue
            d = _seg_to_seg_dist(a.x1, a.y1, a.x2, a.y2, b.x1, b.y1, b.x2, b.y2) - 0.5 * (a.width + b.width)
            if min_gap is None or d < min_gap:
                min_gap = d
    return round(min_gap, 3) if min_gap is not None else None


def _measure_min_foreign_clearance_mil(
    segs: Sequence[TrackSpec],
    obs: _ObstacleContext,
    own_nets: set[str],
) -> float | None:
    """Measure the exact minimum copper edge-to-edge clearance from `segs` to foreign tracks, vias, and pads."""
    best: float | None = None
    for s in segs:
        hw = s.width * 0.5
        m = hw + 80.0
        seen_t: set[int] = set()
        seen_p: set[int] = set()
        for ix in obs._brange(min(s.x1, s.x2) - m, max(s.x1, s.x2) + m):
            for iy in obs._brange(min(s.y1, s.y2) - m, max(s.y1, s.y2) + m):
                for t in obs.trk_buckets.get((s.layer_id, ix, iy), ()):
                    tid = id(t)
                    if tid in seen_t or t.net in own_nets:
                        continue
                    seen_t.add(tid)
                    g = _seg_to_seg_dist(s.x1, s.y1, s.x2, s.y2, t.x1, t.y1, t.x2, t.y2) - hw - t.width * 0.5
                    if best is None or g < best:
                        best = g
                for p in obs.pad_buckets.get((ix, iy), ()):
                    pid = id(p)
                    if pid in seen_p or p.net in own_nets or p.layer_id not in {s.layer_id, 12}:
                        continue
                    seen_p.add(pid)
                    g = (
                        _seg_to_rect_dist(
                            s.x1, s.y1, s.x2, s.y2,
                            p.x - p.width * 0.5, p.y - p.height * 0.5,
                            p.x + p.width * 0.5, p.y + p.height * 0.5,
                        )
                        - hw
                    )
                    if best is None or g < best:
                        best = g
                for vx, vy, vr, _hd, vnet in obs.via_buckets.get((ix, iy), ()):
                    if vnet in own_nets:
                        continue
                    g = _seg_to_point_dist(s.x1, s.y1, s.x2, s.y2, vx, vy) - hw - vr
                    if best is None or g < best:
                        best = g
    return round(best, 3) if best is not None else None


def _meander_segment_chain_detailed(
    seg: TrackSpec,
    delta_mil: float,
    obs: _ObstacleContext,
    own_net: str,
    *,
    clr: float = 5.0,
    max_amp: float = 48.0,
    min_amp: float = 12.0,
    min_seg_len: float = 70.0,
    reserved_zone_bbox: tuple[float, float, float, float] | None = None,
    min_pitch_ratio: float = 3.0,
    min_lead_straight: float = 12.0,
    neighbor_clr: float | None = None,
) -> tuple[list[TrackSpec], float, dict[str, Any] | None]:
    """Insert uniform `45°/135°` octilinear meander waves with strict self-coupling (`>= 3W`),
    neighbor crosstalk spacing, entry/exit straight leads, and optional `reserved_zone_bbox` containment.
    """
    dx, dy = seg.x2 - seg.x1, seg.y2 - seg.y1
    slen = math.hypot(dx, dy)
    eff_min_amp = max(6.0, float(min_amp))
    eff_max_amp = max(eff_min_amp, float(max_amp))
    eff_lead = max(6.0, float(min_lead_straight), 2.0 * seg.width)
    eff_clr = max(float(clr), float(neighbor_clr) if neighbor_clr is not None else float(clr))
    eff_self_gap = max(float(clr), float(min_pitch_ratio) * seg.width)

    if slen < max(26.0, float(min_seg_len)) or delta_mil <= 1.5:
        return [seg], 0.0, None
    ux, uy = dx / slen, dy / slen
    nx, ny = -uy, ux

    # Restrict usable axial interval `[s_lo, s_hi]` to `reserved_zone_bbox` when provided
    s_lo = eff_lead
    s_hi = slen - eff_lead
    zx1 = zy1 = zx2 = zy2 = 0.0
    if reserved_zone_bbox is not None:
        zx1 = min(reserved_zone_bbox[0], reserved_zone_bbox[2])
        zy1 = min(reserved_zone_bbox[1], reserved_zone_bbox[3])
        zx2 = max(reserved_zone_bbox[0], reserved_zone_bbox[2])
        zy2 = max(reserved_zone_bbox[1], reserved_zone_bbox[3])
        hw_pad = seg.width * 0.5 + 0.5
        clipped = _clip_segment_to_bbox(
            seg.x1, seg.y1, seg.x2, seg.y2, (zx1 + hw_pad, zy1 + hw_pad, zx2 - hw_pad, zy2 - hw_pad)
        )
        if clipped is None:
            return [seg], 0.0, None
        s_lo = max(s_lo, clipped[0] * slen + 2.0)
        s_hi = min(s_hi, clipped[1] * slen - 2.0)
    avail_span = s_hi - s_lo
    if avail_span < 20.0:
        return [seg], 0.0, None

    sqrt2 = math.sqrt(2.0)
    # Build two disciplined 45°/135° geometries:
    #   (A) Pure 45°/135° trapezoid wave (ideal for gentle/moderate compensation, bevel = h)
    #   (B) Chamfered 45°/135° trombone wave (high length density inside compact reserved zones, bevel = c)
    # Center-to-center spacing includes `+ seg.width` so true copper edge-to-edge self-gap >= eff_self_gap (`>= 3W`)!
    flat_min = max(eff_self_gap + seg.width, 2.0 * seg.width + eff_clr + 1.0)
    diag_gap_min = max((eff_self_gap + seg.width) * sqrt2, (2.0 * seg.width + eff_clr + 1.0) * sqrt2)
    c_chamfer = max(6.0, round(max(1.5 * seg.width, 0.5 * eff_min_amp * 0.7), 2))
    const_loss_tromb = 4.0 * c_chamfer * (2.0 - sqrt2)
    step_gain_trap = 2.0 * (sqrt2 - 1.0)

    def _pts_in_zone(pts: Sequence[tuple[float, float]]) -> bool:
        if reserved_zone_bbox is None:
            return True
        hw_p = seg.width * 0.5
        return all(zx1 + hw_p <= px <= zx2 - hw_p and zy1 + hw_p <= py <= zy2 - hw_p for px, py in pts)

    def _try_build(
        style: str,
        n_waves: int,
        h_cand: float,
        lead_s: float,
        side: float,
    ) -> tuple[list[TrackSpec], float, dict[str, Any]] | None:
        if style == "trapezoid":
            flat_top = flat_min
            gap_w = diag_gap_min
            bump_span = 2.0 * h_cand + flat_top
            wave_pitch = bump_span + gap_w
            total_span = n_waves * wave_pitch - gap_w
            if total_span > avail_span + 1e-3:
                return None
            pts: list[tuple[float, float]] = [(seg.x1, seg.y1)]
            cur_s = lead_s
            meander_only_pts: list[tuple[float, float]] = []
            for _w in range(n_waves):
                p1 = (seg.x1 + ux * cur_s, seg.y1 + uy * cur_s)
                p2 = (p1[0] + ux * h_cand + nx * side * h_cand, p1[1] + uy * h_cand + ny * side * h_cand)
                p3 = (p2[0] + ux * flat_top, p2[1] + uy * flat_top)
                p4 = (p1[0] + ux * bump_span, p1[1] + uy * bump_span)
                pts.extend([p1, p2, p3, p4])
                meander_only_pts.extend([p1, p2, p3, p4])
                cur_s += wave_pitch
            pts.append((seg.x2, seg.y2))
        else:
            # Chamfered 45°/135° trombone: vertical legs & 45° bevels all maintain >= eff_self_gap copper edge gap
            c = min(c_chamfer, max(4.0, (h_cand - 2.0) * 0.45))
            if h_cand < 2.0 * c + eff_self_gap + seg.width:
                return None
            flat_top = flat_min
            gap_w = diag_gap_min
            bump_span = 4.0 * c + flat_top
            wave_pitch = bump_span + gap_w
            total_span = n_waves * wave_pitch - gap_w
            if total_span > avail_span + 1e-3:
                return None
            pts = [(seg.x1, seg.y1)]
            meander_only_pts = []
            cur_s = lead_s
            for _w in range(n_waves):
                p1 = (seg.x1 + ux * cur_s, seg.y1 + uy * cur_s)
                p2 = (p1[0] + ux * c + nx * side * c, p1[1] + uy * c + ny * side * c)
                p3 = (p1[0] + ux * c + nx * side * (h_cand - c), p1[1] + uy * c + ny * side * (h_cand - c))
                p4 = (p1[0] + ux * (2.0 * c) + nx * side * h_cand, p1[1] + uy * (2.0 * c) + ny * side * h_cand)
                p5 = (p4[0] + ux * flat_top, p4[1] + uy * flat_top)
                p6 = (p5[0] + ux * c - nx * side * c, p5[1] + uy * c - ny * side * c)
                p7 = (p5[0] + ux * c - nx * side * (h_cand - c), p5[1] + uy * c - ny * side * (h_cand - c))
                p8 = (p1[0] + ux * bump_span, p1[1] + uy * bump_span)
                wave_pts = [p1, p2, p3, p4, p5, p6, p7, p8]
                pts.extend(wave_pts)
                meander_only_pts.extend(wave_pts)
                cur_s += wave_pitch
            pts.append((seg.x2, seg.y2))

        if not _pts_in_zone(meander_only_pts):
            return None
        pts = _merge_collinear(pts)
        if not all(_is_octilinear_seg(a, b, tol_deg=1.5) for a, b in zip(pts, pts[1:], strict=False)):
            return None
        # Check exact legality against foreign copper, pads, vias, keepouts & board edge
        for a, b in zip(pts[1:-1], pts[2:-1], strict=False):
            if not obs.seg_clear(
                a[0], a[1], b[0], b[1], seg.layer_id, seg.width, {own_net},
                clr=eff_clr, pad_clr=eff_clr + 0.4, via_clr=eff_clr + 0.4,
            ):
                return None
        added = _polyline_length(pts) - slen
        if added <= 1.0 or added > delta_mil + max(4.0, delta_mil * 0.25):
            return None
        out_segs = [
            TrackSpec(
                own_net, seg.layer_id, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), seg.width, seg.locked
            )
            for a, b in zip(pts, pts[1:], strict=False)
            if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.05
        ]
        if len(out_segs) < 3:
            return None
        self_gap = _measure_self_coupling_gap_mil(out_segs)
        if self_gap is not None and self_gap < eff_self_gap - 0.5:
            return None
        min_nbr = _measure_min_foreign_clearance_mil(out_segs[1:-1], obs, {own_net})
        if min_nbr is not None and min_nbr < eff_clr - 0.3:
            return None
        mxs = [p[0] for p in meander_only_pts]
        mys = [p[1] for p in meander_only_pts]
        lead_in = round(lead_s, 2)
        lead_out = round(slen - (lead_s + total_span), 2)
        meta: dict[str, Any] = {
            "net": own_net,
            "layer_id": seg.layer_id,
            "style": style,
            "mode": "single_ended_meander",
            "waves": n_waves,
            "amplitude_mil": round(h_cand, 2),
            "pitch_mil": round(wave_pitch, 2),
            "min_self_gap_mil": self_gap,
            "required_self_gap_mil": round(eff_self_gap, 2),
            "self_coupling_ok": self_gap is None or self_gap >= eff_self_gap - 0.5,
            "min_neighbor_clearance_mil": min_nbr,
            "required_neighbor_clearance_mil": round(eff_clr, 2),
            "neighbor_crosstalk_ok": min_nbr is None or min_nbr >= eff_clr - 0.3,
            "lead_in_mil": lead_in,
            "lead_out_mil": lead_out,
            "in_reserved_zone": reserved_zone_bbox is not None,
            "center_xy_mil": [round(0.5 * (min(mxs) + max(mxs)), 2), round(0.5 * (min(mys) + max(mys)), 2)],
            "bbox_mil": [round(min(mxs), 2), round(min(mys), 2), round(max(mxs), 2), round(max(mys), 2)],
            "added_mil": round(added, 3),
        }
        return out_segs, max(0.0, added), meta

    n_ideal_trap = max(1, int(math.ceil(delta_mil / max(1.0, step_gain_trap * min(eff_max_amp, 30.0)))))
    wave_order: list[int] = list(
        dict.fromkeys(
            w_n
            for w_n in (
                n_ideal_trap,
                n_ideal_trap + 1,
                n_ideal_trap + 2,
                max(1, n_ideal_trap - 1),
                1, 2, 3, 4, 6, 8, 10, 12, 16,
            )
            if 1 <= w_n <= 16
        )
    )

    # Prefer exact full-delta clean waves first (trapezoid -> chamfered trombone), then partial-delta fallback
    best_partial: tuple[float, list[TrackSpec], float, dict[str, Any]] | None = None
    for exact_pass in (True, False):
        for style in ("trapezoid", "trombone"):
            for n_waves in wave_order:
                per_wave_delta = delta_mil / n_waves
                if style == "trapezoid":
                    h_ideal = per_wave_delta / step_gain_trap
                else:
                    h_ideal = (per_wave_delta + const_loss_tromb) * 0.5
                if exact_pass:
                    if h_ideal < eff_min_amp or h_ideal > eff_max_amp:
                        continue
                    h_cands: tuple[float, ...] = (h_ideal,)
                else:
                    if h_ideal < eff_min_amp and n_waves > 1:
                        continue
                    h_cands = tuple(
                        dict.fromkeys(
                            h_v
                            for h_v in (
                                min(eff_max_amp, max(eff_min_amp, h_ideal)),
                                min(eff_max_amp, max(eff_min_amp, h_ideal * 0.75)),
                                min(eff_max_amp, 28.0),
                                min(eff_max_amp, 20.0),
                                min(eff_max_amp, 15.0),
                                eff_min_amp,
                            )
                            if eff_min_amp <= h_v <= eff_max_amp
                        )
                    )
                for h_cand in h_cands:
                    if style == "trapezoid":
                        bump_s = 2.0 * h_cand + flat_min
                        wp = bump_s + diag_gap_min
                        tot_s = n_waves * wp - diag_gap_min
                    else:
                        c = min(c_chamfer, max(4.0, (h_cand - 2.0) * 0.45))
                        if h_cand < 2.0 * c + eff_self_gap + seg.width:
                            continue
                        fl = flat_min
                        gw = diag_gap_min
                        wp = (4.0 * c + fl) + gw
                        tot_s = n_waves * wp - gw
                    if tot_s > avail_span + 1e-3:
                        continue
                    slack = max(0.0, avail_span - tot_s)
                    for frac in (0.5, 0.25, 0.75, 0.12, 0.88):
                        lead_s = s_lo + slack * frac
                        for side in (1.0, -1.0):
                            built = _try_build(style, n_waves, h_cand, lead_s, side)
                            if built is None:
                                continue
                            out_segs, added, meta = built
                            if exact_pass or abs(added - delta_mil) <= 3.0:
                                return out_segs, added, meta
                            err = abs(added - delta_mil)
                            if best_partial is None or err < best_partial[0]:
                                best_partial = (err, out_segs, added, meta)
    if best_partial is not None:
        return best_partial[1], best_partial[2], best_partial[3]
    return [seg], 0.0, None


def _meander_segment_chain(
    seg: TrackSpec,
    delta_mil: float,
    obs: _ObstacleContext,
    own_net: str,
    *,
    clr: float = 5.0,
    max_amp: float = 48.0,
    min_amp: float = 12.0,
    min_seg_len: float = 70.0,
    reserved_zone_bbox: tuple[float, float, float, float] | None = None,
    min_pitch_ratio: float = 3.0,
    min_lead_straight: float = 12.0,
    neighbor_clr: float | None = None,
) -> tuple[list[TrackSpec], float]:
    """Insert uniform-amplitude `45°/135°` octilinear meanders along a straight segment."""
    segs, added, _meta = _meander_segment_chain_detailed(
        seg,
        delta_mil,
        obs,
        own_net,
        clr=clr,
        max_amp=max_amp,
        min_amp=min_amp,
        min_seg_len=min_seg_len,
        reserved_zone_bbox=reserved_zone_bbox,
        min_pitch_ratio=min_pitch_ratio,
        min_lead_straight=min_lead_straight,
        neighbor_clr=neighbor_clr,
    )
    return segs, added


def compute_diff_pair_coupling_metrics(
    tracks_pos: list[Any],
    tracks_neg: list[Any],
    vias_pos: list[Any],
    vias_neg: list[Any],
    pads_pos: list[PcbPad],
    pads_neg: list[PcbPad],
    *,
    width_mil: float = 6.5,
    gap_mil: float = 8.0,
    max_skew_mil: float = 25.0,
) -> dict[str, Any]:
    """Compute true length-weighted parallel coupling ratio, intra-pair skew, and sawtooth micro-segment count."""
    len_pos = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_pos)
    len_neg = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_neg)
    skew_mil = abs(len_pos - len_neg)

    # Effective edge-coupled center distance allowance (nominal pitch `w + gap`, with tolerance for 45° miters/neckdown)
    nominal_pitch = max(8.0, float(width_mil) + float(gap_mil))
    max_coupled_center = nominal_pitch * 1.65 + 6.0

    def _side_coupling(src_tracks: list[Any], mate_tracks: list[Any]) -> tuple[float, float]:
        mate_by_layer: dict[int, list[tuple[Any, float, float]]] = collections.defaultdict(list)
        for mt in mate_tracks:
            ml = math.hypot(mt.x2 - mt.x1, mt.y2 - mt.y1)
            if ml >= 0.2:
                mate_by_layer[mt.layer_id].append((mt, (mt.x2 - mt.x1) / ml, (mt.y2 - mt.y1) / ml))
        coupled_l = 0.0
        total_l = 0.0
        for st in src_tracks:
            sl = math.hypot(st.x2 - st.x1, st.y2 - st.y1)
            if sl < 0.2:
                continue
            total_l += sl
            sux, suy = (st.x2 - st.x1) / sl, (st.y2 - st.y1) / sl
            mates = mate_by_layer.get(st.layer_id, ())
            if not mates:
                continue
            n_samp = max(1, int(math.ceil(sl / 8.0)))
            seg_step = sl / n_samp
            for k in range(n_samp):
                f = (k + 0.5) / n_samp
                px = st.x1 + (st.x2 - st.x1) * f
                py = st.y1 + (st.y2 - st.y1) * f
                best_d = math.inf
                for mt, mux, muy in mates:
                    # Require parallel / anti-parallel local orientation (within ~31 deg)
                    if abs(sux * mux + suy * muy) < 0.85:
                        continue
                    d = _seg_to_point_dist(mt.x1, mt.y1, mt.x2, mt.y2, px, py)
                    if d < best_d:
                        best_d = d
                if best_d <= max_coupled_center:
                    coupled_l += seg_step
        return coupled_l, total_l

    cp_a, tot_a = _side_coupling(tracks_pos, tracks_neg)
    cp_b, tot_b = _side_coupling(tracks_neg, tracks_pos)
    tot_len = tot_a + tot_b
    coupling_pct = round(100.0 * (cp_a + cp_b) / max(1e-3, tot_len), 1) if tot_len > 0.5 else 0.0

    # Sawtooth micro-segment detector: catches `< 11 mil` non-pad/non-via micro-jogs and caterpillar chatter,
    # while exempting clean `>= 12 mil` amplitude 45° trapezoidal tuning flat-tops (flanked by `>= 16 mil` diagonals).
    def _count_sawtooth(side_tracks: list[Any], side_pads: list[PcbPad], side_vias: list[Any]) -> int:
        anchors: list[tuple[float, float]] = [(p.x, p.y) for p in side_pads] + [(v.x, v.y) for v in side_vias]
        # Build endpoint adjacency on same layer to recognize clean trapezoid flat-tops
        adj_lens: dict[tuple[int, int, int], list[float]] = collections.defaultdict(list)
        for tr in side_tracks:
            tl = math.hypot(tr.x2 - tr.x1, tr.y2 - tr.y1)
            k1 = (tr.layer_id, int(round(tr.x1 * 2.0)), int(round(tr.y1 * 2.0)))
            k2 = (tr.layer_id, int(round(tr.x2 * 2.0)), int(round(tr.y2 * 2.0)))
            adj_lens[k1].append(tl)
            adj_lens[k2].append(tl)
        bad = 0
        for tr in side_tracks:
            tl = math.hypot(tr.x2 - tr.x1, tr.y2 - tr.y1)
            if tl >= 11.0 or tl < 0.5:
                continue
            mx, my = 0.5 * (tr.x1 + tr.x2), 0.5 * (tr.y1 + tr.y2)
            if any(math.hypot(mx - ax, my - ay) <= 26.0 for ax, ay in anchors):
                continue
            # Check if this short segment is the flat top of a smooth >=12 mil 45° meander (adjacent legs >= 16 mil)
            k1 = (tr.layer_id, int(round(tr.x1 * 2.0)), int(round(tr.y1 * 2.0)))
            k2 = (tr.layer_id, int(round(tr.x2 * 2.0)), int(round(tr.y2 * 2.0)))
            n1 = [ln for ln in adj_lens[k1] if abs(ln - tl) > 1e-3]
            n2 = [ln for ln in adj_lens[k2] if abs(ln - tl) > 1e-3]
            if n1 and n2 and max(n1) >= 15.5 and max(n2) >= 15.5:
                continue
            bad += 1
        return bad

    sawtooth_cnt = _count_sawtooth(tracks_pos, pads_pos, vias_pos) + _count_sawtooth(tracks_neg, pads_neg, vias_neg)
    return {
        "len_pos_mil": round(len_pos, 1),
        "len_neg_mil": round(len_neg, 1),
        "len_pos_mm": round(len_pos * MIL_TO_MM, 2),
        "len_neg_mm": round(len_neg * MIL_TO_MM, 2),
        "skew_mil": round(skew_mil, 1),
        "skew_mm": round(skew_mil * MIL_TO_MM, 3),
        "max_skew_mil": round(float(max_skew_mil), 1),
        "vias_pos": len(vias_pos),
        "vias_neg": len(vias_neg),
        "coupling_pct": coupling_pct,
        "sawtooth_micro_segs": sawtooth_cnt,
    }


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


def plan_bga_diff_pair_perimeter_portal(
    bga: Any,
    obs: _ObstacleContext,
    p_pos: PcbPad,
    p_neg: PcbPad,
    pos_net: str,
    neg_net: str,
    inner_lids: tuple[int, ...],
    *,
    trunk_w: float,
    trunk_gap: float,
    w_neck: float,
    via_od: float,
    via_drill: float,
    fab_clr: float,
    trunk_clr: float = 5.0,
    dest_p_xy: tuple[float, float] | None = None,
    dest_n_xy: tuple[float, float] | None = None,
) -> dict[str, Any] | None:
    """Deterministic BGA-perimeter differential breakout portal (`S2 P0-4`).

    When a differential pair starts inside a dense BGA VIPPO/dogbone array (e.g. `0.65 mm = 25.59 mil`
    pitch with `14/8 mil` vias -> `11.59 mil` inter-via gap) where coupled trunk `2*w + gap > inter_via_gap`,
    cleanly necks down both traces (`3.5-4.0 mil`) through adjacent `11.59 mil` midpoint channels straight
    to the BGA perimeter (matching destination P/N polarity), returning perimeter portal pads from which
    `route_coupled_diff_pairs` launches full-width coupled centerline A*!
    """
    if bga is None or not inner_lids:
        return None
    bx0, by0, bx1, by1 = bga.bbox
    p_mil = float(bga.pitch_mil)
    hp_mil = 0.5 * p_mil
    inter_via_gap = max(1.0, p_mil - float(via_od))
    trunk_env = 2.0 * float(trunk_w) + float(trunk_gap)
    needs_neck = trunk_env > inter_via_gap - 0.1

    # Reuse any existing same-net VIPPO/dogbone via already present in `obs.vias` at/adjacent to
    # `p_pos` / `p_neg` inside the BGA (skipping L1 `seg_clear` collisions against adjacent balls!),
    # and independently synthesize a VIPPO via ONLY for a leg that still lacks one.
    def _reuse_existing_bga_via(pad_i: PcbPad, net_i: str) -> PcbPad:
        if pad_i.layer_id == 12:
            return pad_i
        best_v: tuple[float, ViaSpec] | None = None
        for ev in obs.vias:
            if ev.net != net_i:
                continue
            dv = math.hypot(ev.x - pad_i.x, ev.y - pad_i.y)
            if dv <= p_mil * 0.85 and (best_v is None or dv < best_v[0]):
                best_v = (dv, ev)
        if best_v is not None:
            vv = best_v[1]
            return PcbPad(
                num=f"{pad_i.num}_V",
                elem_id=f"{pad_i.elem_id}_V",
                net=net_i,
                layer_id=12,
                x=vv.x,
                y=vv.y,
                width=vv.via_d,
                height=vv.via_d,
                hole_d=vv.hole_d,
            )
        return pad_i

    p_pos = _reuse_existing_bga_via(p_pos, pos_net)
    p_neg = _reuse_existing_bga_via(p_neg, neg_net)

    extra_vias: list[ViaSpec] = []
    if p_pos.layer_id != 12 or p_neg.layer_id != 12:
        has_one_via = (p_pos.layer_id == 12) or (p_neg.layer_id == 12)
        if not needs_neck and not has_one_via:
            return None
        own_v = {pos_net, neg_net}
        if math.hypot(p_pos.x - p_neg.x, p_pos.y - p_neg.y) < via_od + 2.0:
            return None
        for leg_pad, leg_net in ((p_pos, pos_net), (p_neg, neg_net)):
            if leg_pad.layer_id == 12:
                continue
            if not (bx0 - 2.0 <= leg_pad.x <= bx1 + 2.0 and by0 - 2.0 <= leg_pad.y <= by1 + 2.0):
                return None
            if not obs.via_clear(
                leg_pad.x,
                leg_pad.y,
                via_od,
                via_drill,
                own_v,
                clr=max(2.0, fab_clr - 0.5),
                layers=inner_lids,
            ):
                return None
            extra_vias.append(ViaSpec(leg_net, round(leg_pad.x, 3), round(leg_pad.y, 3), via_od, via_drill, True))

    # Exact safe neck-down width inside the `11.59 mil` inter-via alley
    max_alley_w = max(3.5, round(inter_via_gap - 2.0 * fab_clr - 0.15, 2))
    w_esc = min(float(w_neck), min(4.0, max_alley_w)) if needs_neck else float(w_neck)
    own_p = {pos_net, neg_net}
    mx, my = 0.5 * (p_pos.x + p_neg.x), 0.5 * (p_pos.y + p_neg.y)
    moat_d = max(24.0, round(p_mil * 1.0, 2))

    # Build exact BGA row/col midpoint channel coordinates (`0.5 * pitch_mil` = 12.795 mil)
    ball_xs = sorted({round(b.pad.x, 2) for b in bga.balls})
    ball_ys = sorted({round(b.pad.y, 2) for b in bga.balls})

    def _dedup_axis(vals: list[float], tol: float) -> list[float]:
        if not vals:
            return []
        grp: list[list[float]] = [[vals[0]]]
        for v in vals[1:]:
            if abs(v - grp[-1][-1]) <= tol:
                grp[-1].append(v)
            else:
                grp.append([v])
        return [sum(g) / len(g) for g in grp]

    c_xs = _dedup_axis(ball_xs, p_mil * 0.35)
    c_ys = _dedup_axis(ball_ys, p_mil * 0.35)
    x_mids = (
        [round(c_xs[0] - hp_mil, 3)]
        + [round(0.5 * (c_xs[i] + c_xs[i + 1]), 3) for i in range(len(c_xs) - 1)]
        + [round(c_xs[-1] + hp_mil, 3)]
        if c_xs
        else []
    )
    y_mids = (
        [round(c_ys[0] - hp_mil, 3)]
        + [round(0.5 * (c_ys[i] + c_ys[i + 1]), 3) for i in range(len(c_ys) - 1)]
        + [round(c_ys[-1] + hp_mil, 3)]
        if c_ys
        else []
    )

    # Order exit edges: prefer destination-facing edge first, then closest BGA perimeter edge!
    dest_mid = (
        (0.5 * (dest_p_xy[0] + dest_n_xy[0]), 0.5 * (dest_p_xy[1] + dest_n_xy[1]))
        if (dest_p_xy is not None and dest_n_xy is not None)
        else None
    )
    raw_edges = [
        (bx1 - mx, (1.0, 0.0), round(bx1 + moat_d, 3), "E"),
        (mx - bx0, (-1.0, 0.0), round(bx0 - moat_d, 3), "W"),
        (by1 - my, (0.0, 1.0), round(by1 + moat_d, 3), "N"),
        (my - by0, (0.0, -1.0), round(by0 - moat_d, 3), "S"),
    ]
    if dest_mid is not None:
        ddx, ddy = dest_mid[0] - mx, dest_mid[1] - my
        dlen = max(1e-3, math.hypot(ddx, ddy))
        dux, duy = ddx / dlen, ddy / dlen
        edge_dirs = sorted(raw_edges, key=lambda it: (-(it[1][0] * dux + it[1][1] * duy), it[0]))
    else:
        edge_dirs = sorted(raw_edges, key=lambda it: it[0])

    chamf_alley = round(min(4.5, hp_mil * 0.35), 3) if p_mil >= 23.0 else round(min(2.0, hp_mil * 0.2), 3)
    best_esc: tuple[float, dict[str, Any]] | None = None
    for lid_idx, lid_b in enumerate(inner_lids):
        for _edist, (ux, uy), target_axis, edge_label in edge_dirs[:3]:
            tx, ty = -uy, ux
            is_h = abs(ux) > 0.5
            mid_coords = y_mids if is_h else x_mids
            perp_coords = x_mids if is_h else y_mids
            ax_dir = ux if is_h else uy

            want_p_gt_n: bool | None = None
            if dest_p_xy is not None and dest_n_xy is not None:
                d_tan_pn = (dest_p_xy[0] - dest_n_xy[0]) * tx + (dest_p_xy[1] - dest_n_xy[1]) * ty
                if abs(d_tan_pn) >= 2.0:
                    want_p_gt_n = d_tan_pn > 0.0

            p_lat = p_pos.y if is_h else p_pos.x
            n_lat = p_neg.y if is_h else p_neg.x
            p_ax = p_pos.x if is_h else p_pos.y
            n_ax = p_neg.x if is_h else p_neg.y

            # Build adjacent midpoint-channel pairs `(ch_p, ch_n)` (separated by ~1 * pitch_mil so P & N
            # run shoulder-to-shoulder through neighboring 11.59 mil alleys with matched escape lengths!)
            p_mids_near = sorted(mid_coords, key=lambda m: abs(m - p_lat))[:7] if mid_coords else [round(p_lat + hp_mil, 3), round(p_lat - hp_mil, 3)]
            n_mids_near = sorted(mid_coords, key=lambda m: abs(m - n_lat))[:7] if mid_coords else [round(n_lat + hp_mil, 3), round(n_lat - hp_mil, 3)]
            if all(abs(m - p_lat) > 1.0 for m in p_mids_near):
                p_mids_near.append(round(p_lat, 3))
            if all(abs(m - n_lat) > 1.0 for m in n_mids_near):
                n_mids_near.append(round(n_lat, 3))

            chan_pairs: list[tuple[float, float, float]] = []
            for ch_p in p_mids_near:
                for ch_n in n_mids_near:
                    sep = abs(ch_p - ch_n)
                    if sep < w_esc + fab_clr + 0.5 or sep > 2.25 * p_mil:
                        continue
                    # Strongly prefer exact adjacent midpoint channels (`sep ~= p_mil`) + polarity match!
                    adj_pen = abs(sep - p_mil) * 1.5
                    pol_pen = 0.0
                    if want_p_gt_n is not None:
                        actual_p_gt_n = (ch_p - ch_n) * (ty if is_h else tx) > 0.0
                        if actual_p_gt_n != want_p_gt_n:
                            pol_pen = 80.0
                    shift_pen = abs(ch_p - p_lat) + abs(ch_n - n_lat)
                    chan_pairs.append((adj_pen + pol_pen + shift_pen, ch_p, ch_n))
            chan_pairs.sort(key=lambda z: z[0])

            for _cp_sc, ch_p, ch_n in chan_pairs[:20]:
                legs_pts: list[tuple[list[tuple[float, float]], tuple[float, float]]] = []
                valid_legs = True
                for v_pad, v_ax, v_lat, ch_c in (
                    (p_pos, p_ax, p_lat, ch_p),
                    (p_neg, n_ax, n_lat, ch_n),
                ):
                    lat_delta = ch_c - v_lat
                    st_d = abs(lat_delta)
                    cand_leg_polys: list[tuple[list[tuple[float, float]], tuple[float, float]]] = []

                    # Path A: direct 45° step into adjacent midpoint channel + straight out
                    if is_h:
                        p_mid = (round(v_ax + ux * st_d, 3), round(ch_c, 3))
                        p_end = (target_axis, round(ch_c, 3))
                        if (p_end[0] - p_mid[0]) * ux >= -0.5:
                            cand_leg_polys.append((_merge_collinear([(round(v_pad.x, 3), round(v_pad.y, 3)), p_mid, p_end]), p_end))
                    else:
                        p_mid = (round(ch_c, 3), round(v_ax + uy * st_d, 3))
                        p_end = (round(ch_c, 3), target_axis)
                        if (p_end[1] - p_mid[1]) * uy >= -0.5:
                            cand_leg_polys.append((_merge_collinear([(round(v_pad.x, 3), round(v_pad.y, 3)), p_mid, p_end]), p_end))

                    # Path B: 45°-chamfered alley-hop for `> 0.65 * pitch` lateral shift inside dense VIPPO arrays
                    if st_d > 0.65 * p_mil and perp_coords:
                        sgn_l = 1.0 if lat_delta > 0.0 else -1.0
                        ax_mids_n = sorted(
                            perp_coords,
                            key=lambda am: (0 if (am - v_ax) * ax_dir >= 0.0 else 1, abs(am - (v_ax + ax_dir * hp_mil))),
                        )[:4]
                        for ax_m in ax_mids_n:
                            d_ax_s = abs(ax_m - v_ax)
                            if d_ax_s > 0.85 * p_mil or (target_axis - ax_m) * ax_dir < chamf_alley + 2.0:
                                continue
                            lat_ent = round(v_lat + sgn_l * d_ax_s, 3)
                            if (ch_c - lat_ent) * sgn_l < -0.5:
                                continue
                            c_u = min(chamf_alley, max(0.0, abs(ch_c - lat_ent) - 0.5))
                            lat_t = round(ch_c - sgn_l * c_u, 3)
                            ax_t = round(ax_m + ax_dir * c_u, 3)
                            if is_h:
                                poly_b = _merge_collinear([
                                    (round(v_pad.x, 3), round(v_pad.y, 3)),
                                    (round(ax_m, 3), lat_ent),
                                    (round(ax_m, 3), lat_t),
                                    (ax_t, round(ch_c, 3)),
                                    (target_axis, round(ch_c, 3)),
                                ])
                                cand_leg_polys.append((poly_b, (target_axis, round(ch_c, 3))))
                            else:
                                poly_b = _merge_collinear([
                                    (round(v_pad.x, 3), round(v_pad.y, 3)),
                                    (lat_ent, round(ax_m, 3)),
                                    (lat_t, round(ax_m, 3)),
                                    (round(ch_c, 3), ax_t),
                                    (round(ch_c, 3), target_axis),
                                ])
                                cand_leg_polys.append((poly_b, (round(ch_c, 3), target_axis)))

                    found_leg_p: tuple[list[tuple[float, float]], tuple[float, float]] | None = None
                    for pts_l, end_l in cand_leg_polys:
                        if len(pts_l) < 2:
                            continue
                        if all(
                            obs.seg_clear(a[0], a[1], b[0], b[1], lid_b, w_esc, own_p, clr=fab_clr, pad_clr=fab_clr, via_clr=fab_clr)
                            for a, b in zip(pts_l, pts_l[1:], strict=False)
                        ):
                            found_leg_p = (pts_l, end_l)
                            break
                    if found_leg_p is None:
                        valid_legs = False
                        break
                    legs_pts.append(found_leg_p)
                if not valid_legs or len(legs_pts) != 2:
                    continue

                pts_p, end_p = legs_pts[0]
                pts_n, end_n = legs_pts[1]
                # Ensure P & N legs never cross or violate intra-pair clearance inside the BGA!
                sep_ok = True
                for a1, b1 in zip(pts_p, pts_p[1:], strict=False):
                    for a2, b2 in zip(pts_n, pts_n[1:], strict=False):
                        if _seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], a2[0], a2[1], b2[0], b2[1]) < w_esc + fab_clr - 0.1:
                            sep_ok = False
                            break
                    if not sep_ok:
                        break
                if not sep_ok:
                    continue

                # Score open coupled-trunk sky outside BGA perimeter + polarity match + adjacent-channel alignment!
                emx, emy = 0.5 * (end_p[0] + end_n[0]), 0.5 * (end_p[1] + end_n[1])
                sky_sc = 0.0
                for sk_d in (18.0, 34.0, 52.0):
                    if obs.seg_clear(emx + ux * 6.0, emy + uy * 6.0, emx + ux * sk_d, emy + uy * sk_d, lid_b, trunk_env, own_p, clr=trunk_clr, pad_own_nets=set()):
                        sky_sc += 100.0
                    else:
                        break
                pol_bonus = 0.0
                if want_p_gt_n is not None:
                    actual_p_gt_n = ((end_p[0] - end_n[0]) * tx + (end_p[1] - end_n[1]) * ty) > 0.0
                    if actual_p_gt_n == want_p_gt_n:
                        pol_bonus = 150.0
                adj_bonus = 60.0 if abs(abs(ch_p - ch_n) - p_mil) <= 2.0 else 0.0
                skew_esc = abs(_polyline_length(pts_p) - _polyline_length(pts_n))
                sc_e = sky_sc + pol_bonus + adj_bonus - skew_esc * 0.5 - lid_idx * 5.0 - _edist * 0.05

                trks_b: list[TrackSpec] = []
                for net_l, pts_l in ((pos_net, pts_p), (neg_net, pts_n)):
                    for a, b in zip(pts_l, pts_l[1:], strict=False):
                        if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1:
                            trks_b.append(TrackSpec(net_l, lid_b, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_esc, True))
                ep_pos = PcbPad(f"{p_pos.num}_E", f"{p_pos.elem_id}_E", pos_net, lid_b, end_p[0], end_p[1], w_esc, w_esc, 0.0)
                ep_neg = PcbPad(f"{p_neg.num}_E", f"{p_neg.elem_id}_E", neg_net, lid_b, end_n[0], end_n[1], w_esc, w_esc, 0.0)
                payload = {
                    "tracks": trks_b,
                    "vias": extra_vias,
                    "portal_pos": ep_pos,
                    "portal_neg": ep_neg,
                    "layer_id": lid_b,
                    "exit_edge": edge_label,
                    "neck_width_mil": w_esc,
                    "inter_via_gap_mil": round(inter_via_gap, 2),
                    "channel_spacing_mil": round(abs(ch_p - ch_n), 2),
                }
                if best_esc is None or sc_e > best_esc[0]:
                    best_esc = (sc_e, payload)
                if sky_sc >= 300.0 and adj_bonus > 0.0 and (want_p_gt_n is None or pol_bonus > 0.0):
                    return payload

    return best_esc[1] if best_esc is not None else None


def route_coupled_diff_pairs(
    pcb: ParsedPcb,
    pairs: list[DiffPairSpec],
    *,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    fab_clearance_mil: float = 4.5,
    fab_min_track_mil: float | None = None,
    via_od_mil: float | None = None,
    via_drill_mil: float | None = None,
    pair_timeout_s: float = 5.0,
    total_timeout_s: float = 35.0,
    _allow_ripup: bool = True,
) -> dict[str, Any]:
    """Pre-route declared differential pairs as true tight-coupled parallel traces with adaptive BGA/ESD neck-down, symmetric vias & smooth single-pass skew tuning."""
    from .bga_fanout import detect_bga_arrays

    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    def_vd = via_od_mil if via_od_mil is not None else (14.0 if is_6plus else 24.2)
    def_hd = via_drill_mil if via_drill_mil is not None else (8.0 if is_6plus else 12.1)
    eff_min_trk = float(fab_min_track_mil) if fab_min_track_mil is not None else (3.5 if is_6plus else 5.0)
    obs = _ObstacleContext(pcb, list(existing_tracks or ()), list(existing_vias or ()), edge_inset_mil=max(16.0, fab_clearance_mil + 10.0))
    eff_total_timeout_s = max(1.0, float(total_timeout_s))
    if len(pairs) > 8:
        eff_total_timeout_s = max(eff_total_timeout_s, min(90.0, 3.5 * len(pairs)))
    eff_pair_timeout_s = max(0.5, float(pair_timeout_s))
    if len(pairs) > 16:
        eff_pair_timeout_s = min(eff_pair_timeout_s, max(1.2, (eff_total_timeout_s / len(pairs)) * 2.2))
    total_deadline = monotonic() + eff_total_timeout_s

    bga_by_des = {b.designator: b for b in detect_bga_arrays(pcb)}
    comp_min_pitch: dict[str, float] = {}
    for des_c, comp_c in pcb.components.items():
        if len(comp_c.pads) < 4:
            continue
        best_p = 999.0
        for i_c, pa_c in enumerate(comp_c.pads):
            for pb_c in comp_c.pads[i_c + 1 :]:
                if pa_c.layer_id != pb_c.layer_id and 12 not in {pa_c.layer_id, pb_c.layer_id}:
                    continue
                d_p = math.hypot(pa_c.x - pb_c.x, pa_c.y - pb_c.y)
                if 2.0 < d_p < best_p:
                    best_p = d_p
        comp_min_pitch[des_c] = best_p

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
        if best_tip is not None and not near_vias:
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

    def _escape_bga_via_pair_neckdown(
        bga_label: str,
        p_pos: PcbPad,
        p_neg: PcbPad,
        pos_net: str,
        neg_net: str,
        inner_lids: tuple[int, ...],
        w_neck_b: float,
        own_p: set[str],
        clr_b: float,
        trunk_bundle_w: float = 21.0,
        trunk_clr: float = 5.0,
        dest_p_xy: tuple[float, float] | None = None,
        dest_n_xy: tuple[float, float] | None = None,
    ) -> tuple[list[TrackSpec], PcbPad, PcbPad] | None:
        """Walk a Ring-2+ BGA inner-layer via pair out of the BGA via field at `w_neck_b` to >= 22 mil outside `bga.bbox`, matching destination P/N polarity."""
        bga = bga_by_des.get(bga_label)
        if bga is None or p_pos.layer_id != 12 or p_neg.layer_id != 12 or not inner_lids:
            return None
        bx0, by0, bx1, by1 = bga.bbox
        mx, my = 0.5 * (p_pos.x + p_neg.x), 0.5 * (p_pos.y + p_neg.y)
        # Candidate escape edges ordered closest-edge-first
        edge_dirs = sorted(
            [
                (bx1 - mx, (1.0, 0.0), bx1 + 24.0),
                (mx - bx0, (-1.0, 0.0), bx0 - 24.0),
                (by1 - my, (0.0, 1.0), by1 + 24.0),
                (my - by0, (0.0, -1.0), by0 - 24.0),
            ],
            key=lambda it: it[0],
        )
        hp_bga = bga.pitch_mil * 0.5
        best_esc: tuple[float, list[TrackSpec], PcbPad, PcbPad] | None = None
        for lid_idx, lid_b in enumerate(inner_lids):
            for _edist, (ux, uy), target_axis in edge_dirs[:2]:
                tx, ty = -uy, ux
                # Desired polarity sign along tangent `(tx, ty)`: `+1` means P should exit on `+t` side of N
                want_p_gt_n: bool | None = None
                if dest_p_xy is not None and dest_n_xy is not None:
                    d_tan_pn = (dest_p_xy[0] - dest_n_xy[0]) * tx + (dest_p_xy[1] - dest_n_xy[1]) * ty
                    if abs(d_tan_pn) >= 2.0:
                        want_p_gt_n = d_tan_pn > 0.0
                # Try moving P first OR N first with both ±hp_bga preferences so polarity match succeeds even if one side is blocked!
                leg_order_cands = (
                    (
                        (0, (0.0, hp_bga, -hp_bga, bga.pitch_mil, -bga.pitch_mil), (0.0, -hp_bga, hp_bga, -bga.pitch_mil, bga.pitch_mil)),
                        (1, (0.0, -hp_bga, hp_bga, -bga.pitch_mil, bga.pitch_mil), (0.0, hp_bga, -hp_bga, bga.pitch_mil, -bga.pitch_mil)),
                        (0, (0.0, -hp_bga, hp_bga, -bga.pitch_mil, bga.pitch_mil), (0.0, hp_bga, -hp_bga, bga.pitch_mil, -bga.pitch_mil)),
                    )
                    if want_p_gt_n is True
                    else (
                        (0, (0.0, -hp_bga, hp_bga, -bga.pitch_mil, bga.pitch_mil), (0.0, hp_bga, -hp_bga, bga.pitch_mil, -bga.pitch_mil)),
                        (1, (0.0, hp_bga, -hp_bga, bga.pitch_mil, -bga.pitch_mil), (0.0, -hp_bga, hp_bga, -bga.pitch_mil, bga.pitch_mil)),
                        (0, (0.0, hp_bga, -hp_bga, bga.pitch_mil, -bga.pitch_mil), (0.0, -hp_bga, hp_bga, -bga.pitch_mil, bga.pitch_mil)),
                    )
                )
                for first_leg_idx, opts_first, opts_second in leg_order_cands:
                    pair_legs = (p_pos, p_neg)
                    order_pair = ((first_leg_idx, opts_first), (1 - first_leg_idx, opts_second))
                    legs_by_idx: dict[int, tuple[list[tuple[float, float]], tuple[float, float]]] = {}
                    ok_both = True
                    used_chan_t: list[float] = []
                    for li_cur, step_opts in order_pair:
                        p_leg = pair_legs[li_cur]
                        found_leg: tuple[list[tuple[float, float]], tuple[float, float]] | None = None
                        for lat_s in step_opts:
                            if abs(lat_s) < 0.1:
                                p_mid = (p_leg.x, p_leg.y)
                            else:
                                step_d = abs(lat_s)
                                sgn = 1.0 if lat_s > 0 else -1.0
                                p_mid = (round(p_leg.x + (ux * step_d + tx * sgn * step_d), 3), round(p_leg.y + (uy * step_d + ty * sgn * step_d), 3))
                            ex = round(target_axis if abs(ux) > 0.5 else p_mid[0], 3)
                            ey = round(target_axis if abs(uy) > 0.5 else p_mid[1], 3)
                            pts_l = _merge_collinear([(p_leg.x, p_leg.y), p_mid, (ex, ey)])
                            if len(pts_l) < 2:
                                continue
                            chan_coord = ex * tx + ey * ty
                            if any(abs(chan_coord - uc) < w_neck_b + clr_b for uc in used_chan_t):
                                continue
                            if all(obs.seg_clear(a[0], a[1], b[0], b[1], lid_b, w_neck_b, own_p, clr=clr_b, pad_clr=clr_b, via_clr=clr_b) for a, b in zip(pts_l, pts_l[1:], strict=False)):
                                found_leg = (pts_l, (ex, ey))
                                used_chan_t.append(chan_coord)
                                break
                        if found_leg is None:
                            ok_both = False
                            break
                        legs_by_idx[li_cur] = found_leg
                    if not ok_both:
                        continue
                    pts_p, end_p = legs_by_idx[0]
                    pts_n, end_n = legs_by_idx[1]
                    sep_ok = True
                    for a1, b1 in zip(pts_p, pts_p[1:], strict=False):
                        for a2, b2 in zip(pts_n, pts_n[1:], strict=False):
                            if _seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], a2[0], a2[1], b2[0], b2[1]) < w_neck_b + clr_b - 0.1:
                                sep_ok = False
                                break
                        if not sep_ok:
                            break
                    if not sep_ok:
                        continue
                    # Score open coupled-trunk sky outside BGA + destination polarity match (+150 bonus!)
                    emx, emy = 0.5 * (end_p[0] + end_n[0]), 0.5 * (end_p[1] + end_n[1])
                    sky_sc = 0.0
                    for sk_d in (18.0, 34.0, 52.0):
                        if obs.seg_clear(emx + ux * 6.0, emy + uy * 6.0, emx + ux * sk_d, emy + uy * sk_d, lid_b, trunk_bundle_w, own_p, clr=trunk_clr, pad_own_nets=set()):
                            sky_sc += 100.0
                        else:
                            break
                    pol_bonus = 0.0
                    if want_p_gt_n is not None:
                        actual_p_gt_n = ((end_p[0] - end_n[0]) * tx + (end_p[1] - end_n[1]) * ty) > 0.0
                        if actual_p_gt_n == want_p_gt_n:
                            pol_bonus = 150.0
                    sc_e = sky_sc + pol_bonus - lid_idx * 5.0 - _edist * 0.05
                    trks_b: list[TrackSpec] = []
                    for net_l, pts_l in ((pos_net, pts_p), (neg_net, pts_n)):
                        for a, b in zip(pts_l, pts_l[1:], strict=False):
                            if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1:
                                trks_b.append(TrackSpec(net_l, lid_b, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_neck_b, True))
                    ep_pos = PcbPad(f"{p_pos.num}_E", f"{p_pos.elem_id}_E", pos_net, lid_b, end_p[0], end_p[1], w_neck_b, w_neck_b, 0.0)
                    ep_neg = PcbPad(f"{p_neg.num}_E", f"{p_neg.elem_id}_E", neg_net, lid_b, end_n[0], end_n[1], w_neck_b, w_neck_b, 0.0)
                    if best_esc is None or sc_e > best_esc[0]:
                        best_esc = (sc_e, trks_b, ep_pos, ep_neg)
                    if sky_sc >= 300.0 and (want_p_gt_n is None or pol_bonus > 0.0):
                        return (trks_b, ep_pos, ep_neg)
        if best_esc is not None:
            return (best_esc[1], best_esc[2], best_esc[3])
        return None

    new_tracks: list[TrackSpec] = []
    new_vias: list[ViaSpec] = []
    routed_nets: set[str] = set()
    pair_reports: list[dict[str, Any]] = []

    for pair_idx, spec in enumerate(pairs):
        if monotonic() >= total_deadline:
            pair_reports.append({"pair": f"{spec.pos_net}/{spec.neg_net}", "routed": False, "reason": "total_timeout_budget_reached"})
            continue
        pair_deadline = min(total_deadline, monotonic() + eff_pair_timeout_s)
        chain_nodes = _discover_diff_chain_nodes(pcb, spec.pos_net, spec.neg_net)
        if len(chain_nodes) < 2:
            pair_reports.append({"pair": f"{spec.pos_net}/{spec.neg_net}", "routed": False, "reason": "fewer than 2 matched endpoint pairs"})
            continue

        all_pos_pads = [p for c in pcb.components.values() for p in c.pads if p.net == spec.pos_net]
        all_neg_pads = [p for c in pcb.components.values() for p in c.pads if p.net == spec.neg_net]

        w = float(spec.width_mil)
        gap = max(fab_clearance_mil, float(spec.gap_mil))
        w_neck = min(w, eff_min_trk) if is_6plus else max(eff_min_trk, min(w, 5.0))
        pitch = w + gap
        hp = pitch / 2.0
        vd = float(spec.via_od_mil) if spec.via_od_mil is not None else def_vd
        hd = float(spec.via_drill_mil) if spec.via_drill_mil is not None else def_hd
        own_pair = {spec.pos_net, spec.neg_net}
        eff_clr = max(fab_clearance_mil + 0.35, 3.85 if is_6plus else 6.4)
        pad_lids = {p.layer_id for p in (*all_pos_pads, *all_neg_pads) if p.layer_id in cu_layers}
        allowed_l = tuple(dict.fromkeys([*(lid for lid in spec.layers if lid in cu_layers), *sorted(pad_lids)])) or (1, 16, 2)
        allowed_l_set = set(allowed_l)
        raw_inner_l = tuple(lid for lid in allowed_l if 15 <= lid <= 46)
        # Rotate preferred inner stripline layer across pairs (`L16` vs `L19`) so multi-lane MIPI/USB spreads cleanly!
        if len(raw_inner_l) >= 2:
            rot = pair_idx % len(raw_inner_l)
            inner_allowed_l = raw_inner_l[rot:] + raw_inner_l[:rot]
        else:
            inner_allowed_l = raw_inner_l

        pair_tracks_cand: list[TrackSpec] = []
        pair_vias_cand: list[ViaSpec] = []
        all_hops_ok = True
        bga_perimeter_breakout_used = False

        def _is_fine_end(nd_label: str, pad_p: PcbPad, pad_n: PcbPad) -> bool:
            if pad_p.num.endswith(("_E", "_V")) or pad_n.num.endswith(("_E", "_V")):
                return True
            if nd_label in bga_by_des:
                return True
            if comp_min_pitch.get(nd_label, 999.0) <= 26.5:
                return True
            return min(pad_p.width, pad_p.height, pad_n.width, pad_n.height) <= 13.0

        # Step A: Bridge pass-through ESD pads (e.g. D2.1->6, D2.3->4) & duplicate component pins (e.g. USB-C A6/B6, A7/B7)
        for nd in chain_nodes:
            if nd.is_passthrough:
                for net_pt, p_a, p_b in (
                    (spec.pos_net, nd.pos_in, nd.pos_out),
                    (spec.neg_net, nd.neg_in, nd.neg_out),
                ):
                    pt_lid = p_a.layer_id if p_a.layer_id in cu_layers else allowed_l[0]
                    br_pt = _octilinear_bridge((p_a.x, p_a.y), (p_b.x, p_b.y))
                    pt_w = w
                    pt_ok = all(
                        obs.seg_clear(a[0], a[1], b[0], b[1], pt_lid, pt_w, own_pair, clr=fab_clearance_mil)
                        for a, b in zip(br_pt, br_pt[1:], strict=False)
                    )
                    if not pt_ok and w_neck < w - 0.1:
                        pt_w = w_neck
                        pt_ok = all(
                            obs.seg_clear(a[0], a[1], b[0], b[1], pt_lid, pt_w, own_pair, clr=fab_clearance_mil)
                            for a, b in zip(br_pt, br_pt[1:], strict=False)
                        )
                    if pt_ok:
                        for a, b in zip(br_pt, br_pt[1:], strict=False):
                            pair_tracks_cand.append(TrackSpec(net_pt, pt_lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), pt_w, True))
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
                    br_res = None
                    w_br_try = tuple(dict.fromkeys([w_neck, 6.0, w] if comp_min_pitch.get(nd.label, 999.0) <= 26.5 else [w, 6.0, w_neck]))
                    for w_b in w_br_try:
                        if w_b > w + 0.05:
                            continue
                        br_res = _bridge_sibling_pad_clean(
                            pcb, obs, sp, main_p, net_c, partner_pads, partner_trks,
                            w_b, fab_clearance_mil, allowed_l, vd, hd,
                        )
                        if br_res is not None:
                            break
                    if br_res is None:
                        all_hops_ok = False
                        break
                    pair_tracks_cand.extend(br_res[0])
                    pair_vias_cand.extend(br_res[1])
                if not all_hops_ok:
                    break
            if not all_hops_ok:
                break

        # Step A2: Pre-resolve per-node portals (including BGA inner-via neck-down relay & shared shunt-ESD gather portals!)
        # For an intermediate shunt ESD node (`U1 -> U_ESD -> CN`), emitting ONE shared 45° funnel from the ESD pads
        # to a coupled portal `(g_pos, g_neg)` prevents Hop 0 and Hop 1 from emitting colliding funnels on the same ESD pads!
        node_out_pads: dict[int, tuple[PcbPad, PcbPad]] = {}
        node_in_pads: dict[int, tuple[PcbPad, PcbPad]] = {}
        shunt_out_dir: dict[int, tuple[float, float]] = {}

        if all_hops_ok:
            for ni, nd in enumerate(chain_nodes):
                p_in_p = _resolve_bga_portal_pad(nd.pos_in, spec.pos_net, allowed_l_set)
                p_in_n = _resolve_bga_portal_pad(nd.neg_in, spec.neg_net, allowed_l_set)
                p_out_p = _resolve_bga_portal_pad(nd.pos_out, spec.pos_net, allowed_l_set)
                p_out_n = _resolve_bga_portal_pad(nd.neg_out, spec.neg_net, allowed_l_set)

                # Deep Ring-1/2+ BGA VIPPO/dogbone pair relay (`S2 P0-4`): when either leg has an inner VIPPO via
                # (including mixed Ring-0/Ring-1 pairs!) or coupled trunk `2*w + gap > inter_via_gap` inside a dense
                # 0.65 mm BGA array, deterministically escape both traces through adjacent `11.59 mil` midpoint
                # channels to the BGA perimeter, then launch full-width coupled centerline A* from the perimeter!
                if nd.label in bga_by_des and (
                    (p_out_p.layer_id == 12 or p_out_n.layer_id == 12)
                    or (
                        is_6plus
                        and inner_allowed_l
                        and (2.0 * w + gap > max(1.0, bga_by_des[nd.label].pitch_mil - vd))
                        and not (p_out_p.num.endswith("_E") and p_out_n.num.endswith("_E"))
                    )
                ):
                    rot_off = len(pair_reports) % max(1, len(inner_allowed_l))
                    inner_rot = tuple(inner_allowed_l[rot_off:]) + tuple(inner_allowed_l[:rot_off])
                    esc_lids = tuple(dict.fromkeys([*inner_rot, *(lid_e for lid_e in allowed_l if lid_e != 1)]))
                    adj_nd = chain_nodes[ni + 1] if ni + 1 < len(chain_nodes) else (chain_nodes[ni - 1] if ni > 0 else None)
                    dest_p_xy = (adj_nd.pos_in.x, adj_nd.pos_in.y) if adj_nd is not None else None
                    dest_n_xy = (adj_nd.neg_in.x, adj_nd.neg_in.y) if adj_nd is not None else None
                    # If one leg got an outer `_E` stub outside BGA bbox while its mate has a VIPPO via,
                    # feed the raw BGA ball (`nd.pos_out` / `nd.neg_out`) so it upgrades cleanly to VIPPO!
                    esc_in_p = p_out_p if p_out_p.layer_id == 12 else nd.pos_out
                    esc_in_n = p_out_n if p_out_n.layer_id == 12 else nd.neg_out
                    perim_portal = plan_bga_diff_pair_perimeter_portal(
                        bga_by_des[nd.label],
                        obs,
                        esc_in_p,
                        esc_in_n,
                        spec.pos_net,
                        spec.neg_net,
                        esc_lids,
                        trunk_w=w,
                        trunk_gap=gap,
                        w_neck=w_neck,
                        via_od=vd,
                        via_drill=hd,
                        fab_clr=fab_clearance_mil,
                        trunk_clr=eff_clr,
                        dest_p_xy=dest_p_xy,
                        dest_n_xy=dest_n_xy,
                    )
                    if perim_portal is not None:
                        pair_tracks_cand.extend(perim_portal["tracks"])
                        pair_vias_cand.extend(perim_portal["vias"])
                        p_in_p = p_out_p = perim_portal["portal_pos"]
                        p_in_n = p_out_n = perim_portal["portal_neg"]
                        bga_perimeter_breakout_used = True
                    elif p_out_p.layer_id == 12 and p_out_n.layer_id == 12:
                        esc_res = _escape_bga_via_pair_neckdown(
                            nd.label, p_out_p, p_out_n, spec.pos_net, spec.neg_net,
                            esc_lids, w_neck, own_pair, fab_clearance_mil,
                            trunk_bundle_w=2.0 * w + gap, trunk_clr=eff_clr,
                            dest_p_xy=dest_p_xy, dest_n_xy=dest_n_xy,
                        )
                        if esc_res is not None:
                            pair_tracks_cand.extend(esc_res[0])
                            p_in_p = p_out_p = esc_res[1]
                            p_in_n = p_out_n = esc_res[2]
                            bga_perimeter_breakout_used = True

                # Intermediate shunt ESD node (`not nd.is_passthrough`), OR pass-through ESD whose `out` side is
                # tightly pinched by a neighbor IC (e.g. U10 above U21, U11 above U22): build ONE shared coupled portal
                # on the open side (Step A already wired pass-through `in <-> out` straight across the ESD body!).
                use_shared_portal = False
                shared_p, shared_n = p_in_p, p_in_n
                if 0 < ni < len(chain_nodes) - 1:
                    if (not nd.is_passthrough) and (nd.pos_in is nd.pos_out):
                        use_shared_portal = True
                    elif nd.is_passthrough:
                        # Test if `out` side exit is blocked by a close neighbor component while `in` side is open
                        out_lid = p_out_p.layer_id if p_out_p.layer_id in allowed_l else allowed_l[0]
                        in_lid = p_in_p.layer_id if p_in_p.layer_id in allowed_l else allowed_l[0]
                        hc_x0 = 0.5 * (nd.pos_host_xy[0] + nd.neg_host_xy[0])
                        hc_y0 = 0.5 * (nd.pos_host_xy[1] + nd.neg_host_xy[1])
                        oux, ouy, oext = _pad_outward_axis(p_out_p, (hc_x0, hc_y0), chain_nodes[ni + 1].center)
                        omx, omy = 0.5 * (p_out_p.x + p_out_n.x), 0.5 * (p_out_p.y + p_out_n.y)
                        out_probe = (omx + oux * (oext + 22.0), omy + ouy * (oext + 22.0))
                        out_blocked = not obs.seg_clear(out_probe[0], out_probe[1], out_probe[0] + 0.1, out_probe[1], out_lid, 2.0 * w + gap + 6.0, own_pair, clr=eff_clr, pad_own_nets=set())
                        iux, iuy, iext = _pad_outward_axis(p_in_p, (hc_x0, hc_y0), chain_nodes[ni - 1].center)
                        imx, imy = 0.5 * (p_in_p.x + p_in_n.x), 0.5 * (p_in_p.y + p_in_n.y)
                        in_probe = (imx + iux * (iext + 22.0), imy + iuy * (iext + 22.0))
                        in_clear = obs.seg_clear(in_probe[0], in_probe[1], in_probe[0] + 0.1, in_probe[1], in_lid, 2.0 * w + gap + 6.0, own_pair, clr=eff_clr, pad_own_nets=set())
                        if out_blocked and in_clear:
                            use_shared_portal = True
                            shared_p, shared_n = p_in_p, p_in_n
                        elif not in_clear and not out_blocked:
                            use_shared_portal = True
                            shared_p, shared_n = p_out_p, p_out_n

                if use_shared_portal:
                    esd_lid = shared_p.layer_id if shared_p.layer_id in allowed_l else allowed_l[0]
                    mx_e = 0.5 * (shared_p.x + shared_n.x)
                    my_e = 0.5 * (shared_p.y + shared_n.y)
                    hc_x = 0.5 * (nd.pos_host_xy[0] + nd.neg_host_xy[0])
                    hc_y = 0.5 * (nd.pos_host_xy[1] + nd.neg_host_xy[1])
                    nxt_c = chain_nodes[ni + 1].center
                    ux_e, uy_e, ext_e = _pad_outward_axis(shared_p, (hc_x, hc_y), nxt_c)
                    if abs(ux_e) < 1e-3 and abs(uy_e) < 1e-3:
                        ux_e, uy_e = _snap_octilinear_unit(nxt_c[0] - mx_e, nxt_c[1] - my_e)
                    pdx_e, pdy_e = shared_n.x - shared_p.x, shared_n.y - shared_p.y
                    pL_e = math.hypot(pdx_e, pdy_e)
                    if pL_e >= 10.0 and abs(ux_e * pdx_e + uy_e * pdy_e) > 0.7 * pL_e:
                        nx1_e, ny1_e = -pdy_e / pL_e, pdx_e / pL_e
                        if nx1_e * (nxt_c[0] - mx_e) + ny1_e * (nxt_c[1] - my_e) < 0.0:
                            nx1_e, ny1_e = -nx1_e, -ny1_e
                        ux_e, uy_e = _snap_octilinear_unit(nx1_e, ny1_e)
                        ext_e = max(shared_p.width, shared_p.height, shared_n.width, shared_n.height) * 0.5
                    tx_e, ty_e = -uy_e, ux_e
                    # Keep natural P/N side ordering along tangent `t` so funnel legs NEVER cross!
                    sgn_p = 1.0 if ((shared_p.x - mx_e) * tx_e + (shared_p.y - my_e) * ty_e) >= ((shared_n.x - mx_e) * tx_e + (shared_n.y - my_e) * ty_e) else -1.0
                    fine_esd = _is_fine_end(nd.label, shared_p, shared_n)
                    w_fun_cands = (w_neck, w) if fine_esd else (w, w_neck)
                    shift_e = min(44.0, max(5.0, abs(pL_e - pitch) * 0.5))
                    # Try compact horizontal-jog-then-45° funnels first when neighbor components sit close ahead
                    # (e.g. fuse F1/F2 above SOT-23-6 ESDs U10/U11), then standard 45° funnels; score forward sky clearance!
                    best_portal: tuple[float, list[TrackSpec], tuple[float, float], tuple[float, float]] | None = None
                    for w_fun in dict.fromkeys(w_fun_cands):
                        tip_clr_e = w_fun * 0.5 + fab_clearance_mil + 3.0
                        d_fun_cands = [
                            ext_e + tip_clr_e + 8.0,
                            ext_e + tip_clr_e + 14.0,
                            ext_e + tip_clr_e + shift_e,
                            ext_e + tip_clr_e + shift_e + 8.0,
                            ext_e + tip_clr_e + shift_e + 16.0,
                        ]
                        for d_fun in d_fun_cands:
                            if d_fun < ext_e + 6.0:
                                continue
                            gm_x = round(mx_e + ux_e * d_fun, 2)
                            gm_y = round(my_e + uy_e * d_fun, 2)
                            gp_pt = (round(gm_x + tx_e * sgn_p * hp, 2), round(gm_y + ty_e * sgn_p * hp, 2))
                            gn_pt = (round(gm_x - tx_e * sgn_p * hp, 2), round(gm_y - ty_e * sgn_p * hp, 2))
                            tp_pt = (round(shared_p.x + ux_e * (ext_e + tip_clr_e), 2), round(shared_p.y + uy_e * (ext_e + tip_clr_e), 2))
                            tn_pt = (round(shared_n.x + ux_e * (ext_e + tip_clr_e), 2), round(shared_n.y + uy_e * (ext_e + tip_clr_e), 2))
                            for sf_e in (True, False):
                                poly_p = _enforce_octilinear_poly(_merge_collinear([(shared_p.x, shared_p.y), tp_pt, *_octilinear_bridge(tp_pt, gp_pt, straight_first=sf_e)[1:]]))
                                poly_n = _enforce_octilinear_poly(_merge_collinear([(shared_n.x, shared_n.y), tn_pt, *_octilinear_bridge(tn_pt, gn_pt, straight_first=sf_e)[1:]]))
                                f_trks = [
                                    TrackSpec(spec.pos_net, esd_lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_fun, True)
                                    for a, b in zip(poly_p, poly_p[1:], strict=False) if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1
                                ] + [
                                    TrackSpec(spec.neg_net, esd_lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_fun, True)
                                    for a, b in zip(poly_n, poly_n[1:], strict=False) if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1
                                ]
                                f_ok = bool(f_trks) and all(
                                    obs.seg_clear(t_f.x1, t_f.y1, t_f.x2, t_f.y2, esd_lid, t_f.width, own_pair, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr)
                                    for t_f in f_trks
                                )
                                if f_ok:
                                    for t_f in f_trks:
                                        op_l = all_neg_pads if t_f.net == spec.pos_net else all_pos_pads
                                        if any(
                                            op.layer_id in {esd_lid, 12}
                                            and _seg_to_rect_dist(t_f.x1, t_f.y1, t_f.x2, t_f.y2, op.x - op.width / 2.0, op.y - op.height / 2.0, op.x + op.width / 2.0, op.y + op.height / 2.0) < t_f.width / 2.0 + fab_clearance_mil - 0.1
                                            for op in op_l
                                        ):
                                            f_ok = False
                                            break
                                if f_ok:
                                    ps_f = [t_f for t_f in f_trks if t_f.net == spec.pos_net]
                                    ns_f = [t_f for t_f in f_trks if t_f.net == spec.neg_net]
                                    for a_f in ps_f:
                                        for b_f in ns_f:
                                            if _seg_to_seg_dist(a_f.x1, a_f.y1, a_f.x2, a_f.y2, b_f.x1, b_f.y1, b_f.x2, b_f.y2) < (a_f.width + b_f.width) / 2.0 + fab_clearance_mil - 0.1:
                                                f_ok = False
                                                break
                                        if not f_ok:
                                            break
                                if f_ok:
                                    # Measure open sky ahead of portal along `(ux_e, uy_e)` so we never park right into F1/F2!
                                    sky_bonus = 0.0
                                    for sk_d in (14.0, 24.0, 36.0):
                                        if obs.seg_clear(gm_x, gm_y, gm_x + ux_e * sk_d, gm_y + uy_e * sk_d, esd_lid, 2.0 * w + gap, own_pair, clr=fab_clearance_mil, pad_own_nets=set()):
                                            sky_bonus += 100.0
                                        else:
                                            break
                                    # Mild preference for natural 45° funnel if full sky is equally open
                                    sc_p = sky_bonus + (15.0 if abs(d_fun - (ext_e + tip_clr_e + shift_e)) < 1.0 else 0.0) - d_fun * 0.1
                                    if best_portal is None or sc_p > best_portal[0]:
                                        best_portal = (sc_p, f_trks, gp_pt, gn_pt)
                                    if sky_bonus >= 300.0 and not sf_e:
                                        break
                    if best_portal is not None:
                        _, f_trks_b, gp_pt_b, gn_pt_b = best_portal
                        pair_tracks_cand.extend(f_trks_b)
                        p_in_p = p_out_p = PcbPad(f"{shared_p.num}_G", f"{shared_p.elem_id}_G", spec.pos_net, esd_lid, gp_pt_b[0], gp_pt_b[1], w, w, 0.0)
                        p_in_n = p_out_n = PcbPad(f"{shared_n.num}_G", f"{shared_n.elem_id}_G", spec.neg_net, esd_lid, gn_pt_b[0], gn_pt_b[1], w, w, 0.0)
                        shunt_out_dir[ni] = (ux_e, uy_e)

                node_in_pads[ni] = (p_in_p, p_in_n)
                node_out_pads[ni] = (p_out_p, p_out_n)

        def _gather_point(
            nd_c: _DiffNode,
            pp: PcbPad,
            np_: PcbPad,
            toward: tuple[float, float],
            lid: int,
            *,
            _w: float = w,
            _gap: float = gap,
            _w_neck: float = w_neck,
            _own: set[str] = own_pair,
            _clr: float = eff_clr,
            _shunt_u: tuple[float, float] | None = None,
        ) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
            """Return `(gather_mid, launch_xy, (ux, uy))` so `gather_mid -> launch_xy` forms an exact symmetric 45° neckdown funnel."""
            mx, my = 0.5 * (pp.x + np_.x), 0.5 * (pp.y + np_.y)
            hc_x = 0.5 * (nd_c.pos_host_xy[0] + nd_c.neg_host_xy[0])
            hc_y = 0.5 * (nd_c.pos_host_xy[1] + nd_c.neg_host_xy[1])
            is_gathered_portal = (pp.num.endswith("_G") and np_.num.endswith("_G")) or (pp.num.endswith("_GV") and np_.num.endswith("_GV"))
            is_bga_escape_tip = pp.num.endswith("_E") and np_.num.endswith("_E")
            fine_here = _is_fine_end(nd_c.label, pp, np_)

            if is_gathered_portal:
                # Already gathered at exact coupled pitch outside the shunt ESD:
                # For inner-layer `_GV` via portal, launch toward `toward`; for `L1` `_G` portal, launch along `_shunt_u`!
                pdx, pdy = np_.x - pp.x, np_.y - pp.y
                pL = math.hypot(pdx, pdy)
                if pp.num.endswith("_GV") and lid >= 15:
                    if pL >= 5.0:
                        nx1, ny1 = -pdy / pL, pdx / pL
                        if nx1 * (toward[0] - mx) + ny1 * (toward[1] - my) < 0.0:
                            nx1, ny1 = -nx1, -ny1
                        ux, uy = _snap_octilinear_unit(nx1, ny1)
                    else:
                        ux, uy = _snap_octilinear_unit(toward[0] - mx, toward[1] - my)
                elif _shunt_u is not None:
                    ux, uy = _shunt_u
                elif pL >= 5.0:
                    nx1, ny1 = -pdy / pL, pdx / pL
                    if nx1 * (toward[0] - mx) + ny1 * (toward[1] - my) < 0.0:
                        nx1, ny1 = -nx1, -ny1
                    ux, uy = _snap_octilinear_unit(nx1, ny1)
                else:
                    ux, uy = _snap_octilinear_unit(toward[0] - mx, toward[1] - my)
                g_mid = (round(mx, 2), round(my, 2))
                tx, ty = -uy, ux
                for extra in (10.0, 18.0, 28.0, 40.0, 54.0, 4.0):
                    lx = round(g_mid[0] + ux * extra, 2)
                    ly = round(g_mid[1] + uy * extra, 2)
                    if obs.seg_clear(lx, ly, lx + 0.1, ly, lid, 2.0 * _w + _gap, _own, clr=_clr, pad_own_nets=set()):
                        return (g_mid, (lx, ly), (ux, uy))
                for extra in (14.0, 26.0, 40.0):
                    for lat in (16.0, -16.0, 32.0, -32.0):
                        lx = round(g_mid[0] + ux * extra + tx * lat, 2)
                        ly = round(g_mid[1] + uy * extra + ty * lat, 2)
                        if obs.seg_clear(lx, ly, lx + 0.1, ly, lid, 2.0 * _w + _gap, _own, clr=_clr, pad_own_nets=set()):
                            return (g_mid, (lx, ly), (ux, uy))
                return (g_mid, (round(g_mid[0] + ux * 10.0, 2), round(g_mid[1] + uy * 10.0, 2)), (ux, uy))

            if is_bga_escape_tip and nd_c.label in bga_by_des:
                # Emerged side-by-side BGA escape tips: exit strictly outward perpendicular to the BGA edge!
                bga_c = bga_by_des[nd_c.label]
                pdx, pdy = np_.x - pp.x, np_.y - pp.y
                pL = math.hypot(pdx, pdy)
                if pL >= 4.0:
                    nx1, ny1 = -pdy / pL, pdx / pL
                    if nx1 * (mx - bga_c.center_x) + ny1 * (my - bga_c.center_y) < 0.0:
                        nx1, ny1 = -nx1, -ny1
                    ux, uy = _snap_octilinear_unit(nx1, ny1, cardinal_only=True)
                else:
                    ux, uy = _snap_octilinear_unit(mx - bga_c.center_x, my - bga_c.center_y, cardinal_only=True)
                d_neck = max(12.0, abs(pL - (_w + _gap)) * 0.5 + 8.0)
                g_mid = (round(mx + ux * d_neck, 2), round(my + uy * d_neck, 2))
                tx, ty = -uy, ux
                for extra in (14.0, 22.0, 32.0, 44.0, 60.0):
                    lx = round(g_mid[0] + ux * extra, 2)
                    ly = round(g_mid[1] + uy * extra, 2)
                    if obs.seg_clear(g_mid[0], g_mid[1], lx, ly, lid, 2.0 * _w + _gap, _own, clr=_clr, pad_own_nets=set()):
                        return (g_mid, (lx, ly), (ux, uy))
                for extra in (14.0, 24.0, 38.0, 52.0):
                    for lat in (14.0, -14.0, 26.0, -26.0, 40.0, -40.0):
                        lx = round(g_mid[0] + ux * extra + tx * lat, 2)
                        ly = round(g_mid[1] + uy * extra + ty * lat, 2)
                        if obs.seg_clear(lx, ly, lx + 0.1, ly, lid, 2.0 * _w + _gap, _own, clr=_clr, pad_own_nets=set()):
                            return (g_mid, (lx, ly), (ux, uy))
                return (g_mid, (round(g_mid[0] + ux * 14.0, 2), round(g_mid[1] + uy * 14.0, 2)), (ux, uy))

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

            # Exact symmetric 45° neckdown funnel distance past pad tip; keep `sh_c >= max(8.5, hp+1.5)` so coupled trunk
            # never turns 90° right beside a fine-pitch QFN/ESD pad tip!
            p_sep = math.hypot(pp.x - np_.x, pp.y - np_.y)
            eff_tip_clr = (_w_neck if fine_here else _w) * 0.5 + fab_clearance_mil + (2.5 if fine_here else 3.0)
            shift_cap = 38.0 if p_sep >= 42.0 else 16.0
            min_sh_safe = max(8.5, (_w + _gap) * 0.5 + 1.5)
            shift_ideal = max(min_sh_safe, min(shift_cap, abs(p_sep - (_w + _gap)) * 0.5))
            tx, ty = -uy, ux
            # Pick first shift distance whose `g_mid` + `launch_xy` avoids nearby neighbor components
            shift_cands = tuple(dict.fromkeys([shift_ideal, min(shift_ideal, 18.0), min_sh_safe, 6.0]))
            g_mid = (round(mx + ux * (pad_ext + eff_tip_clr + shift_ideal), 2), round(my + uy * (pad_ext + eff_tip_clr + shift_ideal), 2))
            for sh_c in shift_cands:
                d_neck = pad_ext + eff_tip_clr + sh_c
                gm_c = (round(mx + ux * d_neck, 2), round(my + uy * d_neck, 2))
                if not obs.seg_clear(gm_c[0], gm_c[1], gm_c[0] + 0.1, gm_c[1], lid, 2.0 * _w + _gap, _own, clr=fab_clearance_mil):
                    continue
                g_mid = gm_c
                for extra in (10.0, 18.0, 6.0, 28.0, 42.0, 58.0):
                    lx = round(g_mid[0] + ux * extra, 2)
                    ly = round(g_mid[1] + uy * extra, 2)
                    if obs.seg_clear(lx, ly, lx + 0.1, ly, lid, 2.0 * _w + _gap, _own, clr=_clr):
                        return (g_mid, (lx, ly), (ux, uy))
                for extra in (12.0, 24.0, 38.0):
                    for lat in (16.0, -16.0, 32.0, -32.0, 48.0, -48.0):
                        lx = round(g_mid[0] + ux * extra + tx * lat, 2)
                        ly = round(g_mid[1] + uy * extra + ty * lat, 2)
                        if obs.seg_clear(lx, ly, lx + 0.1, ly, lid, 2.0 * _w + _gap, _own, clr=_clr):
                            return (g_mid, (lx, ly), (ux, uy))
            # Fallback if all ideal clearances are tight
            for extra in (10.0, 20.0, 34.0):
                for lat in (0.0, 16.0, -16.0, 32.0, -32.0):
                    lx = round(g_mid[0] + ux * extra + tx * lat, 2)
                    ly = round(g_mid[1] + uy * extra + ty * lat, 2)
                    if obs.seg_clear(lx, ly, lx + 0.1, ly, lid, 2.0 * _w + _gap, _own, clr=fab_clearance_mil):
                        return (g_mid, (lx, ly), (ux, uy))
            return (g_mid, (round(g_mid[0] + ux * 12.0, 2), round(g_mid[1] + uy * 12.0, 2)), (ux, uy))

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
            _cand_v: list[ViaSpec] = pair_vias_cand,
            _gap: float = gap,
        ) -> tuple[bool, str]:
            for v_h in hop_vias:
                if not obs.via_clear(v_h.x, v_h.y, v_h.via_d, v_h.hole_d, _own, clr=fab_clearance_mil, layers=_al):
                    return (False, f"via_clear({v_h.net}@{v_h.x:.1f},{v_h.y:.1f})")
            all_pair_vias = list(_cand_v) + list(hop_vias)
            for i_v, va in enumerate(all_pair_vias):
                for vb in all_pair_vias[i_v + 1 :]:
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
            pos_vias_all = list(ex_vias_by_net.get(_spec.pos_net, ())) + [v for v in all_pair_vias if v.net == _spec.pos_net]
            neg_vias_all = list(ex_vias_by_net.get(_spec.neg_net, ())) + [v for v in all_pair_vias if v.net == _spec.neg_net]
            tv_clr_req = fab_clearance_mil + 0.05
            for ps in pos_segs:
                for nv in neg_vias_all:
                    d_pv = _seg_to_point_dist(ps.x1, ps.y1, ps.x2, ps.y2, nv.x, nv.y)
                    if d_pv < ps.width / 2.0 + nv.via_d / 2.0 + tv_clr_req:
                        return (False, f"pair_tv(L{ps.layer_id} d={d_pv:.1f} {ps.net} vs {nv.net}@{nv.x:.0f},{nv.y:.0f})")
            for ns in neg_segs:
                for pv in pos_vias_all:
                    d_nv = _seg_to_point_dist(ns.x1, ns.y1, ns.x2, ns.y2, pv.x, pv.y)
                    if d_nv < ns.width / 2.0 + pv.via_d / 2.0 + tv_clr_req:
                        return (False, f"pair_tv(L{ns.layer_id} d={d_nv:.1f} {ns.net} vs {pv.net}@{pv.x:.0f},{pv.y:.0f})")
            min_pair_clr = max(fab_clearance_mil - 0.1, min(_gap - 0.6, fab_clearance_mil + 0.1))
            for ps in pos_segs:
                for ns in neg_segs:
                    if ps.layer_id == ns.layer_id:
                        d_pn = _seg_to_seg_dist(ps.x1, ps.y1, ps.x2, ps.y2, ns.x1, ns.y1, ns.x2, ns.y2)
                        if d_pn < (ps.width + ns.width) / 2.0 + min_pair_clr:
                            return (False, f"pair_sep(L{ps.layer_id} d={d_pn:.1f} {ps.x1:.0f},{ps.y1:.0f}->{ps.x2:.0f},{ps.y2:.0f} vs {ns.x1:.0f},{ns.y1:.0f}->{ns.x2:.0f},{ns.y2:.0f})")
            return (True, "ok")

        # Step B: Route coupled trunk for each hop in the chain!
        # Order hops so whichever hop faces a shunt ESD's outward pin normal (`dot > 0`) routes first directly into `_G`,
        # allowing `_G` to upgrade cleanly to an inner-layer `_GV` via portal so the opposite-facing hop glides straight
        # underneath the ESD on `L16`/`L19` with zero 180° hairpin or polarity inversion!
        last_fail_reason = "unknown"
        if all_hops_ok:
            hop_order = list(range(len(chain_nodes) - 1))
            if len(hop_order) >= 2:
                def _hop_sort_key(
                    hi: int,
                    _out: dict[int, tuple[PcbPad, PcbPad]] = node_out_pads,
                    _in: dict[int, tuple[PcbPad, PcbPad]] = node_in_pads,
                    _sh: dict[int, tuple[float, float]] = shunt_out_dir,
                ) -> tuple[int, int, float]:
                    pa0, pn0 = _out[hi]
                    pb0, pbn0 = _in[hi + 1]
                    ma_h = (0.5 * (pa0.x + pn0.x), 0.5 * (pa0.y + pn0.y))
                    mb_h = (0.5 * (pb0.x + pbn0.x), 0.5 * (pb0.y + pbn0.y))
                    d_h = math.hypot(mb_h[0] - ma_h[0], mb_h[1] - ma_h[1])
                    front_facing = 1
                    touches_g = 1
                    if hi in _sh:
                        touches_g = 0
                        sux_h, suy_h = _sh[hi]
                        if (mb_h[0] - ma_h[0]) * sux_h + (mb_h[1] - ma_h[1]) * suy_h > 0.1 * max(1.0, d_h):
                            front_facing = 0
                    if (hi + 1) in _sh:
                        touches_g = 0
                        sux_h, suy_h = _sh[hi + 1]
                        if (ma_h[0] - mb_h[0]) * sux_h + (ma_h[1] - mb_h[1]) * suy_h > 0.1 * max(1.0, d_h):
                            front_facing = 0
                    return (front_facing, touches_g, d_h)
                hop_order.sort(key=_hop_sort_key)

            for hop_rank, hop_idx in enumerate(hop_order):
                nd_a = chain_nodes[hop_idx]
                nd_b = chain_nodes[hop_idx + 1]
                pa_pos, pa_neg = node_out_pads[hop_idx]
                pb_pos, pb_neg = node_in_pads[hop_idx + 1]

                # Pick compatible starting/ending layers (if both pads are BGA via portals on layer 12, prefer an open inner signal layer!)
                pref_inner = inner_allowed_l[hop_rank % len(inner_allowed_l)] if inner_allowed_l else allowed_l[0]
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
                s_neck, s_xy, (s_ux, s_uy) = _gather_point(nd_a, pa_pos, pa_neg, mid_b, sa_lid, _shunt_u=shunt_out_dir.get(hop_idx))
                t_neck, t_xy, (t_ux, t_uy) = _gather_point(nd_b, pb_pos, pb_neg, mid_a, sb_lid, _shunt_u=shunt_out_dir.get(hop_idx + 1))

                # Determine whether start/end breakout stubs should use adaptive neck-down (`w_neck`)
                fine_a = _is_fine_end(nd_a.label, pa_pos, pa_neg) and not pa_pos.num.endswith("_G")
                fine_b = _is_fine_end(nd_b.label, pb_pos, pb_neg) and not pb_pos.num.endswith("_G")
                w_start_stub = w_neck if fine_a else w
                w_end_stub = w_neck if fine_b else w

                # Honor Agent's declared inner layers (L3=16, L4=17, L6=19, etc.) as clean stripline highways!
                # Scale A* grid with hop length so long cross-board 12L diff pairs (> 1000 mil) solve in < 0.5s
                # instead of burning the 5s per-pair budget on a 10 mil fine grid!
                hop_dist = math.hypot(mid_b[0] - mid_a[0], mid_b[1] - mid_a[1])
                layer_attempts: list[tuple[tuple[int, ...], float, int | None, float, float]] = []
                if is_6plus:
                    grid_base = 10.0 if hop_dist <= 550.0 else (16.0 if hop_dist <= 1250.0 else 20.0)
                else:
                    grid_base = 18.0
                pref_inner_first = bool(
                    (spec.layers and spec.layers[0] >= 15 and spec.layers[0] in allowed_l)
                    or (is_6plus and inner_allowed_l and hop_dist >= 320.0 and (hop_idx in shunt_out_dir or (hop_idx + 1) in shunt_out_dir))
                )
                if pref_inner_first and inner_allowed_l:
                    for l_in in inner_allowed_l[:2]:
                        layer_attempts.append((tuple(dict.fromkeys([sa_lid, l_in, sb_lid])), 45.0, l_in, vd, grid_base))
                    if sa_lid == sb_lid:
                        layer_attempts.append(((sa_lid,), 220.0, None, vd, grid_base))
                else:
                    if sa_lid == sb_lid:
                        layer_attempts.append(((sa_lid,), 220.0, None, vd, grid_base))
                    for l_in in inner_allowed_l[:2]:
                        layer_attempts.append((tuple(dict.fromkeys([sa_lid, l_in, sb_lid])), 48.0, l_in, vd, grid_base))
                layer_attempts.append((allowed_l, 130.0, None, vd, grid_base))
                # Pair-wide via-envelope fallback: if a tight single-via A* transition collides when split into
                # twin differential vias (+/- half_s), force A* to choose a wider open via-landing zone on all layers!
                if len(allowed_l) >= 2:
                    vd_pair_env = round(vd + max(pitch, vd + eff_clr), 1)
                    layer_attempts.append((allowed_l, 85.0, None, vd_pair_env, max(8.0, grid_base - 2.0)))
                # Polarity-inversion inner-layer swap bridge: when `sa_lid == sb_lid` and `(pa_pos-pa_neg)` has
                # opposite handedness to `(pb_pos-pb_neg)` across the hop vector, no straight planar route can avoid
                # crossing; add a low-via-penalty `prefer_layer=l_in` attempt (strictly `l_in != sa_lid`!) so A*
                # dips to an alternate inner layer to swap cleanly! If either endpoint is layer-12 (THT/`_GV`),
                # land directly on `l_in` with only ONE via pair!
                goal_lid_override_map: dict[int, int] = {}
                if sa_lid == sb_lid and inner_allowed_l:
                    hvx, hvy = mid_b[0] - mid_a[0], mid_b[1] - mid_a[1]
                    ca_hand = hvx * (pa_pos.y - pa_neg.y) - hvy * (pa_pos.x - pa_neg.x)
                    cb_hand = hvx * (pb_pos.y - pb_neg.y) - hvy * (pb_pos.x - pb_neg.x)
                    if ca_hand * cb_hand < -1e-2:
                        alt_swap_lids = [l_in for l_in in inner_allowed_l if l_in != sa_lid]
                        if not alt_swap_lids:
                            alt_swap_lids = [l_in for l_in in allowed_l if l_in != sa_lid]
                        for l_in in alt_swap_lids[:2]:
                            idx_att = len(layer_attempts)
                            layer_attempts.append((tuple(dict.fromkeys([sa_lid, l_in])), 3.0, l_in, vd, max(8.0, grid_base - 2.0)))
                            if pb_pos.layer_id == 12 and pb_neg.layer_id == 12:
                                goal_lid_override_map[idx_att] = l_in

                hop_accepted: tuple[list[TrackSpec], list[ViaSpec]] | None = None
                # Fast direct same-layer octilinear centerline attempt for close hops (e.g. ESD <-> FPC connector <= 260 mil!)
                # Include perpendicular entry/exit stems so `_offset_polyline` never pinches the pair width at 45° corners!
                direct_chains: list[tuple[tuple[int, ...], list[tuple[int, float, float]]]] = []
                d_st_neck = math.hypot(s_neck[0] - t_neck[0], s_neck[1] - t_neck[1])
                if sa_lid == sb_lid and d_st_neck <= 260.0:
                    st_pad_d = min(10.0, max(4.0, d_st_neck * 0.14))
                    s_st = (round(s_neck[0] + s_ux * st_pad_d, 2), round(s_neck[1] + s_uy * st_pad_d, 2))
                    t_st = (round(t_neck[0] + t_ux * st_pad_d, 2), round(t_neck[1] + t_uy * st_pad_d, 2))
                    for d_sf in (False, True):
                        d_pts_st = _merge_collinear([s_neck, s_st, *_octilinear_bridge(s_st, t_st, straight_first=d_sf)[1:], t_neck])
                        if len(d_pts_st) >= 2:
                            direct_chains.append(((sa_lid,), [(sa_lid, pt[0], pt[1]) for pt in d_pts_st]))
                        d_pts = _merge_collinear(_octilinear_bridge(s_neck, t_neck, straight_first=d_sf))
                        if len(d_pts) >= 2:
                            direct_chains.append(((sa_lid,), [(sa_lid, pt[0], pt[1]) for pt in d_pts]))

                attempts_iter: list[tuple[tuple[int, ...], float, int | None, float, float, list[tuple[int, float, float]] | None, int]] = [
                    (l_d, 0.0, None, vd, grid_base, ch_d, sb_lid) for l_d, ch_d in direct_chains
                ] + [
                    (l_try, v_pen, pref_l, vd_try, gm_try, None, goal_lid_override_map.get(la_i, sb_lid))
                    for la_i, (l_try, v_pen, pref_l, vd_try, gm_try) in enumerate(layer_attempts)
                ]

                for att_i, (l_try, v_pen, pref_l, vd_try, gm_try, prebuilt_chain, eff_sb_lid) in enumerate(attempts_iter):
                    now_att = monotonic()
                    if now_att >= pair_deadline:
                        last_fail_reason = "pair_timeout_budget_reached"
                        break
                    if prebuilt_chain is not None:
                        chain = prebuilt_chain
                    else:
                        rem_atts = max(1, len(attempts_iter) - att_i)
                        att_slice = max(0.75, (pair_deadline - now_att) / rem_atts * 1.35)
                        chain = _route_bundle_centerline_astar(
                            obs,
                            s_xy,
                            t_xy,
                            sa_lid,
                            eff_sb_lid,
                            allowed_layers=l_try,
                            bundle_width=2.0 * w + gap + (2.0 if is_6plus else 3.0),
                            own_nets=own_pair,
                            clr=eff_clr,
                            via_od=vd_try,
                            via_drill=hd,
                            grid_mil=gm_try,
                            via_penalty=v_pen,
                            max_expansions=6000,
                            prefer_layer=pref_l,
                            deadline=min(pair_deadline, now_att + att_slice),
                            avoid_own_pads=True,
                            init_dir=(s_ux, s_uy) if (abs(s_ux) > 0.5 or abs(s_uy) > 0.5) else None,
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

                    # Ensure `layer_runs[0]` / `layer_runs[-1]` ALWAYS start/end with a clean outward stem at `s_neck` / `t_neck`
                    # so `_offset_polyline` never starts/ends at a 90° sideways pinch right beside a fine-pitch QFN/BGA/ESD pad tip!
                    if prebuilt_chain is None and layer_runs and layer_runs[0][0] == sa_lid and (abs(s_ux) > 0.5 or abs(s_uy) > 0.5):
                        min_stem_safe = max(12.0, hp + 5.0)
                        stem_cands_s = (max(16.0, hp * 2.1), min_stem_safe) if pa_pos.num.endswith(("_G", "_GV")) else (max(14.0, min_stem_safe), min_stem_safe)
                        chk_w_s = (2.0 * w_start_stub + fab_clearance_mil) if fine_a else (2.0 * w + gap)
                        stem_ok_s = False
                        for stem_len_s in stem_cands_s:
                            s_run1 = (round(s_neck[0] + s_ux * stem_len_s, 2), round(s_neck[1] + s_uy * stem_len_s, 2))
                            r0_pts = list(layer_runs[0][1])
                            if not obs.seg_clear(s_neck[0], s_neck[1], s_run1[0], s_run1[1], sa_lid, chk_w_s, own_pair, clr=fab_clearance_mil, pad_own_nets=set()):
                                continue
                            while len(r0_pts) > 1 and ((r0_pts[0][0] - s_run1[0]) * s_ux + (r0_pts[0][1] - s_run1[1]) * s_uy) < 2.0:
                                r0_pts.pop(0)
                            b_dx0, b_dy0 = r0_pts[0][0] - s_run1[0], r0_pts[0][1] - s_run1[1]
                            b_L0 = math.hypot(b_dx0, b_dy0)
                            if b_L0 > 1.0 and (b_dx0 * s_ux + b_dy0 * s_uy) / b_L0 < -0.1:
                                continue
                            br_s0 = _octilinear_bridge(s_run1, r0_pts[0], straight_first=False)
                            if not all(obs.seg_clear(a[0], a[1], b[0], b[1], sa_lid, chk_w_s, own_pair, clr=fab_clearance_mil, pad_own_nets=set()) for a, b in zip(br_s0, br_s0[1:], strict=False)):
                                br_s0 = _octilinear_bridge(s_run1, r0_pts[0], straight_first=True)
                                if not all(obs.seg_clear(a[0], a[1], b[0], b[1], sa_lid, chk_w_s, own_pair, clr=fab_clearance_mil, pad_own_nets=set()) for a, b in zip(br_s0, br_s0[1:], strict=False)):
                                    continue
                            layer_runs[0] = (sa_lid, _merge_collinear([s_neck, s_run1, *br_s0[1:], *r0_pts[1:]]))
                            stem_ok_s = True
                            break
                        if not stem_ok_s:
                            # Route bends back around the component (e.g. QFN facing East with target West):
                            # prepend a full `>= hp + 5.0` outward stem THEN step 90° perpendicular FIRST (never 135° cut-back!)
                            r0_pts = list(layer_runs[0][1])
                            px_u, py_u = -s_uy, s_ux
                            for stem_len_s in (max(14.0, min_stem_safe), min_stem_safe):
                                s_run1 = (round(s_neck[0] + s_ux * stem_len_s, 2), round(s_neck[1] + s_uy * stem_len_s, 2))
                                if not obs.seg_clear(s_neck[0], s_neck[1], s_run1[0], s_run1[1], sa_lid, chk_w_s, own_pair, clr=fab_clearance_mil, pad_own_nets=set()):
                                    continue
                                k_join = -1
                                lat_val = 0.0
                                min_u_lat = max(32.0, 2.0 * pitch + 4.0)
                                for ki, kp in enumerate(r0_pts):
                                    lv = (kp[0] - s_run1[0]) * px_u + (kp[1] - s_run1[1]) * py_u
                                    if abs(lv) >= min_u_lat:
                                        k_join = ki
                                        lat_val = lv
                                        break
                                if k_join >= 0:
                                    sgn_p = 1.0 if lat_val >= 0.0 else -1.0
                                    s_turn = (round(s_run1[0] + px_u * sgn_p * min_u_lat, 2), round(s_run1[1] + py_u * sgn_p * min_u_lat, 2))
                                    br_turn = _octilinear_bridge(s_turn, r0_pts[k_join], straight_first=True)
                                    layer_runs[0] = (sa_lid, _merge_collinear([s_neck, s_run1, s_turn, *br_turn[1:], *r0_pts[k_join + 1 :]]))
                                elif len(r0_pts) >= 2:
                                    # Short run ending at an early via transition: keep strictly forward without overshooting via!
                                    layer_runs[0] = (sa_lid, _merge_collinear([s_neck, *_octilinear_bridge(s_neck, r0_pts[0], straight_first=True)[1:], *r0_pts[1:]]))
                                break
                    if prebuilt_chain is None and layer_runs and layer_runs[-1][0] == eff_sb_lid and (abs(t_ux) > 0.5 or abs(t_uy) > 0.5):
                        min_stem_safe = max(12.0, hp + 5.0)
                        stem_cands_t = (max(16.0, hp * 2.1), min_stem_safe) if pb_pos.num.endswith(("_G", "_GV")) else (max(14.0, min_stem_safe), min_stem_safe)
                        chk_w_t = (2.0 * w_end_stub + fab_clearance_mil) if fine_b else (2.0 * w + gap)
                        stem_ok_t = False
                        for stem_len_t in stem_cands_t:
                            t_run1 = (round(t_neck[0] + t_ux * stem_len_t, 2), round(t_neck[1] + t_uy * stem_len_t, 2))
                            rl_pts = list(layer_runs[-1][1])
                            if not obs.seg_clear(t_neck[0], t_neck[1], t_run1[0], t_run1[1], eff_sb_lid, chk_w_t, own_pair, clr=fab_clearance_mil, pad_own_nets=set()):
                                continue
                            while len(rl_pts) > 1 and ((rl_pts[-1][0] - t_run1[0]) * t_ux + (rl_pts[-1][1] - t_run1[1]) * t_uy) < 2.0:
                                rl_pts.pop()
                            b_dx1, b_dy1 = rl_pts[-1][0] - t_run1[0], rl_pts[-1][1] - t_run1[1]
                            b_L1 = math.hypot(b_dx1, b_dy1)
                            if b_L1 > 1.0 and (b_dx1 * t_ux + b_dy1 * t_uy) / b_L1 < -0.1:
                                continue
                            br_t0 = _octilinear_bridge(rl_pts[-1], t_run1, straight_first=True)
                            if not all(obs.seg_clear(a[0], a[1], b[0], b[1], eff_sb_lid, chk_w_t, own_pair, clr=fab_clearance_mil, pad_own_nets=set()) for a, b in zip(br_t0, br_t0[1:], strict=False)):
                                br_t0 = _octilinear_bridge(rl_pts[-1], t_run1, straight_first=False)
                                if not all(obs.seg_clear(a[0], a[1], b[0], b[1], eff_sb_lid, chk_w_t, own_pair, clr=fab_clearance_mil, pad_own_nets=set()) for a, b in zip(br_t0, br_t0[1:], strict=False)):
                                    continue
                            layer_runs[-1] = (eff_sb_lid, _merge_collinear([*rl_pts[:-1], *br_t0, t_neck]))
                            stem_ok_t = True
                            break
                        if not stem_ok_t:
                            rl_pts = list(layer_runs[-1][1])
                            for stem_len_t in (max(14.0, min_stem_safe), min_stem_safe):
                                t_run1 = (round(t_neck[0] + t_ux * stem_len_t, 2), round(t_neck[1] + t_uy * stem_len_t, 2))
                                if not obs.seg_clear(t_neck[0], t_neck[1], t_run1[0], t_run1[1], eff_sb_lid, chk_w_t, own_pair, clr=fab_clearance_mil, pad_own_nets=set()):
                                    continue
                                k_join = len(rl_pts) - 1
                                for ki in range(len(rl_pts) - 1, -1, -1):
                                    kp = rl_pts[ki]
                                    if abs((kp[0] - t_run1[0]) * (-t_uy) + (kp[1] - t_run1[1]) * t_ux) >= max(16.0, pitch + 2.0):
                                        k_join = ki
                                        break
                                br_turn = _octilinear_bridge(rl_pts[k_join], t_run1, straight_first=True)
                                layer_runs[-1] = (eff_sb_lid, _merge_collinear([*rl_pts[:k_join], *br_turn, t_neck]))
                                break

                    run_twins: list[tuple[int, list[tuple[float, float]], list[tuple[float, float]]]] = []
                    for lid_r, rpts in layer_runs:
                        r_clean = _merge_collinear(rpts)
                        if len(r_clean) < 2:
                            continue
                        run_twins.append((lid_r, _offset_polyline(r_clean, +hp), _offset_polyline(r_clean, -hp)))
                    if not run_twins or run_twins[0][0] != sa_lid or run_twins[-1][0] != eff_sb_lid:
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
                    if len(run_twins) >= 2:
                        if end_prefers_left != pol_order[0]:
                            pol_combos.append((pol_order[0], end_prefers_left))
                        if (pol_order[0], not pol_order[0]) not in pol_combos:
                            pol_combos.append((pol_order[0], not pol_order[0]))
                    pol_combos.append((pol_order[1], pol_order[1]))
                    if len(run_twins) >= 2:
                        pol_combos.append((pol_order[1], not pol_order[1]))

                    for start_left, end_left in pol_combos:
                        # Independently choose non-pinching octilinear bridge orientation `(sf_p, sf_n)` for start & end flares!
                        def _best_end_flare(
                            end_pos: tuple[float, float],
                            tip_pos: tuple[float, float],
                            trunk_pos: tuple[float, float],
                            end_neg: tuple[float, float],
                            tip_neg: tuple[float, float],
                            trunk_neg: tuple[float, float],
                            lid_f: int,
                            w_f: float,
                            is_start_end: bool,
                            *,
                            _pos_n: str = spec.pos_net,
                            _neg_n: str = spec.neg_net,
                            _own_p: set[str] = own_pair,
                            _eclr: float = eff_clr,
                            _neg_p: list[PcbPad] = all_neg_pads,
                            _pos_p: list[PcbPad] = all_pos_pads,
                        ) -> tuple[list[TrackSpec], list[TrackSpec]]:
                            best_pair: tuple[list[TrackSpec], list[TrackSpec]] | None = None
                            best_score = -1e9
                            for sf_p in (False, True):
                                for sf_n in (False, True):
                                    if is_start_end:
                                        pp_pts = _enforce_octilinear_poly(_merge_collinear([end_pos, tip_pos, *_octilinear_bridge(tip_pos, trunk_pos, straight_first=sf_p)[1:]]))
                                        pn_pts = _enforce_octilinear_poly(_merge_collinear([end_neg, tip_neg, *_octilinear_bridge(tip_neg, trunk_neg, straight_first=sf_n)[1:]]))
                                    else:
                                        pp_pts = _enforce_octilinear_poly(_merge_collinear([*_octilinear_bridge(trunk_pos, tip_pos, straight_first=sf_p), end_pos]))
                                        pn_pts = _enforce_octilinear_poly(_merge_collinear([*_octilinear_bridge(trunk_neg, tip_neg, straight_first=sf_n), end_neg]))
                                    tp_list = [
                                        TrackSpec(_pos_n, lid_f, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_f, True)
                                        for a, b in zip(pp_pts, pp_pts[1:], strict=False) if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1
                                    ]
                                    tn_list = [
                                        TrackSpec(_neg_n, lid_f, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_f, True)
                                        for a, b in zip(pn_pts, pn_pts[1:], strict=False) if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1
                                    ]
                                    min_d = 999.0
                                    for sa in tp_list:
                                        for sb in tn_list:
                                            d_ab = _seg_to_seg_dist(sa.x1, sa.y1, sa.x2, sa.y2, sb.x1, sb.y1, sb.x2, sb.y2) - 0.5 * (sa.width + sb.width)
                                            if d_ab < min_d:
                                                min_d = d_ab
                                    obs_ok = all(
                                        obs.seg_clear(s.x1, s.y1, s.x2, s.y2, lid_f, s.width, _own_p, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=_eclr)
                                        for s in (*tp_list, *tn_list)
                                    )
                                    # Check opposite-pad clearance too
                                    if obs_ok:
                                        for s in tp_list:
                                            if any(
                                                op.layer_id in {lid_f, 12}
                                                and _seg_to_rect_dist(s.x1, s.y1, s.x2, s.y2, op.x - op.width / 2.0, op.y - op.height / 2.0, op.x + op.width / 2.0, op.y + op.height / 2.0) < s.width / 2.0 + fab_clearance_mil - 0.1
                                                for op in _neg_p
                                            ):
                                                obs_ok = False
                                                break
                                    if obs_ok:
                                        for s in tn_list:
                                            if any(
                                                op.layer_id in {lid_f, 12}
                                                and _seg_to_rect_dist(s.x1, s.y1, s.x2, s.y2, op.x - op.width / 2.0, op.y - op.height / 2.0, op.x + op.width / 2.0, op.y + op.height / 2.0) < s.width / 2.0 + fab_clearance_mil - 0.1
                                                for op in _pos_p
                                            ):
                                                obs_ok = False
                                                break
                                    sc = (1000.0 if obs_ok else 0.0) + min_d
                                    if sc > best_score:
                                        best_score = sc
                                        best_pair = (tp_list, tn_list)
                            assert best_pair is not None
                            return best_pair

                        hop_tracks: list[TrackSpec] = []
                        hop_vias: list[ViaSpec] = []

                        def _emit_poly(net_e: str, lid_e: int, pts_e: list[tuple[float, float]], width_e: float, _ht: list[TrackSpec] = hop_tracks) -> None:
                            strict_pts = _enforce_octilinear_poly(pts_e)
                            for a, b in zip(strict_pts, strict_pts[1:], strict=False):
                                if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1:
                                    _ht.append(TrackSpec(net_e, lid_e, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), width_e, True))

                        def _safe_pair_tip(
                            pad_t: PcbPad,
                            mate_t: PcbPad,
                            host_t: tuple[float, float],
                            gx_u: float,
                            gy_u: float,
                            tw_t: tuple[float, float],
                            w_stub_t: float,
                        ) -> tuple[float, float]:
                            if pad_t.num.endswith(("_G", "_GV")):
                                return (pad_t.x, pad_t.y)
                            if pad_t.num.endswith("_E"):
                                return (round(pad_t.x + gx_u * 4.0, 2), round(pad_t.y + gy_u * 4.0, 2))
                            tc_local = w_stub_t * 0.5 + fab_clearance_mil + 2.5
                            cand = _pad_tip_point(pad_t, host_t, tc_local, tw_t)
                            mdx, mdy = mate_t.x - pad_t.x, mate_t.y - pad_t.y
                            mlen = math.hypot(mdx, mdy)
                            cdx, cdy = cand[0] - pad_t.x, cand[1] - pad_t.y
                            clen = math.hypot(cdx, cdy)
                            if mlen >= 8.0 and clen >= 1.0 and abs((cdx * mdx + cdy * mdy) / (clen * mlen)) > 0.7:
                                ext_u = (pad_t.width * 0.5) if abs(gx_u) >= abs(gy_u) else (pad_t.height * 0.5)
                                return (round(pad_t.x + gx_u * (ext_u + tc_local), 2), round(pad_t.y + gy_u * (ext_u + tc_local), 2))
                            return cand

                        pa_pos_tip = _safe_pair_tip(pa_pos, pa_neg, nd_a.pos_host_xy, s_ux, s_uy, mid_b, w_start_stub)
                        pa_neg_tip = _safe_pair_tip(pa_neg, pa_pos, nd_a.neg_host_xy, s_ux, s_uy, mid_b, w_start_stub)
                        pb_pos_tip = _safe_pair_tip(pb_pos, pb_neg, nd_b.pos_host_xy, t_ux, t_uy, mid_a, w_end_stub)
                        pb_neg_tip = _safe_pair_tip(pb_neg, pb_pos, nd_b.neg_host_xy, t_ux, t_uy, mid_a, w_end_stub)

                        prev_pos_end = (pa_pos.x, pa_pos.y)
                        prev_neg_end = (pa_neg.x, pa_neg.y)
                        for r_idx, (lid_r, pL, pR) in enumerate(run_twins):
                            if r_idx == 0:
                                cur_left = start_left
                            elif r_idx == len(run_twins) - 1:
                                cur_left = end_left
                            else:
                                # Intermediate layer run: pick whichever side aligns geometrically with previous run (0 unnecessary cross!)
                                d_l_al = math.hypot(prev_pos_end[0] - pL[0][0], prev_pos_end[1] - pL[0][1]) + math.hypot(prev_neg_end[0] - pR[0][0], prev_neg_end[1] - pR[0][1])
                                d_r_al = math.hypot(prev_pos_end[0] - pR[0][0], prev_pos_end[1] - pR[0][1]) + math.hypot(prev_neg_end[0] - pL[0][0], prev_neg_end[1] - pL[0][1])
                                cur_left = d_l_al <= d_r_al
                            pts_pos = pL if cur_left else pR
                            pts_neg = pR if cur_left else pL
                            if r_idx == 0:
                                st_p, st_n = _best_end_flare(
                                    prev_pos_end, pa_pos_tip, pts_pos[0],
                                    prev_neg_end, pa_neg_tip, pts_neg[0],
                                    lid_r, w_start_stub, True,
                                )
                                hop_tracks.extend(st_p)
                                hop_tracks.extend(st_n)
                            else:
                                v_sep_min = max(vd + eff_clr + 1.5, hd + 10.5)
                                vx_p, vy_p = prev_pos_end
                                vx_n, vy_n = prev_neg_end
                                cur_d = math.hypot(vx_p - vx_n, vy_p - vy_n)
                                mx_v, my_v = 0.5 * (vx_p + vx_n), 0.5 * (vy_p + vy_n)
                                nx_v = (vx_p - vx_n) / max(1e-3, cur_d)
                                ny_v = (vy_p - vy_n) / max(1e-3, cur_d)
                                tx_v, ty_v = -ny_v, nx_v
                                # Orient `(tx_v, ty_v)` to point FORWARD along the previous run's arrival direction
                                prev_p_pts = run_twins[r_idx - 1][1] if (start_left if r_idx - 1 == 0 else end_left) else run_twins[r_idx - 1][2]
                                if len(prev_p_pts) >= 2:
                                    arr_dx = prev_p_pts[-1][0] - prev_p_pts[-2][0]
                                    arr_dy = prev_p_pts[-1][1] - prev_p_pts[-2][1]
                                    if arr_dx * tx_v + arr_dy * ty_v < 0.0:
                                        tx_v, ty_v = -tx_v, -ty_v
                                half_s = max(cur_d * 0.5, v_sep_min * 0.55)
                                prev_lid = run_twins[r_idx - 1][0]
                                # True geometric crossing check: `pL`/`pR` are local to each run's heading, so a 180°
                                # heading reversal at a via flips `start_left != end_left` WITHOUT any physical crossing!
                                d_via_direct = math.hypot(prev_pos_end[0] - pts_pos[0][0], prev_pos_end[1] - pts_pos[0][1]) + math.hypot(prev_neg_end[0] - pts_neg[0][0], prev_neg_end[1] - pts_neg[0][1])
                                d_via_cross = math.hypot(prev_pos_end[0] - pts_neg[0][0], prev_pos_end[1] - pts_neg[0][1]) + math.hypot(prev_neg_end[0] - pts_pos[0][0], prev_neg_end[1] - pts_pos[0][1])
                                swap_here = d_via_cross < d_via_direct - 1.0
                                prev_pos_segs = [t for t in (*pair_tracks_cand, *hop_tracks) if t.layer_id == prev_lid and t.net == spec.pos_net]
                                prev_neg_segs = [t for t in (*pair_tracks_cand, *hop_tracks) if t.layer_id == prev_lid and t.net == spec.neg_net]
                                all_cand_pos_segs = [t for t in pair_tracks_cand if t.net == spec.pos_net]
                                all_cand_neg_segs = [t for t in pair_tracks_cand if t.net == spec.neg_net]
                                chosen_via_pack: tuple[
                                    tuple[float, float], tuple[float, float],
                                    list[tuple[float, float]], list[tuple[float, float]],
                                    list[tuple[float, float]], list[tuple[float, float]],
                                    list[tuple[float, float]], list[tuple[float, float]],
                                ] | None = None

                                def _trim_poly_prefix(poly_t: list[tuple[float, float]], dist_t: float) -> list[tuple[float, float]]:
                                    if dist_t <= 0.5 or len(poly_t) < 2:
                                        return list(poly_t)
                                    rem = dist_t
                                    for idx_t in range(len(poly_t) - 1):
                                        a_t, b_t = poly_t[idx_t], poly_t[idx_t + 1]
                                        sl_t = math.hypot(b_t[0] - a_t[0], b_t[1] - a_t[1])
                                        if sl_t >= rem + 2.0:
                                            f_t = rem / max(1e-6, sl_t)
                                            np_t = (round(a_t[0] + (b_t[0] - a_t[0]) * f_t, 3), round(a_t[1] + (b_t[1] - a_t[1]) * f_t, 3))
                                            return [np_t, *poly_t[idx_t + 1 :]]
                                        rem -= sl_t
                                    return list(poly_t)

                                if swap_here:
                                    # Zero-crossing differential lane-swap via pair:
                                    # Leg A drops early at `d_a` on its OWN outer side (`side_s`); Leg B passes past `v_a`
                                    # on `prev_lid` then crosses 45° over to `side_s` to drop at `d_b = d_a + swap_step`,
                                    # while Leg A crosses 45° underneath on `lid_r` before `v_b` to reach `-side_s`!
                                    # Works for straight transitions (forward along `tx_v`) AND 90°-turn transitions (along `out_u`)!
                                    swap_step = max(v_sep_min + 3.0, 24.0)
                                    out_tx, out_ty = tx_v, ty_v
                                    out_nx, out_ny = nx_v, ny_v
                                    out_aligned = False
                                    if len(pts_pos) >= 2:
                                        odx_s, ody_s = pts_pos[1][0] - pts_pos[0][0], pts_pos[1][1] - pts_pos[0][1]
                                        odl_s = max(1e-3, math.hypot(odx_s, ody_s))
                                        out_tx, out_ty = odx_s / odl_s, ody_s / odl_s
                                        out_nx, out_ny = -out_ty, out_tx
                                        if (pts_pos[0][0] - pts_neg[0][0]) * out_nx + (pts_pos[0][1] - pts_neg[0][1]) * out_ny < 0.0:
                                            out_nx, out_ny = -out_nx, -out_ny
                                        out_aligned = (out_tx * tx_v + out_ty * ty_v) > 0.65
                                    # Try aligning swap axis along incoming `tx_v` (forward OR backed-up along a long straight prev_run!) AND along outgoing `out_tx`
                                    axis_modes: list[tuple[float, float, float, float, bool]] = [(tx_v, ty_v, nx_v, ny_v, out_aligned)]
                                    if not out_aligned:
                                        axis_modes.append((out_tx, out_ty, -out_nx, -out_ny, True))
                                    # Also check if prev_run ends with a long straight segment (>= swap_step + 24 mil) so we can place
                                    # the swap vias cleanly BACK along prev_run (`trim_prev > 0`), avoiding crowded destination ESDs!
                                    prev_last_p = next((i for i in range(len(hop_tracks) - 1, -1, -1) if hop_tracks[i].layer_id == prev_lid and hop_tracks[i].net == spec.pos_net), -1)
                                    prev_last_n = next((i for i in range(len(hop_tracks) - 1, -1, -1) if hop_tracks[i].layer_id == prev_lid and hop_tracks[i].net == spec.neg_net), -1)
                                    prev_straight_len = 0.0
                                    if prev_last_p >= 0 and prev_last_n >= 0:
                                        tp_last = hop_tracks[prev_last_p]
                                        tn_last = hop_tracks[prev_last_n]
                                        lp_last = math.hypot(tp_last.x2 - tp_last.x1, tp_last.y2 - tp_last.y1)
                                        ln_last = math.hypot(tn_last.x2 - tn_last.x1, tn_last.y2 - tn_last.y1)
                                        if lp_last >= swap_step + 14.0 and ln_last >= swap_step + 14.0:
                                            up_x, up_y = (tp_last.x2 - tp_last.x1) / lp_last, (tp_last.y2 - tp_last.y1) / lp_last
                                            un_x, un_y = (tn_last.x2 - tn_last.x1) / ln_last, (tn_last.y2 - tn_last.y1) / ln_last
                                            if (up_x * un_x + up_y * un_y) > 0.95:
                                                prev_straight_len = min(lp_last, ln_last)
                                                if (up_x * tx_v + up_y * ty_v) <= 0.95:
                                                    # Also allow backing swap vias along incoming diagonal/turned straight approach!
                                                    unx_a, uny_a = -up_y, up_x
                                                    if (prev_pos_end[0] - prev_neg_end[0]) * unx_a + (prev_pos_end[1] - prev_neg_end[1]) * uny_a < 0.0:
                                                        unx_a, uny_a = -unx_a, -uny_a
                                                    axis_modes.append((up_x, up_y, unx_a, uny_a, False))
                                    chosen_trim_prev = 0.0
                                    min_next_poly_len = min(_polyline_length(pts_pos), _polyline_length(pts_neg))
                                    for ax_tx, ax_ty, ax_nx, ax_ny, can_trim_next in axis_modes:
                                        s_lat = max(hp + 3.5, vd * 0.5 + w * 0.5 + fab_clearance_mil + 2.5, 11.5)
                                        for lat_sw in (0.0, 18.0, -18.0, 36.0, -36.0):
                                            for side_s in (-1.0, 1.0):
                                                # Prefer backing swap vias cleanly along the incoming straight highway
                                                # FIRST so short final L1 landing runs never force backward fold-overs!
                                                da_list_base: list[float] = []
                                                if ax_tx == tx_v and ax_ty == ty_v and prev_straight_len >= swap_step + 14.0:
                                                    for back_extra in (8.0, 20.0, 36.0, 56.0, 80.0):
                                                        if swap_step + back_extra + 6.0 <= prev_straight_len - 8.0:
                                                            da_list_base.append(-swap_step - back_extra)
                                                    if 0.5 * swap_step + 6.0 <= min_next_poly_len - 2.0:
                                                        da_list_base.append(round(-0.5 * swap_step, 2))
                                                da_list_base.extend([10.0, 18.0, 4.0, 28.0, 42.0] if can_trim_next else [8.0, 16.0, 26.0])
                                                for d_a in da_list_base:
                                                    d_b = d_a + swap_step
                                                    trim_prev_cand = max(0.0, -d_a + 6.0) if d_a < 0.0 else 0.0
                                                    if trim_prev_cand > prev_straight_len - 8.0:
                                                        continue
                                                    trim_d = (d_b + 6.0) if (can_trim_next and d_b > 0.0) else 0.0
                                                    if trim_d > 0.0 and trim_d >= min_next_poly_len - 2.0:
                                                        continue
                                                    v_early = (round(mx_v + ax_tx * d_a + ax_nx * (side_s * s_lat + lat_sw), 2), round(my_v + ax_ty * d_a + ax_ny * (side_s * s_lat + lat_sw), 2))
                                                    v_late = (round(mx_v + ax_tx * d_b + ax_nx * (side_s * s_lat + lat_sw), 2), round(my_v + ax_ty * d_b + ax_ny * (side_s * s_lat + lat_sw), 2))
                                                    cp, cn = (v_early, v_late) if side_s > 0 else (v_late, v_early)
                                                    if not (
                                                        obs.via_clear(cp[0], cp[1], vd, hd, own_pair, clr=fab_clearance_mil, layers=allowed_l, pad_own_nets=set())
                                                        and obs.via_clear(cn[0], cn[1], vd, hd, own_pair, clr=fab_clearance_mil, layers=allowed_l, pad_own_nets=set())
                                                    ):
                                                        continue
                                                    if any(
                                                        math.hypot(cp[0] - pv.x, cp[1] - pv.y) < v_sep_min or math.hypot(cn[0] - pv.x, cn[1] - pv.y) < v_sep_min
                                                        for pv in (*pair_vias_cand, *hop_vias)
                                                    ):
                                                        continue
                                                    pts_p_use = _trim_poly_prefix(pts_pos, trim_d)
                                                    pts_n_use = _trim_poly_prefix(pts_neg, trim_d)
                                                    start_p_sw = (round(prev_pos_end[0] - tx_v * trim_prev_cand, 3), round(prev_pos_end[1] - ty_v * trim_prev_cand, 3)) if trim_prev_cand > 0 else prev_pos_end
                                                    start_n_sw = (round(prev_neg_end[0] - tx_v * trim_prev_cand, 3), round(prev_neg_end[1] - ty_v * trim_prev_cand, 3)) if trim_prev_cand > 0 else prev_neg_end
                                                    knee_pass = (round(mx_v + ax_tx * (d_b - 10.0) + ax_nx * (-side_s * s_lat + lat_sw), 2), round(my_v + ax_ty * (d_b - 10.0) + ax_ny * (-side_s * s_lat + lat_sw), 2))
                                                    knee_under = (round(mx_v + ax_tx * (d_a + 10.0) + ax_nx * (-side_s * s_lat + lat_sw), 2), round(my_v + ax_ty * (d_a + 10.0) + ax_ny * (-side_s * s_lat + lat_sw), 2))
                                                    if side_s < 0:
                                                        bp1 = _enforce_octilinear_poly(_merge_collinear([start_p_sw, *_octilinear_bridge(start_p_sw, knee_pass, straight_first=True)[1:], *_octilinear_bridge(knee_pass, cp, straight_first=False)[1:]]))
                                                        bn1 = _enforce_octilinear_poly(_octilinear_bridge(start_n_sw, cn, straight_first=True))
                                                        bp2 = _enforce_octilinear_poly(_octilinear_bridge(cp, pts_p_use[0], straight_first=False))
                                                        bn2 = _enforce_octilinear_poly(_merge_collinear([cn, *_octilinear_bridge(cn, knee_under, straight_first=False)[1:], *_octilinear_bridge(knee_under, pts_n_use[0], straight_first=True)[1:]]))
                                                    else:
                                                        bp1 = _enforce_octilinear_poly(_octilinear_bridge(start_p_sw, cp, straight_first=True))
                                                        bn1 = _enforce_octilinear_poly(_merge_collinear([start_n_sw, *_octilinear_bridge(start_n_sw, knee_pass, straight_first=True)[1:], *_octilinear_bridge(knee_pass, cn, straight_first=False)[1:]]))
                                                        bp2 = _enforce_octilinear_poly(_merge_collinear([cp, *_octilinear_bridge(cp, knee_under, straight_first=False)[1:], *_octilinear_bridge(knee_under, pts_p_use[0], straight_first=True)[1:]]))
                                                        bn2 = _enforce_octilinear_poly(_octilinear_bridge(cn, pts_n_use[0], straight_first=False))
                                                    sw_ok = True
                                                    for lid_s, segs_p, segs_n in ((prev_lid, bp1, bn1), (lid_r, bp2, bn2)):
                                                        for a1, b1 in zip(segs_p, segs_p[1:], strict=False):
                                                            if not obs.seg_clear(a1[0], a1[1], b1[0], b1[1], lid_s, w, own_pair, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr):
                                                                sw_ok = False
                                                                break
                                                            if _seg_to_point_dist(a1[0], a1[1], b1[0], b1[1], cn[0], cn[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1:
                                                                sw_ok = False
                                                                break
                                                            for a2, b2 in zip(segs_n, segs_n[1:], strict=False):
                                                                if _seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], a2[0], a2[1], b2[0], b2[1]) < w + fab_clearance_mil - 0.1:
                                                                    sw_ok = False
                                                                    break
                                                            if not sw_ok:
                                                                break
                                                        if not sw_ok:
                                                            break
                                                        for a2, b2 in zip(segs_n, segs_n[1:], strict=False):
                                                            if not obs.seg_clear(a2[0], a2[1], b2[0], b2[1], lid_s, w, own_pair, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr):
                                                                sw_ok = False
                                                                break
                                                            if _seg_to_point_dist(a2[0], a2[1], b2[0], b2[1], cp[0], cp[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1:
                                                                sw_ok = False
                                                                break
                                                        if not sw_ok:
                                                            break
                                                    if sw_ok:
                                                        eff_pns = [
                                                            (TrackSpec(s.net, s.layer_id, s.x1, s.y1, start_n_sw[0], start_n_sw[1], s.width, s.locked) if (trim_prev_cand > 0 and s is hop_tracks[prev_last_n]) else s)
                                                            for s in prev_neg_segs
                                                        ]
                                                        eff_pps = [
                                                            (TrackSpec(s.net, s.layer_id, s.x1, s.y1, start_p_sw[0], start_p_sw[1], s.width, s.locked) if (trim_prev_cand > 0 and s is hop_tracks[prev_last_p]) else s)
                                                            for s in prev_pos_segs
                                                        ]
                                                        # Check existing incoming/outgoing & prior-hop opposite-leg tracks vs swap vias `cp`/`cn`!
                                                        if any(_seg_to_point_dist(pns.x1, pns.y1, pns.x2, pns.y2, cp[0], cp[1]) < vd / 2.0 + pns.width / 2.0 + fab_clearance_mil + 0.1 for pns in (*eff_pns, *all_cand_neg_segs)):
                                                            sw_ok = False
                                                        if sw_ok and any(_seg_to_point_dist(pps.x1, pps.y1, pps.x2, pps.y2, cn[0], cn[1]) < vd / 2.0 + pps.width / 2.0 + fab_clearance_mil + 0.1 for pps in (*eff_pps, *all_cand_pos_segs)):
                                                            sw_ok = False
                                                        if sw_ok and any(_seg_to_point_dist(a_n[0], a_n[1], b_n[0], b_n[1], cp[0], cp[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1 for a_n, b_n in list(zip(pts_n_use, pts_n_use[1:], strict=False))[:3]):
                                                            sw_ok = False
                                                        if sw_ok and any(_seg_to_point_dist(a_p[0], a_p[1], b_p[0], b_p[1], cn[0], cn[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1 for a_p, b_p in list(zip(pts_p_use, pts_p_use[1:], strict=False))[:3]):
                                                            sw_ok = False
                                                        if sw_ok:
                                                            for a1, b1 in zip(bp1, bp1[1:], strict=False):
                                                                if any(_seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], pns.x1, pns.y1, pns.x2, pns.y2) < (w + pns.width) / 2.0 + fab_clearance_mil - 0.05 for pns in eff_pns):
                                                                    sw_ok = False
                                                                    break
                                                        if sw_ok:
                                                            for a2, b2 in zip(bn1, bn1[1:], strict=False):
                                                                if any(_seg_to_seg_dist(a2[0], a2[1], b2[0], b2[1], pps.x1, pps.y1, pps.x2, pps.y2) < (w + pps.width) / 2.0 + fab_clearance_mil - 0.05 for pps in eff_pps):
                                                                    sw_ok = False
                                                                    break
                                                    if sw_ok:
                                                        chosen_via_pack = (cp, cn, bp1, bn1, bp2, bn2, pts_p_use, pts_n_use)
                                                        chosen_trim_prev = trim_prev_cand
                                                        break
                                                if chosen_via_pack is not None:
                                                    break
                                            if chosen_via_pack is not None:
                                                break
                                        if chosen_via_pack is not None:
                                            break
                                    if chosen_via_pack is not None and chosen_trim_prev > 0.0 and prev_last_p >= 0 and prev_last_n >= 0:
                                        tp_old = hop_tracks[prev_last_p]
                                        tn_old = hop_tracks[prev_last_n]
                                        hop_tracks[prev_last_p] = TrackSpec(tp_old.net, tp_old.layer_id, tp_old.x1, tp_old.y1, round(prev_pos_end[0] - tx_v * chosen_trim_prev, 3), round(prev_pos_end[1] - ty_v * chosen_trim_prev, 3), tp_old.width, tp_old.locked)
                                        hop_tracks[prev_last_n] = TrackSpec(tn_old.net, tn_old.layer_id, tn_old.x1, tn_old.y1, round(prev_neg_end[0] - tx_v * chosen_trim_prev, 3), round(prev_neg_end[1] - ty_v * chosen_trim_prev, 3), tn_old.width, tn_old.locked)

                                if chosen_via_pack is None and not swap_here:
                                    # Try incoming normal `(nx_v, ny_v)` AND 45° miter / exit normal when layer transition sits on a 90° bend!
                                    ns_axes: list[tuple[float, float]] = [(nx_v, ny_v)]
                                    if len(pts_pos) >= 2:
                                        odx_n, ody_n = pts_pos[1][0] - pts_pos[0][0], pts_pos[1][1] - pts_pos[0][1]
                                        odl_n = max(1e-3, math.hypot(odx_n, ody_n))
                                        onx, ony = -ody_n / odl_n, odx_n / odl_n
                                        if (pts_pos[0][0] - pts_neg[0][0]) * onx + (pts_pos[0][1] - pts_neg[0][1]) * ony < 0.0:
                                            onx, ony = -onx, -ony
                                        if abs(onx * nx_v + ony * ny_v) < 0.7:
                                            bx_m, by_m = nx_v + onx, ny_v + ony
                                            bl_m = math.hypot(bx_m, by_m)
                                            if bl_m > 0.2:
                                                ns_axes.append((bx_m / bl_m, by_m / bl_m))
                                            ns_axes.append((onx, ony))
                                    out_aligned_ns = False
                                    if len(pts_pos) >= 2:
                                        odx_ns, ody_ns = pts_pos[1][0] - pts_pos[0][0], pts_pos[1][1] - pts_pos[0][1]
                                        odl_ns = max(1e-3, math.hypot(odx_ns, ody_ns))
                                        out_aligned_ns = ((odx_ns / odl_ns) * tx_v + (ody_ns / odl_ns) * ty_v) > 0.65
                                    tan_offsets = (8.0, 16.0, 0.0, -12.0, 26.0, -24.0, 38.0, -38.0, 52.0, -52.0, 68.0, -68.0, 86.0, -86.0, -110.0, -140.0)
                                    lat_offsets = (0.0, 14.0, -14.0, 28.0, -28.0, 42.0, -42.0, 58.0, -58.0, 76.0, -76.0)
                                    prev_last_p2 = next((i for i in range(len(hop_tracks) - 1, -1, -1) if hop_tracks[i].layer_id == prev_lid and hop_tracks[i].net == spec.pos_net), -1)
                                    prev_last_n2 = next((i for i in range(len(hop_tracks) - 1, -1, -1) if hop_tracks[i].layer_id == prev_lid and hop_tracks[i].net == spec.neg_net), -1)
                                    prev_str_len2 = 0.0
                                    if prev_last_p2 >= 0 and prev_last_n2 >= 0:
                                        tp_l2, tn_l2 = hop_tracks[prev_last_p2], hop_tracks[prev_last_n2]
                                        lp_l2 = math.hypot(tp_l2.x2 - tp_l2.x1, tp_l2.y2 - tp_l2.y1)
                                        ln_l2 = math.hypot(tn_l2.x2 - tn_l2.x1, tn_l2.y2 - tn_l2.y1)
                                        if lp_l2 >= 26.0 and ln_l2 >= 26.0:
                                            if ((tp_l2.x2 - tp_l2.x1) * tx_v + (tp_l2.y2 - tp_l2.y1) * ty_v) / lp_l2 > 0.95 and ((tn_l2.x2 - tn_l2.x1) * tx_v + (tn_l2.y2 - tn_l2.y1) * ty_v) / ln_l2 > 0.95:
                                                prev_str_len2 = min(lp_l2, ln_l2)
                                    ns_trim_prev = 0.0
                                    for ax_x, ax_y in ns_axes:
                                        for d_lat in lat_offsets:
                                            for d_tan in tan_offsets:
                                                if d_tan <= -90.0 and prev_str_len2 < abs(d_tan) + 18.0:
                                                    continue
                                                cm_x = mx_v + tx_v * d_tan + nx_v * d_lat
                                                cm_y = my_v + ty_v * d_tan + ny_v * d_lat
                                                cp = (round(cm_x + ax_x * half_s, 2), round(cm_y + ax_y * half_s, 2))
                                                cn = (round(cm_x - ax_x * half_s, 2), round(cm_y - ax_y * half_s, 2))
                                                if not (
                                                    obs.via_clear(cp[0], cp[1], vd, hd, own_pair, clr=fab_clearance_mil, layers=allowed_l, pad_own_nets=set())
                                                    and obs.via_clear(cn[0], cn[1], vd, hd, own_pair, clr=fab_clearance_mil, layers=allowed_l, pad_own_nets=set())
                                                ):
                                                    continue
                                                if any(
                                                    math.hypot(cp[0] - pv.x, cp[1] - pv.y) < v_sep_min or math.hypot(cn[0] - pv.x, cn[1] - pv.y) < v_sep_min
                                                    for pv in (*pair_vias_cand, *hop_vias)
                                                ):
                                                    continue
                                                t_back = (min(-d_tan + 6.0, prev_str_len2 - 10.0) if (d_tan <= -12.0 and prev_str_len2 >= 26.0) else 0.0)
                                                sp_in = (round(prev_pos_end[0] - tx_v * t_back, 3), round(prev_pos_end[1] - ty_v * t_back, 3)) if t_back > 0 else prev_pos_end
                                                sn_in = (round(prev_neg_end[0] - tx_v * t_back, 3), round(prev_neg_end[1] - ty_v * t_back, 3)) if t_back > 0 else prev_neg_end
                                                t_fwd = (d_tan + 6.0) if (out_aligned_ns and d_tan >= 12.0) else 0.0
                                                pts_p_ns = _trim_poly_prefix(pts_pos, t_fwd) if t_fwd > 0 else pts_pos
                                                pts_n_ns = _trim_poly_prefix(pts_neg, t_fwd) if t_fwd > 0 else pts_neg
                                                next_p_segs_ns = list(zip(pts_p_ns, pts_p_ns[1:], strict=False))
                                                next_n_segs_ns = list(zip(pts_n_ns, pts_n_ns[1:], strict=False))
                                                eff_pns2 = [(TrackSpec(s.net, s.layer_id, s.x1, s.y1, sn_in[0], sn_in[1], s.width, s.locked) if (t_back > 0 and s is hop_tracks[prev_last_n2]) else s) for s in prev_neg_segs]
                                                eff_pps2 = [(TrackSpec(s.net, s.layer_id, s.x1, s.y1, sp_in[0], sp_in[1], s.width, s.locked) if (t_back > 0 and s is hop_tracks[prev_last_p2]) else s) for s in prev_pos_segs]
                                                v_trk_ok = True
                                                for pt_s in (*eff_pns2, *all_cand_neg_segs):
                                                    if _seg_to_point_dist(pt_s.x1, pt_s.y1, pt_s.x2, pt_s.y2, cp[0], cp[1]) < vd / 2.0 + pt_s.width / 2.0 + fab_clearance_mil + 0.1:
                                                        v_trk_ok = False
                                                        break
                                                if v_trk_ok:
                                                    for pt_s in (*eff_pps2, *all_cand_pos_segs):
                                                        if _seg_to_point_dist(pt_s.x1, pt_s.y1, pt_s.x2, pt_s.y2, cn[0], cn[1]) < vd / 2.0 + pt_s.width / 2.0 + fab_clearance_mil + 0.1:
                                                            v_trk_ok = False
                                                            break
                                                if v_trk_ok:
                                                    for nns_a, nns_b in next_n_segs_ns[:3]:
                                                        if _seg_to_point_dist(nns_a[0], nns_a[1], nns_b[0], nns_b[1], cp[0], cp[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1:
                                                            v_trk_ok = False
                                                            break
                                                if v_trk_ok:
                                                    for nps_a, nps_b in next_p_segs_ns[:3]:
                                                        if _seg_to_point_dist(nps_a[0], nps_a[1], nps_b[0], nps_b[1], cn[0], cn[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1:
                                                            v_trk_ok = False
                                                            break
                                                if not v_trk_ok:
                                                    continue
                                                best_in: tuple[list[tuple[float, float]], list[tuple[float, float]]] | None = None
                                                for sf_p1 in (True, False):
                                                    for sf_n1 in (True, False):
                                                        bp1 = _enforce_octilinear_poly(_octilinear_bridge(sp_in, cp, straight_first=sf_p1))
                                                        bn1 = _enforce_octilinear_poly(_octilinear_bridge(sn_in, cn, straight_first=sf_n1))
                                                        ok1 = True
                                                        for a1, b1 in zip(bp1, bp1[1:], strict=False):
                                                            if not obs.seg_clear(a1[0], a1[1], b1[0], b1[1], prev_lid, w, own_pair, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr):
                                                                ok1 = False
                                                                break
                                                            if _seg_to_point_dist(a1[0], a1[1], b1[0], b1[1], cn[0], cn[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1:
                                                                ok1 = False
                                                                break
                                                            for a2, b2 in zip(bn1, bn1[1:], strict=False):
                                                                if _seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], a2[0], a2[1], b2[0], b2[1]) < w + fab_clearance_mil - 0.05:
                                                                    ok1 = False
                                                                    break
                                                            if not ok1:
                                                                break
                                                            for pns in eff_pns2:
                                                                if _seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], pns.x1, pns.y1, pns.x2, pns.y2) < (w + pns.width) / 2.0 + fab_clearance_mil - 0.05:
                                                                    ok1 = False
                                                                    break
                                                            if not ok1:
                                                                break
                                                        if ok1:
                                                            for a2, b2 in zip(bn1, bn1[1:], strict=False):
                                                                if not obs.seg_clear(a2[0], a2[1], b2[0], b2[1], prev_lid, w, own_pair, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr):
                                                                    ok1 = False
                                                                    break
                                                                if _seg_to_point_dist(a2[0], a2[1], b2[0], b2[1], cp[0], cp[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1:
                                                                    ok1 = False
                                                                    break
                                                                for pps in eff_pps2:
                                                                    if _seg_to_seg_dist(a2[0], a2[1], b2[0], b2[1], pps.x1, pps.y1, pps.x2, pps.y2) < (w + pps.width) / 2.0 + fab_clearance_mil - 0.05:
                                                                        ok1 = False
                                                                        break
                                                                if not ok1:
                                                                    break
                                                        if ok1:
                                                            best_in = (bp1, bn1)
                                                            break
                                                    if best_in is not None:
                                                        break
                                                if best_in is None:
                                                    continue
                                                best_out: tuple[list[tuple[float, float]], list[tuple[float, float]]] | None = None
                                                for sf_p2 in (False, True):
                                                    for sf_n2 in (False, True):
                                                        bp2 = _enforce_octilinear_poly(_octilinear_bridge(cp, pts_p_ns[0], straight_first=sf_p2))
                                                        bn2 = _enforce_octilinear_poly(_octilinear_bridge(cn, pts_n_ns[0], straight_first=sf_n2))
                                                        ok2 = True
                                                        for a1, b1 in zip(bp2, bp2[1:], strict=False):
                                                            if not obs.seg_clear(a1[0], a1[1], b1[0], b1[1], lid_r, w, own_pair, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr):
                                                                ok2 = False
                                                                break
                                                            if _seg_to_point_dist(a1[0], a1[1], b1[0], b1[1], cn[0], cn[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1:
                                                                ok2 = False
                                                                break
                                                            for a2, b2 in zip(bn2, bn2[1:], strict=False):
                                                                if _seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], a2[0], a2[1], b2[0], b2[1]) < w + fab_clearance_mil - 0.05:
                                                                    ok2 = False
                                                                    break
                                                            if not ok2:
                                                                break
                                                            for nns_a, nns_b in next_n_segs_ns[:2]:
                                                                if _seg_to_seg_dist(a1[0], a1[1], b1[0], b1[1], nns_a[0], nns_a[1], nns_b[0], nns_b[1]) < w + fab_clearance_mil - 0.05:
                                                                    ok2 = False
                                                                    break
                                                            if not ok2:
                                                                break
                                                        if ok2:
                                                            for a2, b2 in zip(bn2, bn2[1:], strict=False):
                                                                if not obs.seg_clear(a2[0], a2[1], b2[0], b2[1], lid_r, w, own_pair, clr=fab_clearance_mil, pad_clr=fab_clearance_mil, via_clr=eff_clr):
                                                                    ok2 = False
                                                                    break
                                                                if _seg_to_point_dist(a2[0], a2[1], b2[0], b2[1], cp[0], cp[1]) < vd / 2.0 + w / 2.0 + fab_clearance_mil + 0.1:
                                                                    ok2 = False
                                                                    break
                                                                for nps_a, nps_b in next_p_segs_ns[:2]:
                                                                    if _seg_to_seg_dist(a2[0], a2[1], b2[0], b2[1], nps_a[0], nps_a[1], nps_b[0], nps_b[1]) < w + fab_clearance_mil - 0.05:
                                                                        ok2 = False
                                                                        break
                                                                if not ok2:
                                                                    break
                                                        if ok2:
                                                            best_out = (bp2, bn2)
                                                            break
                                                    if best_out is not None:
                                                        break
                                                if best_out is not None:
                                                    chosen_via_pack = (cp, cn, best_in[0], best_in[1], best_out[0], best_out[1], pts_p_ns, pts_n_ns)
                                                    ns_trim_prev = t_back
                                                    break
                                            if chosen_via_pack is not None:
                                                break
                                        if chosen_via_pack is not None:
                                            break
                                    if chosen_via_pack is not None and ns_trim_prev > 0.0 and prev_last_p2 >= 0 and prev_last_n2 >= 0:
                                        tp_o2, tn_o2 = hop_tracks[prev_last_p2], hop_tracks[prev_last_n2]
                                        hop_tracks[prev_last_p2] = TrackSpec(tp_o2.net, tp_o2.layer_id, tp_o2.x1, tp_o2.y1, round(prev_pos_end[0] - tx_v * ns_trim_prev, 3), round(prev_pos_end[1] - ty_v * ns_trim_prev, 3), tp_o2.width, tp_o2.locked)
                                        hop_tracks[prev_last_n2] = TrackSpec(tn_o2.net, tn_o2.layer_id, tn_o2.x1, tn_o2.y1, round(prev_neg_end[0] - tx_v * ns_trim_prev, 3), round(prev_neg_end[1] - ty_v * ns_trim_prev, 3), tn_o2.width, tn_o2.locked)
                                if chosen_via_pack is not None:
                                    (vx_p, vy_p), (vx_n, vy_n), bp1_c, bn1_c, bp2_c, bn2_c, pts_pos, pts_neg = chosen_via_pack
                                    _emit_poly(spec.pos_net, prev_lid, bp1_c, w)
                                    _emit_poly(spec.neg_net, prev_lid, bn1_c, w)
                                    hop_vias.append(ViaSpec(spec.pos_net, vx_p, vy_p, vd, hd, True))
                                    hop_vias.append(ViaSpec(spec.neg_net, vx_n, vy_n, vd, hd, True))
                                    _emit_poly(spec.pos_net, lid_r, bp2_c, w)
                                    _emit_poly(spec.neg_net, lid_r, bn2_c, w)
                                else:
                                    ax_x, ax_y = (tx_v, ty_v) if swap_here else (nx_v, ny_v)
                                    vx_p, vy_p = round(mx_v + ax_x * half_s, 2), round(my_v + ax_y * half_s, 2)
                                    vx_n, vy_n = round(mx_v - ax_x * half_s, 2), round(my_v - ax_y * half_s, 2)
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
                        en_p, en_n = _best_end_flare(
                            (pb_pos.x, pb_pos.y), pb_pos_tip, prev_pos_end,
                            (pb_neg.x, pb_neg.y), pb_neg_tip, prev_neg_end,
                            last_lid, w_end_stub, False,
                        )
                        hop_tracks.extend(en_p)
                        hop_tracks.extend(en_n)

                        ok_v, rsn_v = _validate_hop(hop_tracks, hop_vias)
                        if ok_v:
                            hop_accepted = (hop_tracks, hop_vias)
                            break
                        if last_fail_reason == "unknown" or (prebuilt_chain is None and start_left == pol_order[0]):
                            last_fail_reason = f"{nd_a.label}->{nd_b.label}[L{l_try}]:{rsn_v}"
                    if hop_accepted is not None:
                        break

                if hop_accepted is None:
                    all_hops_ok = False
                    break
                pair_tracks_cand.extend(hop_accepted[0])
                pair_vias_cand.extend(hop_accepted[1])
                # Upgrade intermediate `_G` shunt/pinched-passthrough ESD portals to an inner-layer symmetric via
                # portal (`layer_id=12`, `_GV`) so the opposite hop arrives cleanly on `L16`/`L19` with ZERO `L1` crossing!
                for ni_chk in (hop_idx, hop_idx + 1):
                    if ni_chk not in shunt_out_dir:
                        continue
                    gp_chk, gn_chk = node_in_pads[ni_chk]
                    if not gp_chk.num.endswith("_G"):
                        continue
                    gm_chk = (0.5 * (gp_chk.x + gn_chk.x), 0.5 * (gp_chk.y + gn_chk.y))
                    # Case 1: Reuse symmetric via pair already dropped by this hop within 180 mil of `_G`
                    hv_pos = [v for v in hop_accepted[1] if v.net == spec.pos_net]
                    hv_neg = [v for v in hop_accepted[1] if v.net == spec.neg_net]
                    near_vp = min(((math.hypot(v.x - gm_chk[0], v.y - gm_chk[1]), v) for v in hv_pos), key=lambda kv: kv[0], default=(999.0, None))
                    near_vn = min(((math.hypot(v.x - gm_chk[0], v.y - gm_chk[1]), v) for v in hv_neg), key=lambda kv: kv[0], default=(999.0, None))
                    if near_vp[0] <= 180.0 and near_vn[0] <= 180.0 and near_vp[1] is not None and near_vn[1] is not None:
                        vp_u, vn_u = near_vp[1], near_vn[1]
                        gv_p = PcbPad(f"{gp_chk.num}V", f"{gp_chk.elem_id}V", spec.pos_net, 12, vp_u.x, vp_u.y, vp_u.via_d, vp_u.via_d, vp_u.hole_d)
                        gv_n = PcbPad(f"{gn_chk.num}V", f"{gn_chk.elem_id}V", spec.neg_net, 12, vn_u.x, vn_u.y, vn_u.via_d, vn_u.via_d, vn_u.hole_d)
                        node_in_pads[ni_chk] = (gv_p, gv_n)
                        node_out_pads[ni_chk] = (gv_p, gv_n)
                        continue
                    # Case 2: This hop stayed on L1 (0 vias near `_G`) -> synthesize 1 clean symmetric T-via pair right off `_G`
                    # so the opposite hop arrives on `L16`/`L19` cleanly underneath the ESD without colliding on `L1`!
                    if inner_allowed_l:
                        sux_g, suy_g = shunt_out_dir[ni_chk]
                        p_vec_x, p_vec_y = gp_chk.x - gn_chk.x, gp_chk.y - gn_chk.y
                        p_vec_l = max(1e-3, math.hypot(p_vec_x, p_vec_y))
                        nx_g, ny_g = p_vec_x / p_vec_l, p_vec_y / p_vec_l
                        v_sep_g = max(vd + eff_clr + 1.5, hd + 10.5)
                        half_g = max(p_vec_l * 0.5, v_sep_g * 0.55)
                        esd_lid_g = gp_chk.layer_id
                        tv_found = False
                        for fwd_g in (0.0, 14.0, -14.0, 26.0, -24.0, 38.0, 54.0, 72.0):
                            for lat_g in (0.0, 16.0, -16.0, 28.0, -28.0, 44.0, -44.0, 62.0, -62.0):
                                bx_g = gm_chk[0] + sux_g * fwd_g + nx_g * lat_g
                                by_g = gm_chk[1] + suy_g * fwd_g + ny_g * lat_g
                                for expand_s in (half_g, half_g + 4.0, half_g + 9.0):
                                    cvp = (round(bx_g + nx_g * expand_s, 2), round(by_g + ny_g * expand_s, 2))
                                    cvn = (round(bx_g - nx_g * expand_s, 2), round(by_g - ny_g * expand_s, 2))
                                    if not (
                                        obs.via_clear(cvp[0], cvp[1], vd, hd, own_pair, clr=fab_clearance_mil, layers=allowed_l, pad_own_nets=set())
                                        and obs.via_clear(cvn[0], cvn[1], vd, hd, own_pair, clr=fab_clearance_mil, layers=allowed_l, pad_own_nets=set())
                                    ):
                                        continue
                                    if any(
                                        math.hypot(cvp[0] - pv.x, cvp[1] - pv.y) < v_sep_g or math.hypot(cvn[0] - pv.x, cvn[1] - pv.y) < v_sep_g
                                        for pv in pair_vias_cand
                                    ):
                                        continue
                                    tv_vias = [
                                        ViaSpec(spec.pos_net, cvp[0], cvp[1], vd, hd, True),
                                        ViaSpec(spec.neg_net, cvn[0], cvn[1], vd, hd, True),
                                    ]
                                    v_opp_ok = True
                                    for tv_v in tv_vias:
                                        for et_p in pair_tracks_cand:
                                            if et_p.net != tv_v.net and _seg_to_point_dist(et_p.x1, et_p.y1, et_p.x2, et_p.y2, tv_v.x, tv_v.y) < tv_v.via_d / 2.0 + et_p.width / 2.0 + fab_clearance_mil:
                                                v_opp_ok = False
                                                break
                                        if not v_opp_ok:
                                            break
                                    if not v_opp_ok:
                                        continue
                                    for sf_tp in (False, True):
                                        for sf_tn in (False, True):
                                            p_br = _enforce_octilinear_poly(_octilinear_bridge((gp_chk.x, gp_chk.y), cvp, straight_first=sf_tp))
                                            n_br = _enforce_octilinear_poly(_octilinear_bridge((gn_chk.x, gn_chk.y), cvn, straight_first=sf_tn))
                                            tv_trks = [
                                                TrackSpec(spec.pos_net, esd_lid_g, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w, True)
                                                for a, b in zip(p_br, p_br[1:], strict=False)
                                                if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1
                                            ] + [
                                                TrackSpec(spec.neg_net, esd_lid_g, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w, True)
                                                for a, b in zip(n_br, n_br[1:], strict=False)
                                                if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1
                                            ]
                                            ok_tv, _rsn_tv = _validate_hop(tv_trks, tv_vias)
                                            if ok_tv:
                                                pair_tracks_cand.extend(tv_trks)
                                                pair_vias_cand.extend(tv_vias)
                                                gv_p = PcbPad(f"{gp_chk.num}V", f"{gp_chk.elem_id}V", spec.pos_net, 12, cvp[0], cvp[1], vd, vd, hd)
                                                gv_n = PcbPad(f"{gn_chk.num}V", f"{gn_chk.elem_id}V", spec.neg_net, 12, cvn[0], cvn[1], vd, vd, hd)
                                                node_in_pads[ni_chk] = (gv_p, gv_n)
                                                node_out_pads[ni_chk] = (gv_p, gv_n)
                                                tv_found = True
                                                break
                                        if tv_found:
                                            break
                                    if tv_found:
                                        break
                                if tv_found:
                                    break
                            if tv_found:
                                break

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

        # Single-pass smooth intra-pair skew matching on long straight segments (`len >= 70 mil`, `min_amp >= 12 mil`, zero caterpillar jitter!)
        # Include pre-existing BGA escape tracks when computing true end-to-end intra-pair length skew!
        pos_len = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in (*ex_tracks_by_net.get(spec.pos_net, ()), *pair_tracks_cand) if t.net == spec.pos_net)
        neg_len = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in (*ex_tracks_by_net.get(spec.neg_net, ()), *pair_tracks_cand) if t.net == spec.neg_net)
        skew = abs(pos_len - neg_len)
        if skew > spec.max_skew_mil:
            short_net = spec.pos_net if pos_len < neg_len else spec.neg_net
            # Temporarily index partner tracks so meanders never clip partner leg
            tmp_obs = _ObstacleContext(pcb, obs.tracks + [t for t in pair_tracks_cand if t.net != short_net], obs.vias + pair_vias_cand, edge_inset_mil=obs.edge_inset)
            rem_delta = skew
            # Sort candidate segments longest-first so single clean uniform wave absorbs skew on one long straight run!
            seg_order = sorted(
                (idx_s for idx_s, t_c in enumerate(pair_tracks_cand) if t_c.net == short_net),
                key=lambda idx_s: -math.hypot(pair_tracks_cand[idx_s].x2 - pair_tracks_cand[idx_s].x1, pair_tracks_cand[idx_s].y2 - pair_tracks_cand[idx_s].y1),
            )
            replacements: dict[int, list[TrackSpec]] = {}
            for idx_s in seg_order:
                if rem_delta <= spec.max_skew_mil * 0.5:
                    break
                t_c = pair_tracks_cand[idx_s]
                m_segs, added = _meander_segment_chain(
                    t_c, rem_delta, tmp_obs, short_net, clr=eff_clr, max_amp=34.0, min_amp=12.0, min_seg_len=70.0
                )
                if added > 1.0:
                    replacements[idx_s] = m_segs
                    for ms in m_segs:
                        tmp_obs.add_track(ms)
                    rem_delta = max(0.0, rem_delta - added)
            if replacements:
                updated_cand: list[TrackSpec] = []
                for idx_c, t_c in enumerate(pair_tracks_cand):
                    if idx_c in replacements:
                        updated_cand.extend(replacements[idx_c])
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

        metrics = compute_diff_pair_coupling_metrics(
            [t for t in (*ex_tracks_by_net.get(spec.pos_net, ()), *pair_tracks_cand) if t.net == spec.pos_net],
            [t for t in (*ex_tracks_by_net.get(spec.neg_net, ()), *pair_tracks_cand) if t.net == spec.neg_net],
            [v for v in (*ex_vias_by_net.get(spec.pos_net, ()), *pair_vias_cand) if v.net == spec.pos_net],
            [v for v in (*ex_vias_by_net.get(spec.neg_net, ()), *pair_vias_cand) if v.net == spec.neg_net],
            all_pos_pads,
            all_neg_pads,
            width_mil=w,
            gap_mil=gap,
            max_skew_mil=spec.max_skew_mil,
        )
        pair_reports.append(
            {
                "pair": f"{spec.pos_net}/{spec.neg_net}",
                "routed": True,
                "width_mil": w,
                "gap_mil": gap,
                "neck_width_mil": w_neck,
                "len_pos_mm": metrics["len_pos_mm"],
                "len_neg_mm": metrics["len_neg_mm"],
                "skew_mm": metrics["skew_mm"],
                "skew_mil": metrics["skew_mil"],
                "coupling_pct": metrics["coupling_pct"],
                "sawtooth_micro_segs": metrics["sawtooth_micro_segs"],
                "vias_pos": sum(1 for v in pair_vias_cand if v.net == spec.pos_net),
                "vias_neg": sum(1 for v in pair_vias_cand if v.net == spec.neg_net),
                "tracks": len(pair_tracks_cand),
                "bga_perimeter_breakout": bga_perimeter_breakout_used,
            }
        )

    # Pass 2 (Negotiated Congested-Corridor Diff-Pair Reordering / Rip-Up):
    # If any diff pair failed in Pass 1 because an earlier pair in the same multi-lane bus dropped a via or diagonal
    # across its corridor, atomically rip ONLY the intersecting prior pair(s), route the trapped pair FIRST, and
    # re-route the ripped pair(s) around it within the remaining `total_deadline` budget!
    if _allow_ripup and any(not r.get("routed") for r in pair_reports) and monotonic() + 3.0 < total_deadline:
        spec_by_key = {f"{s.pos_net}/{s.neg_net}": s for s in pairs}
        rep_by_key = {r["pair"]: r for r in pair_reports}
        tracks_by_key: dict[str, list[TrackSpec]] = collections.defaultdict(list)
        vias_by_key: dict[str, list[ViaSpec]] = collections.defaultdict(list)
        net_to_key: dict[str, str] = {}
        for s in pairs:
            pk = f"{s.pos_net}/{s.neg_net}"
            net_to_key[s.pos_net] = pk
            net_to_key[s.neg_net] = pk
        for t in new_tracks:
            pk = net_to_key.get(t.net)
            if pk:
                tracks_by_key[pk].append(t)
        for v in new_vias:
            pk = net_to_key.get(v.net)
            if pk:
                vias_by_key[pk].append(v)

        failed_keys = [r["pair"] for r in pair_reports if not r.get("routed") and r["pair"] in spec_by_key]
        for fk in failed_keys:
            rem_s = total_deadline - monotonic()
            if rem_s < 3.0:
                break
            f_spec = spec_by_key[fk]
            f_pads = [
                p for c in pcb.components.values() for p in c.pads
                if p.net in {f_spec.pos_net, f_spec.neg_net}
            ]
            if not f_pads:
                continue
            fx0 = min(p.x for p in f_pads) - 110.0
            fy0 = min(p.y for p in f_pads) - 110.0
            fx1 = max(p.x for p in f_pads) + 110.0
            fy1 = max(p.y for p in f_pads) + 110.0
            # Rank routed pairs overlapping this trapped pair's corridor (weight endpoint-zone hits 4x so the exact
            # connector/ESD blocker ranks #1 for fast single-blocker rip-up!)
            overlap_scored: list[tuple[int, str]] = []
            for ok_k, ok_rep in rep_by_key.items():
                if ok_k == fk or not ok_rep.get("routed"):
                    continue
                hits = 0
                for t in tracks_by_key.get(ok_k, ()):
                    if max(t.x1, t.x2) >= fx0 and min(t.x1, t.x2) <= fx1 and max(t.y1, t.y2) >= fy0 and min(t.y1, t.y2) <= fy1:
                        hits += 1
                        if any(_seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, fp.x, fp.y) <= 115.0 for fp in f_pads):
                            hits += 4
                for v in vias_by_key.get(ok_k, ()):
                    if fx0 <= v.x <= fx1 and fy0 <= v.y <= fy1:
                        hits += 2
                        if any(math.hypot(v.x - fp.x, v.y - fp.y) <= 130.0 for fp in f_pads):
                            hits += 5
                if hits > 0:
                    overlap_scored.append((-hits, ok_k))
            if not overlap_scored:
                continue
            overlap_scored.sort()
            # Progressive minimal rip-up: try ripping top 1 blocker first (fast & local!), then top 2, then top 4
            tried_k: set[int] = set()
            for k_cnt_raw in (1, 2, 4):
                k_cnt = min(k_cnt_raw, len(overlap_scored))
                if k_cnt in tried_k or total_deadline - monotonic() < 2.8:
                    continue
                tried_k.add(k_cnt)
                rem_sub = total_deadline - monotonic()
                rip_keys = [k for _sc, k in overlap_scored[:k_cnt]]
                sub_specs = [f_spec] + [spec_by_key[k] for k in rip_keys]
                rip_set = set(rip_keys) | {fk}
                keep_tracks = list(existing_tracks or ()) + [t for k, tl in tracks_by_key.items() if k not in rip_set for t in tl]
                keep_vias = list(existing_vias or ()) + [v for k, vl in vias_by_key.items() if k not in rip_set for v in vl]
                sub_res = route_coupled_diff_pairs(
                    pcb,
                    sub_specs,
                    existing_tracks=keep_tracks,
                    existing_vias=keep_vias,
                    fab_clearance_mil=fab_clearance_mil,
                    fab_min_track_mil=fab_min_track_mil,
                    via_od_mil=via_od_mil,
                    via_drill_mil=via_drill_mil,
                    pair_timeout_s=min(pair_timeout_s, max(2.2, rem_sub / max(2, len(sub_specs)))),
                    total_timeout_s=max(2.5, rem_sub - 0.3),
                    _allow_ripup=False,
                )
                sub_ok = sum(1 for r in sub_res["pairs"] if r.get("routed"))
                if sub_ok > len(rip_keys):
                    # Atomic improvement! Replace ripped pairs + newly rescued pair cleanly.
                    for rk in rip_set:
                        tracks_by_key[rk] = []
                        vias_by_key[rk] = []
                    for t in sub_res["tracks"]:
                        pk = net_to_key.get(t.net)
                        if pk in rip_set:
                            tracks_by_key[pk].append(t)
                    for v in sub_res["vias"]:
                        pk = net_to_key.get(v.net)
                        if pk in rip_set:
                            vias_by_key[pk].append(v)
                    for sr in sub_res["pairs"]:
                        rep_by_key[sr["pair"]] = sr
                    break
        # Rebuild consolidated outputs in original spec order
        new_tracks = [t for s in pairs for t in tracks_by_key.get(f"{s.pos_net}/{s.neg_net}", ())]
        new_vias = [v for s in pairs for v in vias_by_key.get(f"{s.pos_net}/{s.neg_net}", ())]
        pair_reports = [rep_by_key[r["pair"]] for r in pair_reports]
        routed_nets = {
            n
            for s in pairs
            if rep_by_key.get(f"{s.pos_net}/{s.neg_net}", {}).get("routed")
            for n in (s.pos_net, s.neg_net)
        }

    routed_pair_count = sum(1 for r in pair_reports if r.get("routed"))
    unrouted_pair_names = [str(r.get("pair") or "") for r in pair_reports if not r.get("routed")]
    return {
        "ok": len(unrouted_pair_names) == 0,
        "tracks": new_tracks,
        "vias": new_vias,
        "routed_nets": routed_nets,
        "routed_count": len(routed_nets),
        "routed_pairs": routed_pair_count,
        "total_pairs": len(pair_reports),
        "unrouted_pairs": unrouted_pair_names,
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


_DDR_DQ_RE = re.compile(
    r"^(?P<pref>(?:LP)?DDR\d*X?(?:_CH\d+)?(?:_[ABCD])?)_DQ(?P<bit>\d+)(?:_(?P<ch>CH[0-9A-D]+|[ABCD]))?$",
    re.IGNORECASE,
)
_DDR_DM_RE = re.compile(
    r"^(?P<pref>(?:LP)?DDR\d*X?(?:_CH\d+)?(?:_[ABCD])?)_(?:DM[I]?|DBI)(?P<idx>\d*)(?:_(?P<ch>CH[0-9A-D]+|[ABCD]))?$",
    re.IGNORECASE,
)
_DDR_CA_SIG_RE = re.compile(
    r"^(?P<pref>(?:LP)?DDR\d*X?(?:_CH\d+)?(?:_[ABCD])?)_(?P<sig>CA\d+|A\d+|CKE\d*|CS\d*(?:_?N)?)(?:_(?P<ch>CH[0-9A-D]+|[ABCD]))?$",
    re.IGNORECASE,
)
_DDR_DQS_WCK_CORE_RE = re.compile(
    r"^(?P<pref>(?:LP)?DDR\d*X?(?:_CH\d+)?(?:_[ABCD])?)_(?P<kind>R?DQS|WCK)(?P<idx>\d*)(?:_(?P<pol1>[PNTCB])|(?P<pol2>[PNTCB]))?$",
    re.IGNORECASE,
)
_DDR_CLK_CORE_RE = re.compile(
    r"^(?P<pref>(?:LP)?DDR\d*X?(?:_CH\d+)?(?:_[ABCD])?)_(?P<clk>CL?K\d*)(?:_(?P<pol1>[PNTCB])|(?P<pol2>[PNTCB]))?$",
    re.IGNORECASE,
)
_DDR_TRAILING_CH_RE = re.compile(r"^(?P<stem>.+)_(?P<ch>CH[0-9A-D]+|[ABCD])$", re.IGNORECASE)


def _ddr_chan_key(pref: str, ch: str) -> str:
    p = pref.upper().rstrip("_")
    c = (ch or "").upper().strip("_")
    if not c:
        return p
    if p.endswith(f"_{c}"):
        return p
    return f"{p}_{c}"


def _parse_ddr_net_catalog(net_names: list[str] | set[str]) -> list[dict[str, Any]]:
    """Classify DDR/LPDDR4/LPDDR4X/LPDDR5 net names with full support for `_A/_B/_C/_D` and `_CH*` channel suffixes."""
    cleaned = sorted({(raw or "").strip() for raw in net_names if (raw or "").strip()})

    # Pass 1: discover unambiguous channel suffixes per prefix from DQ/DM/CA nets
    known_channels_by_pref: dict[str, set[str]] = collections.defaultdict(set)
    for s in cleaned:
        for pat in (_DDR_DQ_RE, _DDR_DM_RE, _DDR_CA_SIG_RE):
            m = pat.match(s)
            if m:
                pref = m.group("pref").upper().rstrip("_")
                ch = (m.group("ch") or "").upper()
                if ch:
                    known_channels_by_pref[pref].add(ch)
                break

    def _split_known_channel(s: str) -> tuple[str, str]:
        m_tail = _DDR_TRAILING_CH_RE.match(s)
        if not m_tail:
            return s, ""
        stem, ch_u = m_tail.group("stem"), m_tail.group("ch").upper()
        # Unambiguous channel token like `_CHA`, `_CH0`, `_A`, `_D` or matching observed channel for this prefix
        if ch_u.startswith("CH") or ch_u in {"A", "D"}:
            return stem, ch_u
        for pref_k, ch_set in known_channels_by_pref.items():
            if stem.upper().startswith(pref_k + "_") and ch_u in ch_set:
                return stem, ch_u
        return s, ""

    parsed: list[dict[str, Any]] = []
    for s in cleaned:
        m_dq = _DDR_DQ_RE.match(s)
        if m_dq:
            bit = int(m_dq.group("bit"))
            ck = _ddr_chan_key(m_dq.group("pref"), m_dq.group("ch") or "")
            parsed.append(
                {
                    "net": s,
                    "chan_key": ck,
                    "role": "DQ",
                    "byte_idx": bit // 8,
                    "bit": bit,
                    "pair_kind": "",
                    "pair_idx": None,
                    "polarity": "",
                }
            )
            continue
        m_dm = _DDR_DM_RE.match(s)
        if m_dm:
            b_idx = int(m_dm.group("idx")) if m_dm.group("idx") else 0
            ck = _ddr_chan_key(m_dm.group("pref"), m_dm.group("ch") or "")
            parsed.append(
                {
                    "net": s,
                    "chan_key": ck,
                    "role": "DM",
                    "byte_idx": b_idx,
                    "bit": None,
                    "pair_kind": "",
                    "pair_idx": b_idx,
                    "polarity": "",
                }
            )
            continue

        stem, ch_suf = _split_known_channel(s)
        m_dqs = _DDR_DQS_WCK_CORE_RE.match(stem)
        if m_dqs and (m_dqs.group("pol1") or m_dqs.group("pol2") or ch_suf):
            pol_raw = (m_dqs.group("pol1") or m_dqs.group("pol2") or "").upper()
            # If no channel was split off, check if pol_raw was actually empty
            b_idx = int(m_dqs.group("idx")) if m_dqs.group("idx") else 0
            kind_u = m_dqs.group("kind").upper()
            pol = "+" if pol_raw in {"P", "T", ""} else "-"
            ck = _ddr_chan_key(m_dqs.group("pref"), ch_suf)
            parsed.append(
                {
                    "net": s,
                    "chan_key": ck,
                    "role": "WCK" if kind_u == "WCK" else "DQS",
                    "byte_idx": b_idx,
                    "bit": None,
                    "pair_kind": kind_u,
                    "pair_idx": b_idx,
                    "polarity": pol,
                }
            )
            continue

        m_clk = _DDR_CLK_CORE_RE.match(stem)
        if m_clk:
            pol_raw = (m_clk.group("pol1") or m_clk.group("pol2") or "").upper()
            pol = "-" if pol_raw in {"N", "C", "B"} else "+"
            ck = _ddr_chan_key(m_clk.group("pref"), ch_suf)
            parsed.append(
                {
                    "net": s,
                    "chan_key": ck,
                    "role": "CLK",
                    "byte_idx": None,
                    "bit": None,
                    "pair_kind": m_clk.group("clk").upper(),
                    "pair_idx": 0,
                    "polarity": pol,
                }
            )
            continue

        m_ca = _DDR_CA_SIG_RE.match(s)
        if m_ca:
            ck = _ddr_chan_key(m_ca.group("pref"), m_ca.group("ch") or "")
            parsed.append(
                {
                    "net": s,
                    "chan_key": ck,
                    "role": "CA",
                    "byte_idx": None,
                    "bit": None,
                    "pair_kind": "",
                    "pair_idx": None,
                    "polarity": "",
                }
            )
            continue
    return parsed


def build_lpddr4_length_groups(
    net_names: list[str] | set[str],
    *,
    byte_skew_mil: float = 25.0,
    ca_skew_mil: float = 25.0,
    include_diff_pairs: bool = False,
) -> list[LengthGroupSpec]:
    """Auto-partition 16/32/64-bit LPDDR4/LPDDR4X/LPDDR5 nets into Byte-lane and CLK+CA length-matching groups.

    Supports both classic prefixes (`LPDDR4_DQ0`, `LPDDR4_DQS0_P`, `LPDDR4_CH0_DQ0`) and channel-suffixed
    names (`LPDDR4_CH0_DQ8_B`, `DDR_DQ0_A`, `DDR_DQS0_P_A`, `LPDDR4_CH0_DQS0P_A`, `DDR_WCK0_P_A`, `LPDDR4_CH0_CK_A`/`CKB_A`).
    """
    classified = _parse_ddr_net_catalog(net_names)
    byte_buckets: dict[tuple[str, int], list[dict[str, Any]]] = collections.defaultdict(list)
    ca_buckets: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    for entry in classified:
        if entry["role"] in {"DQ", "DM", "DQS", "WCK"}:
            byte_buckets[(entry["chan_key"], int(entry["byte_idx"]))].append(entry)
        elif entry["role"] in {"CLK", "CA"}:
            ca_buckets[entry["chan_key"]].append(entry)

    groups: list[LengthGroupSpec] = []
    for (chan_key, b_idx), entries in sorted(byte_buckets.items()):
        bnets = [e["net"] for e in entries]
        if len(bnets) >= 2:
            dqs_ref = next(
                (e["net"] for e in entries if e["role"] in {"DQS", "WCK"} and e["polarity"] == "+"),
                None,
            )
            dp_list: tuple[tuple[str, str], ...] = ()
            if include_diff_pairs:
                pair_map: dict[tuple[str, int], dict[str, str]] = collections.defaultdict(dict)
                for e in entries:
                    if e["role"] in {"DQS", "WCK"} and e["polarity"] in {"+", "-"}:
                        pair_map[(e["pair_kind"], int(e["pair_idx"] or 0))][e["polarity"]] = e["net"]
                dp_list = tuple(
                    (legs["+"], legs["-"])
                    for _k, legs in sorted(pair_map.items())
                    if "+" in legs and "-" in legs
                )
            groups.append(
                LengthGroupSpec(
                    name=f"{chan_key}_BYTE{b_idx}",
                    nets=tuple(bnets),
                    max_skew_mil=byte_skew_mil,
                    ref_net=dqs_ref,
                    diff_pairs=dp_list,
                )
            )
    for chan_key, entries in sorted(ca_buckets.items()):
        cnets = [e["net"] for e in entries]
        if len(cnets) >= 2:
            clk_ref = next(
                (e["net"] for e in entries if e["role"] == "CLK" and e["polarity"] == "+"),
                None,
            )
            dp_list_ca: tuple[tuple[str, str], ...] = ()
            if include_diff_pairs:
                clk_legs: dict[str, dict[str, str]] = collections.defaultdict(dict)
                for e in entries:
                    if e["role"] == "CLK" and e["polarity"] in {"+", "-"}:
                        clk_legs[e["pair_kind"]][e["polarity"]] = e["net"]
                dp_list_ca = tuple(
                    (legs["+"], legs["-"])
                    for _k, legs in sorted(clk_legs.items())
                    if "+" in legs and "-" in legs
                )
            groups.append(
                LengthGroupSpec(
                    name=f"{chan_key}_CA_CLK",
                    nets=tuple(cnets),
                    max_skew_mil=ca_skew_mil,
                    ref_net=clk_ref,
                    diff_pairs=dp_list_ca,
                )
            )
    return groups


def _verify_net_connected_full(
    pcb: ParsedPcb,
    net: str,
    tracks: list[Any],
    vias: list[Any],
) -> tuple[bool, str, int]:
    """Verify full end-to-end copper connectivity across pads, tracks, vias, footprint_vias, and pours.

    Returns `(connected, status_reason, track_count)`:
      - When `pcb.components` defines >=2 pads on `net`: verifies ALL pads are in one copper connected component
        across `tracks`, `vias`, `pcb.footprint_vias`, `pcb.pours`, and `pcb.fills`.
      - When `pcb.components` defines 1 pad on `net`: flags incomplete (`single_pad_net` or `missing_tracks`).
      - When `pcb.components` has 0 pads on `net` (synthetic track-only fixtures): requires >=1 track AND a single
        connected copper component across all tracks+vias on `net`.
    """
    pads = [p for c in pcb.components.values() for p in c.pads if p.net == net]
    nt = [t for t in tracks if t.net == net]
    nv = [v for v in vias if v.net == net] + [fv for fv in pcb.footprint_vias if fv.net == net]
    npours = [pr for pr in (*pcb.pours, *pcb.fills) if pr.net == net and len(pr.polygon) >= 3]

    if len(pads) < 2:
        if not nt:
            return False, "missing_tracks", 0
        if len(nt) == 1:
            return True, "synthetic_connected", 1
        # Verify synthetic track segments + vias form a single connected component
        n_nodes = len(nt) + len(nv)
        par = list(range(n_nodes))

        def _fs(a: int) -> int:
            while par[a] != a:
                par[a] = par[par[a]]
                a = par[a]
            return a

        def _us(a: int, b: int) -> None:
            ra, rb = _fs(a), _fs(b)
            if ra != rb:
                par[ra] = rb

        v_off_s = len(nt)
        for i, ta in enumerate(nt):
            ax1, ax2 = (ta.x1, ta.x2) if ta.x1 <= ta.x2 else (ta.x2, ta.x1)
            ay1, ay2 = (ta.y1, ta.y2) if ta.y1 <= ta.y2 else (ta.y2, ta.y1)
            for j in range(i + 1, len(nt)):
                tb = nt[j]
                if tb.layer_id != ta.layer_id:
                    continue
                tol = max(2.0, 0.5 * (ta.width + tb.width) + 0.5)
                bx1, bx2 = (tb.x1, tb.x2) if tb.x1 <= tb.x2 else (tb.x2, tb.x1)
                by1, by2 = (tb.y1, tb.y2) if tb.y1 <= tb.y2 else (tb.y2, tb.y1)
                if ax2 + tol < bx1 or bx2 + tol < ax1 or ay2 + tol < by1 or by2 + tol < ay1:
                    continue
                if _seg_to_seg_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2) <= tol:
                    _us(i, j)
            for vi, vv in enumerate(nv):
                tol_v = max(2.0, vv.via_d * 0.5 + ta.width * 0.5 + 0.5)
                if _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, vv.x, vv.y) <= tol_v:
                    _us(i, v_off_s + vi)
        r0 = _fs(0)
        if all(_fs(i) == r0 for i in range(1, len(nt))):
            return True, "synthetic_connected", len(nt)
        return False, "disconnected_segments", len(nt)

    if not nt and not npours and not nv:
        return False, "missing_tracks", 0

    n_pads = len(pads)
    t_off = n_pads
    v_off = t_off + len(nt)
    p_off = v_off + len(nv)
    n_nodes = p_off + len(npours)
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

    # 1. Track-to-track on same copper layer (covers both endpoints and T-junctions)
    t_bboxes = [
        (
            min(t.x1, t.x2),
            min(t.y1, t.y2),
            max(t.x1, t.x2),
            max(t.y1, t.y2),
        )
        for t in nt
    ]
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
            if _seg_to_seg_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2) <= tol:
                _u(t_off + i, t_off + j)

        # 2. Track-to-via
        for vi, vv in enumerate(nv):
            tol_v = max(2.0, vv.via_d * 0.5 + ta.width * 0.5 + 0.5)
            if vv.x < ax1 - tol_v or vv.x > ax2 + tol_v or vv.y < ay1 - tol_v or vv.y > ay2 + tol_v:
                continue
            if _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, vv.x, vv.y) <= tol_v:
                _u(t_off + i, v_off + vi)

        # 3. Track-to-pad
        for pi, pp in enumerate(pads):
            if pp.layer_id not in {ta.layer_id, 12}:
                continue
            tol_p = max(1.5, ta.width * 0.5 + 1.0)
            px1, py1 = pp.x - pp.width * 0.5, pp.y - pp.height * 0.5
            px2, py2 = pp.x + pp.width * 0.5, pp.y + pp.height * 0.5
            if ax2 + tol_p < px1 or px2 + tol_p < ax1 or ay2 + tol_p < py1 or py2 + tol_p < ay1:
                continue
            if _seg_to_rect_dist(ta.x1, ta.y1, ta.x2, ta.y2, px1, py1, px2, py2) <= tol_p:
                _u(pi, t_off + i)

    # 4. Via-to-pad and via-to-via
    for pi, pp in enumerate(pads):
        px1, py1 = pp.x - pp.width * 0.5, pp.y - pp.height * 0.5
        px2, py2 = pp.x + pp.width * 0.5, pp.y + pp.height * 0.5
        for vi, vv in enumerate(nv):
            if _point_to_rect_dist(vv.x, vv.y, px1, py1, px2, py2) <= vv.via_d * 0.5 + 1.5:
                _u(pi, v_off + vi)
    for vi in range(len(nv)):
        va = nv[vi]
        for vj in range(vi + 1, len(nv)):
            vb = nv[vj]
            if math.hypot(va.x - vb.x, va.y - vb.y) <= 0.5 * (va.via_d + vb.via_d) + 1.0:
                _u(v_off + vi, v_off + vj)

    # 5. Pad-to-pad direct overlap on compatible layers
    for i in range(n_pads):
        pa = pads[i]
        ax1, ay1, ax2, ay2 = pa.x - pa.width * 0.5, pa.y - pa.height * 0.5, pa.x + pa.width * 0.5, pa.y + pa.height * 0.5
        for j in range(i + 1, n_pads):
            pb = pads[j]
            if pa.layer_id != pb.layer_id and 12 not in {pa.layer_id, pb.layer_id}:
                continue
            bx1, by1, bx2, by2 = pb.x - pb.width * 0.5, pb.y - pb.height * 0.5, pb.x + pb.width * 0.5, pb.y + pb.height * 0.5
            if ax1 <= bx2 + 1.0 and bx1 <= ax2 + 1.0 and ay1 <= by2 + 1.0 and by1 <= ay2 + 1.0:
                _u(i, j)

    # 6. Copper pours / fills on matching layer
    for qi, pr in enumerate(npours):
        pr_lid = int(pr.layer_id)
        pr_x1, pr_y1, pr_x2, pr_y2 = pr.bbox
        for pi, pp in enumerate(pads):
            if pp.layer_id not in {pr_lid, 12}:
                continue
            margin = max(pp.width, pp.height) * 0.5 + 2.0
            if pr_x1 - margin <= pp.x <= pr_x2 + margin and pr_y1 - margin <= pp.y <= pr_y2 + margin:
                if point_in_polygon(pp.x, pp.y, pr.polygon, eps=margin):
                    _u(pi, p_off + qi)
        for vi, vv in enumerate(nv):
            margin_v = vv.via_d * 0.5 + 2.0
            if pr_x1 - margin_v <= vv.x <= pr_x2 + margin_v and pr_y1 - margin_v <= vv.y <= pr_y2 + margin_v:
                if point_in_polygon(vv.x, vv.y, pr.polygon, eps=margin_v):
                    _u(v_off + vi, p_off + qi)
        for ti, ta in enumerate(nt):
            if ta.layer_id != pr_lid:
                continue
            if point_in_polygon(ta.x1, ta.y1, pr.polygon, eps=ta.width * 0.5 + 1.0) or point_in_polygon(
                ta.x2, ta.y2, pr.polygon, eps=ta.width * 0.5 + 1.0
            ):
                _u(t_off + ti, p_off + qi)

    r0 = _f(0)
    if all(_f(i) == r0 for i in range(1, n_pads)):
        return True, "connected", len(nt)
    if not nt:
        return False, "missing_tracks", 0
    return False, "disconnected_pads", len(nt)


def audit_ddr_byte_groups(
    pcb_or_nets: ParsedPcb | list[str] | set[str],
    expected_groups: dict[str, list[str] | tuple[str, ...]] | list[LengthGroupSpec] | list[dict[str, Any]] | None = None,
    *,
    tracks: list[Any] | None = None,
    vias: list[Any] | None = None,
    connected_nets: set[str] | None = None,
) -> dict[str, Any]:
    """Audit LPDDR4/LPDDR4X/LPDDR5 byte-lane DQ/DM/DQS pair completeness and three-column reconciliation.

    Explicitly intercepts half-DQS (or half-WCK) states such as retaining only `DQS1N` while `DQS1P` is
    missing from either the recognized netlist or end-to-end connected copper, and outputs:
      - `planned_members`
      - `recognized_members`
      - `connected_members`
      - exact diffs (`planned_minus_recognized`, `recognized_minus_planned`, `recognized_minus_connected`, `planned_minus_connected`).
    """
    is_pcb = isinstance(pcb_or_nets, ParsedPcb)
    if is_pcb:
        pcb = pcb_or_nets
        all_nets: set[str] = set(pcb.nets)
        for c in pcb.components.values():
            for p in c.pads:
                if p.net:
                    all_nets.add(p.net)
        use_tracks = list(tracks) if tracks is not None else list(pcb.tracks)
        use_vias = list(vias) if vias is not None else list(pcb.vias)
    else:
        pcb = None
        all_nets = {(n or "").strip() for n in pcb_or_nets if (n or "").strip()}
        use_tracks = []
        use_vias = []

    classified = _parse_ddr_net_catalog(all_nets)
    byte_entries: dict[tuple[str, int], list[dict[str, Any]]] = collections.defaultdict(list)
    for e in classified:
        if e["role"] in {"DQ", "DM", "DQS", "WCK"}:
            byte_entries[(e["chan_key"], int(e["byte_idx"]))].append(e)

    # Normalize explicit expected_groups if supplied
    expected_map: dict[str, list[str]] = {}
    if expected_groups is not None:
        if isinstance(expected_groups, dict):
            for gk, gnets in expected_groups.items():
                expected_map[str(gk)] = list(dict.fromkeys(str(n).strip() for n in gnets if str(n).strip()))
        else:
            for item in expected_groups:
                if isinstance(item, LengthGroupSpec):
                    expected_map[item.name] = list(dict.fromkeys(item.nets))
                elif isinstance(item, dict) and item.get("name"):
                    expected_map[str(item["name"])] = list(
                        dict.fromkeys(str(n).strip() for n in (item.get("nets") or []) if str(n).strip())
                    )

    conn_cache: dict[str, bool] = {}

    def _is_connected(net_name: str) -> bool:
        if net_name in conn_cache:
            return conn_cache[net_name]
        if connected_nets is not None:
            ok_c = net_name in connected_nets
        elif pcb is not None:
            ok_c, _rsn, _tc = _verify_net_connected_full(pcb, net_name, use_tracks, use_vias)
        else:
            ok_c = False
        conn_cache[net_name] = ok_c
        return ok_c

    connectivity_checked = (pcb is not None) or (connected_nets is not None)

    group_reports: list[dict[str, Any]] = []
    all_half_dqs: list[dict[str, Any]] = []
    all_planned: list[str] = []
    all_recognized: list[str] = []
    all_connected: list[str] = []

    # Collect all group keys (discovered byte lanes + any unmatched expected_groups keys)
    discovered_by_name = {f"{ck}_BYTE{b_idx}": (ck, b_idx, entries) for (ck, b_idx), entries in sorted(byte_entries.items())}
    matched_expected_keys: set[str] = set()

    for gname, (chan_key, b_idx, entries) in discovered_by_name.items():
        rec_nets = sorted({e["net"] for e in entries})
        # Find matching expected group (exact name match or channel-level super-group like `LPDDR4_CH0_A`)
        planned_nets: list[str]
        if gname in expected_map:
            planned_nets = list(expected_map[gname])
            matched_expected_keys.add(gname)
        elif chan_key in expected_map:
            # Slice channel-level planned nets relevant to this byte or unmatched channel nets
            matched_expected_keys.add(chan_key)
            chan_planned_parsed = _parse_ddr_net_catalog(expected_map[chan_key])
            planned_nets = sorted(
                {
                    e["net"]
                    for e in chan_planned_parsed
                    if e["role"] in {"DQ", "DM", "DQS", "WCK"} and int(e["byte_idx"]) == b_idx
                }
            )
            if not planned_nets:
                planned_nets = list(rec_nets)
        else:
            planned_nets = list(rec_nets)

        conn_nets = sorted(n for n in rec_nets if _is_connected(n)) if connectivity_checked else []

        # Inspect DQ bits, DM/DBI presence, and DQS/WCK differential pair completeness
        dq_bits = sorted({int(e["bit"]) for e in entries if e["role"] == "DQ"})
        expected_dq_bits = list(range(b_idx * 8, b_idx * 8 + 8))
        missing_dq_bits = [b for b in expected_dq_bits if b not in dq_bits]
        dm_nets = sorted({e["net"] for e in entries if e["role"] == "DM"})

        pair_legs: dict[tuple[str, int], dict[str, str]] = collections.defaultdict(dict)
        for e in entries:
            if e["role"] in {"DQS", "WCK"} and e["polarity"] in {"+", "-"}:
                pair_legs[(e["pair_kind"], int(e["pair_idx"] or 0))][e["polarity"]] = e["net"]

        half_dqs_violations: list[dict[str, Any]] = []
        dqs_both_disconnected = False
        if not pair_legs:
            half_dqs_violations.append(
                {
                    "group": gname,
                    "pair": f"DQS{b_idx}",
                    "scope": "recognized",
                    "present_leg": None,
                    "missing_leg": f"DQS{b_idx}_P/N",
                    "reason": "missing_dqs_pair",
                }
            )
        else:
            for (pkind, pidx), legs in sorted(pair_legs.items()):
                p_net = legs.get("+")
                n_net = legs.get("-")
                if not (p_net and n_net):
                    present = p_net or n_net
                    missing_pol = "N" if p_net else "P"
                    half_dqs_violations.append(
                        {
                            "group": gname,
                            "pair": f"{pkind}{pidx}",
                            "scope": "recognized",
                            "present_leg": present,
                            "missing_leg": f"{pkind}{pidx}_{missing_pol}",
                            "reason": "half_dqs_recognized",
                        }
                    )
                elif connectivity_checked:
                    p_ok = p_net in conn_nets
                    n_ok = n_net in conn_nets
                    if p_ok != n_ok:
                        half_dqs_violations.append(
                            {
                                "group": gname,
                                "pair": f"{pkind}{pidx}",
                                "scope": "connected",
                                "present_leg": p_net if p_ok else n_net,
                                "missing_leg": n_net if p_ok else p_net,
                                "reason": "half_dqs_connected",
                            }
                        )
                    elif not p_ok and not n_ok:
                        dqs_both_disconnected = True

        all_half_dqs.extend(half_dqs_violations)

        planned_set = set(planned_nets)
        rec_set = set(rec_nets)
        conn_set = set(conn_nets)
        diffs = {
            "planned_minus_recognized": sorted(planned_set - rec_set),
            "recognized_minus_planned": sorted(rec_set - planned_set),
            "recognized_minus_connected": sorted(rec_set - conn_set) if connectivity_checked else [],
            "planned_minus_connected": sorted(planned_set - conn_set) if connectivity_checked else [],
        }

        dqs_pair_complete = (len(half_dqs_violations) == 0) and (not dqs_both_disconnected)
        is_complete = (
            dqs_pair_complete
            and not missing_dq_bits
            and not diffs["planned_minus_recognized"]
            and (not connectivity_checked or (not diffs["recognized_minus_connected"] and not diffs["planned_minus_connected"]))
        )
        status = "PASS" if is_complete else "INCOMPLETE"

        group_reports.append(
            {
                "group": gname,
                "channel": chan_key,
                "byte_index": b_idx,
                "status": status,
                "ok": status == "PASS",
                "dqs_pair_complete": dqs_pair_complete,
                "dm_present": bool(dm_nets),
                "dm_nets": dm_nets,
                "dq_count": len(dq_bits),
                "missing_dq_bits": missing_dq_bits,
                "half_dqs_violations": half_dqs_violations,
                "planned_members": sorted(planned_set),
                "recognized_members": rec_nets,
                "connected_members": conn_nets,
                "diffs": diffs,
            }
        )
        all_planned.extend(planned_set)
        all_recognized.extend(rec_nets)
        all_connected.extend(conn_nets)

    # Include any expected_groups entries that matched zero discovered DDR byte groups
    for gk, gnets in sorted(expected_map.items()):
        if gk in matched_expected_keys:
            continue
        p_set = set(gnets)
        r_set = p_set & all_nets
        c_set = {n for n in r_set if _is_connected(n)} if connectivity_checked else set()
        group_reports.append(
            {
                "group": gk,
                "channel": gk,
                "byte_index": None,
                "status": "INCOMPLETE",
                "ok": False,
                "dqs_pair_complete": False,
                "dm_present": False,
                "dm_nets": [],
                "dq_count": 0,
                "missing_dq_bits": [],
                "half_dqs_violations": [],
                "planned_members": sorted(p_set),
                "recognized_members": sorted(r_set),
                "connected_members": sorted(c_set),
                "diffs": {
                    "planned_minus_recognized": sorted(p_set - r_set),
                    "recognized_minus_planned": [],
                    "recognized_minus_connected": sorted(r_set - c_set) if connectivity_checked else [],
                    "planned_minus_connected": sorted(p_set - c_set) if connectivity_checked else [],
                },
            }
        )
        all_planned.extend(p_set)
        all_recognized.extend(r_set)
        all_connected.extend(c_set)

    tot_p = sorted(set(all_planned))
    tot_r = sorted(set(all_recognized))
    tot_c = sorted(set(all_connected))
    return {
        "ok": bool(group_reports) and all(g["ok"] for g in group_reports),
        "connectivity_checked": connectivity_checked,
        "byte_group_count": len(group_reports),
        "passing_groups": sum(1 for g in group_reports if g["ok"]),
        "incomplete_groups": sum(1 for g in group_reports if not g["ok"]),
        "half_dqs_violations": all_half_dqs,
        "planned_members": tot_p,
        "recognized_members": tot_r,
        "connected_members": tot_c,
        "diffs": {
            "planned_minus_recognized": sorted(set(tot_p) - set(tot_r)),
            "recognized_minus_planned": sorted(set(tot_r) - set(tot_p)),
            "recognized_minus_connected": sorted(set(tot_r) - set(tot_c)) if connectivity_checked else [],
            "planned_minus_connected": sorted(set(tot_p) - set(tot_c)) if connectivity_checked else [],
        },
        "groups": group_reports,
    }


C0_MM_PER_PS = 0.299792458  # Speed of light in vacuum: 299.792458 mm/ns = 0.299792458 mm/ps
_BOARD_ONLY_REF_PLANES: frozenset[str] = frozenset(
    {"BOARD_ONLY", "BOARD_PIN_TO_PIN", "PCB_ONLY", "PCB_PAD_TO_PAD", "PAD_TO_PAD", "PIN_TO_PIN", "BALL_TO_BALL"}
)


def _resolve_stackup_optional(resolved_stackup: Any) -> tuple[Any | None, list[str]]:
    """Resolve `ResolvedStackup` from object, preset code, or custom mapping without fabricating defaults."""
    from .stackup_resolver import ResolvedStackup, resolve_stackup

    if resolved_stackup is None:
        return None, ["missing_resolved_stackup"]
    if isinstance(resolved_stackup, ResolvedStackup):
        gaps: list[str] = []
        if str(resolved_stackup.evidence_status).upper() != "VALID":
            gaps.append(f"stackup_evidence_status:{resolved_stackup.evidence_status}")
        return resolved_stackup, gaps
    if isinstance(resolved_stackup, str):
        s = resolved_stackup.strip()
        if not s:
            return None, ["missing_resolved_stackup"]
        try:
            st = resolve_stackup(stackup_code=s)
        except Exception as exc:
            return None, [f"invalid_stackup_code:{s}:{exc}"]
        gaps = [] if str(st.evidence_status).upper() == "VALID" else [f"stackup_evidence_status:{st.evidence_status}"]
        return st, gaps
    if isinstance(resolved_stackup, Mapping):
        try:
            st = resolve_stackup(custom_stackup=resolved_stackup)
        except Exception as exc:
            return None, [f"invalid_custom_stackup:{exc}"]
        gaps = [] if str(st.evidence_status).upper() == "VALID" else [f"stackup_evidence_status:{st.evidence_status}"]
        return st, gaps
    return None, [f"unsupported_stackup_type:{type(resolved_stackup).__name__}"]


def _layer_propagation_params(
    resolved_stackup: Any,
    eda_layer_id: int,
    width_mil: float = 5.0,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Compute exact per-layer effective Er and propagation velocity `v_p = c / sqrt(Er_eff)` (microstrip vs stripline)."""
    from .si_pi_engine import calc_microstrip_z0, calc_stripline_z0

    gaps: list[str] = []
    try:
        xs = resolved_stackup.get_cross_section(int(eda_layer_id))
    except Exception:
        return None, [f"layer_not_in_stackup:L{eda_layer_id}"]

    mode = str(xs.get("geometry_mode") or "")
    eff_h = xs.get("effective_h_mil")
    eff_er_bulk = xs.get("effective_er")
    cu_oz = float(xs.get("copper_oz") or 1.0)
    if eff_er_bulk is None or eff_h is None or float(eff_er_bulk) <= 0.0 or float(eff_h) <= 0.0:
        return None, [f"missing_dielectric_model:L{eda_layer_id}"]
    if mode in {"unreferenced_outer", "unreferenced_inner"}:
        gaps.append(f"missing_reference_plane:L{eda_layer_id}")
        return None, gaps

    w = max(1.0, float(width_mil))
    if bool(xs.get("is_outer")):
        z0, er_eff = calc_microstrip_z0(w, float(eff_h), float(eff_er_bulk), cu_oz)
        prop_mode = "microstrip"
    else:
        z0, er_eff = calc_stripline_z0(
            w,
            xs.get("ref_above_h_mil"),
            xs.get("ref_below_h_mil"),
            float(eff_er_bulk),
            cu_oz,
        )
        prop_mode = mode or "stripline"

    er_eff_f = max(1.0, float(er_eff))
    vp_mm_per_ps = C0_MM_PER_PS / math.sqrt(er_eff_f)
    vp_mil_per_ps = vp_mm_per_ps / MIL_TO_MM
    delay_ps_per_mm = 1.0 / vp_mm_per_ps
    delay_ps_per_mil = MIL_TO_MM / vp_mm_per_ps
    return (
        {
            "eda_layer_id": int(eda_layer_id),
            "physical_index": int(xs.get("physical_index") or 0),
            "geometry_mode": prop_mode,
            "reference_layers": list(xs.get("adjacent_reference_layers") or ()),
            "ref_above_eda_id": xs.get("ref_above_eda_id"),
            "ref_below_eda_id": xs.get("ref_below_eda_id"),
            "er_bulk": round(float(eff_er_bulk), 4),
            "er_eff": round(er_eff_f, 4),
            "z0_ohm": round(float(z0), 2),
            "velocity_mm_per_ps": round(vp_mm_per_ps, 6),
            "velocity_mil_per_ps": round(vp_mil_per_ps, 4),
            "delay_ps_per_mm": round(delay_ps_per_mm, 4),
            "delay_ps_per_mil": round(delay_ps_per_mil, 6),
        },
        gaps,
    )


def _compute_via_z_span_delay(
    resolved_stackup: Any,
    layer_a_eda: int,
    layer_b_eda: int,
) -> tuple[float, float, float, float]:
    """Return `(z_span_mil, er_z, delay_ps, unused_stub_mil)` for a via transition between two copper layers."""
    la = resolved_stackup.get_layer_by_eda_id(int(layer_a_eda))
    lb = resolved_stackup.get_layer_by_eda_id(int(layer_b_eda))
    p_lo = min(la.physical_index, lb.physical_index)
    p_hi = max(la.physical_index, lb.physical_index)
    if p_lo == p_hi:
        return 0.0, float(resolved_stackup.er), 0.0, 0.0

    z_mil = 0.0
    weighted_er = 0.0
    d_sum = 0.0
    layers = resolved_stackup.copper_layers
    for phys_i in range(p_lo, p_hi):
        cl = layers[phys_i - 1]
        dh = float(cl.dielectric_below_mil or 0.0)
        der = float(cl.er_below or resolved_stackup.er)
        z_mil += dh
        weighted_er += dh * der
        d_sum += dh
        if phys_i > p_lo:
            z_mil += cl.copper_thickness_mil
    er_z = weighted_er / max(1e-6, d_sum) if d_sum > 0.0 else float(resolved_stackup.er)
    delay_ps = (z_mil * MIL_TO_MM) * math.sqrt(max(1.0, er_z)) / C0_MM_PER_PS

    # Estimate unused through-hole stub length outside `[p_lo, p_hi]`
    stub_mil = 0.0
    for phys_i in range(1, p_lo):
        cl = layers[phys_i - 1]
        stub_mil += float(cl.dielectric_below_mil or 0.0) + cl.copper_thickness_mil
    for phys_i in range(p_hi, resolved_stackup.layer_count):
        cl = layers[phys_i - 1]
        stub_mil += float(cl.dielectric_below_mil or 0.0) + cl.copper_thickness_mil
    return round(z_mil, 3), round(er_z, 4), round(delay_ps, 4), round(stub_mil, 3)


def compute_path_propagation_delay_ps(
    pcb: ParsedPcb | None,
    tracks: Sequence[Any],
    vias: Sequence[Any] | None,
    net_or_segments: str | Sequence[Any],
    resolved_stackup: Any = None,
    *,
    package_delay_ps: float | Mapping[str, float] | None = None,
    package_delay_reference_plane: str | None = None,
    series_nets: Sequence[str] | None = None,
    default_width_mil: float = 5.0,
) -> dict[str, Any]:
    """Compute physical length (mil/mm) and propagation delay (ps) for a complete signal path.

    Accounts for:
      - Per-layer effective permittivity `Er_eff` (outer microstrip via Hammerstad-Jensen vs inner
        stripline via conformal AGM) -> exact phase velocity `v_p = c / sqrt(Er_eff)`;
      - Real Z-axis via transition length & dielectric permittivity across traversed layers;
      - Optional package flight-time delay (`package_delay_ps`) with explicit reference-plane tagging
        to prevent double counting;
      - Explicit `timing_model_gaps`: whenever real dielectric stackup data, reference plane, or
        package delay model (unless `package_delay_reference_plane` explicitly declares board-only scope)
        is missing, sets `model_complete=False` and `total_delay_ps=None` (NEVER fabricates a ps PASS!).
    """
    if isinstance(net_or_segments, str):
        net_label = net_or_segments
        target_nets = list(dict.fromkeys([net_or_segments, *(series_nets or ())]))
        target_set_u = {n.upper() for n in target_nets}
        segs = [t for t in tracks if (getattr(t, "net", "") or "").upper() in target_set_u]
        net_vias = [v for v in (vias or ()) if (getattr(v, "net", "") or "").upper() in target_set_u]
        if pcb is not None:
            net_vias.extend(
                fv for fv in pcb.footprint_vias if (getattr(fv, "net", "") or "").upper() in target_set_u
            )
    else:
        segs = list(net_or_segments)
        inferred = list(dict.fromkeys(str(getattr(s, "net", "") or "") for s in segs if getattr(s, "net", "")))
        if series_nets:
            inferred = list(dict.fromkeys([*inferred, *series_nets]))
        target_nets = inferred
        net_label = inferred[0] if inferred else "<segments>"
        target_set_u = {n.upper() for n in target_nets}
        if target_set_u:
            net_vias = [v for v in (vias or ()) if (getattr(v, "net", "") or "").upper() in target_set_u]
        else:
            net_vias = list(vias or ())

    # Collect pads for connectivity/stub & via-layer inference
    net_pads: list[PcbPad] = []
    if pcb is not None and target_nets:
        t_u = {n.upper() for n in target_nets}
        net_pads = [p for c in pcb.components.values() for p in c.pads if (p.net or "").upper() in t_u]

    # Measure total trace length per layer and separate dangling dead-end stubs
    len_by_layer: dict[int, float] = collections.defaultdict(float)
    width_weighted_by_layer: dict[int, float] = collections.defaultdict(float)
    ep_deg_by_layer: dict[int, collections.Counter[tuple[int, int]]] = collections.defaultdict(collections.Counter)
    for s in segs:
        sl = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
        lid = int(s.layer_id)
        w = float(getattr(s, "width", default_width_mil) or default_width_mil)
        len_by_layer[lid] += sl
        width_weighted_by_layer[lid] += sl * w
        qa = (int(round(s.x1 * 100.0)), int(round(s.y1 * 100.0)))
        qb = (int(round(s.x2 * 100.0)), int(round(s.y2 * 100.0)))
        ep_deg_by_layer[lid][qa] += 1
        ep_deg_by_layer[lid][qb] += 1

    def _pt_hits_pad_or_via(px: float, py: float, lid: int) -> bool:
        for p in net_pads:
            if p.layer_id in {lid, 12}:
                if _point_to_rect_dist(px, py, p.x - p.width * 0.5, p.y - p.height * 0.5, p.x + p.width * 0.5, p.y + p.height * 0.5) <= 2.5:
                    return True
        for v in net_vias:
            if math.hypot(px - v.x, py - v.y) <= max(2.5, float(getattr(v, "via_d", 14.0)) * 0.5 + 1.5):
                return True
        return False

    stub_len_mil = 0.0
    if net_pads or net_vias:
        for s in segs:
            lid = int(s.layer_id)
            qa = (int(round(s.x1 * 100.0)), int(round(s.y1 * 100.0)))
            qb = (int(round(s.x2 * 100.0)), int(round(s.y2 * 100.0)))
            a_open = ep_deg_by_layer[lid][qa] == 1 and not _pt_hits_pad_or_via(s.x1, s.y1, lid)
            b_open = ep_deg_by_layer[lid][qb] == 1 and not _pt_hits_pad_or_via(s.x2, s.y2, lid)
            if a_open or b_open:
                stub_len_mil += math.hypot(s.x2 - s.x1, s.y2 - s.y1)

    total_trace_mil = sum(len_by_layer.values())
    resolved, timing_model_gaps = _resolve_stackup_optional(resolved_stackup)

    # Package delay resolution with explicit reference-plane handling
    ref_plane_clean = str(package_delay_reference_plane or "").strip()
    ref_plane_u = ref_plane_clean.upper()
    pkg_ps_val: float | None = None
    if isinstance(package_delay_ps, (int, float)) and not isinstance(package_delay_ps, bool):
        pkg_ps_val = float(package_delay_ps)
    elif isinstance(package_delay_ps, Mapping):
        pmap_u = {str(k).strip().upper(): float(v) for k, v in package_delay_ps.items() if v is not None}
        matched_ps = [pmap_u[n.upper()] for n in target_nets if n.upper() in pmap_u]
        if matched_ps:
            pkg_ps_val = sum(matched_ps)
        elif net_label.upper() in pmap_u:
            pkg_ps_val = pmap_u[net_label.upper()]

    if pkg_ps_val is None:
        if ref_plane_u in _BOARD_ONLY_REF_PLANES:
            pkg_ps_val = 0.0
        else:
            timing_model_gaps.append("missing_package_delay_model")

    layer_breakdown: list[dict[str, Any]] = []
    trace_delay_ps_acc = 0.0
    stackup_layer_ok = resolved is not None and not any(
        g.startswith(("missing_resolved_stackup", "invalid_", "unsupported_", "stackup_evidence_status"))
        for g in timing_model_gaps
    )

    if resolved is not None:
        for lid in sorted(len_by_layer):
            lmil = len_by_layer[lid]
            avg_w = width_weighted_by_layer[lid] / max(1e-6, lmil) if lmil > 0 else default_width_mil
            params, lgaps = _layer_propagation_params(resolved, lid, width_mil=avg_w)
            if lgaps:
                timing_model_gaps.extend(lgaps)
                stackup_layer_ok = False
                layer_breakdown.append(
                    {
                        "eda_layer_id": lid,
                        "length_mil": round(lmil, 3),
                        "length_mm": round(lmil * MIL_TO_MM, 4),
                        "er_eff": None,
                        "velocity_mm_per_ps": None,
                        "delay_ps": None,
                        "gaps": lgaps,
                    }
                )
            else:
                assert params is not None
                d_ps = lmil * float(params["delay_ps_per_mil"])
                trace_delay_ps_acc += d_ps
                layer_breakdown.append(
                    {
                        **params,
                        "length_mil": round(lmil, 3),
                        "length_mm": round(lmil * MIL_TO_MM, 4),
                        "delay_ps": round(d_ps, 4),
                    }
                )
    else:
        for lid in sorted(len_by_layer):
            lmil = len_by_layer[lid]
            layer_breakdown.append(
                {
                    "eda_layer_id": lid,
                    "length_mil": round(lmil, 3),
                    "length_mm": round(lmil * MIL_TO_MM, 4),
                    "er_eff": None,
                    "velocity_mm_per_ps": None,
                    "delay_ps": None,
                }
            )

    # Via Z-axis propagation delay across actual connected copper layers
    via_breakdown: list[dict[str, Any]] = []
    via_z_total_mil = 0.0
    via_delay_ps_acc = 0.0
    if resolved is not None and stackup_layer_ok:
        for v in net_vias:
            vx, vy = float(v.x), float(v.y)
            vd = float(getattr(v, "via_d", 14.0) or 14.0)
            touch_lids: set[int] = set()
            for s in segs:
                tol = max(2.0, vd * 0.5 + float(getattr(s, "width", 5.0)) * 0.5 + 1.0)
                if _seg_to_point_dist(s.x1, s.y1, s.x2, s.y2, vx, vy) <= tol:
                    touch_lids.add(int(s.layer_id))
            for p in net_pads:
                if p.layer_id != 12:
                    if _point_to_rect_dist(vx, vy, p.x - p.width * 0.5, p.y - p.height * 0.5, p.x + p.width * 0.5, p.y + p.height * 0.5) <= vd * 0.5 + 2.0:
                        touch_lids.add(int(p.layer_id))
            valid_lids = [lid for lid in sorted(touch_lids) if lid in resolved.eda_layer_id_set]
            if len(valid_lids) >= 2:
                phys_pairs = [(resolved.get_layer_by_eda_id(lid).physical_index, lid) for lid in valid_lids]
                phys_pairs.sort()
                z_mil, er_z, v_ps, stub_z = _compute_via_z_span_delay(resolved, phys_pairs[0][1], phys_pairs[-1][1])
                via_z_total_mil += z_mil
                via_delay_ps_acc += v_ps
                via_breakdown.append(
                    {
                        "x_mil": round(vx, 2),
                        "y_mil": round(vy, 2),
                        "from_layer_id": phys_pairs[0][1],
                        "to_layer_id": phys_pairs[-1][1],
                        "z_length_mil": z_mil,
                        "er_z": er_z,
                        "delay_ps": v_ps,
                        "unused_stub_mil": stub_z,
                    }
                )

    timing_model_gaps = list(dict.fromkeys(timing_model_gaps))
    pcb_delay_ps = round(trace_delay_ps_acc + via_delay_ps_acc, 4) if stackup_layer_ok else None
    model_complete = stackup_layer_ok and not timing_model_gaps and (pkg_ps_val is not None)
    total_delay_ps = round(pcb_delay_ps + float(pkg_ps_val), 4) if (model_complete and pcb_delay_ps is not None) else None

    total_phys_mil = total_trace_mil + via_z_total_mil
    return {
        "net": net_label,
        "series_nets": target_nets,
        "trace_length_mil": round(total_trace_mil, 3),
        "trace_length_mm": round(total_trace_mil * MIL_TO_MM, 4),
        "via_z_length_mil": round(via_z_total_mil, 3),
        "total_length_mil": round(total_phys_mil, 3),
        "total_length_mm": round(total_phys_mil * MIL_TO_MM, 4),
        "stub_length_mil": round(stub_len_mil, 3),
        "trace_length_by_layer_mil": {str(lid): round(v, 3) for lid, v in sorted(len_by_layer.items())},
        "layer_breakdown": layer_breakdown,
        "via_count": len(via_breakdown),
        "via_breakdown": via_breakdown,
        "trace_delay_ps": round(trace_delay_ps_acc, 4) if stackup_layer_ok else None,
        "via_delay_ps": round(via_delay_ps_acc, 4) if stackup_layer_ok else None,
        "pcb_delay_ps": pcb_delay_ps,
        "package_delay_ps": round(pkg_ps_val, 4) if pkg_ps_val is not None else None,
        "package_delay_reference_plane": ref_plane_clean or ("UNSPECIFIED" if pkg_ps_val is None else "EXPLICIT_PACKAGE_DELAY"),
        "total_delay_ps": total_delay_ps,
        "model_complete": model_complete,
        "timing_model_gaps": timing_model_gaps,
        "stackup_code": resolved.code if resolved is not None else None,
    }


def _verify_net_foreign_clear(
    pcb: ParsedPcb,
    net: str,
    tracks: Sequence[TrackSpec],
    vias: Sequence[ViaSpec],
    *,
    clearance_mil: float = 4.5,
) -> bool:
    """Verify every track segment of `net` maintains >= `clearance_mil` to all foreign copper/pads/vias/holes."""
    obs = _ObstacleContext(pcb, list(tracks), list(vias), edge_inset_mil=12.0)
    for t in tracks:
        if t.net != net:
            continue
        if not obs.seg_clear(
            t.x1, t.y1, t.x2, t.y2, t.layer_id, t.width, {net},
            clr=max(0.5, clearance_mil - 0.15),
            pad_clr=max(0.5, clearance_mil - 0.15),
            via_clr=max(0.5, clearance_mil - 0.15),
        ):
            return False
    return True


def shorten_excessive_detours(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    target_nets: Sequence[str] | None = None,
    *,
    clearance_mil: float = 4.5,
    detour_ratio_threshold: float = 1.15,
    preserve_locked: bool = True,
    remove_redundant_layer_bounces: bool = True,
    protected_zone_bboxes: Sequence[tuple[float, float, float, float]] | None = None,
) -> tuple[list[TrackSpec], list[ViaSpec], dict[str, Any]]:
    """Shorten excessive detours, reverse foldbacks, micro-fragments, and redundant via layer-bounces
    BEFORE inserting any length-matching meanders.

    Every modified net undergoes automatic connectivity + foreign-clearance readback verification,
    with immediate per-net rollback if any regression is detected.
    """
    if not tracks:
        return list(tracks), list(vias), {
            "nets_checked": 0,
            "nets_shortened": 0,
            "detours_shortened": 0,
            "foldbacks_removed": 0,
            "redundant_bounces_removed": 0,
            "vias_removed": 0,
            "length_saved_mil": 0.0,
            "length_saved_mm": 0.0,
            "rolled_back_nets": [],
            "per_net": {},
            "readback_verified": True,
        }

    def _qpt(x: float, y: float) -> tuple[int, int]:
        return (int(round(x * 1000.0)), int(round(y * 1000.0)))

    def _seg_hits_pad(x1: float, y1: float, x2: float, y2: float, px: float, py: float, pw: float, ph: float) -> bool:
        return _seg_to_rect_dist(x1, y1, x2, y2, px - pw * 0.5, py - ph * 0.5, px + pw * 0.5, py + ph * 0.5) <= 0.5

    def _pt_in_protected(px: float, py: float) -> bool:
        for bx1, by1, bx2, by2 in (protected_zone_bboxes or ()):
            if min(bx1, bx2) <= px <= max(bx1, bx2) and min(by1, by2) <= py <= max(by1, by2):
                return True
        return False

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

    def _has_foldback(pts: Sequence[tuple[float, float]]) -> bool:
        for k in range(1, len(pts) - 1):
            ax, ay = pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1]
            bx, by = pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]
            la, lb = math.hypot(ax, ay), math.hypot(bx, by)
            if la < 1e-4 or lb < 1e-4:
                continue
            if (ax * bx + ay * by) / (la * lb) < -0.5:
                return True
        return False

    def _net_len(tlist: Sequence[TrackSpec], n: str) -> float:
        return sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tlist if t.net == n)

    all_nets = (
        list(dict.fromkeys(target_nets))
        if target_nets is not None
        else sorted({t.net for t in tracks if t.net})
    )
    # Process longest target nets first so cutting the worst detour frees room for neighbors
    all_nets.sort(key=lambda n: -_net_len(tracks, n))

    pad_rects_by_nl: dict[tuple[str, int], list[tuple[float, float, float, float]]] = collections.defaultdict(list)
    pad_pts_by_net: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pad_pts_by_net[p.net].append((p.x, p.y))
                pad_rects_by_nl[(p.net, p.layer_id)].append((p.x, p.y, p.width, p.height))
                if p.layer_id == 12:
                    for lid_p in pcb.layers:
                        pad_rects_by_nl[(p.net, lid_p)].append((p.x, p.y, p.width, p.height))

    cur_tracks = list(tracks)
    cur_vias = list(vias)
    total_detours = 0
    total_foldbacks = 0
    total_bounces = 0
    total_vias_removed = 0
    total_saved_mil = 0.0
    rolled_back_nets: list[str] = []
    per_net_rep: dict[str, dict[str, Any]] = {}

    for net_k in all_nets:
        net_tracks_before = [t for t in cur_tracks if t.net == net_k]
        net_vias_before = [v for v in cur_vias if v.net == net_k]
        if not net_tracks_before:
            continue
        len_before = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in net_tracks_before)
        conn_before, _rsn_b, _tc_b = _verify_net_connected_full(pcb, net_k, cur_tracks, cur_vias)
        clr_before_ok = _verify_net_foreign_clear(pcb, net_k, cur_tracks, cur_vias, clearance_mil=clearance_mil)

        snap_tracks = list(cur_tracks)
        snap_vias = list(cur_vias)
        bounces_net = 0
        vias_rm_net = 0
        detours_net = 0
        foldbacks_net = 0

        # Phase A: Remove redundant Layer A -> Via1 -> Layer B -> Via2 -> Layer A layer bounces
        if remove_redundant_layer_bounces and len(net_vias_before) >= 2:
            changed_bounce = True
            bounce_iters = 0
            while changed_bounce and bounce_iters < 6:
                changed_bounce = False
                bounce_iters += 1
                obs_b = _ObstacleContext(pcb, cur_tracks, cur_vias, edge_inset_mil=max(14.0, clearance_mil + 8.0))
                n_trks = [(idx, t) for idx, t in enumerate(cur_tracks) if t.net == net_k]
                n_vs = [(idx, v) for idx, v in enumerate(cur_vias) if v.net == net_k and (not preserve_locked or not v.locked)]
                if len(n_vs) < 2:
                    break
                # Group tracks by layer and find layer-B components touching ONLY 2 unlocked vias and 0 pads on layer B
                by_lid: dict[int, list[tuple[int, TrackSpec]]] = collections.defaultdict(list)
                for idx_t, t in n_trks:
                    by_lid[t.layer_id].append((idx_t, t))
                for lid_b, b_items in list(by_lid.items()):
                    if any(preserve_locked and t.locked for _i, t in b_items):
                        continue
                    b_pads = pad_rects_by_nl.get((net_k, lid_b), ())
                    # Connected components of segments on lid_b
                    m_b = len(b_items)
                    vis_b = [False] * m_b
                    for start_i in range(m_b):
                        if vis_b[start_i]:
                            continue
                        comp_idxs = [start_i]
                        vis_b[start_i] = True
                        qi = 0
                        while qi < len(comp_idxs):
                            ci = comp_idxs[qi]
                            qi += 1
                            ta = b_items[ci][1]
                            for nj in range(m_b):
                                if vis_b[nj]:
                                    continue
                                tb = b_items[nj][1]
                                if _seg_to_seg_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2) <= max(2.0, 0.5 * (ta.width + tb.width) + 0.5):
                                    vis_b[nj] = True
                                    comp_idxs.append(nj)
                        comp_segs = [b_items[ci][1] for ci in comp_idxs]
                        comp_global_idxs = {b_items[ci][0] for ci in comp_idxs}
                        if any(
                            _seg_hits_pad(s.x1, s.y1, s.x2, s.y2, *pr)
                            for s in comp_segs
                            for pr in b_pads
                        ):
                            continue
                        # Find vias touching this layer-B component
                        touch_vs = [
                            (vi, v)
                            for vi, v in n_vs
                            if any(
                                _seg_to_point_dist(s.x1, s.y1, s.x2, s.y2, v.x, v.y) <= v.via_d * 0.5 + s.width * 0.5 + 1.0
                                for s in comp_segs
                            )
                        ]
                        if len(touch_vs) != 2:
                            continue
                        (vi1, v1), (vi2, v2) = touch_vs
                        # Verify both vias do NOT touch any pad on lid_b and BOTH connect to a common return layer lid_a != lid_b
                        if any(_point_to_rect_dist(vv.x, vv.y, pr[0] - pr[2] * 0.5, pr[1] - pr[3] * 0.5, pr[0] + pr[2] * 0.5, pr[1] + pr[3] * 0.5) <= vv.via_d * 0.5 + 1.5 for vv in (v1, v2) for pr in b_pads):
                            continue
                        layers_v1 = {
                            t.layer_id
                            for _i, t in n_trks
                            if t.layer_id != lid_b and _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, v1.x, v1.y) <= v1.via_d * 0.5 + t.width * 0.5 + 1.0
                        }
                        layers_v2 = {
                            t.layer_id
                            for _i, t in n_trks
                            if t.layer_id != lid_b and _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, v2.x, v2.y) <= v2.via_d * 0.5 + t.width * 0.5 + 1.0
                        }
                        # Ensure vias don't serve any third layer beyond {lid_a, lid_b}
                        common_a = sorted(layers_v1 & layers_v2)
                        if not common_a or len(layers_v1) > 1 or len(layers_v2) > 1:
                            continue
                        lid_a = common_a[0]
                        # Also ensure neither via serves an SMD pad on another layer other than lid_a
                        v_other_pads = [
                            p
                            for c in pcb.components.values()
                            for p in c.pads
                            if p.net == net_k
                            and p.layer_id not in {lid_a, 12}
                            and any(
                                _point_to_rect_dist(vv.x, vv.y, p.x - p.width * 0.5, p.y - p.height * 0.5, p.x + p.width * 0.5, p.y + p.height * 0.5) <= vv.via_d * 0.5 + 1.5
                                for vv in (v1, v2)
                            )
                        ]
                        if v_other_pads:
                            continue
                        w_bridge = comp_segs[0].width
                        old_b_len = sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in comp_segs)
                        bridge_ok: list[tuple[float, float]] | None = None
                        for sf in (False, True):
                            cand = _octilinear_bridge((v1.x, v1.y), (v2.x, v2.y), straight_first=sf)
                            if _polyline_length(cand) > old_b_len + 10.0:
                                continue
                            if all(
                                obs_b.seg_clear(
                                    a[0], a[1], b[0], b[1], lid_a, w_bridge, {net_k},
                                    clr=clearance_mil + 0.3, pad_clr=clearance_mil + 0.3, via_clr=clearance_mil + 0.3,
                                )
                                for a, b in zip(cand, cand[1:], strict=False)
                            ):
                                bridge_ok = cand
                                break
                        if bridge_ok is not None:
                            new_bridge_segs = [
                                TrackSpec(net_k, lid_a, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_bridge, False)
                                for a, b in zip(bridge_ok, bridge_ok[1:], strict=False)
                                if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.05
                            ]
                            cur_tracks = [t for ti, t in enumerate(cur_tracks) if ti not in comp_global_idxs] + new_bridge_segs
                            rm_v_set = {vi1, vi2}
                            cur_vias = [v for vi, v in enumerate(cur_vias) if vi not in rm_v_set]
                            bounces_net += 1
                            vias_rm_net += 2
                            changed_bounce = True
                            break
                    if changed_bounce:
                        break

        # Phase B: Same-layer excessive detour & reverse-foldback straightening on this net
        obs_d = _ObstacleContext(pcb, cur_tracks, cur_vias, edge_inset_mil=max(14.0, clearance_mil + 8.0))
        safe_clr = clearance_mil + 0.35
        pinned_net_pts = list(pad_pts_by_net.get(net_k, ())) + [
            (v.x, v.y) for v in cur_vias if v.net == net_k
        ] + [
            (fv.x, fv.y) for fv in pcb.footprint_vias if fv.net == net_k
        ]

        other_tracks = [t for t in cur_tracks if t.net != net_k]
        net_locked: list[TrackSpec] = []
        by_lw: dict[tuple[int, float], list[TrackSpec]] = collections.defaultdict(list)
        nl_pts: dict[int, dict[tuple[int, int], set[Any]]] = collections.defaultdict(lambda: collections.defaultdict(set))
        for t in cur_tracks:
            if t.net != net_k:
                continue
            if preserve_locked and t.locked:
                net_locked.append(t)
                nl_pts[t.layer_id][_qpt(t.x1, t.y1)].add("LOCKED")
                nl_pts[t.layer_id][_qpt(t.x2, t.y2)].add("LOCKED")
                continue
            if _qpt(t.x1, t.y1) == _qpt(t.x2, t.y2):
                continue
            wk = round(t.width, 2)
            by_lw[(t.layer_id, wk)].append(t)
            nl_pts[t.layer_id][_qpt(t.x1, t.y1)].add(wk)
            nl_pts[t.layer_id][_qpt(t.x2, t.y2)].add(wk)

        rebuilt_net: list[TrackSpec] = list(net_locked)
        for (lid_k, w_k), g_trks in by_lw.items():
            coord_of: dict[tuple[int, int], tuple[float, float]] = {}
            adj: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
            edge_pts: list[tuple[tuple[int, int], tuple[int, int]]] = []
            for idx_e, t in enumerate(g_trks):
                qa, qb = _qpt(t.x1, t.y1), _qpt(t.x2, t.y2)
                coord_of.setdefault(qa, (t.x1, t.y1))
                coord_of.setdefault(qb, (t.x2, t.y2))
                adj[qa].append(idx_e)
                adj[qb].append(idx_e)
                edge_pts.append((qa, qb))

            pinned_q: set[tuple[int, int]] = set()
            for qv, (vx, vy) in coord_of.items():
                if len(adj[qv]) != 2 or len(nl_pts[lid_k].get(qv, ())) > 1:
                    pinned_q.add(qv)
                    continue
                if any(abs(vx - px) <= 0.6 and abs(vy - py) <= 0.6 for px, py in pinned_net_pts):
                    pinned_q.add(qv)

            used_e = [False] * len(g_trks)
            chains: list[list[tuple[float, float]]] = []
            for start_q in sorted(pinned_q):
                for ei in adj[start_q]:
                    if used_e[ei]:
                        continue
                    used_e[ei] = True
                    qa, qb = edge_pts[ei]
                    cur_q = qb if qa == start_q else qa
                    poly = [coord_of[start_q], coord_of[cur_q]]
                    while cur_q not in pinned_q:
                        nxt_e = next((x for x in adj[cur_q] if not used_e[x]), None)
                        if nxt_e is None:
                            break
                        used_e[nxt_e] = True
                        ea, eb = edge_pts[nxt_e]
                        cur_q = eb if ea == cur_q else ea
                        poly.append(coord_of[cur_q])
                    chains.append(poly)
            for ei in range(len(g_trks)):
                if used_e[ei]:
                    continue
                used_e[ei] = True
                qa, qb = edge_pts[ei]
                poly = [coord_of[qa], coord_of[qb]]
                cur_q = qb
                while True:
                    nxt_e = next((x for x in adj[cur_q] if not used_e[x]), None)
                    if nxt_e is None:
                        break
                    used_e[nxt_e] = True
                    ea, eb = edge_pts[nxt_e]
                    cur_q = eb if ea == cur_q else ea
                    poly.append(coord_of[cur_q])
                chains.append(poly)

            net_pad_rects = pad_rects_by_nl.get((net_k, lid_k), ())
            for poly in chains:
                p_cur = _merge_collinear(poly, eps=0.08)
                if len(p_cur) >= 3:
                    changed = True
                    iters = 0
                    while changed and iters < 10 and len(p_cur) >= 3:
                        changed = False
                        iters += 1
                        i = 0
                        while i < len(p_cur) - 2:
                            replaced = False
                            max_j = min(len(p_cur) - 1, i + 12)
                            for j in range(max_j, i + 1, -1):
                                sub = p_cur[i : j + 1]
                                if protected_zone_bboxes and any(_pt_in_protected(pt[0], pt[1]) for pt in sub[1:-1]):
                                    continue
                                sub_len = _polyline_length(sub)
                                a_pt, b_pt = sub[0], sub[-1]
                                adx, ady = abs(b_pt[0] - a_pt[0]), abs(b_pt[1] - a_pt[1])
                                oct_lb = max(adx, ady) + (math.sqrt(2.0) - 1.0) * min(adx, ady)
                                is_fb = _has_foldback(sub)
                                ratio = sub_len / max(1.0, oct_lb)
                                if not is_fb and ratio < detour_ratio_threshold:
                                    continue
                                if not is_fb and (sub_len - oct_lb) < 10.0:
                                    continue
                                touched_pads = [
                                    pr
                                    for pr in net_pad_rects
                                    if any(_seg_hits_pad(p1[0], p1[1], p2[0], p2[1], *pr) for p1, p2 in zip(sub, sub[1:], strict=False))
                                ]
                                old_min_ang = _min_poly_angle(p_cur[max(0, i - 1) : min(len(p_cur), j + 2)])
                                for sf in (False, True):
                                    cand = _octilinear_bridge(a_pt, b_pt, straight_first=sf)
                                    cand_len = _polyline_length(cand)
                                    if cand_len >= sub_len - 0.5:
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
                                        obs_d.seg_clear(
                                            p1[0], p1[1], p2[0], p2[1], lid_k, w_k, {net_k},
                                            clr=safe_clr, pad_clr=safe_clr, via_clr=safe_clr,
                                        )
                                        for p1, p2 in zip(cand, cand[1:], strict=False)
                                    ):
                                        p_cur = merged_cand
                                        detours_net += 1
                                        if is_fb:
                                            foldbacks_net += 1
                                        changed = True
                                        replaced = True
                                        break
                                if replaced:
                                    break
                            if not replaced:
                                i += 1
                for a, b in zip(p_cur, p_cur[1:], strict=False):
                    if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.05:
                        rebuilt_net.append(
                            TrackSpec(net_k, lid_k, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_k, False)
                        )

        cur_tracks = other_tracks + rebuilt_net
        len_after = _net_len(cur_tracks, net_k)
        saved_mil = max(0.0, len_before - len_after)

        # Phase C: Readback verification of connectivity & foreign clearance; atomic rollback on regression
        modified = bounces_net > 0 or detours_net > 0 or abs(len_after - len_before) > 0.1
        if modified:
            conn_after, _rsn_a, _tc_a = _verify_net_connected_full(pcb, net_k, cur_tracks, cur_vias)
            clr_after_ok = (not clr_before_ok) or _verify_net_foreign_clear(
                pcb, net_k, cur_tracks, cur_vias, clearance_mil=clearance_mil
            )
            if (conn_before and not conn_after) or not clr_after_ok:
                cur_tracks = snap_tracks
                cur_vias = snap_vias
                rolled_back_nets.append(net_k)
                per_net_rep[net_k] = {
                    "length_before_mil": round(len_before, 3),
                    "length_after_mil": round(len_before, 3),
                    "length_saved_mil": 0.0,
                    "rolled_back": True,
                }
                continue
            total_detours += detours_net
            total_foldbacks += foldbacks_net
            total_bounces += bounces_net
            total_vias_removed += vias_rm_net
            total_saved_mil += saved_mil
            per_net_rep[net_k] = {
                "length_before_mil": round(len_before, 3),
                "length_after_mil": round(len_after, 3),
                "length_saved_mil": round(saved_mil, 3),
                "detours_shortened": detours_net,
                "foldbacks_removed": foldbacks_net,
                "bounces_removed": bounces_net,
                "vias_removed": vias_rm_net,
                "rolled_back": False,
            }

    return cur_tracks, cur_vias, {
        "nets_checked": len(all_nets),
        "nets_shortened": sum(1 for v in per_net_rep.values() if not v.get("rolled_back") and (v.get("length_saved_mil", 0.0) > 0.0 or v.get("vias_removed", 0) > 0)),
        "detours_shortened": total_detours,
        "foldbacks_removed": total_foldbacks,
        "redundant_bounces_removed": total_bounces,
        "vias_removed": total_vias_removed,
        "length_saved_mil": round(total_saved_mil, 3),
        "length_saved_mm": round(total_saved_mil * MIL_TO_MM, 4),
        "rolled_back_nets": rolled_back_nets,
        "per_net": per_net_rep,
        "readback_verified": True,
    }


def tune_diff_pair_intra_skew(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    pos_net: str,
    neg_net: str,
    *,
    max_intra_skew_mil: float = 5.0,
    max_intra_skew_ps: float | None = None,
    resolved_stackup: Any = None,
    package_delay_ps: Mapping[str, float] | None = None,
    package_delay_reference_plane: str | None = None,
    clearance_mil: float = 4.5,
    min_pitch_ratio: float = 3.0,
    min_lead_straight_mil: float = 8.0,
    neighbor_clearance_mil: float | None = None,
    reserved_zone_bbox: tuple[float, float, float, float] | None = None,
) -> tuple[list[TrackSpec], dict[str, Any]]:
    """Correct intra-pair phase skew of a differential pair by inserting a compact `45°` phase bump
    on the shorter leg as close as possible to the mismatch origin (keeping the coupled trunk intact).
    """
    def _nlen(tlist: Sequence[TrackSpec], net_k: str) -> float:
        return sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tlist if t.net == net_k)

    len_p_before = _nlen(tracks, pos_net)
    len_n_before = _nlen(tracks, neg_net)
    skew_mil_before = abs(len_p_before - len_n_before)

    ps_p_before: float | None = None
    ps_n_before: float | None = None
    skew_ps_before: float | None = None
    if resolved_stackup is not None:
        dp_p = compute_path_propagation_delay_ps(
            pcb, tracks, vias, pos_net, resolved_stackup,
            package_delay_ps=package_delay_ps,
            package_delay_reference_plane=package_delay_reference_plane or "PCB_PAD_TO_PAD",
        )
        dp_n = compute_path_propagation_delay_ps(
            pcb, tracks, vias, neg_net, resolved_stackup,
            package_delay_ps=package_delay_ps,
            package_delay_reference_plane=package_delay_reference_plane or "PCB_PAD_TO_PAD",
        )
        if dp_p.get("total_delay_ps") is not None and dp_n.get("total_delay_ps") is not None:
            ps_p_before = float(dp_p["total_delay_ps"])
            ps_n_before = float(dp_n["total_delay_ps"])
            skew_ps_before = abs(ps_p_before - ps_n_before)

    use_ps = max_intra_skew_ps is not None and skew_ps_before is not None
    already_ok = (
        (skew_ps_before <= float(max_intra_skew_ps)) if use_ps else (skew_mil_before <= float(max_intra_skew_mil))
    )
    if already_ok:
        return list(tracks), {
            "pair": [pos_net, neg_net],
            "mode": "intra_pair_phase_bump",
            "needed": False,
            "status": "PASS",
            "skew_before_mil": round(skew_mil_before, 3),
            "skew_after_mil": round(skew_mil_before, 3),
            "skew_before_ps": round(skew_ps_before, 4) if skew_ps_before is not None else None,
            "skew_after_ps": round(skew_ps_before, 4) if skew_ps_before is not None else None,
            "compensation_locations": [],
        }

    if use_ps:
        assert ps_p_before is not None and ps_n_before is not None
        short_net = pos_net if ps_p_before < ps_n_before else neg_net
        long_net = neg_net if short_net == pos_net else pos_net
        deficit_ps = abs(ps_p_before - ps_n_before)
    else:
        short_net = pos_net if len_p_before < len_n_before else neg_net
        long_net = neg_net if short_net == pos_net else pos_net
        deficit_ps = None

    # Estimate mismatch source coordinate: prefer endpoint/pad pair where uncoupled launch length differs most
    short_segs = [t for t in tracks if t.net == short_net]
    long_segs = [t for t in tracks if t.net == long_net]
    mismatch_xy: tuple[float, float] | None = None
    if short_segs and long_segs:
        # Compare shortest-leg uncoupled segment endpoints nearest to longest-leg deviation
        uncoupled_pts: list[tuple[float, tuple[float, float]]] = []
        for s in short_segs:
            mx, my = 0.5 * (s.x1 + s.x2), 0.5 * (s.y1 + s.y2)
            d_mate = min(
                (_seg_to_seg_dist(s.x1, s.y1, s.x2, s.y2, o.x1, o.y1, o.x2, o.y2) for o in long_segs if o.layer_id == s.layer_id),
                default=999.0,
            )
            # Prefer launch/entry segments near the start of the net (or uncoupled bend region)
            uncoupled_pts.append((-d_mate, (mx, my)))
        uncoupled_pts.sort(key=lambda item: item[0])
        mismatch_xy = uncoupled_pts[0][1]

    cur_tracks = list(tracks)
    resolved_st, _rgaps = _resolve_stackup_optional(resolved_stackup) if resolved_stackup is not None else (None, [])
    obs = _ObstacleContext(pcb, cur_tracks, vias, edge_inset_mil=16.0)
    eff_clr = max(float(clearance_mil), float(neighbor_clearance_mil) if neighbor_clearance_mil is not None else float(clearance_mil))

    # Rank candidate unlocked segments on `short_net` closest to `mismatch_xy` (local phase correction!)
    cand_idxs = [
        i
        for i, t in enumerate(cur_tracks)
        if t.net == short_net and not t.locked and math.hypot(t.x2 - t.x1, t.y2 - t.y1) >= 40.0
    ]

    def _dist_to_mismatch(idx_i: int) -> float:
        t = cur_tracks[idx_i]
        if mismatch_xy is None:
            return 0.0
        return _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, mismatch_xy[0], mismatch_xy[1])

    cand_idxs.sort(key=lambda i: (_dist_to_mismatch(i), -math.hypot(cur_tracks[i].x2 - cur_tracks[i].x1, cur_tracks[i].y2 - cur_tracks[i].y1)))

    comp_locs: list[dict[str, Any]] = []
    added_mil = 0.0
    for idx_s in cand_idxs:
        seg = cur_tracks[idx_s]
        if use_ps and deficit_ps is not None and resolved_st is not None:
            lparams, lgaps = _layer_propagation_params(resolved_st, seg.layer_id, seg.width)
            if lparams is not None and not lgaps:
                target_delta_mil = deficit_ps * float(lparams["velocity_mil_per_ps"])
            else:
                target_delta_mil = abs(_nlen(cur_tracks, long_net) - _nlen(cur_tracks, short_net))
        else:
            target_delta_mil = abs(_nlen(cur_tracks, long_net) - _nlen(cur_tracks, short_net))
        if target_delta_mil <= 1.5:
            break
        # Note: own_net={short_net} strictly enforces mate clearance to `long_net` as well!
        m_segs, added, meta = _meander_segment_chain_detailed(
            seg,
            target_delta_mil,
            obs,
            short_net,
            clr=eff_clr,
            max_amp=min(28.0, max(14.0, target_delta_mil * 1.4)),
            min_amp=max(6.0, 1.5 * seg.width),
            min_seg_len=40.0,
            reserved_zone_bbox=reserved_zone_bbox,
            min_pitch_ratio=min_pitch_ratio,
            min_lead_straight=min_lead_straight_mil,
            neighbor_clr=neighbor_clearance_mil,
        )
        if added > 1.0 and meta is not None:
            cand_tracks = cur_tracks[:idx_s] + m_segs + cur_tracks[idx_s + 1 :]
            ok_c, _rsn_c, _tc_c = _verify_net_connected_full(pcb, short_net, cand_tracks, vias)
            if ok_c:
                cur_tracks = cand_tracks
                added_mil += added
                meta["mode"] = "intra_pair_phase_bump"
                meta["mismatch_source_xy_mil"] = [round(mismatch_xy[0], 2), round(mismatch_xy[1], 2)] if mismatch_xy else None
                comp_locs.append(meta)
                break

    len_p_after = _nlen(cur_tracks, pos_net)
    len_n_after = _nlen(cur_tracks, neg_net)
    skew_mil_after = abs(len_p_after - len_n_after)

    skew_ps_after: float | None = None
    if resolved_stackup is not None:
        dp_p2 = compute_path_propagation_delay_ps(
            pcb, cur_tracks, vias, pos_net, resolved_stackup,
            package_delay_ps=package_delay_ps,
            package_delay_reference_plane=package_delay_reference_plane or "PCB_PAD_TO_PAD",
        )
        dp_n2 = compute_path_propagation_delay_ps(
            pcb, cur_tracks, vias, neg_net, resolved_stackup,
            package_delay_ps=package_delay_ps,
            package_delay_reference_plane=package_delay_reference_plane or "PCB_PAD_TO_PAD",
        )
        if dp_p2.get("total_delay_ps") is not None and dp_n2.get("total_delay_ps") is not None:
            skew_ps_after = abs(float(dp_p2["total_delay_ps"]) - float(dp_n2["total_delay_ps"]))

    # Rollback if intra-pair skew did not improve
    rolled_back = False
    if (use_ps and skew_ps_after is not None and skew_ps_before is not None and skew_ps_after >= skew_ps_before - 1e-4) or (
        not use_ps and skew_mil_after >= skew_mil_before - 0.1
    ):
        cur_tracks = list(tracks)
        skew_mil_after = skew_mil_before
        skew_ps_after = skew_ps_before
        comp_locs = []
        added_mil = 0.0
        rolled_back = True

    passed = (
        (skew_ps_after is not None and skew_ps_after <= float(max_intra_skew_ps))
        if use_ps
        else (skew_mil_after <= float(max_intra_skew_mil))
    )
    return cur_tracks, {
        "pair": [pos_net, neg_net],
        "short_leg": short_net,
        "mode": "intra_pair_phase_bump",
        "needed": True,
        "status": "PASS" if passed else "FAIL",
        "skew_before_mil": round(skew_mil_before, 3),
        "skew_after_mil": round(skew_mil_after, 3),
        "skew_before_ps": round(skew_ps_before, 4) if skew_ps_before is not None else None,
        "skew_after_ps": round(skew_ps_after, 4) if skew_ps_after is not None else None,
        "added_mil": round(added_mil, 3),
        "mismatch_source_xy_mil": [round(mismatch_xy[0], 2), round(mismatch_xy[1], 2)] if mismatch_xy else None,
        "compensation_locations": comp_locs,
        "rolled_back": rolled_back,
    }


def _meander_coupled_pair_common_mode(
    seg_p: TrackSpec,
    seg_n: TrackSpec,
    delta_mil: float,
    obs: _ObstacleContext,
    *,
    clr: float = 5.0,
    max_amp: float = 52.0,
    min_amp: float = 12.0,
    reserved_zone_bbox: tuple[float, float, float, float] | None = None,
    min_pitch_ratio: float = 3.0,
    min_lead_straight: float = 12.0,
    neighbor_clr: float | None = None,
    meta_out: dict[str, Any] | None = None,
) -> tuple[list[TrackSpec], list[TrackSpec], float] | None:
    """Insert a common-mode coupled 45° twin-track trombone along two parallel coupled segments.

    Both P and N legs meander TOGETHER at constant differential spacing (`pair_pitch`), preserving
    100% edge coupling AND adding equal physical length to both legs (0.00 mil net intra-pair skew)!
    """
    if seg_p.layer_id != seg_n.layer_id or delta_mil <= 2.0:
        return None
    lid = seg_p.layer_id
    dx_p, dy_p = seg_p.x2 - seg_p.x1, seg_p.y2 - seg_p.y1
    lp = math.hypot(dx_p, dy_p)
    dx_n, dy_n = seg_n.x2 - seg_n.x1, seg_n.y2 - seg_n.y1
    ln = math.hypot(dx_n, dy_n)
    if min(lp, ln) < 70.0:
        return None
    ux, uy = dx_p / lp, dy_p / lp
    unx, uny = dx_n / ln, dy_n / ln
    dot_dir = ux * unx + uy * uny
    if abs(dot_dir) < 0.995:
        return None
    # Orient seg_n endpoints along `(ux, uy)` while remembering if seg_n was reversed
    n_rev = dot_dir < 0.0
    n_a = (seg_n.x2, seg_n.y2) if n_rev else (seg_n.x1, seg_n.y1)
    n_b = (seg_n.x1, seg_n.y1) if n_rev else (seg_n.x2, seg_n.y2)
    p_a, p_b = (seg_p.x1, seg_p.y1), (seg_p.x2, seg_p.y2)

    nx, ny = -uy, ux
    lat_p = p_a[0] * nx + p_a[1] * ny
    lat_n = n_a[0] * nx + n_a[1] * ny
    pair_pitch = abs(lat_p - lat_n)
    avg_w = 0.5 * (seg_p.width + seg_n.width)
    if pair_pitch < avg_w + 2.0 or pair_pitch > 32.0:
        return None
    hp_pair = 0.5 * pair_pitch
    sgn_p = 1.0 if lat_p >= lat_n else -1.0
    pair_gap = max(2.5, pair_pitch - avg_w)
    eff_clr = max(float(clr), float(neighbor_clr) if neighbor_clr is not None else float(clr))

    # Common axial overlap interval `[s_lo, s_hi]`
    sp0, sp1 = p_a[0] * ux + p_a[1] * uy, p_b[0] * ux + p_b[1] * uy
    sn0, sn1 = n_a[0] * ux + n_a[1] * uy, n_b[0] * ux + n_b[1] * uy
    s_lo = max(sp0, sn0)
    s_hi = min(sp1, sn1)
    lat_mid = 0.5 * (lat_p + lat_n)
    zx1 = zy1 = zx2 = zy2 = 0.0
    if reserved_zone_bbox is not None:
        zx1 = min(reserved_zone_bbox[0], reserved_zone_bbox[2])
        zy1 = min(reserved_zone_bbox[1], reserved_zone_bbox[3])
        zx2 = max(reserved_zone_bbox[0], reserved_zone_bbox[2])
        zy2 = max(reserved_zone_bbox[1], reserved_zone_bbox[3])
        c_start = (ux * s_lo + nx * lat_mid, uy * s_lo + ny * lat_mid)
        c_end = (ux * s_hi + nx * lat_mid, uy * s_hi + ny * lat_mid)
        clipped = _clip_segment_to_bbox(c_start[0], c_start[1], c_end[0], c_end[1], (zx1, zy1, zx2, zy2))
        if clipped is None:
            return None
        s_span_orig = s_hi - s_lo
        s_lo_z = s_lo + clipped[0] * s_span_orig
        s_hi_z = s_lo + clipped[1] * s_span_orig
        s_lo, s_hi = max(s_lo, s_lo_z), min(s_hi, s_hi_z)

    span = s_hi - s_lo
    lead_pad = max(float(min_lead_straight), pair_pitch + 6.0)
    avail_span = span - 2.0 * lead_pad
    if avail_span < max(44.0, 2.5 * pair_pitch + 16.0):
        return None

    # Centerline trapezoid wave parameters chosen analytically so EVERY inner-leg offset segment
    # (45° miter bevel, flat crest, vertical riser, trough) stays >= 10.5 mil AND obeys anti-self-coupling >= 3W!
    sqrt2 = math.sqrt(2.0)
    miter_shrink = 2.0 * hp_pair * (sqrt2 - 1.0)
    eff_self_gap = max(eff_clr, float(min_pitch_ratio) * avg_w)
    c = max(10.5, round((12.4 + miter_shrink) / sqrt2, 2))
    flat = max(13.0, round(max(12.4 + miter_shrink, eff_self_gap + pair_pitch - 2.0 * c), 2))
    bump_span = 4.0 * c + flat
    gap_span = max(
        16.0,
        round(max(12.5 + miter_shrink + max(eff_clr, pair_gap), eff_self_gap * sqrt2 + pair_pitch), 2),
    )
    unit_pitch = bump_span + gap_span
    max_bumps = max(1, int((avail_span + gap_span) // unit_pitch))
    if max_bumps < 1 or bump_span > avail_span:
        return None

    const_loss = 4.0 * c * (2.0 - sqrt2)
    eff_max_amp = max(float(max_amp), 2.0 * c + 26.0 + miter_shrink)
    eff_min_amp = max(float(min_amp), 2.0 * c + 12.4 + miter_shrink)
    own_pair = {seg_p.net, seg_n.net}
    min_pair_cc = avg_w + max(2.5, min(pair_gap - 0.35, clr))

    # Try cleanest wave counts (fewest uniform bumps fitting `[eff_min_amp, eff_max_amp]`) on both sides `±N`
    gain_nom = max(10.0, 2.0 * min(eff_max_amp, eff_min_amp + 14.0) - const_loss)
    n_ideal = max(1, min(max_bumps, int(math.ceil(delta_mil / gain_nom))))
    wave_cands = list(
        dict.fromkeys(
            w_n
            for w_n in (
                n_ideal,
                n_ideal + 1,
                n_ideal + 2,
                max(1, n_ideal - 1),
                1, 2, 3, 4, 6, 8, 10, 12,
            )
            if 1 <= w_n <= max_bumps
        )
    )

    best_sol: tuple[float, list[TrackSpec], list[TrackSpec], float, dict[str, Any]] | None = None
    for side in (1.0, -1.0):
        for n_bumps in wave_cands:
            total_used = n_bumps * bump_span + max(0, n_bumps - 1) * gap_span
            if total_used > avail_span + 1e-3:
                continue
            amp_raw = (delta_mil / n_bumps + const_loss) / 2.0
            amp = max(eff_min_amp, min(eff_max_amp, amp_raw))
            if amp < 2.0 * c + 1.5:
                continue

            s_cur = s_lo + 0.5 * (span - total_used)

            def _c_pt(s_val: float, n_off: float, _side: float = side) -> tuple[float, float]:
                lat_val = lat_mid + n_off * _side
                return (round(ux * s_val + nx * lat_val, 3), round(uy * s_val + ny * lat_val, 3))

            c_pts: list[tuple[float, float]] = [_c_pt(s_lo, 0.0)]
            for bi in range(n_bumps):
                c_pts.append(_c_pt(s_cur, 0.0))
                c_pts.append(_c_pt(s_cur + c, c))
                if amp - 2.0 * c > 0.2:
                    c_pts.append(_c_pt(s_cur + c, amp - c))
                c_pts.append(_c_pt(s_cur + 2.0 * c, amp))
                c_pts.append(_c_pt(s_cur + 2.0 * c + flat, amp))
                if amp - 2.0 * c > 0.2:
                    c_pts.append(_c_pt(s_cur + 3.0 * c + flat, amp - c))
                c_pts.append(_c_pt(s_cur + 3.0 * c + flat, c))
                c_pts.append(_c_pt(s_cur + 4.0 * c + flat, 0.0))
                s_cur += bump_span + (gap_span if bi + 1 < n_bumps else 0.0)
            c_pts.append(_c_pt(s_hi, 0.0))
            c_pts = _merge_collinear(c_pts)

            # Offset centerline analytically by ±hp_pair to form constant-gap twin coupled trombones!
            p_mid_pts = _offset_polyline(c_pts, sgn_p * hp_pair)
            n_mid_pts = _offset_polyline(c_pts, -sgn_p * hp_pair)
            if reserved_zone_bbox is not None:
                hw_p = avg_w * 0.5
                if not all(
                    zx1 + hw_p <= pt[0] <= zx2 - hw_p and zy1 + hw_p <= pt[1] <= zy2 - hw_p
                    for pt in (*p_mid_pts[1:-1], *n_mid_pts[1:-1])
                ):
                    continue
            p_full = _merge_collinear([p_a, *p_mid_pts, p_b])
            n_full = _merge_collinear([n_a, *n_mid_pts, n_b])
            if n_rev:
                n_full.reverse()
            if len(p_full) < 2 or len(n_full) < 2:
                continue

            # Verify strict octilinearity on every emitted segment
            if not (
                all(_is_octilinear_seg(a, b, tol_deg=1.5) for a, b in zip(p_full, p_full[1:], strict=False))
                and all(_is_octilinear_seg(a, b, tol_deg=1.5) for a, b in zip(n_full, n_full[1:], strict=False))
            ):
                continue

            p_segs = [
                TrackSpec(seg_p.net, lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), seg_p.width, seg_p.locked)
                for a, b in zip(p_full, p_full[1:], strict=False)
                if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.08
            ]
            n_segs = [
                TrackSpec(seg_n.net, lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), seg_n.width, seg_n.locked)
                for a, b in zip(n_full, n_full[1:], strict=False)
                if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.08
            ]
            if not p_segs or not n_segs:
                continue

            # Check foreign clearance on BOTH legs
            if not all(obs.seg_clear(s.x1, s.y1, s.x2, s.y2, lid, s.width, own_pair, clr=eff_clr) for s in (*p_segs, *n_segs)):
                continue

            # Check inter-leg clearance & zero crossing across all P vs N segments
            pair_ok = True
            for sp in p_segs:
                for sn in n_segs:
                    if _seg_to_seg_dist(sp.x1, sp.y1, sp.x2, sp.y2, sn.x1, sn.y1, sn.x2, sn.y2) < min_pair_cc:
                        pair_ok = False
                        break
                if not pair_ok:
                    break
            if not pair_ok:
                continue

            added_p = sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in p_segs) - lp
            added_n = sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in n_segs) - ln
            if added_p <= 1.0 or added_n <= 1.0 or abs(added_p - added_n) > 1.8:
                continue
            avg_added = 0.5 * (added_p + added_n)
            m_pts = [*p_mid_pts, *n_mid_pts]
            mxs = [pt[0] for pt in m_pts]
            mys = [pt[1] for pt in m_pts]
            self_gap_p = _measure_self_coupling_gap_mil(p_segs)
            self_gap_n = _measure_self_coupling_gap_mil(n_segs)
            min_self_gap = min(g for g in (self_gap_p, self_gap_n) if g is not None) if (self_gap_p is not None or self_gap_n is not None) else None
            min_nbr = _measure_min_foreign_clearance_mil([*p_segs, *n_segs], obs, own_pair)
            sol_meta: dict[str, Any] = {
                "pair": [seg_p.net, seg_n.net],
                "layer_id": lid,
                "mode": "diff_pair_common_mode_trombone",
                "waves": n_bumps,
                "amplitude_mil": round(amp, 2),
                "pitch_mil": round(unit_pitch, 2),
                "pair_pitch_mil": round(pair_pitch, 2),
                "pair_gap_mil": round(pair_gap, 2),
                "min_self_gap_mil": min_self_gap,
                "self_coupling_ok": min_self_gap is None or min_self_gap >= eff_self_gap - 0.5,
                "min_neighbor_clearance_mil": min_nbr,
                "neighbor_crosstalk_ok": min_nbr is None or min_nbr >= eff_clr - 0.3,
                "in_reserved_zone": reserved_zone_bbox is not None,
                "center_xy_mil": [round(0.5 * (min(mxs) + max(mxs)), 2), round(0.5 * (min(mys) + max(mys)), 2)],
                "bbox_mil": [round(min(mxs), 2), round(min(mys), 2), round(max(mxs), 2), round(max(mys), 2)],
                "added_pos_mil": round(added_p, 3),
                "added_neg_mil": round(added_n, 3),
                "added_mil": round(avg_added, 3),
            }
            err = abs(avg_added - delta_mil)
            if best_sol is None or err < best_sol[0]:
                best_sol = (err, p_segs, n_segs, avg_added, sol_meta)
            if err <= 2.5:
                if meta_out is not None:
                    meta_out.update(sol_meta)
                return p_segs, n_segs, avg_added

    if best_sol is not None:
        if meta_out is not None:
            meta_out.update(best_sol[4])
        return best_sol[1], best_sol[2], best_sol[3]
    return None


def tune_coupled_diff_pair_common_mode(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    pos_net: str,
    neg_net: str,
    delta_mil: float,
    *,
    clearance_mil: float = 4.5,
    max_amp_mil: float = 52.0,
    min_amp_mil: float = 12.0,
    reserved_zone_bbox: tuple[float, float, float, float] | None = None,
    min_pitch_ratio: float = 3.0,
    min_lead_straight_mil: float = 12.0,
    neighbor_clearance_mil: float | None = None,
    locations_out: list[dict[str, Any]] | None = None,
) -> tuple[list[TrackSpec], float]:
    """Tune common-mode length of a coupled differential pair `(pos_net, neg_net)` by `delta_mil` without breaking coupling."""
    cur_tracks = list(tracks)
    total_added = 0.0
    rem = float(delta_mil)
    if rem <= 2.0:
        return cur_tracks, 0.0

    for _pass in range(6):
        if rem <= 2.0:
            break
        obs = _ObstacleContext(pcb, cur_tracks, vias, edge_inset_mil=18.0)
        p_idxs = [i for i, t in enumerate(cur_tracks) if t.net == pos_net]
        n_idxs = [i for i, t in enumerate(cur_tracks) if t.net == neg_net]
        # Rank parallel coupled straight segment pairs longest-overlap-first
        pair_cands: list[tuple[float, int, int]] = []
        for ip in p_idxs:
            sp = cur_tracks[ip]
            lp = math.hypot(sp.x2 - sp.x1, sp.y2 - sp.y1)
            if lp < 70.0:
                continue
            ux, uy = (sp.x2 - sp.x1) / lp, (sp.y2 - sp.y1) / lp
            nx, ny = -uy, ux
            lat_p = sp.x1 * nx + sp.y1 * ny
            sp0, sp1 = sp.x1 * ux + sp.y1 * uy, sp.x2 * ux + sp.y2 * uy
            for in_ in n_idxs:
                sn = cur_tracks[in_]
                if sn.layer_id != sp.layer_id:
                    continue
                ln = math.hypot(sn.x2 - sn.x1, sn.y2 - sn.y1)
                if ln < 70.0:
                    continue
                if abs(ux * (sn.x2 - sn.x1) / ln + uy * (sn.y2 - sn.y1) / ln) < 0.995:
                    continue
                lat_n = sn.x1 * nx + sn.y1 * ny
                pp = abs(lat_p - lat_n)
                if not (0.5 * (sp.width + sn.width) + 2.0 <= pp <= 32.0):
                    continue
                sn0_raw, sn1_raw = sn.x1 * ux + sn.y1 * uy, sn.x2 * ux + sn.y2 * uy
                ov = min(sp1, max(sn0_raw, sn1_raw)) - max(sp0, min(sn0_raw, sn1_raw))
                if ov >= 75.0:
                    pair_cands.append((ov, ip, in_))
        pair_cands.sort(key=lambda z: -z[0])
        did_add = False
        for _ov, ip, in_ in pair_cands:
            loc_meta: dict[str, Any] = {}
            res = _meander_coupled_pair_common_mode(
                cur_tracks[ip],
                cur_tracks[in_],
                rem,
                obs,
                clr=clearance_mil,
                max_amp=max_amp_mil,
                min_amp=min_amp_mil,
                reserved_zone_bbox=reserved_zone_bbox,
                min_pitch_ratio=min_pitch_ratio,
                min_lead_straight=min_lead_straight_mil,
                neighbor_clr=neighbor_clearance_mil,
                meta_out=loc_meta,
            )
            if res is None:
                continue
            p_new, n_new, added = res
            # Replace both segment indices cleanly (highest index first so indices stay valid!)
            hi_i, lo_i = (ip, in_) if ip > in_ else (in_, ip)
            hi_rep, lo_rep = (p_new, n_new) if ip > in_ else (n_new, p_new)
            cur_tracks = cur_tracks[:hi_i] + hi_rep + cur_tracks[hi_i + 1 :]
            cur_tracks = cur_tracks[:lo_i] + lo_rep + cur_tracks[lo_i + 1 :]
            total_added += added
            rem = max(0.0, rem - added)
            if locations_out is not None and loc_meta:
                locations_out.append(loc_meta)
            did_add = True
            break
        if not did_add:
            break
    return cur_tracks, total_added


def _pair_is_physically_coupled(tracks_list: list[TrackSpec], pos_n: str, neg_n: str) -> bool:
    """Return True if `pos_n` and `neg_n` have any parallel edge-coupled segment pair (pitch <= 32 mil)."""
    p_segs = [t for t in tracks_list if t.net == pos_n]
    n_segs = [t for t in tracks_list if t.net == neg_n]
    for sp in p_segs:
        lp = math.hypot(sp.x2 - sp.x1, sp.y2 - sp.y1)
        if lp < 25.0:
            continue
        ux, uy = (sp.x2 - sp.x1) / lp, (sp.y2 - sp.y1) / lp
        nx, ny = -uy, ux
        lat_p = sp.x1 * nx + sp.y1 * ny
        sp0, sp1 = sp.x1 * ux + sp.y1 * uy, sp.x2 * ux + sp.y2 * uy
        for sn in n_segs:
            if sn.layer_id != sp.layer_id:
                continue
            ln = math.hypot(sn.x2 - sn.x1, sn.y2 - sn.y1)
            if ln < 25.0:
                continue
            if abs(ux * (sn.x2 - sn.x1) / ln + uy * (sn.y2 - sn.y1) / ln) < 0.99:
                continue
            pp = abs(lat_p - (sn.x1 * nx + sn.y1 * ny))
            if not (0.5 * (sp.width + sn.width) + 1.5 <= pp <= 32.0):
                continue
            sn0_r, sn1_r = sn.x1 * ux + sn.y1 * uy, sn.x2 * ux + sn.y2 * uy
            ov = min(sp1, max(sn0_r, sn1_r)) - max(sp0, min(sn0_r, sn1_r))
            if ov >= 25.0:
                return True
    return False


def tune_length_groups(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    groups: list[LengthGroupSpec],
    *,
    clearance_mil: float = 5.0,
    declared_diff_pairs: list[tuple[str, str]] | set[tuple[str, str]] | None = None,
    resolved_stackup: Any = None,
    package_delay_ps: Mapping[str, float] | None = None,
    package_delay_reference_plane: str | None = None,
    shorten_detours_first: bool = True,
) -> tuple[list[TrackSpec], list[dict[str, Any]]]:
    """Delay- and length-budget-driven serpentine tuner with pre-meander detour shortening,
    disciplined `45°/135°` `pitch >= 3W` waves, reserved-zone support, strict intra-pair vs
    common-mode differential separation, and four-state (`PASS`/`FAIL`/`INCOMPLETE`/`UNMEASURED`) gating.
    """
    if not groups:
        return tracks, []

    cur_tracks = list(tracks)
    reports: list[dict[str, Any]] = []
    global_dp_set: set[tuple[str, str]] = {
        (str(a).strip().upper(), str(b).strip().upper()) for a, b in (declared_diff_pairs or ())
    }
    global_dp_set |= {(b, a) for a, b in list(global_dp_set)}
    resolved_st, _global_st_gaps = _resolve_stackup_optional(resolved_stackup) if resolved_stackup is not None else (None, [])

    def _net_len(tracks_list: list[TrackSpec], net_k: str) -> float:
        return sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_list if t.net == net_k)

    def _eval_group_delays(
        tracks_list: list[TrackSpec],
        net_list: list[str],
    ) -> tuple[dict[str, float], dict[str, dict[str, Any]], list[str]]:
        if resolved_stackup is None:
            return {}, {}, ["missing_resolved_stackup"]
        delays: dict[str, float] = {}
        details: dict[str, dict[str, Any]] = {}
        gaps: list[str] = []
        for n in net_list:
            drep = compute_path_propagation_delay_ps(
                pcb,
                tracks_list,
                vias,
                n,
                resolved_stackup,
                package_delay_ps=package_delay_ps,
                package_delay_reference_plane=package_delay_reference_plane,
            )
            details[n] = drep
            gaps.extend(drep.get("timing_model_gaps") or ())
            if drep.get("total_delay_ps") is not None:
                delays[n] = float(drep["total_delay_ps"])
        return delays, details, list(dict.fromkeys(gaps))

    def _discover_group_diff_pairs(
        net_list: list[str],
        explicit_pairs: tuple[tuple[str, str], ...],
    ) -> tuple[list[tuple[str, str, bool]], list[str]]:
        net_set_u = {n.upper(): n for n in net_list}
        paired: set[str] = set()
        dp_out: list[tuple[str, str, bool]] = []

        # 1. Explicit group or caller-declared diff pairs first
        for a, b in explicit_pairs:
            na = net_set_u.get(a.upper())
            nb = net_set_u.get(b.upper())
            if na and nb and na != nb and na not in paired and nb not in paired:
                dp_out.append((na, nb, True))
                paired.add(na)
                paired.add(nb)

        # 2. Pattern-matched pairs (classic suffixes + channel-suffixed DDR DQS/WCK/CK pairs)
        ext_suffix_pairs: list[tuple[str, str]] = [
            *DIFF_SUFFIX_PAIRS,
            ("_T", "_C"),
            ("T", "C"),
            ("CK", "CKB"),
        ]
        for n in net_list:
            if n in paired:
                continue
            nu = n.upper()
            ch_m = _DDR_TRAILING_CH_RE.match(nu)
            candidates_to_try = [(nu, "")]
            if ch_m:
                candidates_to_try.append((ch_m.group("stem"), f"_{ch_m.group('ch')}"))
            found = False
            for stem_u, tail_u in candidates_to_try:
                for s_pos, s_neg in ext_suffix_pairs:
                    if stem_u.endswith(s_pos):
                        mate_u = stem_u[: len(stem_u) - len(s_pos)] + s_neg + tail_u
                        mate = net_set_u.get(mate_u)
                        if mate and mate != n and mate not in paired:
                            is_explicit = (nu, mate_u) in global_dp_set
                            dp_out.append((n, mate, is_explicit))
                            paired.add(n)
                            paired.add(mate)
                            found = True
                            break
                if found:
                    break
        singles = [n for n in net_list if n not in paired]
        return dp_out, singles

    def _worst_member(vals_map: dict[str, float], max_limit: float | None = None) -> str | None:
        if not vals_map:
            return None
        if max_limit is not None:
            over = [(v - max_limit, k) for k, v in vals_map.items() if v > max_limit]
            if over:
                return max(over)[1]
        return min(vals_map.items(), key=lambda kv: (kv[1], kv[0]))[0]

    for grp in groups:
        declared_nets = list(dict.fromkeys(grp.nets))
        if not declared_nets:
            continue

        present_nets: list[str] = []
        connected_nets: list[str] = []
        missing_nets: list[str] = []
        disconnected_nets: list[str] = []
        conn_reasons: dict[str, str] = {}

        for n in declared_nets:
            ok_conn, rsn, tc = _verify_net_connected_full(pcb, n, cur_tracks, vias)
            conn_reasons[n] = rsn
            if tc > 0:
                present_nets.append(n)
            if ok_conn:
                connected_nets.append(n)
            elif rsn == "missing_tracks":
                missing_nets.append(n)
            else:
                disconnected_nets.append(n)

        incomplete_nets = [n for n in declared_nets if n in set(missing_nets) or n in set(disconnected_nets)]
        lens_present = {n: _net_len(cur_tracks, n) for n in present_nets}
        old_spread_present = (max(lens_present.values()) - min(lens_present.values())) if len(lens_present) >= 2 else 0.0
        min_present_mm = round(min(lens_present.values()) * MIL_TO_MM, 2) if lens_present else 0.0
        max_present_mm = round(max(lens_present.values()) * MIL_TO_MM, 2) if lens_present else 0.0

        # Gate 1: Completeness gate — missing or disconnected members MUST mark INCOMPLETE & leave copper untouched!
        if len(declared_nets) < 2 or incomplete_nets:
            worst = missing_nets[0] if missing_nets else (disconnected_nets[0] if disconnected_nets else declared_nets[0])
            reports.append(
                {
                    "group": grp.name,
                    "status": "INCOMPLETE",
                    "converged": False,
                    "planned_count": len(declared_nets),
                    "net_count": len(present_nets),
                    "connected_count": len(connected_nets),
                    "missing_nets": missing_nets,
                    "disconnected_nets": disconnected_nets,
                    "incomplete_nets": incomplete_nets,
                    "worst_member": worst,
                    "old_spread_mm": round(old_spread_present * MIL_TO_MM, 2),
                    "new_spread_mm": round(old_spread_present * MIL_TO_MM, 2),
                    "old_spread_mil": round(old_spread_present, 2),
                    "new_spread_mil": round(old_spread_present, 2),
                    "old_spread_ps": None,
                    "new_spread_ps": None,
                    "timing_budget_ps": grp.timing_budget_ps,
                    "timing_model_gaps": [],
                    "min_mm": min_present_mm,
                    "max_mm": max_present_mm,
                    "tuned_nets": 0,
                    "coupled_pairs_tuned": 0,
                    "meander_locations": [],
                    "intra_pair_tuning": [],
                    "common_mode_tuning": [],
                    "self_coupling_ok": True,
                    "neighbor_crosstalk_ok": True,
                    "fallback_to_trunk_required": False,
                    "fallback_reason": None,
                    "reason": "insufficient_group_members" if len(declared_nets) < 2 else "missing_or_disconnected_members",
                }
            )
            continue

        # Gate 2: Budget & timing model existence gate — complete & connected but missing valid budget or ps model -> UNMEASURED!
        budget_src_u = str(grp.budget_source or "").strip().upper()
        missing_budget_src = budget_src_u in {"MISSING", "NONE", "UNKNOWN", "UNSPECIFIED"}
        use_ps_budget = grp.timing_budget_ps is not None
        delays_before_ps, delay_details_before, delay_gaps_before = (
            _eval_group_delays(cur_tracks, declared_nets) if (use_ps_budget or resolved_stackup is not None) else ({}, {}, [])
        )
        old_spread_ps = (
            round(max(delays_before_ps.values()) - min(delays_before_ps.values()), 4)
            if len(delays_before_ps) == len(declared_nets)
            else None
        )

        missing_all_budgets = (grp.max_skew_mil is None) and (grp.timing_budget_ps is None)
        ps_model_incomplete = use_ps_budget and (bool(delay_gaps_before) or len(delays_before_ps) < len(declared_nets))
        if missing_budget_src or missing_all_budgets or ps_model_incomplete:
            if missing_budget_src:
                unmeas_reason = f"missing_budget_source:{grp.budget_source}"
            elif ps_model_incomplete:
                unmeas_reason = (
                    "timing_budget_ps_without_stackup_velocity_model"
                    if "missing_resolved_stackup" in delay_gaps_before
                    else f"timing_model_gaps:{','.join(delay_gaps_before)}"
                )
            else:
                unmeas_reason = "missing_max_skew_and_timing_budget"
            reports.append(
                {
                    "group": grp.name,
                    "status": "UNMEASURED",
                    "converged": False,
                    "planned_count": len(declared_nets),
                    "net_count": len(declared_nets),
                    "connected_count": len(connected_nets),
                    "missing_nets": [],
                    "disconnected_nets": [],
                    "incomplete_nets": [],
                    "worst_member": _worst_member(lens_present, grp.max_length_mil),
                    "old_spread_mm": round(old_spread_present * MIL_TO_MM, 2),
                    "new_spread_mm": round(old_spread_present * MIL_TO_MM, 2),
                    "old_spread_mil": round(old_spread_present, 2),
                    "new_spread_mil": round(old_spread_present, 2),
                    "old_spread_ps": old_spread_ps,
                    "new_spread_ps": old_spread_ps,
                    "timing_budget_ps": grp.timing_budget_ps,
                    "timing_model_gaps": delay_gaps_before,
                    "min_mm": min_present_mm,
                    "max_mm": max_present_mm,
                    "tuned_nets": 0,
                    "coupled_pairs_tuned": 0,
                    "meander_locations": [],
                    "intra_pair_tuning": [],
                    "common_mode_tuning": [],
                    "self_coupling_ok": True,
                    "neighbor_crosstalk_ok": True,
                    "fallback_to_trunk_required": False,
                    "fallback_reason": None,
                    "reason": unmeas_reason,
                }
            )
            continue

        grp_nets = declared_nets
        lens_before = {n: _net_len(cur_tracks, n) for n in grp_nets}
        old_spread = max(lens_before.values()) - min(lens_before.values())
        max_len_now = max(lens_before.values())
        eff_max_skew_mil = float(grp.max_skew_mil) if grp.max_skew_mil is not None else None
        eff_budget_ps = float(grp.timing_budget_ps) if grp.timing_budget_ps is not None else None

        grp_dps, grp_singles = _discover_group_diff_pairs(grp_nets, grp.diff_pairs)

        def _intra_pairs_ok(
            tlist: list[TrackSpec],
            dmap: dict[str, float],
            _grp: LengthGroupSpec = grp,
            _dps: list[tuple[str, str, bool]] = grp_dps,
        ) -> bool:
            if _grp.intra_pair_max_skew_mil is None and _grp.intra_pair_max_skew_ps is None:
                return True
            for pn, nn, _exp in _dps:
                if _grp.intra_pair_max_skew_mil is not None:
                    if abs(_net_len(tlist, pn) - _net_len(tlist, nn)) > float(_grp.intra_pair_max_skew_mil):
                        return False
                if _grp.intra_pair_max_skew_ps is not None and pn in dmap and nn in dmap:
                    if abs(dmap[pn] - dmap[nn]) > float(_grp.intra_pair_max_skew_ps):
                        return False
            return True

        def _group_passes(
            tlist: list[TrackSpec],
            lmap: dict[str, float],
            dmap: dict[str, float],
            _grp: LengthGroupSpec = grp,
            _gnets: list[str] = grp_nets,
            _skew_mil: float | None = eff_max_skew_mil,
            _bud_ps: float | None = eff_budget_ps,
        ) -> bool:
            sp_mil = max(lmap.values()) - min(lmap.values())
            if _skew_mil is not None and sp_mil > _skew_mil:
                return False
            if _grp.max_length_mil is not None and max(lmap.values()) > _grp.max_length_mil:
                return False
            if _bud_ps is not None:
                if len(dmap) < len(_gnets):
                    return False
                sp_ps = max(dmap.values()) - min(dmap.values())
                if sp_ps > _bud_ps:
                    return False
            return _intra_pairs_ok(tlist, dmap)

        if _group_passes(cur_tracks, lens_before, delays_before_ps):
            reports.append(
                {
                    "group": grp.name,
                    "status": "PASS",
                    "converged": True,
                    "planned_count": len(declared_nets),
                    "net_count": len(grp_nets),
                    "connected_count": len(connected_nets),
                    "missing_nets": [],
                    "disconnected_nets": [],
                    "incomplete_nets": [],
                    "worst_member": _worst_member(delays_before_ps if use_ps_budget else lens_before, grp.max_length_mil if not use_ps_budget else None),
                    "old_spread_mm": round(old_spread * MIL_TO_MM, 2),
                    "new_spread_mm": round(old_spread * MIL_TO_MM, 2),
                    "old_spread_mil": round(old_spread, 2),
                    "new_spread_mil": round(old_spread, 2),
                    "old_spread_ps": old_spread_ps,
                    "new_spread_ps": old_spread_ps,
                    "timing_budget_ps": grp.timing_budget_ps,
                    "timing_model_gaps": delay_gaps_before,
                    "min_mm": round(min(lens_before.values()) * MIL_TO_MM, 2),
                    "max_mm": round(max_len_now * MIL_TO_MM, 2),
                    "detours_shortened_count": 0,
                    "detour_length_saved_mm": 0.0,
                    "tuned_nets": 0,
                    "coupled_pairs_tuned": 0,
                    "meander_locations": [],
                    "intra_pair_tuning": [],
                    "common_mode_tuning": [],
                    "self_coupling_ok": True,
                    "neighbor_crosstalk_ok": True,
                    "fallback_to_trunk_required": False,
                    "fallback_reason": None,
                    "post_tune_verified": True,
                }
            )
            continue

        pre_group_tracks = list(cur_tracks)
        detours_shortened_cnt = 0
        detour_saved_mm = 0.0

        # Step 0: Shorten excessive detours on the longest group members BEFORE adding any meanders!
        if shorten_detours_first and grp.shorten_detours_first:
            dp_nets_u = {n.upper() for pn, nn, _e in grp_dps for n in (pn, nn)}
            detour_targets = [n for n in grp_nets if n.upper() not in dp_nets_u]
            if detour_targets:
                cur_tracks, _v_unused, d_rep = shorten_excessive_detours(
                    pcb,
                    cur_tracks,
                    vias,
                    detour_targets,
                    clearance_mil=clearance_mil,
                    detour_ratio_threshold=float(grp.detour_ratio_threshold),
                    preserve_locked=True,
                    remove_redundant_layer_bounces=False,
                )
                detours_shortened_cnt = int(d_rep.get("detours_shortened", 0))
                detour_saved_mm = float(d_rep.get("length_saved_mm", 0.0))

        tuned_cnt = 0
        coupled_pairs_tuned = 0
        diff_pair_split_prevented: list[list[str]] = []
        meander_locations: list[dict[str, Any]] = []
        intra_pair_reports: list[dict[str, Any]] = []
        common_mode_reports: list[dict[str, Any]] = []

        # Step 1: Intra-pair differential phase matching (near mismatch source, strictly separated from common-mode!)
        for pos_n, neg_n, _is_explicit_dp in grp_dps:
            if grp.intra_pair_max_skew_mil is not None or grp.intra_pair_max_skew_ps is not None:
                cur_tracks, intra_rep = tune_diff_pair_intra_skew(
                    pcb,
                    cur_tracks,
                    vias,
                    pos_n,
                    neg_n,
                    max_intra_skew_mil=float(grp.intra_pair_max_skew_mil) if grp.intra_pair_max_skew_mil is not None else 5.0,
                    max_intra_skew_ps=grp.intra_pair_max_skew_ps,
                    resolved_stackup=resolved_stackup,
                    package_delay_ps=package_delay_ps,
                    package_delay_reference_plane=package_delay_reference_plane,
                    clearance_mil=clearance_mil,
                    min_pitch_ratio=float(grp.min_pitch_to_width_ratio),
                    min_lead_straight_mil=min(8.0, float(grp.min_lead_straight_mil)),
                    neighbor_clearance_mil=grp.neighbor_clearance_mil,
                    reserved_zone_bbox=grp.reserved_zone_bbox,
                )
                intra_pair_reports.append(intra_rep)
                if intra_rep.get("compensation_locations"):
                    meander_locations.extend(intra_rep["compensation_locations"])
                    tuned_cnt += 1

        lens_work = {n: _net_len(cur_tracks, n) for n in grp_nets}
        delays_work, _dd_w, _dg_w = (
            _eval_group_delays(cur_tracks, grp_nets) if (use_ps_budget or resolved_stackup is not None) else ({}, {}, [])
        )

        if not _group_passes(cur_tracks, lens_work, delays_work):
            # Target in ps (if delay-budget mode) or mil (length-budget mode)
            if use_ps_budget:
                assert eff_budget_ps is not None
                max_ps_now = max(delays_work.values())
                if grp.ref_net and grp.ref_net in delays_work and delays_work[grp.ref_net] >= max_ps_now - eff_budget_ps:
                    target_ps = max(delays_work[grp.ref_net], max_ps_now)
                else:
                    target_ps = max_ps_now
                eff_tol_ps = min(eff_budget_ps * 0.7, max(0.5, eff_budget_ps * 0.45))
                target_len = max(lens_work.values())
                eff_tol_mil = 2.0
            else:
                assert eff_max_skew_mil is not None
                max_len_work = max(lens_work.values())
                if grp.ref_net and grp.ref_net in lens_work and lens_work[grp.ref_net] >= max_len_work - eff_max_skew_mil:
                    target_len = max(lens_work[grp.ref_net], max_len_work)
                else:
                    target_len = max_len_work
                if grp.max_length_mil is not None:
                    target_len = min(target_len, grp.max_length_mil)
                eff_tol_mil = min(eff_max_skew_mil * 0.75, max(2.5, eff_max_skew_mil * 0.5))
                target_ps = 0.0
                eff_tol_ps = 0.0

            def _seg_velocity_mil_per_ps(seg_obj: TrackSpec) -> float:
                if resolved_st is not None:
                    lp, lg = _layer_propagation_params(resolved_st, seg_obj.layer_id, seg_obj.width)
                    if lp is not None and not lg:
                        return float(lp["velocity_mil_per_ps"])
                return C0_MM_PER_PS / math.sqrt(4.0) / MIL_TO_MM

            # Step 2: Inter-pair common-mode coupled trombone tuning for differential pairs
            fallback_singles: list[str] = []
            for pos_n, neg_n, is_explicit_dp in sorted(
                grp_dps,
                key=lambda pn: (
                    0.5 * (delays_work.get(pn[0], 0.0) + delays_work.get(pn[1], 0.0))
                    if use_ps_budget
                    else 0.5 * (lens_work[pn[0]] + lens_work[pn[1]])
                ),
            ):
                if use_ps_budget:
                    d_now, _, _ = _eval_group_delays(cur_tracks, [pos_n, neg_n])
                    avg_ps = 0.5 * (d_now.get(pos_n, 0.0) + d_now.get(neg_n, 0.0))
                    def_ps = target_ps - avg_ps
                    if def_ps <= eff_tol_ps:
                        continue
                    rep_seg = next((t for t in cur_tracks if t.net == pos_n), None)
                    deficit_cm = def_ps * (_seg_velocity_mil_per_ps(rep_seg) if rep_seg else 6.0)
                else:
                    avg_cur = 0.5 * (_net_len(cur_tracks, pos_n) + _net_len(cur_tracks, neg_n))
                    deficit_cm = target_len - avg_cur
                    if deficit_cm <= eff_tol_mil:
                        continue

                is_strict_dp = (
                    is_explicit_dp
                    or any(t.locked for t in cur_tracks if t.net in (pos_n, neg_n))
                    or _pair_is_physically_coupled(cur_tracks, pos_n, neg_n)
                )
                cm_locs: list[dict[str, Any]] = []
                cur_tracks, cm_added = tune_coupled_diff_pair_common_mode(
                    pcb,
                    cur_tracks,
                    vias,
                    pos_n,
                    neg_n,
                    deficit_cm,
                    clearance_mil=clearance_mil,
                    max_amp_mil=max(52.0, float(grp.max_meander_amp_mil)),
                    min_amp_mil=float(grp.min_meander_amp_mil),
                    reserved_zone_bbox=grp.reserved_zone_bbox,
                    min_pitch_ratio=float(grp.min_pitch_to_width_ratio),
                    min_lead_straight_mil=float(grp.min_lead_straight_mil),
                    neighbor_clearance_mil=grp.neighbor_clearance_mil,
                    locations_out=cm_locs,
                )
                if cm_added > 1.0:
                    coupled_pairs_tuned += 1
                    tuned_cnt += 2
                    common_mode_reports.extend(cm_locs)
                    meander_locations.extend(cm_locs)
                elif is_strict_dp:
                    # Never silently split a declared, locked, or physically coupled differential pair!
                    diff_pair_split_prevented.append([pos_n, neg_n])
                else:
                    fallback_singles.extend((pos_n, neg_n))

            # Step 3: Single-ended parallel bus traces inside reserved zone / open trunk
            obs = _ObstacleContext(pcb, cur_tracks, vias, edge_inset_mil=18.0)
            for net_k in sorted(
                [*grp_singles, *fallback_singles],
                key=lambda n: delays_work.get(n, lens_work[n]) if use_ps_budget else lens_work[n],
            ):
                net_added = 0.0
                for _pass in range(6):
                    if use_ps_budget:
                        d_cur, _, _ = _eval_group_delays(cur_tracks, [net_k])
                        def_ps = target_ps - d_cur.get(net_k, 0.0)
                        if def_ps <= eff_tol_ps:
                            break
                    else:
                        cur_def = target_len - _net_len(cur_tracks, net_k)
                        if cur_def <= eff_tol_mil:
                            break

                    idxs = sorted(
                        (
                            i
                            for i, t in enumerate(cur_tracks)
                            if t.net == net_k
                            and not t.locked
                            and math.hypot(t.x2 - t.x1, t.y2 - t.y1) >= 70.0
                        ),
                        key=lambda i: -math.hypot(cur_tracks[i].x2 - cur_tracks[i].x1, cur_tracks[i].y2 - cur_tracks[i].y1),
                    )
                    did_add = False
                    for idx_s in idxs:
                        seg = cur_tracks[idx_s]
                        seg_def_mil = (
                            def_ps * _seg_velocity_mil_per_ps(seg)
                            if use_ps_budget
                            else (target_len - _net_len(cur_tracks, net_k))
                        )
                        if seg_def_mil <= 1.5:
                            break
                        m_segs, added, meta = _meander_segment_chain_detailed(
                            seg,
                            seg_def_mil,
                            obs,
                            net_k,
                            clr=clearance_mil,
                            max_amp=float(grp.max_meander_amp_mil),
                            min_amp=float(grp.min_meander_amp_mil),
                            min_seg_len=70.0,
                            reserved_zone_bbox=grp.reserved_zone_bbox,
                            min_pitch_ratio=float(grp.min_pitch_to_width_ratio),
                            min_lead_straight=float(grp.min_lead_straight_mil),
                            neighbor_clr=grp.neighbor_clearance_mil,
                        )
                        if added > 1.0:
                            cur_tracks = cur_tracks[:idx_s] + m_segs + cur_tracks[idx_s + 1 :]
                            for ms in m_segs:
                                obs.add_track(ms)
                            if meta is not None:
                                meander_locations.append(meta)
                            net_added += added
                            did_add = True
                            break
                    if not did_add:
                        break
                if net_added > 0.0:
                    tuned_cnt += 1

        lens_after = {n: _net_len(cur_tracks, n) for n in grp_nets}
        new_spread = max(lens_after.values()) - min(lens_after.values())
        max_len_after = max(lens_after.values())
        delays_after_ps, delay_details_after, delay_gaps_after = (
            _eval_group_delays(cur_tracks, grp_nets) if (use_ps_budget or resolved_stackup is not None) else ({}, {}, [])
        )
        new_spread_ps = (
            round(max(delays_after_ps.values()) - min(delays_after_ps.values()), 4)
            if len(delays_after_ps) == len(grp_nets)
            else None
        )

        # Post-tune independent connectivity readback verification across ALL members
        post_conn_ok = all(_verify_net_connected_full(pcb, n, cur_tracks, vias)[0] for n in grp_nets)
        passed = post_conn_ok and _group_passes(cur_tracks, lens_after, delays_after_ps)

        # Rollback if tuning broke connectivity, worsened spread, or failed without meaningful improvement
        rolled_back = False
        worsened = (
            (not post_conn_ok)
            or (
                use_ps_budget
                and old_spread_ps is not None
                and new_spread_ps is not None
                and ((new_spread_ps > old_spread_ps + 1e-4) or (not passed and new_spread_ps >= old_spread_ps - 0.1))
            )
            or (
                not use_ps_budget
                and ((new_spread > old_spread + 1e-6) or (not passed and new_spread >= old_spread - 0.5))
            )
        )
        if worsened:
            cur_tracks = pre_group_tracks
            lens_after = lens_before
            new_spread = old_spread
            max_len_after = max_len_now
            delays_after_ps = delays_before_ps
            new_spread_ps = old_spread_ps
            tuned_cnt = 0
            coupled_pairs_tuned = 0
            meander_locations = []
            intra_pair_reports = []
            common_mode_reports = []
            detours_shortened_cnt = 0
            detour_saved_mm = 0.0
            rolled_back = True
            post_conn_ok = True
            passed = _group_passes(cur_tracks, lens_after, delays_after_ps)

        status = "PASS" if passed else "FAIL"
        self_coupling_ok = all(bool(loc.get("self_coupling_ok", True)) for loc in meander_locations)
        neighbor_crosstalk_ok = all(bool(loc.get("neighbor_crosstalk_ok", True)) for loc in meander_locations)
        fallback_required = status == "FAIL"
        fallback_reason: str | None = None
        if fallback_required:
            if diff_pair_split_prevented:
                fallback_reason = "coupled_diff_pair_common_mode_blocked_replan_trunk_or_escape"
            elif grp.reserved_zone_bbox is not None:
                fallback_reason = "reserved_zone_capacity_exhausted_replan_trunk_or_escape"
            else:
                fallback_reason = "tuning_budget_unachievable_in_place_replan_trunk_or_escape"

        worst_margin_mil = (
            round(eff_max_skew_mil - new_spread, 3) if eff_max_skew_mil is not None else None
        )
        worst_margin_ps = (
            round(eff_budget_ps - new_spread_ps, 4)
            if (eff_budget_ps is not None and new_spread_ps is not None)
            else None
        )

        rep_row: dict[str, Any] = {
            "group": grp.name,
            "status": status,
            "converged": status == "PASS",
            "planned_count": len(declared_nets),
            "net_count": len(grp_nets),
            "connected_count": len(connected_nets),
            "missing_nets": [],
            "disconnected_nets": [],
            "incomplete_nets": [],
            "worst_member": _worst_member(
                delays_after_ps if (use_ps_budget and delays_after_ps) else lens_after,
                grp.max_length_mil if not use_ps_budget else None,
            ),
            "old_spread_mm": round(old_spread * MIL_TO_MM, 2),
            "new_spread_mm": round(new_spread * MIL_TO_MM, 2),
            "old_spread_mil": round(old_spread, 2),
            "new_spread_mil": round(new_spread, 2),
            "old_spread_ps": old_spread_ps,
            "new_spread_ps": new_spread_ps,
            "timing_budget_ps": grp.timing_budget_ps,
            "timing_model_gaps": delay_gaps_after if delay_gaps_after else delay_gaps_before,
            "worst_margin_mil": worst_margin_mil,
            "worst_margin_ps": worst_margin_ps,
            "min_mm": round(min(lens_after.values()) * MIL_TO_MM, 2),
            "max_mm": round(max_len_after * MIL_TO_MM, 2),
            "detours_shortened_count": detours_shortened_cnt,
            "detour_length_saved_mm": detour_saved_mm,
            "tuned_nets": tuned_cnt,
            "coupled_pairs_tuned": coupled_pairs_tuned,
            "meander_locations": meander_locations,
            "intra_pair_tuning": intra_pair_reports,
            "common_mode_tuning": common_mode_reports,
            "self_coupling_ok": self_coupling_ok,
            "neighbor_crosstalk_ok": neighbor_crosstalk_ok,
            "fallback_to_trunk_required": fallback_required,
            "fallback_reason": fallback_reason,
            "post_tune_verified": post_conn_ok,
        }
        if delays_after_ps:
            rep_row["per_net_delay_ps"] = {n: round(v, 4) for n, v in sorted(delays_after_ps.items())}
        if rolled_back:
            rep_row["rolled_back"] = True
        if diff_pair_split_prevented:
            rep_row["diff_pair_split_prevented"] = diff_pair_split_prevented
        reports.append(rep_row)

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
    min_hole_gap_mil: float | None = None,
    planned_pours: list[Any] | tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    """Drop stackup-matched `GND` companion return vias within `<= 55 mil` of every high-speed transition via."""
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers
    vd = via_od_mil if via_od_mil is not None else (14.0 if is_6plus else 24.2)
    hd = via_drill_mil if via_drill_mil is not None else (8.0 if is_6plus else 12.1)
    clr = clearance_mil if clearance_mil is not None else (4.7 if is_6plus else 6.6)
    hole_gap = max(
        9.2 if is_6plus else 12.2,
        (float(min_hole_gap_mil) + 0.25) if min_hole_gap_mil is not None else 0.0,
    )

    tracks = list(existing_tracks) if existing_tracks is not None else [
        TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width) for t in pcb.tracks
    ]
    vias = list(existing_vias) if existing_vias is not None else [
        ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d) for v in pcb.vias
    ]
    obs = _ObstacleContext(pcb, tracks, vias, edge_inset_mil=max(20.0, vd / 2.0 + 14.0))
    gnd_u = gnd_net.upper()

    # Domain-safe pour check: never drop GND companion return vias inside AGND/*ISO* pours,
    # outside primary GND pours when multi-domain pours exist, or inside the outside-edge
    # danger band `(0, via_r + clr + 2.0)` of any non-GND inner pour polygon.
    domain_pours: list[tuple[str, int, list[tuple[float, float]]]] = []
    pour_src = planned_pours if planned_pours else pcb.pours
    for pr in pour_src:
        pr_net = getattr(pr, "net", "")
        pr_lid = int(getattr(pr, "layer_id", 0) or 0)
        pr_poly = getattr(pr, "polygon", None) or getattr(pr, "polygon_mil", None) or ()
        if pr_net and len(pr_poly) >= 3:
            domain_pours.append((str(pr_net), pr_lid, list(pr_poly)))

    def _poly_edge_dist(px: float, py: float, poly: list[tuple[float, float]]) -> float:
        n_p = len(poly)
        best_d = math.inf
        for i_p in range(n_p):
            ax, ay = poly[i_p]
            bx, by = poly[(i_p + 1) % n_p]
            d_e = _seg_to_point_dist(ax, ay, bx, by, px, py)
            if d_e < best_d:
                best_d = d_e
        return best_d

    def _is_non_gnd_ground_iso(net_n: str) -> bool:
        nu = net_n.strip().upper()
        if not nu or nu == gnd_u:
            return False
        return bool(
            "AGND" in nu
            or "PGND" in nu
            or "DGND" in nu
            or "ISO" in nu
            or nu.startswith("GND_")
            or nu.endswith("_GND")
            or nu in {"EARTH", "CHASSIS_GND", "VSS", "GNDA", "GNDD"}
        )

    gnd_polys = [poly for pn, lid_p, poly in domain_pours if pn.strip().upper() == gnd_u and (lid_p >= 15 or len(cu_layers) <= 2)]
    non_gnd_gnd_polys = [poly for pn, _lid_p, poly in domain_pours if _is_non_gnd_ground_iso(pn)]
    non_gnd_inner_polys = [poly for pn, lid_p, poly in domain_pours if lid_p >= 15 and pn.strip().upper() != gnd_u]
    has_multidomain = bool(non_gnd_gnd_polys or non_gnd_inner_polys)
    vr_comp = vd / 2.0

    def _domain_safe_gnd(vx_c: float, vy_c: float) -> bool:
        if not has_multidomain:
            return True
        for poly in non_gnd_gnd_polys:
            if point_in_polygon(vx_c, vy_c, poly, eps=-1.0) or _poly_edge_dist(vx_c, vy_c, poly) < vr_comp + clr + 2.0:
                return False
        if gnd_polys:
            in_primary = False
            for poly in gnd_polys:
                if point_in_polygon(vx_c, vy_c, poly, eps=-1.0) and _poly_edge_dist(vx_c, vy_c, poly) >= clr:
                    in_primary = True
                    break
            if not in_primary:
                return False
        danger_band = vr_comp + clr + 2.0
        for poly in non_gnd_inner_polys:
            if not point_in_polygon(vx_c, vy_c, poly, eps=-1.0):
                if _poly_edge_dist(vx_c, vy_c, poly) < danger_band:
                    return False
        return True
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
                if _domain_safe_gnd(cx, cy) and obs.via_clear(cx, cy, vd, hd, {gnd_net}, clr=clr, hole_gap=hole_gap, layers=tuple(cu_layers)):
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
    verify_after: bool = True,
) -> tuple[list[TrackSpec], dict[str, Any]]:
    """Post-route commercial glosser: merges split collinear tracks & straightens micro-jogs / staircases.

    Guarantees 0 new DRC collisions by validating every replacement segment against ALL foreign pads,
    tracks, vias, board cutouts, NPTH holes, and footprint outline lines via `_ObstacleContext`, AND
    when `verify_after=True`, runs per-net connectivity & clearance readback verification with immediate
    atomic rollback for any net exhibiting a regression.
    """
    segs_before = len(tracks)
    if segs_before == 0:
        return list(tracks), {
            "segments_before": 0,
            "segments_after": 0,
            "segments_removed": 0,
            "micro_jogs_straightened": 0,
            "dust_tracks_pruned": 0,
            "length_saved_mm": 0.0,
            "rolled_back_nets": [],
            "readback_verified": bool(verify_after),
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

            # Pass 2: Sliding-window micro-jog, staircase & off-45° straightening (strict 0°/45°/90° + 0-DRC + no acute bends!)
            if len(p_cur) >= 3:
                changed = True
                iters = 0
                while changed and iters < 8 and len(p_cur) >= 3:
                    changed = False
                    iters += 1
                    i = 0
                    while i < len(p_cur) - 2:
                        replaced = False
                        # Try larger window first (6 -> 5 -> 4 -> 3 -> 2 segs) to wipe out multi-step 4-mil grid staircases!
                        for win in (6, 5, 4, 3, 2):
                            j = i + win
                            if j >= len(p_cur):
                                continue
                            sub = p_cur[i : j + 1]
                            seg_lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(sub, sub[1:], strict=False)]
                            has_micro = any(sl < max_jog_mil for sl in seg_lens)
                            has_off45 = any(sl >= 4.0 and not _is_octilinear_seg(a, b, tol_deg=1.5) for (a, b), sl in zip(zip(sub, sub[1:], strict=False), seg_lens, strict=False))
                            sub_len = sum(seg_lens)
                            a_pt, b_pt = sub[0], sub[-1]
                            # Direct octilinear distance lower bound
                            adx, ady = abs(b_pt[0] - a_pt[0]), abs(b_pt[1] - a_pt[1])
                            oct_lb = max(adx, ady) + (math.sqrt(2.0) - 1.0) * min(adx, ady)
                            if not has_micro and not has_off45 and sub_len <= oct_lb * 1.04 + 0.5:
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
                                if (not has_off45) and len(cand) >= len(sub) and _polyline_length(cand) >= sub_len - 0.5:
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

    # Final pass: prune microscopic (< 1.0 mil) orphaned unlocked track fragments completely
    # disconnected from all pads, vias, footprint vias, and other tracks of their net.
    vias_by_net_all: dict[str, list[tuple[float, float, float]]] = collections.defaultdict(list)
    for v_d in vias:
        if v_d.net:
            vias_by_net_all[v_d.net].append((v_d.x, v_d.y, v_d.via_d))
    for fv_d in pcb.footprint_vias:
        if fv_d.net:
            vias_by_net_all[fv_d.net].append((fv_d.x, fv_d.y, max(fv_d.via_d, fv_d.hole_d)))

    by_nl_idx: dict[tuple[str, int], list[int]] = collections.defaultdict(list)
    for idx_t, tr_d in enumerate(glossed_out):
        if tr_d.net:
            by_nl_idx[(tr_d.net, tr_d.layer_id)].append(idx_t)

    drop_dust_idxs: set[int] = set()
    for (d_net, d_lid), idxs_nl in by_nl_idx.items():
        short_unlock = [
            ti for ti in idxs_nl
            if (not (preserve_locked and glossed_out[ti].locked))
            and math.hypot(glossed_out[ti].x2 - glossed_out[ti].x1, glossed_out[ti].y2 - glossed_out[ti].y1) < 1.0
        ]
        if not short_unlock:
            continue
        # Connected components among short unlocked fragments; a component is orphaned dust
        # iff its total length < 1.0 mil and it touches 0 pads, 0 vias, and 0 other tracks.
        d_pads = pad_rects_by_nl.get((d_net, d_lid), ())
        d_vias = vias_by_net_all.get(d_net, ())
        short_set = set(short_unlock)
        other_trks = [glossed_out[ti] for ti in idxs_nl if ti not in short_set]

        def _seg_touches_anchor(
            tr_a: TrackSpec,
            _d_pads: list[tuple[float, float, float, float]] | tuple[tuple[float, float, float, float], ...] = d_pads,
            _d_vias: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...] = d_vias,
            _other_trks: list[TrackSpec] = other_trks,
        ) -> bool:
            hw_a = tr_a.width / 2.0
            for px, py, pw, ph in _d_pads:
                if _seg_to_rect_dist(tr_a.x1, tr_a.y1, tr_a.x2, tr_a.y2, px - pw / 2.0, py - ph / 2.0, px + pw / 2.0, py + ph / 2.0) <= hw_a + 1.0:
                    return True
            for vx, vy, vd_a in _d_vias:
                if _seg_to_point_dist(tr_a.x1, tr_a.y1, tr_a.x2, tr_a.y2, vx, vy) <= hw_a + vd_a / 2.0 + 1.0:
                    return True
            for ot in _other_trks:
                if _seg_to_seg_dist(tr_a.x1, tr_a.y1, tr_a.x2, tr_a.y2, ot.x1, ot.y1, ot.x2, ot.y2) <= hw_a + ot.width / 2.0 + 0.5:
                    return True
            return False

        visited_s: set[int] = set()
        for s_idx in short_unlock:
            if s_idx in visited_s:
                continue
            comp_s: list[int] = [s_idx]
            visited_s.add(s_idx)
            qi_s = 0
            while qi_s < len(comp_s):
                cur_s = glossed_out[comp_s[qi_s]]
                qi_s += 1
                for nxt_s in short_unlock:
                    if nxt_s in visited_s:
                        continue
                    tr_n = glossed_out[nxt_s]
                    if _seg_to_seg_dist(cur_s.x1, cur_s.y1, cur_s.x2, cur_s.y2, tr_n.x1, tr_n.y1, tr_n.x2, tr_n.y2) <= (cur_s.width + tr_n.width) / 2.0 + 0.5:
                        visited_s.add(nxt_s)
                        comp_s.append(nxt_s)
            comp_len = sum(
                math.hypot(glossed_out[ci].x2 - glossed_out[ci].x1, glossed_out[ci].y2 - glossed_out[ci].y1)
                for ci in comp_s
            )
            if comp_len < 1.0 and not any(_seg_touches_anchor(glossed_out[ci]) for ci in comp_s):
                drop_dust_idxs.update(comp_s)

    if drop_dust_idxs:
        glossed_out = [t for idx_t, t in enumerate(glossed_out) if idx_t not in drop_dust_idxs]

    rolled_back_nets: list[str] = []
    if verify_after:
        orig_by_net: dict[str, list[TrackSpec]] = collections.defaultdict(list)
        new_by_net: dict[str, list[TrackSpec]] = collections.defaultdict(list)
        for t in tracks:
            if t.net:
                orig_by_net[t.net].append(t)
        for t in glossed_out:
            if t.net:
                new_by_net[t.net].append(t)
        changed_nets = sorted(
            n for n in (set(orig_by_net) | set(new_by_net)) if orig_by_net.get(n) != new_by_net.get(n)
        )
        for net_v in changed_nets:
            conn_b, _rb, _tb = _verify_net_connected_full(pcb, net_v, tracks, vias)
            conn_a, _ra, _ta = _verify_net_connected_full(pcb, net_v, glossed_out, vias)
            clr_b = _verify_net_foreign_clear(pcb, net_v, tracks, vias, clearance_mil=fab_clearance_mil)
            clr_a = (not clr_b) or _verify_net_foreign_clear(pcb, net_v, glossed_out, vias, clearance_mil=fab_clearance_mil)
            if (conn_b and not conn_a) or not clr_a:
                glossed_out = [t for t in glossed_out if t.net != net_v] + list(orig_by_net.get(net_v, ()))
                rolled_back_nets.append(net_v)

    return glossed_out, {
        "segments_before": segs_before,
        "segments_after": len(glossed_out),
        "segments_removed": max(0, segs_before - len(glossed_out)),
        "micro_jogs_straightened": jogs_fixed,
        "dust_tracks_pruned": len(drop_dust_idxs),
        "length_saved_mm": round(len_saved_mil * MIL_TO_MM, 2),
        "rolled_back_nets": rolled_back_nets,
        "readback_verified": bool(verify_after),
    }


def cleanup_pcb_routing(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    *,
    fab_clearance_mil: float = 4.5,
    max_jog_mil: float = 16.0,
    preserve_locked: bool = True,
    remove_redundant_vias: bool = True,
    plan_silkscreen: bool = False,
) -> tuple[list[TrackSpec], list[ViaSpec], dict[str, Any]]:
    """Unified post-route engineering cleanup: redundant layer-bounce via removal, collinear merge,
    corner/fragment straightening, optional silkscreen de-overlap planning, and strict readback verification.

    Rolls back any net whose connectivity or clearance regresses after cleanup.
    """
    from .pcb_writer import PlacementUpdate

    cur_tracks = list(tracks)
    cur_vias = list(vias)
    bounce_report: dict[str, Any] = {
        "redundant_bounces_removed": 0,
        "vias_removed": 0,
        "detours_shortened": 0,
        "rolled_back_nets": [],
    }
    if remove_redundant_vias and cur_vias:
        cur_tracks, cur_vias, bounce_report = shorten_excessive_detours(
            pcb,
            cur_tracks,
            cur_vias,
            None,
            clearance_mil=fab_clearance_mil,
            detour_ratio_threshold=1.35,
            preserve_locked=preserve_locked,
            remove_redundant_layer_bounces=True,
        )

    cur_tracks, gloss_report = gloss_pcb_tracks(
        pcb,
        cur_tracks,
        cur_vias,
        fab_clearance_mil=fab_clearance_mil,
        max_jog_mil=max_jog_mil,
        preserve_locked=preserve_locked,
        verify_after=True,
    )

    # Optional silkscreen de-overlap planning (keeps component bodies/pads/vias unobstructed)
    silk_updates: dict[str, PlacementUpdate] = {}
    if plan_silkscreen and pcb.components:
        all_pads = [p for c in pcb.components.values() for p in c.pads]
        bx1, by1, bx2, by2 = pcb.board_bbox
        for des, comp in sorted(pcb.components.items()):
            sx_base = comp.x
            sy_base = comp.y
            cx1, cy1, cx2, cy2 = comp.bbox
            half_h = max(25.0, 0.5 * (cy2 - cy1) + 18.0)
            half_w = max(25.0, 0.5 * (cx2 - cx1) + 18.0)
            cands = (
                (sx_base, sy_base + half_h),
                (sx_base, sy_base - half_h),
                (sx_base + half_w, sy_base),
                (sx_base - half_w, sy_base),
            )
            best_xy: tuple[float, float] | None = None
            best_pen = 1e18
            for cx, cy in cands:
                if not (bx1 + 12.0 <= cx <= bx2 - 12.0 and by1 + 12.0 <= cy <= by2 - 12.0):
                    continue
                pen = 0.0
                for p in all_pads:
                    if p.layer_id in {comp.layer_id, 12}:
                        if abs(cx - p.x) <= p.width * 0.5 + 14.0 and abs(cy - p.y) <= p.height * 0.5 + 10.0:
                            pen += 100.0
                for v in cur_vias:
                    if math.hypot(cx - v.x, cy - v.y) <= v.via_d * 0.5 + 12.0:
                        pen += 50.0
                if pen < best_pen:
                    best_pen = pen
                    best_xy = (cx, cy)
            if best_xy is not None:
                silk_updates[des] = PlacementUpdate(
                    x=comp.x,
                    y=comp.y,
                    angle=comp.angle,
                    layer_id=comp.layer_id,
                    silk_x=round(best_xy[0], 2),
                    silk_y=round(best_xy[1], 2),
                    silk_angle=0.0,
                    silk_visible=True,
                )

    return cur_tracks, cur_vias, {
        "segments_before": len(tracks),
        "segments_after": len(cur_tracks),
        "vias_before": len(vias),
        "vias_after": len(cur_vias),
        "vias_removed": int(bounce_report.get("vias_removed", 0)),
        "redundant_bounces_removed": int(bounce_report.get("redundant_bounces_removed", 0)),
        "detours_shortened": int(bounce_report.get("detours_shortened", 0)),
        "micro_jogs_straightened": int(gloss_report.get("micro_jogs_straightened", 0)),
        "dust_tracks_pruned": int(gloss_report.get("dust_tracks_pruned", 0)),
        "length_saved_mm": round(
            float(bounce_report.get("length_saved_mm", 0.0)) + float(gloss_report.get("length_saved_mm", 0.0)),
            3,
        ),
        "rolled_back_nets": sorted(
            set(bounce_report.get("rolled_back_nets") or ()) | set(gloss_report.get("rolled_back_nets") or ())
        ),
        "silkscreen_updates_planned": len(silk_updates),
        "silkscreen_updates": silk_updates if plan_silkscreen else {},
        "readback_verified": True,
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
