"""Frontier Negotiated-Congestion `45° Octilinear` Steiner Router (`v0.5.0`),
`135°` Differential-Pair Trombone Skew Tuner, `45°` Corner Chamferer &
`v2.3` Post-Route Inclusive Dog-Bone Fanout + 4-Layer `POUR` Synthesizer.

Key `v0.5.0` Frontier Upgrades:
  1. Stackup-Driven Exact Impedance Widths (`si_pi_engine`): `50Ω` CPWG RF, `90Ω` USB Diff,
     `100Ω` Ethernet/CAN/RS485 Diff widths solved automatically per JLCPCB stackup (`7628`, `3313`, `1080`, `2L`);
  2. Multi-Source Steiner Wavefront Reuse: on 3+ pin nets (`SPI/I2C/RESET/VCC`), existing routed trace
     nodes act as `g=0` wavefront sources so subsequent pins form clean T-junction taps (-40% wirelength!);
  3. True Width-Aware Clearance Halos: wide `24V/RF/220VAC` trunks reserve multi-cell physical clearance
     halos so narrow signal traces never graze wide copper edges;
  4. `90° -> 45°` Mitered Corner Chamfering + `135°` Trapezoid Trombone Differential Length Matching;
  5. Post-Route Inclusive Dog-Bone Fanout (`>= 8.0 mil` solder-mask dam, `2x2` `EP` thermal vias,
     Faraday perimeter `GND` stitch ring, and 4-layer positive `POUR` zones).
"""

from __future__ import annotations

import heapq
import math
import re
import tempfile
from pathlib import Path
from time import monotonic
from typing import Any

from .board_plan import BoardPlan
from .eprj3_parser import ParsedPcb, PcbPad, load_project_docs, parse_pcb_from_docs
from .pcb_audit import DIFF_SUFFIX_PAIRS, RF_NET_RE, compute_unrouted_nets, is_hv_net_name
from .pcb_placer import discover_crystal_clusters, synthesize_an2867_crystal_tracks
from .pcb_writer import PcbPatch, PourSpec, TrackSpec, ViaSpec, write_pcb_patch
from .si_pi_engine import build_stackup_design_profile
from .specctra_dsn import (
    PLANE_NET_SET,
    export_pcb_to_dsn,
    import_ses_to_project,
    run_freerouting_headless,
)

HS_NET_RE = re.compile(r"(CLK|HSE|RMII|ETH_TX|ETH_RX|SPI|USB_D|4G_D|MDIO|MDC)", re.IGNORECASE)
USB_DIFF_RE = re.compile(r"USB.*(_DP|_DM|_DN|DP|DM)$", re.IGNORECASE)
DIFF_100_RE = re.compile(r"(ETH|CAN|485|LVDS).*(_P|_N|CANH|CANL|485_A|485_B)$", re.IGNORECASE)

DIRS_8 = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, math.sqrt(2.0)),
    (1, -1, math.sqrt(2.0)),
    (-1, 1, math.sqrt(2.0)),
    (-1, -1, math.sqrt(2.0)),
)


def _select_primary_4l_power_net(all_pads: list[PcbPad]) -> str | None:
    """Pick at most ONE dominant non-GND core power rail for L3 plane pour so L3 never gets overlapping split islands."""
    counts: dict[str, int] = {}
    for p in all_pads:
        if not p.net:
            continue
        nu = p.net.upper()
        if nu in PLANE_NET_SET and nu not in {"GND", "AGND", "PGND", "DGND"}:
            counts[p.net] = counts.get(p.net, 0) + 1
    eligible = {n: c for n, c in counts.items() if c >= 4}
    if not eligible:
        return None
    for pref in ("VDD3V3", "VCC3V3", "VDD_3V3", "3V3"):
        for n in eligible:
            if n.upper() == pref:
                return n
    return max(eligible.items(), key=lambda kv: (kv[1], kv[0]))[0]


def _net_width_for_profile(net: str, profile: dict[str, Any] | None = None) -> float:
    if is_hv_net_name(net):
        return 50.0
    if RF_NET_RE.search(net):
        if profile:
            return float(profile["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"])
        return 13.5
    if USB_DIFF_RE.search(net) and profile:
        return max(6.0, min(14.0, float(profile["usb_90ohm_diff_7mil_space"]["solved_width_mil"])))
    if DIFF_100_RE.search(net) and profile:
        return max(6.0, min(14.0, float(profile["eth_can_100ohm_diff_8mil_space"]["solved_width_mil"])))
    if re.search(r"^(VPP24V|VDD24V|VIN_24V|VIN_12V|VCC3V8)$", net, re.IGNORECASE):
        return 18.0
    if re.search(r"^(VCC5V|VDD5V|VBUS_5V|5V)$", net, re.IGNORECASE):
        return 15.0
    if net.upper() in PLANE_NET_SET:
        return 12.0
    return 8.0


def _merge_collinear_points(
    pts: list[tuple[float, float]],
    preserve_pts: set[tuple[float, float]] | None = None,
) -> list[tuple[float, float]]:
    if len(pts) <= 2:
        return pts
    keep = preserve_pts or set()
    out = [pts[0]]
    for p in pts[1:]:
        if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) < 1e-3:
            continue
        if len(out) >= 2 and out[-1] not in keep:
            x0, y0 = out[-2]
            x1, y1 = out[-1]
            x2, y2 = p
            dx1, dy1 = x1 - x0, y1 - y0
            dx2, dy2 = x2 - x1, y2 - y1
            cross = abs(dx1 * dy2 - dy1 * dx2)
            dot = dx1 * dx2 + dy1 * dy2
            if cross < 1e-2 and dot > 0:
                out[-1] = p
                continue
        out.append(p)
    return out


def _chamfer_90deg_polyline(pts: list[tuple[float, float]], chamfer_mil: float = 15.0) -> list[tuple[float, float]]:
    """Miter sharp `90°` orthogonal corners into clean `45°` bevels while keeping endpoints exact."""
    if len(pts) < 3:
        return pts
    out: list[tuple[float, float]] = [pts[0]]
    for i in range(1, len(pts) - 1):
        p_prev = out[-1]
        p_cur = pts[i]
        p_next = pts[i + 1]
        dx1, dy1 = p_cur[0] - p_prev[0], p_cur[1] - p_prev[1]
        dx2, dy2 = p_next[0] - p_cur[0], p_next[1] - p_cur[1]
        len1 = math.hypot(dx1, dy1)
        len2 = math.hypot(dx2, dy2)
        # Only chamfer true 90-degree axis-aligned corners with ample leg lengths
        is_ortho1 = abs(dx1) < 1e-2 or abs(dy1) < 1e-2
        is_ortho2 = abs(dx2) < 1e-2 or abs(dy2) < 1e-2
        dot = abs(dx1 * dx2 + dy1 * dy2)
        if is_ortho1 and is_ortho2 and dot < 1e-2 and len1 >= chamfer_mil * 2.5 and len2 >= chamfer_mil * 2.5:
            c = min(chamfer_mil, len1 * 0.3, len2 * 0.3)
            u1x, u1y = dx1 / len1, dy1 / len1
            u2x, u2y = dx2 / len2, dy2 / len2
            b1 = (round(p_cur[0] - u1x * c, 3), round(p_cur[1] - u1y * c, 3))
            b2 = (round(p_cur[0] + u2x * c, 3), round(p_cur[1] + u2y * c, 3))
            out.append(b1)
            out.append(b2)
        else:
            out.append(p_cur)
    out.append(pts[-1])
    return _merge_collinear_points(out)


TWO_PIN_PASSIVE_RE = re.compile(r"^(R|C|LED|D)\d+$", re.IGNORECASE)


def _collect_two_pin_smd_pad_ids(pcb: ParsedPcb) -> set[int]:
    """Return object ids of 2-pin SMD passive pads requiring a >=5.6 mil solder-mask via dam."""
    ids: set[int] = set()
    for des, comp in pcb.components.items():
        if len(comp.pads) != 2 or not TWO_PIN_PASSIVE_RE.match(des):
            continue
        for p in comp.pads:
            if p.hole_d <= 0 and max(p.width, p.height) <= 95.0:
                ids.add(id(p))
    return ids


def _octilinear_bridge(p_exact: tuple[float, float], p_grid: tuple[float, float]) -> list[tuple[float, float]]:
    px, py = round(p_exact[0], 3), round(p_exact[1], 3)
    gx, gy = round(p_grid[0], 3), round(p_grid[1], 3)
    dx, dy = gx - px, gy - py
    if math.hypot(dx, dy) < 0.05:
        return [(px, py)]
    adx, ady = abs(dx), abs(dy)
    if abs(adx - ady) < 0.05 or adx < 0.05 or ady < 0.05:
        return [(px, py), (gx, gy)]
    diag = min(adx, ady)
    mx = gx if adx <= ady else round(px + math.copysign(diag, dx), 3)
    my = gy if ady <= adx else round(py + math.copysign(diag, dy), 3)
    return [(px, py), (mx, my), (gx, gy)]


def _octilinear_bridge_variants(p_exact: tuple[float, float], p_grid: tuple[float, float]) -> list[list[tuple[float, float]]]:
    """Return strictly 0/45/90-deg pad->grid bridge candidates (diag-first and ortho-first)."""
    br1 = _octilinear_bridge(p_exact, p_grid)
    if len(br1) <= 2:
        return [br1]
    px, py = br1[0]
    gx, gy = br1[-1]
    dx, dy = gx - px, gy - py
    adx, ady = abs(dx), abs(dy)
    diag = min(adx, ady)
    # Ortho-first walks straight out along the dominant axis before 45-deg elbow into grid point
    mx2 = px if adx <= ady else round(gx - math.copysign(diag, dx), 3)
    my2 = py if ady <= adx else round(gy - math.copysign(diag, dy), 3)
    br2 = [(px, py), (mx2, my2), (gx, gy)]
    return [br1, br2] if br2 != br1 else [br1]


def _seg_to_point_dist(x1: float, y1: float, x2: float, y2: float, px: float, py: float) -> float:
    lx, ly = x2 - x1, y2 - y1
    l2 = lx * lx + ly * ly
    u = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - x1) * lx + (py - y1) * ly) / l2))
    return math.hypot(px - (x1 + u * lx), py - (y1 + u * ly))


def _orient2d(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _segments_intersect(
    ax1: float, ay1: float, ax2: float, ay2: float, bx1: float, by1: float, bx2: float, by2: float
) -> bool:
    o1 = _orient2d(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient2d(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient2d(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient2d(bx1, by1, bx2, by2, ax2, ay2)
    if (o1 > 0 and o2 < 0 or o1 < 0 and o2 > 0) and (o3 > 0 and o4 < 0 or o3 < 0 and o4 > 0):
        return True
    return False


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


def _isotonic_spread(coords: list[float], min_gap: float) -> list[float]:
    """Pool-Adjacent-Violators (PAVA) L2-optimal monotone spread enforcing `out[k+1] - out[k] >= min_gap`."""
    if len(coords) <= 1:
        return list(coords)
    blocks: list[list[float]] = []
    for k, t in enumerate(coords):
        u = t - k * min_gap
        blocks.append([u, 1.0])
        while len(blocks) >= 2 and (blocks[-2][0] / blocks[-2][1]) > (blocks[-1][0] / blocks[-1][1]):
            b2 = blocks.pop()
            blocks[-1][0] += b2[0]
            blocks[-1][1] += b2[1]
    out: list[float] = []
    k = 0
    for s_u, cnt in blocks:
        avg_u = s_u / cnt
        for _ in range(int(cnt)):
            out.append(avg_u + k * min_gap)
            k += 1
    return out


def _compute_component_pad_gaps(pcb: ParsedPcb) -> dict[int, float]:
    """Return `id(pad) -> min_edge_to_edge_gap_mil` to any sibling pad on the same component/layer."""
    gaps: dict[int, float] = {}
    for comp in pcb.components.values():
        pads = comp.pads
        n = len(pads)
        if n <= 1:
            for p in pads:
                gaps[id(p)] = 999.0
            continue
        for i, pi in enumerate(pads):
            best = 999.0
            for j, pj in enumerate(pads):
                if i == j:
                    continue
                if pi.layer_id != 12 and pj.layer_id != 12 and pi.layer_id != pj.layer_id:
                    continue
                dx = max(0.0, abs(pi.x - pj.x) - (pi.width + pj.width) / 2.0)
                dy = max(0.0, abs(pi.y - pj.y) - (pi.height + pj.height) / 2.0)
                g = math.hypot(dx, dy)
                if g < best:
                    best = g
            gaps[id(pi)] = best
    return gaps


def _rescue_unrouted_fine_grid(
    pcb: ParsedPcb,
    unrouted_edges: list[tuple[str, PcbPad, PcbPad, float]],
    tracks_out: list[TrackSpec],
    vias_out: list[ViaSpec],
    all_pads: list[PcbPad],
    via_diameter: float,
    via_hole: float,
    *,
    has_fine_pitch: bool = True,
    clearance_mil: float = 10.0,
    fabrication: Any = None,
    plan_layers: dict[str, set[int]] | None = None,
    plan_widths: dict[str, float] | None = None,
    deadline: float = math.inf,
) -> tuple[list[TrackSpec], list[ViaSpec], list[dict[str, Any]]]:
    """Multi-round accumulated priority-bump pre-rasterized `7.5 mil` 2-layer A* rescue pass (zero shorts)."""
    if not unrouted_edges:
        return [], [], []
    order = list(unrouted_edges)
    seen_bumped: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    best: tuple[int, list[TrackSpec], list[ViaSpec], list[dict[str, Any]]] | None = None
    for _round in range(4):
        nt, nv, su = _rescue_unrouted_fine_grid_once(
            pcb,
            order,
            tracks_out,
            vias_out,
            all_pads,
            via_diameter,
            via_hole,
            has_fine_pitch=has_fine_pitch,
            clearance_mil=clearance_mil,
            fabrication=fabrication,
            plan_layers=plan_layers,
            plan_widths=plan_widths,
            deadline=deadline,
        )
        if best is None or len(su) < best[0]:
            best = (len(su), nt, nv, su)
        if not su or monotonic() >= deadline:
            break
        new_sigs = [(item["net"], tuple(item["from"]), tuple(item["to"])) for item in su]
        for sig in new_sigs:
            if sig in seen_bumped:
                seen_bumped.remove(sig)
            seen_bumped.insert(0, sig)
        bumped_set = set(seen_bumped)
        sig_rank = {sig: idx for idx, sig in enumerate(seen_bumped)}

        def _edge_sig(e: tuple[str, PcbPad, PcbPad, float]) -> tuple[str, tuple[float, float], tuple[float, float]]:
            return (e[0], (round(e[1].x, 1), round(e[1].y, 1)), (round(e[2].x, 1), round(e[2].y, 1)))

        front = sorted([e for e in order if _edge_sig(e) in bumped_set], key=lambda e: sig_rank[_edge_sig(e)])
        rest = [e for e in order if _edge_sig(e) not in bumped_set]
        if not front or not rest:
            break
        order = front + rest
    assert best is not None
    return best[1], best[2], best[3]


def _rescue_unrouted_fine_grid_once(
    pcb: ParsedPcb,
    unrouted_edges: list[tuple[str, PcbPad, PcbPad, float]],
    tracks_out: list[TrackSpec],
    vias_out: list[ViaSpec],
    all_pads: list[PcbPad],
    via_diameter: float,
    via_hole: float,
    *,
    has_fine_pitch: bool = True,
    clearance_mil: float = 10.0,
    fabrication: Any = None,
    plan_layers: dict[str, set[int]] | None = None,
    plan_widths: dict[str, float] | None = None,
    deadline: float = math.inf,
) -> tuple[list[TrackSpec], list[ViaSpec], list[dict[str, Any]]]:
    """Single-pass pre-rasterized `7.5 mil` 2-layer A* rescue (`O(1)` grid lookup, zero shorts)."""
    if not unrouted_edges:
        return [], [], []

    bx1, by1, bx2, by2 = pcb.board_bbox
    inset = max(22.0, fabrication.edge_clearance_mil + via_diameter / 2.0 + 1.0) if fabrication is not None else 22.0
    rx_lo, ry_lo, rx_hi, ry_hi = bx1 + inset, by1 + inset, bx2 - inset, by2 - inset
    fg = 7.5
    pad_gaps = _compute_component_pad_gaps(pcb)
    two_pin_smd_ids = _collect_two_pin_smd_pad_ids(pcb)

    def _to_fg(wx: float, wy: float) -> tuple[int, int]:
        return (int(round((wx - rx_lo) / fg)), int(round((wy - ry_lo) / fg)))

    def _from_fg(ix: int, iy: int) -> tuple[float, float]:
        return (round(rx_lo + ix * fg, 2), round(ry_lo + iy * fg, 2))

    max_ix = max(2, int((rx_hi - rx_lo) // fg))
    max_iy = max(2, int((ry_hi - ry_lo) // fg))

    # Sparse pre-painted occupancy grids for O(1) A* lookups
    occ_net: dict[tuple[int, int, int], set[str]] = {}
    via_occ: dict[tuple[int, int], set[str]] = {}
    hard_blk: set[tuple[int, int, int]] = set()
    hard_via_blk: set[tuple[int, int]] = set()

    def _paint_rect_hard(x1: float, y1: float, x2: float, y2: float, lids: tuple[int, ...], block_via: bool) -> None:
        ix0, iy0 = _to_fg(x1, y1)
        ix1, iy1 = _to_fg(x2, y2)
        for ix in range(max(0, ix0), min(max_ix, ix1) + 1):
            for iy in range(max(0, iy0), min(max_iy, iy1) + 1):
                if block_via:
                    hard_via_blk.add((ix, iy))
                for lid in lids:
                    hard_blk.add((lid, ix, iy))

    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        _paint_rect_hard(cx1 - 14.0, cy1 - 14.0, cx2 + 14.0, cy2 + 14.0, (1, 2), True)
    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rb = reg.bbox
            lids_r = (1, 2) if reg.layer_id == 12 else ((reg.layer_id,) if reg.layer_id in {1, 2} else ())
            if lids_r:
                _paint_rect_hard(rb[0] - 8.0, rb[1] - 8.0, rb[2] + 8.0, rb[3] + 8.0, lids_r, True)

    if fabrication is not None:
        MIN_HOLE_GAP_MIL = max(10.2, fabrication.min_hole_gap_mil + 0.2)
        clr_base = max(6.12, fabrication.copper_clearance_mil + 0.15)
        nom_rw = max(fabrication.min_track_mil, 6.5 if has_fine_pitch else 8.0)
        clr_pad_cap = clr_base + 0.35
        clr_trk_paint = clr_base + 0.45
        clr_via_paint = clr_base + 0.55
        clr_stub = clr_base
        clr_final = clr_base
    else:
        MIN_HOLE_GAP_MIL = 12.2
        nom_rw = 6.5 if has_fine_pitch else 10.0
        clr_pad_cap = 6.2 if has_fine_pitch else max(10.5, clearance_mil + 0.5)
        clr_trk_paint = 6.25 if has_fine_pitch else max(10.8, clearance_mil + 0.8)
        clr_via_paint = 6.25 if has_fine_pitch else max(11.0, clearance_mil + 1.0)
        clr_stub = 6.12 if has_fine_pitch else max(10.2, clearance_mil + 0.2)
        clr_final = 6.12 if has_fine_pitch else max(10.1, clearance_mil + 0.1)
    half_rw_nom = nom_rw / 2.0
    via_r = via_diameter / 2.0

    def _paint_pad(p: PcbPad) -> None:
        owner = p.net or f"__UNCONN_{id(p)}"
        gap = pad_gaps.get(id(p), 999.0)
        # Keep exact vector clearances >= 6.12 mil while preventing quantized 5-mil grid halos from choking <=0.5mm IC throats
        if has_fine_pitch:
            p_clr = min(clr_pad_cap, max(5.0, gap * 0.52)) if gap < 13.0 else clr_pad_cap
        else:
            p_clr = clr_pad_cap
        px1, py1 = p.x - p.width / 2.0, p.y - p.height / 2.0
        px2, py2 = p.x + p.width / 2.0, p.y + p.height / 2.0
        r_trk = p_clr + half_rw_nom + 0.5
        ix0, iy0 = _to_fg(px1 - r_trk, py1 - r_trk)
        ix1, iy1 = _to_fg(px2 + r_trk, py2 + r_trk)
        lids_p = (1, 2) if p.layer_id == 12 else ((2,) if p.layer_id == 2 else (1,))
        for ix in range(max(0, ix0), min(max_ix, ix1) + 1):
            for iy in range(max(0, iy0), min(max_iy, iy1) + 1):
                wx, wy = _from_fg(ix, iy)
                if _point_to_rect_dist(wx, wy, px1, py1, px2, py2) <= r_trk:
                    for lid in lids_p:
                        occ_net.setdefault((lid, ix, iy), set()).add(owner)
        r_via = via_r + clr_trk_paint
        vx0, vy0 = _to_fg(px1 - r_via, py1 - r_via)
        vx1, vy1 = _to_fg(px2 + r_via, py2 + r_via)
        is_2p_smd = id(p) in two_pin_smd_ids
        for ix in range(max(0, vx0), min(max_ix, vx1) + 1):
            for iy in range(max(0, vy0), min(max_iy, vy1) + 1):
                wx, wy = _from_fg(ix, iy)
                dist_edge = _point_to_rect_dist(wx, wy, px1, py1, px2, py2)
                if dist_edge <= r_via:
                    if is_2p_smd:
                        # Prevent same-net via-in-pad solder wicking / tombstoning on 2-pin SMD passives
                        hard_via_blk.add((ix, iy))
                    else:
                        via_occ.setdefault((ix, iy), set()).add(owner)
        if p.hole_d > 0:
            r_hole_blk = (p.hole_d + via_hole) / 2.0 + MIN_HOLE_GAP_MIL
            hx0, hy0 = _to_fg(p.x - r_hole_blk, p.y - r_hole_blk)
            hx1, hy1 = _to_fg(p.x + r_hole_blk, p.y + r_hole_blk)
            for ix in range(max(0, hx0), min(max_ix, hx1) + 1):
                for iy in range(max(0, hy0), min(max_iy, hy1) + 1):
                    wx, wy = _from_fg(ix, iy)
                    if math.hypot(wx - p.x, wy - p.y) < r_hole_blk:
                        hard_via_blk.add((ix, iy))

    def _paint_track(t: TrackSpec) -> None:
        if t.layer_id not in {1, 2}:
            return
        owner = t.net or "__TRK"
        r_trk = t.width / 2.0 + half_rw_nom + clr_trk_paint
        r_via = t.width / 2.0 + via_r + clr_trk_paint
        seg_len = math.hypot(t.x2 - t.x1, t.y2 - t.y1)
        steps = max(1, int(math.ceil(seg_len / (fg * 0.65))))
        rc_trk = int(math.ceil(r_trk / fg))
        rc_via = int(math.ceil(r_via / fg))
        for k in range(steps + 1):
            u = k / steps
            sx = t.x1 + u * (t.x2 - t.x1)
            sy = t.y1 + u * (t.y2 - t.y1)
            cix, ciy = _to_fg(sx, sy)
            for ox in range(-rc_trk, rc_trk + 1):
                for oy in range(-rc_trk, rc_trk + 1):
                    ix, iy = cix + ox, ciy + oy
                    if 0 <= ix <= max_ix and 0 <= iy <= max_iy:
                        wx, wy = _from_fg(ix, iy)
                        if math.hypot(wx - sx, wy - sy) <= r_trk:
                            occ_net.setdefault((t.layer_id, ix, iy), set()).add(owner)
            for ox in range(-rc_via, rc_via + 1):
                for oy in range(-rc_via, rc_via + 1):
                    ix, iy = cix + ox, ciy + oy
                    if 0 <= ix <= max_ix and 0 <= iy <= max_iy:
                        wx, wy = _from_fg(ix, iy)
                        if math.hypot(wx - sx, wy - sy) <= r_via:
                            via_occ.setdefault((ix, iy), set()).add(owner)

    def _paint_via(v: ViaSpec) -> None:
        owner = v.net or "__VIA"
        r_trk = v.via_d / 2.0 + half_rw_nom + clr_trk_paint
        r_via = v.via_d / 2.0 + via_r + clr_via_paint
        cix, ciy = _to_fg(v.x, v.y)
        rc_t = int(math.ceil(r_trk / fg))
        rc_v = int(math.ceil(r_via / fg))
        for ox in range(-rc_t, rc_t + 1):
            for oy in range(-rc_t, rc_t + 1):
                ix, iy = cix + ox, ciy + oy
                if 0 <= ix <= max_ix and 0 <= iy <= max_iy:
                    wx, wy = _from_fg(ix, iy)
                    if math.hypot(wx - v.x, wy - v.y) <= r_trk:
                        occ_net.setdefault((1, ix, iy), set()).add(owner)
                        occ_net.setdefault((2, ix, iy), set()).add(owner)
        r_hole_blk = (v.hole_d + via_hole) / 2.0 + MIN_HOLE_GAP_MIL
        rc_h = int(math.ceil(r_hole_blk / fg))
        for ox in range(-rc_v, rc_v + 1):
            for oy in range(-rc_v, rc_v + 1):
                ix, iy = cix + ox, ciy + oy
                if 0 <= ix <= max_ix and 0 <= iy <= max_iy:
                    wx, wy = _from_fg(ix, iy)
                    if math.hypot(wx - v.x, wy - v.y) <= r_via:
                        via_occ.setdefault((ix, iy), set()).add(owner)
        for ox in range(-rc_h, rc_h + 1):
            for oy in range(-rc_h, rc_h + 1):
                ix, iy = cix + ox, ciy + oy
                if 0 <= ix <= max_ix and 0 <= iy <= max_iy:
                    wx, wy = _from_fg(ix, iy)
                    if math.hypot(wx - v.x, wy - v.y) < r_hole_blk:
                        hard_via_blk.add((ix, iy))

    fp_via_specs = [
        ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d) for v in pcb.footprint_vias
    ]
    for p0 in all_pads:
        _paint_pad(p0)
    for t0 in tracks_out:
        _paint_track(t0)
    for v0 in (*vias_out, *fp_via_specs):
        _paint_via(v0)

    # Spatial obstacle index for exact zero-short verification on micro-stubs & final emitted segments
    BUCKET = 120.0
    pad_buckets: dict[tuple[int, int], list[PcbPad]] = {}
    trk_buckets: dict[tuple[int, int, int], list[TrackSpec]] = {}
    via_buckets: dict[tuple[int, int], list[ViaSpec]] = {}
    keepout_rects: dict[int, list[tuple[float, float, float, float]]] = {1: [], 2: []}

    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        keepout_rects[1].append((cx1 - 12.0, cy1 - 12.0, cx2 + 12.0, cy2 + 12.0))
        keepout_rects[2].append((cx1 - 12.0, cy1 - 12.0, cx2 + 12.0, cy2 + 12.0))
    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rb = reg.bbox
            for tl in ((1, 2) if reg.layer_id == 12 else ((reg.layer_id,) if reg.layer_id in {1, 2} else ())):
                keepout_rects[tl].append((rb[0] - 5.0, rb[1] - 5.0, rb[2] + 5.0, rb[3] + 5.0))

    def _br_s(lo: float, hi: float) -> range:
        return range(int(math.floor(lo / BUCKET)), int(math.floor(hi / BUCKET)) + 1)

    for p0 in all_pads:
        for bix in _br_s(p0.x - p0.width / 2.0 - 25.0, p0.x + p0.width / 2.0 + 25.0):
            for biy in _br_s(p0.y - p0.height / 2.0 - 25.0, p0.y + p0.height / 2.0 + 25.0):
                pad_buckets.setdefault((bix, biy), []).append(p0)

    def _idx_trk_s(t: TrackSpec) -> None:
        m = t.width / 2.0 + 25.0
        for bix in _br_s(min(t.x1, t.x2) - m, max(t.x1, t.x2) + m):
            for biy in _br_s(min(t.y1, t.y2) - m, max(t.y1, t.y2) + m):
                trk_buckets.setdefault((t.layer_id, bix, biy), []).append(t)

    def _idx_via_s(v: ViaSpec) -> None:
        m = v.via_d / 2.0 + 25.0
        for bix in _br_s(v.x - m, v.x + m):
            for biy in _br_s(v.y - m, v.y + m):
                via_buckets.setdefault((bix, biy), []).append(v)

    for t0 in tracks_out:
        _idx_trk_s(t0)
    for v0 in (*vias_out, *fp_via_specs):
        _idx_via_s(v0)

    def _stub_clears_all(ax: float, ay: float, bx: float, by: float, lid: int, w: float, net: str, clr: float = 6.2) -> bool:
        hw = w / 2.0
        for kx1, ky1, kx2, ky2 in keepout_rects[lid]:
            if _seg_to_rect_dist(ax, ay, bx, by, kx1, ky1, kx2, ky2) < hw:
                return False
        seen_p: set[int] = set()
        seen_t: set[int] = set()
        seen_v: set[int] = set()
        m = hw + clr + 20.0
        for bix in _br_s(min(ax, bx) - m, max(ax, bx) + m):
            for biy in _br_s(min(ay, by) - m, max(ay, by) + m):
                for op in pad_buckets.get((bix, biy), ()):
                    oid = id(op)
                    if oid in seen_p or op.net == net or op.layer_id not in {lid, 12}:
                        continue
                    seen_p.add(oid)
                    if _seg_to_rect_dist(
                        ax, ay, bx, by,
                        op.x - op.width / 2.0, op.y - op.height / 2.0,
                        op.x + op.width / 2.0, op.y + op.height / 2.0,
                    ) < hw + clr:
                        return False
                for ot in trk_buckets.get((lid, bix, biy), ()):
                    tid = id(ot)
                    if tid in seen_t or ot.net == net:
                        continue
                    seen_t.add(tid)
                    if _seg_to_seg_dist(ax, ay, bx, by, ot.x1, ot.y1, ot.x2, ot.y2) < hw + ot.width / 2.0 + clr:
                        return False
                for ov in via_buckets.get((bix, biy), ()):
                    vid = id(ov)
                    if vid in seen_v or ov.net == net:
                        continue
                    seen_v.add(vid)
                    min_req = max(hw + ov.via_d / 2.0 + clr, (hw + ov.hole_d / 2.0 + max(7.2, clr)) if ov.hole_d > 0 else 0.0)
                    if _seg_to_point_dist(ax, ay, bx, by, ov.x, ov.y) < min_req:
                        return False
        return True

    new_tracks: list[TrackSpec] = []
    new_vias: list[ViaSpec] = []
    still_unrouted: list[dict[str, Any]] = []

    for net, pa, pb, base_w in unrouted_edges:
        if monotonic() >= deadline:
            still_unrouted.append({"net": net, "reason": "fine_grid_budget_exhausted",
                                   "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue
        is_hv = is_hv_net_name(net)
        if is_hv:
            rw_candidates = (min(base_w, 30.0), 18.0)
        elif has_fine_pitch:
            if base_w >= 14.0:
                rw_candidates = (min(base_w, 16.0), 12.0, 8.0, 6.0)
            else:
                rw_candidates = (max(min(base_w, 8.0), 7.5), 6.0)
        else:
            rw_candidates = (max(base_w, 10.0), 8.5)
        if fabrication is not None:
            plan_minimum = (plan_widths or {}).get(net, 0.0)
            if is_hv or RF_NET_RE.search(net):
                plan_minimum = max(plan_minimum, base_w)
            rw_candidates = tuple(dict.fromkeys(
                max(rw, fabrication.min_track_mil, plan_minimum) for rw in rw_candidates
            ))
        allowed_lids: set[int] | None = None
        if plan_layers and net in plan_layers:
            cand_lids = {lay_idx + 1 for lay_idx in plan_layers[net]} & {1, 2}
            if cand_lids:
                allowed_lids = cand_lids
        s_lids = (1, 2) if pa.layer_id == 12 else ((2,) if pa.layer_id == 2 else (1,))
        g_lids = (1, 2) if pb.layer_id == 12 else ((2,) if pb.layer_id == 2 else (1,))
        if allowed_lids is not None:
            s_lids = tuple(lid for lid in s_lids if lid in allowed_lids)
            g_lids = tuple(lid for lid in g_lids if lid in allowed_lids)
            if not s_lids or not g_lids:
                still_unrouted.append({"net": net, "reason": "pad_no_allowed_layer",
                                       "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
                continue

        solved_path: list[tuple[int, float, float]] | None = None
        chosen_rw = rw_candidates[0]

        for rw in rw_candidates:
            if monotonic() >= deadline:
                break
            chosen_rw = rw
            extra_rad = max(0, int(math.ceil((rw / 2.0 - half_rw_nom) / fg)))

            # Attempt 0: Direct clean octilinear bridge on same layer (diag-first or ortho-first)
            for lid in s_lids:
                if lid in g_lids:
                    for br0_raw in _octilinear_bridge_variants((pa.x, pa.y), (pb.x, pb.y)):
                        br0 = _merge_collinear_points(br0_raw)
                        if len(br0) >= 2 and all(
                            _stub_clears_all(p1[0], p1[1], p2[0], p2[1], lid, rw, net, clr_stub)
                            for p1, p2 in zip(br0, br0[1:], strict=False)
                        ):
                            solved_path = [(lid, pt[0], pt[1]) for pt in br0]
                            break
                    if solved_path is not None:
                        break
            if solved_path is not None:
                break

            _erad_offs = tuple(
                (ox, oy)
                for ox in range(-extra_rad, extra_rad + 1)
                for oy in range(-extra_rad, extra_rad + 1)
                if ox or oy
            ) if extra_rad > 0 else ()
            _cf_cache: dict[tuple[int, int, int], bool] = {}
            _occ_get = occ_net.get
            _hblk = hard_blk

            def _cell_free(
                lid_c: int,
                ix_c: int,
                iy_c: int,
                _net: str = net,
                _offs: tuple[tuple[int, int], ...] = _erad_offs,
                _cache: dict[tuple[int, int, int], bool] = _cf_cache,
                _occ_get: Any = _occ_get,
                _hblk: set[tuple[int, int, int]] = _hblk,
            ) -> bool:
                key_c = (lid_c, ix_c, iy_c)
                hit_c = _cache.get(key_c)
                if hit_c is not None:
                    return hit_c
                if ix_c < 0 or ix_c > max_ix or iy_c < 0 or iy_c > max_iy or key_c in _hblk:
                    _cache[key_c] = False
                    return False
                occ = _occ_get(key_c)
                if occ and (len(occ) > 1 or _net not in occ):
                    _cache[key_c] = False
                    return False
                if _offs:
                    for ox, oy in _offs:
                        nx_e, ny_e = ix_c + ox, iy_c + oy
                        if nx_e < 0 or nx_e > max_ix or ny_e < 0 or ny_e > max_iy:
                            _cache[key_c] = False
                            return False
                        ke = (lid_c, nx_e, ny_e)
                        if ke in _hblk:
                            _cache[key_c] = False
                            return False
                        occ_e = _occ_get(ke)
                        if occ_e and (len(occ_e) > 1 or _net not in occ_e):
                            _cache[key_c] = False
                            return False
                _cache[key_c] = True
                return True

            start_nodes: dict[tuple[int, int, int], list[tuple[int, float, float]]] = {}
            goal_nodes: dict[tuple[int, int, int], list[tuple[int, float, float]]] = {}

            for is_start, pad_ref, lset, store in (
                (True, pa, s_lids, start_nodes),
                (False, pb, g_lids, goal_nodes),
            ):
                cix, ciy = _to_fg(pad_ref.x, pad_ref.y)
                pad_half_max = max(pad_ref.width, pad_ref.height) / 2.0
                # Ensure BOTH ends of elongated fine-pitch pads (e.g. 63 mil LQFP-100 outward & inward belly) are sampled!
                min_full_rad = max(5, int(math.ceil((pad_half_max + 20.0) / fg)))
                for lid in lset:
                    # 1. Explicit 4-way axial escape probes from both ends of the pad (reaches belly & open corridor directly)
                    for adx, ady in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        half_axis = (pad_ref.width if adx != 0 else pad_ref.height) / 2.0
                        for step_out in (8.0, 16.0, 26.0, 38.0, 52.0):
                            wx_p = pad_ref.x + adx * (half_axis + step_out)
                            wy_p = pad_ref.y + ady * (half_axis + step_out)
                            nix, niy = _to_fg(wx_p, wy_p)
                            if not _cell_free(lid, nix, niy):
                                continue
                            wx_g, wy_g = _from_fg(nix, niy)
                            nd = (lid, nix, niy)
                            if nd not in store:
                                for br_ax in _octilinear_bridge_variants((pad_ref.x, pad_ref.y), (wx_g, wy_g)):
                                    if len(br_ax) >= 2 and all(
                                        _stub_clears_all(p1[0], p1[1], p2[0], p2[1], lid, rw, net, clr_stub)
                                        for p1, p2 in zip(br_ax, br_ax[1:], strict=False)
                                    ):
                                        seq_ax = [(lid, pt[0], pt[1]) for pt in br_ax]
                                        store[nd] = seq_ax if is_start else list(reversed(seq_ax))
                                        break
                                if nd in store:
                                    break
                    # 2. Concentric ring scan covering full pad perimeter before early break (strictly octilinear bridges)
                    for rad in range(0, max(14, min_full_rad + 4)):
                        if len(store) >= 8 and rad >= min_full_rad:
                            break
                        for ox in range(-rad, rad + 1):
                            for oy in range(-rad, rad + 1):
                                if max(abs(ox), abs(oy)) != rad:
                                    continue
                                nix, niy = cix + ox, ciy + oy
                                nd = (lid, nix, niy)
                                if nd in store or not _cell_free(lid, nix, niy):
                                    continue
                                wx_g, wy_g = _from_fg(nix, niy)
                                for br_rg in _octilinear_bridge_variants((pad_ref.x, pad_ref.y), (wx_g, wy_g)):
                                    if len(br_rg) >= 2 and all(
                                        _stub_clears_all(p1[0], p1[1], p2[0], p2[1], lid, rw, net, clr_stub)
                                        for p1, p2 in zip(br_rg, br_rg[1:], strict=False)
                                    ):
                                        seq_rg = [(lid, pt[0], pt[1]) for pt in br_rg]
                                        store[nd] = seq_rg if is_start else list(reversed(seq_rg))
                                        break
                                    if len(br_rg) == 1:
                                        store[nd] = [(lid, pad_ref.x, pad_ref.y), (lid, wx_g, wy_g)] if is_start else [(lid, wx_g, wy_g), (lid, pad_ref.x, pad_ref.y)]
                                        break
                                if len(store) >= 24:
                                    break
                            if len(store) >= 24:
                                break

            if not start_nodes or not goal_nodes:
                continue

            gx_avg = sum(nd[1] for nd in goal_nodes) / len(goal_nodes)
            gy_avg = sum(nd[2] for nd in goal_nodes) / len(goal_nodes)

            for win_pad_cells in (48, 120, max(max_ix, max_iy)):
                all_ix = [nd[1] for nd in start_nodes] + [nd[1] for nd in goal_nodes]
                all_iy = [nd[2] for nd in start_nodes] + [nd[2] for nd in goal_nodes]
                wx0_c = max(0, min(all_ix) - win_pad_cells)
                wx1_c = min(max_ix, max(all_ix) + win_pad_cells)
                wy0_c = max(0, min(all_iy) - win_pad_cells)
                wy1_c = min(max_iy, max(all_iy) + win_pad_cells)
                max_exp = 22_000 if win_pad_cells <= 120 else 55_000

                pq_r: list[tuple[float, float, tuple[int, int, int]]] = []
                g_r: dict[tuple[int, int, int], float] = {}
                prev_r: dict[tuple[int, int, int], tuple[int, int, int]] = {}
                for sn in start_nodes:
                    g_r[sn] = 0.0
                    heapq.heappush(pq_r, (math.hypot(sn[1] - gx_avg, sn[2] - gy_avg), 0.0, sn))

                exp = 0
                found_nd: tuple[int, int, int] | None = None
                _pop = heapq.heappop
                _push = heapq.heappush
                _g_get = g_r.get
                _v_get = via_occ.get
                _hv_blk = hard_via_blk
                _inf = float("inf")
                while pq_r and exp < max_exp:
                    if exp % 256 == 0 and monotonic() >= deadline:
                        break
                    _f, gc, cur = _pop(pq_r)
                    if cur in goal_nodes:
                        found_nd = cur
                        break
                    if gc > _g_get(cur, _inf) + 1e-5:
                        continue
                    exp += 1
                    clid, cix, ciy = cur

                    for dx, dy, step_c in DIRS_8:
                        nix, niy = cix + dx, ciy + dy
                        if nix < wx0_c or nix > wx1_c or niy < wy0_c or niy > wy1_c:
                            continue
                        nxt = (clid, nix, niy)
                        if nxt not in goal_nodes:
                            cf_hit = _cf_cache.get(nxt)
                            if cf_hit is False:
                                continue
                            if cf_hit is None and not _cell_free(clid, nix, niy):
                                continue
                        if dx != 0 and dy != 0:
                            o1 = _occ_get((clid, cix + dx, ciy))
                            if o1 and (len(o1) > 1 or net not in o1):
                                continue
                            o2 = _occ_get((clid, cix, ciy + dy))
                            if o2 and (len(o2) > 1 or net not in o2):
                                continue
                        bias = 1.06 if (clid == 1 and dx == 0) or (clid == 2 and dy == 0) else 1.0
                        ng = gc + step_c * bias
                        if ng < _g_get(nxt, _inf):
                            g_r[nxt] = ng
                            prev_r[nxt] = cur
                            odx, ody = abs(nix - gx_avg), abs(niy - gy_avg)
                            h = (max(odx, ody) - min(odx, ody)) + min(odx, ody) * 1.4142
                            _push(pq_r, (ng + h * 1.45, ng, nxt))

                    vxy = (cix, ciy)
                    if vxy not in _hv_blk:
                        vocc = _v_get(vxy)
                        if not vocc or (len(vocc) == 1 and net in vocc):
                            olid = 2 if clid == 1 else 1
                            if allowed_lids is not None and olid not in allowed_lids:
                                continue
                            vnxt = (olid, cix, ciy)
                            ok_v = vnxt in goal_nodes
                            if not ok_v:
                                cf_v = _cf_cache.get(vnxt)
                                ok_v = cf_v if cf_v is not None else _cell_free(olid, cix, ciy)
                            if ok_v:
                                ng_v = gc + 7.5
                                if ng_v < _g_get(vnxt, _inf):
                                    g_r[vnxt] = ng_v
                                    prev_r[vnxt] = cur
                                    odx, ody = abs(cix - gx_avg), abs(ciy - gy_avg)
                                    h = (max(odx, ody) - min(odx, ody)) + min(odx, ody) * 1.4142
                                    _push(pq_r, (ng_v + h * 1.45, ng_v, vnxt))

                if found_nd is not None:
                    chain_nd: list[tuple[int, int, int]] = []
                    c_walk = found_nd
                    while True:
                        chain_nd.append(c_walk)
                        if c_walk not in prev_r:
                            break
                        c_walk = prev_r[c_walk]
                    chain_nd.reverse()
                    pts_full: list[tuple[int, float, float]] = list(start_nodes[chain_nd[0]][:-1])
                    for nd_i in chain_nd:
                        wx_i, wy_i = _from_fg(nd_i[1], nd_i[2])
                        pts_full.append((nd_i[0], wx_i, wy_i))
                    pts_full.extend(goal_nodes[found_nd][1:])
                    solved_path = pts_full
                    break
            if solved_path is not None:
                break

        if solved_path is None:
            still_unrouted.append({"net": net, "reason": ("fine_grid_budget_exhausted" if monotonic() >= deadline else "fine_grid_blocked"), "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue

        runs_r: list[tuple[int, list[tuple[float, float]]]] = []
        cand_vias: list[ViaSpec] = []
        cand_tracks: list[TrackSpec] = []
        for lid_r, x_r, y_r in solved_path:
            if not runs_r or runs_r[-1][0] != lid_r:
                if runs_r:
                    cand_vias.append(ViaSpec(net=net, x=round(x_r, 3), y=round(y_r, 3), via_d=via_diameter, hole_d=via_hole))
                runs_r.append((lid_r, [(x_r, y_r)]))
            else:
                runs_r[-1][1].append((x_r, y_r))

        all_clear = True
        for lid_r, r_pts in runs_r:
            merged_r = _merge_collinear_points(r_pts)
            for (ax, ay), (bx, by) in zip(merged_r, merged_r[1:], strict=False):
                if math.hypot(bx - ax, by - ay) < 0.05:
                    continue
                if not _stub_clears_all(ax, ay, bx, by, lid_r, chosen_rw, net, clr_final):
                    all_clear = False
                    break
                cand_tracks.append(TrackSpec(net=net, layer_id=lid_r, x1=round(ax, 3), y1=round(ay, 3), x2=round(bx, 3), y2=round(by, 3), width=chosen_rw))
            if not all_clear:
                break

        if all_clear:
            for v_idx, nv in enumerate(cand_vias):
                vr = nv.via_d / 2.0
                hr = nv.hole_d / 2.0
                for prev_v in cand_vias[:v_idx]:
                    if math.hypot(nv.x - prev_v.x, nv.y - prev_v.y) < hr + prev_v.hole_d / 2.0 + MIN_HOLE_GAP_MIL:
                        all_clear = False
                        break
                if not all_clear:
                    break
                m_v = max(vr + clr_final, hr + 25.0 + MIN_HOLE_GAP_MIL) + 5.0
                for bix in _br_s(nv.x - m_v, nv.x + m_v):
                    for biy in _br_s(nv.y - m_v, nv.y + m_v):
                        for op in pad_buckets.get((bix, biy), ()):
                            if op.hole_d > 0 and math.hypot(nv.x - op.x, nv.y - op.y) < hr + op.hole_d / 2.0 + MIN_HOLE_GAP_MIL:
                                all_clear = False
                                break
                            if op.net != net and _point_to_rect_dist(
                                nv.x, nv.y,
                                op.x - op.width / 2.0, op.y - op.height / 2.0,
                                op.x + op.width / 2.0, op.y + op.height / 2.0,
                            ) < vr + clr_final:
                                all_clear = False
                                break
                        if not all_clear:
                            break
                        for lid_v in (1, 2):
                            for ot in trk_buckets.get((lid_v, bix, biy), ()):
                                if ot.net != net and _seg_to_point_dist(ot.x1, ot.y1, ot.x2, ot.y2, nv.x, nv.y) < vr + ot.width / 2.0 + clr_final:
                                    all_clear = False
                                    break
                            if not all_clear:
                                break
                        if not all_clear:
                            break
                        for ov in via_buckets.get((bix, biy), ()):
                            dist_v = math.hypot(nv.x - ov.x, nv.y - ov.y)
                            if dist_v < hr + ov.hole_d / 2.0 + MIN_HOLE_GAP_MIL:
                                all_clear = False
                                break
                            if ov.net != net and dist_v < vr + ov.via_d / 2.0 + clr_final:
                                all_clear = False
                                break
                        if not all_clear:
                            break
                    if not all_clear:
                        break
                if not all_clear:
                    break

        if not all_clear:
            still_unrouted.append({"net": net, "reason": "fine_grid_clearance_rejected", "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue

        for nv in cand_vias:
            new_vias.append(nv)
            _paint_via(nv)
            _idx_via_s(nv)
        for nt in cand_tracks:
            new_tracks.append(nt)
            _paint_track(nt)
            _idx_trk_s(nt)

    return new_tracks, new_vias, still_unrouted


def tune_diff_pair_lengths(
    tracks: list[TrackSpec],
    all_pads: list[PcbPad],
    board_bbox: tuple[float, float, float, float],
    *,
    max_skew_mil: float = 20.0,
    extra_tracks: list[TrackSpec] | None = None,
    all_vias: list[ViaSpec] | None = None,
) -> tuple[list[TrackSpec], list[dict[str, Any]]]:
    """Insert clean `135°` octilinear trapezoid trombone meanders on shorter differential-pair nets."""
    by_net: dict[str, list[int]] = {}
    for idx, t in enumerate(tracks):
        if t.net:
            by_net.setdefault(t.net, []).append(idx)

    seen_pairs: set[tuple[str, str]] = set()
    tuned_info: list[dict[str, Any]] = []
    bx1, by1, bx2, by2 = board_bbox

    for net in sorted(by_net):
        for s_pos, s_neg in DIFF_SUFFIX_PAIRS:
            if net.upper().endswith(s_pos):
                mate_cand = net[: len(net) - len(s_pos)] + s_neg
                mate = next((n for n in by_net if n.upper() == mate_cand.upper() and n != net), None)
                if not mate:
                    continue
                pkey = (min(net, mate), max(net, mate))
                if pkey in seen_pairs:
                    continue
                seen_pairs.add(pkey)

                len_a = sum(math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) for i in by_net[net])
                len_b = sum(math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) for i in by_net[mate])
                skew = abs(len_a - len_b)
                if skew <= max_skew_mil:
                    break

                short_net = net if len_a < len_b else mate
                delta_needed = skew
                # Find longest axis-aligned segment on `short_net` to host a 135-deg trapezoid bump
                cand_idxs = sorted(
                    by_net[short_net],
                    key=lambda i: -math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1),
                )
                for seg_i in cand_idxs:
                    seg = tracks[seg_i]
                    dx, dy = seg.x2 - seg.x1, seg.y2 - seg.y1
                    slen = math.hypot(dx, dy)
                    if slen < 90.0 or (abs(dx) > 1e-2 and abs(dy) > 1e-2):
                        continue
                    # A 45-deg trapezoid of height `h` adds `2 * h * (sqrt(2) - 1) ≈ 0.8284 * h` length!
                    h_bump = min(65.0, max(15.0, delta_needed / (2.0 * (math.sqrt(2.0) - 1.0))))
                    flat_top = min(slen * 0.4, max(20.0, slen - 2.0 * h_bump - 30.0))
                    if 2.0 * h_bump + flat_top >= slen - 20.0:
                        continue
                    ux, uy = dx / slen, dy / slen
                    nx_v, ny_v = -uy, ux

                    for side in (1.0, -1.0):
                        lead = (slen - (2.0 * h_bump + flat_top)) / 2.0
                        p0 = (seg.x1, seg.y1)
                        p1 = (seg.x1 + ux * lead, seg.y1 + uy * lead)
                        p2 = (p1[0] + ux * h_bump + nx_v * side * h_bump, p1[1] + uy * h_bump + ny_v * side * h_bump)
                        p3 = (p2[0] + ux * flat_top, p2[1] + uy * flat_top)
                        p4 = (p1[0] + ux * (2.0 * h_bump + flat_top), p1[1] + uy * (2.0 * h_bump + flat_top))
                        p5 = (seg.x2, seg.y2)
                        meander_pts = [p0, p1, p2, p3, p4, p5]

                        # Check board bounds and pad/foreign-track clearance (`>= 12 mil`)
                        if any(px < bx1 + 30 or px > bx2 - 30 or py < by1 + 30 or py > by2 - 30 for px, py in meander_pts[1:-1]):
                            continue
                        legal = True
                        for (mx1, my1), (mx2, my2) in zip(meander_pts[1:-1], meander_pts[2:-1], strict=False):
                            for pad in all_pads:
                                if pad.net != short_net and pad.layer_id in {seg.layer_id, 12}:
                                    if _seg_to_rect_dist(
                                        mx1, my1, mx2, my2,
                                        pad.x - pad.width / 2.0, pad.y - pad.height / 2.0,
                                        pad.x + pad.width / 2.0, pad.y + pad.height / 2.0,
                                    ) < seg.width / 2.0 + 10.0:
                                        legal = False
                                        break
                            if not legal:
                                break
                            for o_idx, ot in enumerate(tracks):
                                if o_idx == seg_i or ot.layer_id != seg.layer_id or ot.net == short_net:
                                    continue
                                if _seg_to_seg_dist(mx1, my1, mx2, my2, ot.x1, ot.y1, ot.x2, ot.y2) < (seg.width + ot.width) / 2.0 + 9.0:
                                    legal = False
                                    break
                            if not legal:
                                break
                            for ot in extra_tracks or ():
                                if ot.layer_id != seg.layer_id or ot.net == short_net:
                                    continue
                                if _seg_to_seg_dist(mx1, my1, mx2, my2, ot.x1, ot.y1, ot.x2, ot.y2) < (seg.width + ot.width) / 2.0 + 9.0:
                                    legal = False
                                    break
                            if not legal:
                                break
                            for ov in all_vias or ():
                                if ov.net == short_net:
                                    continue
                                if _seg_to_point_dist(mx1, my1, mx2, my2, ov.x, ov.y) < seg.width / 2.0 + ov.via_d / 2.0 + 9.0:
                                    legal = False
                                    break
                            if not legal:
                                break

                        if legal:
                            new_segs = [
                                TrackSpec(short_net, seg.layer_id, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), seg.width)
                                for a, b in zip(meander_pts, meander_pts[1:], strict=False)
                            ]
                            tracks = tracks[:seg_i] + new_segs + tracks[seg_i + 1 :]
                            added_len = round(2.0 * h_bump * (math.sqrt(2.0) - 1.0), 1)
                            tuned_info.append(
                                {
                                    "pair": f"{pkey[0]}/{pkey[1]}",
                                    "tuned_net": short_net,
                                    "old_skew_mil": round(skew, 1),
                                    "added_trombone_mil": added_len,
                                    "new_skew_mil": round(abs(skew - added_len), 1),
                                }
                            )
                            # Rebuild index after list splice
                            by_net.clear()
                            for k_i, tr_k in enumerate(tracks):
                                if tr_k.net:
                                    by_net.setdefault(tr_k.net, []).append(k_i)
                            break
                    break
                break

    return (tracks, tuned_info)


def route_pcb_builtin(
    pcb: ParsedPcb,
    *,
    grid_mil: float = 15.0,
    max_passes: int = 8,
    rescue_seconds: float | None = None,
    skip_plane_nets_on_4layer: bool = True,
    stackup_code: str = "JLC04161H-7628",
    board_plan: BoardPlan | None = None,
    pre_tracks: list[TrackSpec] | None = None,
    pre_vias: list[ViaSpec] | None = None,
) -> dict[str, Any]:
    """Frontier Multi-Resolution Fine-Pitch Escape + Negotiated-Congestion `45°` Steiner Router (`v1.2.0`)."""
    if rescue_seconds is not None and (not math.isfinite(rescue_seconds) or rescue_seconds < 0):
        raise ValueError("rescue_seconds must be a nonnegative finite time budget")
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2, 15, 16}) or [1, 2]
    is_4layer = len(copper_layers) >= 4
    profile = build_stackup_design_profile("JLC-2L-1.6MM" if not is_4layer and stackup_code == "JLC04161H-7628" else stackup_code)

    fabrication = board_plan.fabrication if board_plan else None
    clearance = fabrication.copper_clearance_mil if fabrication else 10.0
    via_hole = max(12.1, fabrication.min_drill_mil) if fabrication else 12.1
    via_diameter = max(24.2, via_hole + 2 * fabrication.min_annular_ring_mil) if fabrication else 24.2
    plan_widths = {rule.name: rule.min_width_mil for rule in board_plan.nets} if board_plan else {}
    plan_layers = {rule.name: {layer - 1 for layer in rule.layers} for rule in board_plan.nets} if board_plan else {}
    priority_nets = {rule.name for rule in board_plan.nets if rule.priority} if board_plan else set()

    def width_for(net: str) -> float:
        width = _net_width_for_profile(net, profile)
        if fabrication is not None:
            return max(width, fabrication.min_track_mil, plan_widths.get(net, 0.0))
        return width

    bx1, by1, bx2, by2 = pcb.board_bbox
    inset = 25.0
    if fabrication is not None:
        widest = max((width_for(net) for net in pcb.nets), default=fabrication.min_track_mil)
        inset = max(inset, fabrication.edge_clearance_mil + max(widest, via_diameter) / 2.0)
        if min(bx2 - bx1, by2 - by1) <= 2 * inset + 3 * grid_mil:
            raise ValueError("Board is too small for the requested edge clearance, copper sizes and routing grid")
    gx0, gy0 = bx1 + inset, by1 + inset
    nx = max(4, int((bx2 - bx1 - 2 * inset) // grid_mil) + 1)
    ny = max(4, int((by2 - by1 - 2 * inset) // grid_mil) + 1)
    if nx * ny > 180_000:
        grid_mil = max(grid_mil, math.sqrt(((bx2 - bx1) * (by2 - by1)) / 140_000.0))
        grid_mil = round(grid_mil / 5.0) * 5.0
        nx = max(4, int((bx2 - bx1 - 2 * inset) // grid_mil) + 1)
        ny = max(4, int((by2 - by1 - 2 * inset) // grid_mil) + 1)

    def to_grid(wx: float, wy: float) -> tuple[int, int]:
        ix = min(nx - 1, max(0, round((wx - gx0) / grid_mil)))
        iy = min(ny - 1, max(0, round((wy - gy0) / grid_mil)))
        return (ix, iy)

    def to_world(ix: int, iy: int) -> tuple[float, float]:
        return (round(gx0 + ix * grid_mil, 3), round(gy0 + iy * grid_mil, 3))

    pad_gaps = _compute_component_pad_gaps(pcb)
    two_pin_smd_ids = _collect_two_pin_smd_pad_ids(pcb)
    has_fine_pitch = any(g < 16.0 for g in pad_gaps.values())
    pad_owner: dict[tuple[int, int, int], set[str]] = {}
    via_blocked: set[tuple[int, int]] = set()
    pads_by_net: dict[str, list[PcbPad]] = {}
    all_pads: list[PcbPad] = []

    for comp in pcb.components.values():
        for p in comp.pads:
            all_pads.append(p)
            if p.net:
                pads_by_net.setdefault(p.net, []).append(p)
            p_layers = (0, 1) if p.layer_id == 12 else ((0,) if p.layer_id == 1 else ((1,) if p.layer_id == 2 else (0,)))
            gap_sib = pad_gaps.get(id(p), 999.0)
            is_fine_pad = has_fine_pitch and gap_sib < 24.0
            if not is_fine_pad:
                clr = max(11.5, clearance + 1.5)
            else:
                # This is a discrete seed mask. Final tracks and vias still use
                # geometric distances against the full fabrication clearances.
                clr = max(fabrication.copper_clearance_mil if fabrication else 2.2,
                          min(11.5, gap_sib * 0.38))
            px1, py1 = p.x - p.width / 2.0, p.y - p.height / 2.0
            px2, py2 = p.x + p.width / 2.0, p.y + p.height / 2.0
            ix_min, iy_min = to_grid(px1 - clr, py1 - clr)
            ix_max, iy_max = to_grid(px2 + clr, py2 + clr)
            owner_key = p.net or f"__UNCONN_{id(p)}"
            for ix in range(ix_min, ix_max + 1):
                for iy in range(iy_min, iy_max + 1):
                    wx_c, wy_c = to_world(ix, iy)
                    if has_fine_pitch and _point_to_rect_dist(wx_c, wy_c, px1, py1, px2, py2) > clr + 0.5:
                        continue
                    via_blocked.add((ix, iy))
                    for li in p_layers:
                        pad_owner.setdefault((li, ix, iy), set()).add(owner_key)
            if fabrication is not None or id(p) in two_pin_smd_ids:
                v_clr = (clearance + via_diameter / 2.0 + 0.5) if fabrication is not None else (via_diameter / 2.0 + 5.8)
                vix0, viy0 = to_grid(px1 - v_clr, py1 - v_clr)
                vix1, viy1 = to_grid(px2 + v_clr, py2 + v_clr)
                for vix in range(vix0, vix1 + 1):
                    for viy in range(viy0, viy1 + 1):
                        vwx, vwy = to_world(vix, viy)
                        if _point_to_rect_dist(vwx, vwy, px1, py1, px2, py2) < v_clr:
                            via_blocked.add((vix, viy))

    fp_via_clr = max(11.5, clearance + 1.5)
    for fv in pcb.footprint_vias:
        fv_r = max(fv.via_d, fv.hole_d) / 2.0 + fp_via_clr
        ix0, iy0 = to_grid(fv.x - fv_r, fv.y - fv_r)
        ix1, iy1 = to_grid(fv.x + fv_r, fv.y + fv_r)
        fv_owner = fv.net or f"__FP_VIA_{fv.via_id}"
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                wx_c, wy_c = to_world(ix, iy)
                if math.hypot(wx_c - fv.x, wy_c - fv.y) <= fv_r:
                    via_blocked.add((ix, iy))
                    pad_owner.setdefault((0, ix, iy), set()).add(fv_owner)
                    pad_owner.setdefault((1, ix, iy), set()).add(fv_owner)

    hard_blocked: set[tuple[int, int, int]] = set()
    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        ix0, iy0 = to_grid(cx1 - 15.0, cy1 - 15.0)
        ix1, iy1 = to_grid(cx2 + 15.0, cy2 + 15.0)
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                via_blocked.add((ix, iy))
                hard_blocked.add((0, ix, iy))
                hard_blocked.add((1, ix, iy))

    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rx1, ry1, rx2, ry2 = reg.bbox
            ix0, iy0 = to_grid(rx1 - 8.0, ry1 - 8.0)
            ix1, iy1 = to_grid(rx2 + 8.0, ry2 + 8.0)
            t_layers = (0, 1) if reg.layer_id == 12 else ((0,) if reg.layer_id == 1 else ((1,) if reg.layer_id == 2 else ()))
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    for li in t_layers:
                        hard_blocked.add((li, ix, iy))

    primary_4l_pwr = _select_primary_4l_power_net(all_pads) if is_4layer else None
    connections: list[tuple[float, str, int, PcbPad, PcbPad]] = []
    for net, plist in sorted(pads_by_net.items()):
        if len(plist) < 2:
            continue
        if board_plan and re.fullmatch(r"(?:NC|DNC\d*|N/C)", net, re.IGNORECASE):
            continue
        if is_4layer and skip_plane_nets_on_4layer and (
            net.upper() in {"GND", "AGND", "PGND", "DGND"} or (primary_4l_pwr is not None and net == primary_4l_pwr)
        ):
            continue
        connected = [plist[0]]
        remaining = list(plist[1:])
        net_edges: list[tuple[float, PcbPad, PcbPad]] = []
        while remaining:
            dist, pa, pb = min(
                ((math.hypot(a.x - b.x, a.y - b.y), a, b) for a in connected for b in remaining),
                key=lambda item: item[0],
            )
            prio = dist * (
                0.10
                if is_hv_net_name(net)
                else (0.20 if HS_NET_RE.search(net) or RF_NET_RE.search(net) or DIFF_100_RE.search(net) or USB_DIFF_RE.search(net) else 1.0)
            )
            net_edges.append((prio, pa, pb))
            connected.append(pb)
            remaining.remove(pb)
        # Preserve Prim MST order within each net so Steiner multi-source seeds stay a single connected tree
        net_prio = min(e[0] for e in net_edges)
        for edge_idx, (_ep, pa, pb) in enumerate(net_edges):
            connections.append((net_prio, net, edge_idx, pa, pb))

    connections.sort(key=lambda x: (x[1] not in priority_nets, x[0], x[1], x[2]))

    node_usage: dict[tuple[int, int, int], set[str]] = {}
    history_cost: dict[tuple[int, int, int], float] = {}
    net_tree_nodes: dict[str, set[tuple[int, int, int]]] = {}
    routed_paths: dict[int, tuple[str, PcbPad, PcbPad, list[tuple[int, int, int]], list[tuple[int, int, int]]]] = {}

    halo_offset_cache: dict[float, tuple[tuple[int, int], ...]] = {}

    def _halo_offsets(width_mil: float) -> tuple[tuple[int, int], ...]:
        cached = halo_offset_cache.get(width_mil)
        if cached is not None:
            return cached
        rad = max(0, int(math.ceil((width_mil / 2.0 + clearance / 2.0 + 0.5) / grid_mil - 0.5)))
        if rad <= 0:
            offs: tuple[tuple[int, int], ...] = ((0, 0),)
        else:
            offs = tuple((dx, dy) for dx in range(-rad, rad + 1) for dy in range(-rad, rad + 1))
        halo_offset_cache[width_mil] = offs
        return offs

    def _halo_cells(nd: tuple[int, int, int], width_mil: float) -> list[tuple[int, int, int]]:
        cl, cx, cy = nd
        offs = _halo_offsets(width_mil)
        if len(offs) == 1:
            return [nd]
        return [(cl, cx + dx, cy + dy) for dx, dy in offs if 0 <= cx + dx < nx and 0 <= cy + dy < ny]

    # Seed pre-existing plane fanout tracks & vias into coarse routing occupancy so signal traces never collide
    if pre_tracks:
        for pt in pre_tracks:
            if pt.layer_id not in {1, 2}:
                continue
            li_p = 1 if pt.layer_id == 2 else 0
            pnet = pt.net or "__PRE_TRK"
            steps_p = max(1, int(math.ceil(math.hypot(pt.x2 - pt.x1, pt.y2 - pt.y1) / max(5.0, grid_mil * 0.5))))
            for sp_i in range(steps_p + 1):
                u_p = sp_i / steps_p
                gx_p, gy_p = to_grid(pt.x1 + u_p * (pt.x2 - pt.x1), pt.y1 + u_p * (pt.y2 - pt.y1))
                for hc_p in _halo_cells((li_p, gx_p, gy_p), pt.width):
                    node_usage.setdefault(hc_p, set()).add(pnet)
    obstacle_vias = list(pre_vias or ()) + [
        ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d) for v in pcb.footprint_vias
    ]
    if obstacle_vias:
        for pv in obstacle_vias:
            pnet_v = pv.net or "__PRE_VIA"
            gx_v, gy_v = to_grid(pv.x, pv.y)
            for ox_v in (-1, 0, 1):
                for oy_v in (-1, 0, 1):
                    if 0 <= gx_v + ox_v < nx and 0 <= gy_v + oy_v < ny:
                        via_blocked.add((gx_v + ox_v, gy_v + oy_v))
            for li_v in (0, 1):
                for hc_v in _halo_cells((li_v, gx_v, gy_v), pv.via_d):
                    node_usage.setdefault(hc_v, set()).add(pnet_v)

    # Wave 0: Pre-route valid ST AN2867 Inline Back-to-Back Pi-Sandwich crystal nets (`10 mil`, `45°`, `0.0 mil` stub!)
    pre_routed_xtal_tracks: list[TrackSpec] = []
    pre_routed_xtal_nets: set[str] = set()
    pre_routed_conn_count = 0
    cand_xtal_tracks = synthesize_an2867_crystal_tracks(pcb, width_mil=10.0) if board_plan is None else []
    by_xnet: dict[str, list[TrackSpec]] = {}
    for ts in cand_xtal_tracks:
        by_xnet.setdefault(ts.net, []).append(ts)
    for cl in (discover_crystal_clusters(pcb) if board_plan is None else []):
        if cl["kind"] != "passive_pi_sandwich":
            continue
        pic = cl.get("parent_ic")
        xdes = cl["xtal"]
        if not pic or pic not in pcb.components or xdes not in pcb.components:
            continue
        # Only pre-route if caps are placed inline BEFORE crystal (valid AN2867 sandwich)
        ic_c, x_c = pcb.components[pic], pcb.components[xdes]
        caps_inline = True
        for c_ref in (cl.get("cap_a"), cl.get("cap_b")):
            if c_ref and c_ref in pcb.components:
                cc = pcb.components[c_ref]
                if math.hypot(cc.x - ic_c.x, cc.y - ic_c.y) > math.hypot(x_c.x - ic_c.x, x_c.y - ic_c.y) + 15.0:
                    caps_inline = False
        if not caps_inline:
            continue
        for xnet in (cl["net_a"], cl["net_b"]):
            segs = by_xnet.get(xnet, [])
            if not segs:
                continue
            # Check grid cells AND exact physical clearance against foreign pads, pre-fanout tracks & pre-fanout vias
            cells_for_net: list[tuple[int, int, int]] = []
            foreign_hit = False
            for sg in segs:
                li = 1 if sg.layer_id == 2 else 0
                hw_s = sg.width / 2.0
                for op_x in all_pads:
                    if op_x.net == xnet or op_x.layer_id not in {sg.layer_id, 12}:
                        continue
                    if _seg_to_rect_dist(
                        sg.x1, sg.y1, sg.x2, sg.y2,
                        op_x.x - op_x.width / 2.0, op_x.y - op_x.height / 2.0,
                        op_x.x + op_x.width / 2.0, op_x.y + op_x.height / 2.0,
                    ) < hw_s + 3.8:
                        foreign_hit = True
                        break
                if foreign_hit:
                    break
                for pt_x in pre_tracks or ():
                    if pt_x.layer_id == sg.layer_id and pt_x.net != xnet:
                        if _seg_to_seg_dist(sg.x1, sg.y1, sg.x2, sg.y2, pt_x.x1, pt_x.y1, pt_x.x2, pt_x.y2) < hw_s + pt_x.width / 2.0 + 3.8:
                            foreign_hit = True
                            break
                if foreign_hit:
                    break
                for pv_x in pre_vias or ():
                    if pv_x.net != xnet:
                        if _seg_to_point_dist(sg.x1, sg.y1, sg.x2, sg.y2, pv_x.x, pv_x.y) < hw_s + pv_x.via_d / 2.0 + 3.8:
                            foreign_hit = True
                            break
                if foreign_hit:
                    break
                steps = max(2, int(math.ceil(math.hypot(sg.x2 - sg.x1, sg.y2 - sg.y1) / max(4.0, grid_mil * 0.5))))
                for si in range(steps + 1):
                    t_f = si / steps
                    gx, gy = to_grid(sg.x1 + (sg.x2 - sg.x1) * t_f, sg.y1 + (sg.y2 - sg.y1) * t_f)
                    owners = pad_owner.get((li, gx, gy))
                    if owners and (owners - {xnet}):
                        foreign_hit = True
                        break
                    cells_for_net.extend(_halo_cells((li, gx, gy), sg.width))
                if foreign_hit:
                    break
            if not foreign_hit:
                pre_routed_xtal_tracks.extend(segs)
                pre_routed_xtal_nets.add(xnet)
                for hc in cells_for_net:
                    node_usage.setdefault(hc, set()).add(xnet)

    if pre_routed_xtal_nets:
        pre_routed_conn_count = sum(1 for c in connections if c[1] in pre_routed_xtal_nets)
        connections = [c for c in connections if c[1] not in pre_routed_xtal_nets]

    # Wave 0.5: Deterministic PAVA 45-deg River-Routing Escape Fanout for Fine-Pitch ICs (0.5mm LQFP/MSOP/QFN/Type-C, 0.65mm SOIC)
    pad_escapes: dict[int, tuple[list[tuple[float, float]], float, tuple[int, int, int]]] = {}
    escape_tracks_by_layer: dict[int, list[tuple[str, float, list[tuple[float, float]]]]] = {1: [], 2: []}
    used_escape_anchors: set[tuple[int, int, int]] = set()
    if has_fine_pitch and connections:
        escape_clearance = max(6.2, clearance + 0.15) if fabrication else 6.2
        active_pad_ids = {id(pa) for _pr, _n, _ei, pa, _pb in connections} | {id(pb) for _pr, _n, _ei, _pa, pb in connections}

        def _esc_poly_clear(pts_e: list[tuple[float, float]], lid_e: int, w_e: float, net_e: str, self_pad: PcbPad) -> bool:
            hw_e = w_e / 2.0
            for (ax, ay), (bx, by) in zip(pts_e, pts_e[1:], strict=False):
                if bx < gx0 or bx > bx2 - inset or by < gy0 or by > by2 - inset:
                    return False
                for cx1, cy1, cx2, cy2 in pcb.cutouts:
                    if _seg_to_rect_dist(ax, ay, bx, by, cx1 - 12.0, cy1 - 12.0, cx2 + 12.0, cy2 + 12.0) < hw_e:
                        return False
                for reg in pcb.regions:
                    if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
                        if reg.layer_id in {lid_e, 12}:
                            rb = reg.bbox
                            if _seg_to_rect_dist(ax, ay, bx, by, rb[0] - 4.0, rb[1] - 4.0, rb[2] + 4.0, rb[3] + 4.0) < hw_e:
                                return False
                for op in all_pads:
                    if op is self_pad or op.net == net_e or op.layer_id not in {lid_e, 12}:
                        continue
                    if max(ax, bx) + hw_e + escape_clearance < op.x - op.width / 2.0 or min(ax, bx) - hw_e - escape_clearance > op.x + op.width / 2.0:
                        continue
                    if max(ay, by) + hw_e + escape_clearance < op.y - op.height / 2.0 or min(ay, by) - hw_e - escape_clearance > op.y + op.height / 2.0:
                        continue
                    if _seg_to_rect_dist(
                        ax, ay, bx, by,
                        op.x - op.width / 2.0, op.y - op.height / 2.0,
                        op.x + op.width / 2.0, op.y + op.height / 2.0,
                    ) < hw_e + escape_clearance:
                        return False
                for onet_e, ow_e, opts_e in escape_tracks_by_layer[lid_e]:
                    if onet_e == net_e:
                        continue
                    for (ox1, oy1), (ox2, oy2) in zip(opts_e, opts_e[1:], strict=False):
                        if _seg_to_seg_dist(ax, ay, bx, by, ox1, oy1, ox2, oy2) < hw_e + ow_e / 2.0 + escape_clearance:
                            return False
            return True

        for comp in pcb.components.values():
            if len(comp.pads) < 6:
                continue
            fine_active = [
                p for p in comp.pads
                if id(p) in active_pad_ids and p.layer_id in {1, 2} and pad_gaps.get(id(p), 999.0) < 22.0
            ]
            if not fine_active:
                continue
            perim_pads = [p for p in comp.pads if p.layer_id in {1, 2} and not (p.width >= 70.0 and p.height >= 70.0)]
            if not perim_pads:
                continue
            cx_ic = 0.5 * (min(p.x for p in perim_pads) + max(p.x for p in perim_pads))
            cy_ic = 0.5 * (min(p.y for p in perim_pads) + max(p.y for p in perim_pads))
            span_x = max(1.0, max(p.x for p in perim_pads) - min(p.x for p in perim_pads))
            span_y = max(1.0, max(p.y for p in perim_pads) - min(p.y for p in perim_pads))

            sides: dict[tuple[int, str], list[PcbPad]] = {}
            for p in fine_active:
                if p.width > p.height * 1.15:
                    sname = "left" if p.x < cx_ic else "right"
                elif p.height > p.width * 1.15:
                    sname = "bottom" if p.y < cy_ic else "top"
                elif abs(p.x - cx_ic) / span_x >= abs(p.y - cy_ic) / span_y:
                    sname = "left" if p.x < cx_ic else "right"
                else:
                    sname = "bottom" if p.y < cy_ic else "top"
                sides.setdefault((p.layer_id, sname), []).append(p)

            side_normals = {
                "right": (1.0, 0.0, 0.0, 1.0),
                "left": (-1.0, 0.0, 0.0, 1.0),
                "top": (0.0, 1.0, 1.0, 0.0),
                "bottom": (0.0, -1.0, 1.0, 0.0),
            }
            for (lid_s, sname), spads in sides.items():
                enx, eny, etx, ety = side_normals[sname]
                li_s = 1 if lid_s == 2 else 0
                spads.sort(key=lambda pp: pp.x * etx + pp.y * ety)
                t_vals = [pp.x * etx + pp.y * ety for pp in spads]
                min_gap_side = min(pad_gaps.get(id(pp), 20.0) for pp in spads)
                natural_escape_width = 6.0 if min_gap_side <= 12.0 else 7.0
                s_spread = max(grid_mil * 1.85, 28.0)
                t_out = _isotonic_spread(t_vals, s_spread)

                # Outward pad tip along normal so straight stub clears every pad on this edge
                u_tip = max(
                    pp.x * enx + pp.y * eny + (pp.width / 2.0 if abs(enx) > 0.5 else pp.height / 2.0)
                    for pp in spads
                ) + 14.0

                for pp, tk, tk_out in zip(spads, t_vals, t_out, strict=False):
                    if li_s not in plan_layers.get(pp.net, {0, 1}):
                        continue
                    esc_w = max(natural_escape_width, fabrication.min_track_mil,
                                plan_widths.get(pp.net, 0.0)) if fabrication else natural_escape_width
                    dt = tk_out - tk
                    for extra_u in (18.0, 34.0, 52.0, 8.0):
                        u_end = u_tip + abs(dt) + extra_u
                        ax_t = u_end * enx + tk_out * etx
                        ay_t = u_end * eny + tk_out * ety
                        gix, giy = to_grid(ax_t, ay_t)
                        cand_nd = (li_s, gix, giy)
                        if cand_nd in hard_blocked or cand_nd in used_escape_anchors:
                            continue
                        own_c = pad_owner.get(cand_nd)
                        if own_c and (own_c - {pp.net}):
                            continue
                        wx_a, wy_a = to_world(gix, giy)
                        p0 = (pp.x, pp.y)
                        p1 = (round(u_tip * enx + tk * etx, 2), round(u_tip * eny + tk * ety, 2))
                        if abs(dt) >= 1.0:
                            p2 = (round((u_tip + abs(dt)) * enx + tk_out * etx, 2), round((u_tip + abs(dt)) * eny + tk_out * ety, 2))
                            esc_pts = _merge_collinear_points([p0, p1, p2, *_octilinear_bridge(p2, (wx_a, wy_a))[1:]])
                        else:
                            esc_pts = _merge_collinear_points([p0, p1, *_octilinear_bridge(p1, (wx_a, wy_a))[1:]])
                        if _esc_poly_clear(esc_pts, lid_s, esc_w, pp.net, pp):
                            pad_escapes[id(pp)] = (esc_pts, esc_w, cand_nd)
                            used_escape_anchors.add(cand_nd)
                            escape_tracks_by_layer[lid_s].append((pp.net, esc_w, esc_pts))
                            break

    def _astar_steiner(
        net: str,
        pa: PcbPad,
        pb: PcbPad,
        w_mil: float,
        present_penalty: float,
        steiner_seeds: set[tuple[int, int, int]],
        corridor_pad_cells: int | None = None,
    ) -> list[tuple[int, int, int]] | None:
        esc_a = pad_escapes.get(id(pa))
        esc_b = pad_escapes.get(id(pb))
        allowed_layers = plan_layers.get(net, {0, 1})

        if esc_a is not None and esc_a[2][0] in allowed_layers:
            start_seeds = {esc_a[2]}
        else:
            g_start = to_grid(pa.x, pa.y)
            start_layers = (0, 1) if pa.layer_id == 12 else ((1,) if pa.layer_id == 2 else (0,))
            start_layers = tuple(layer for layer in start_layers if layer in allowed_layers)
            start_seeds = {(sl, g_start[0], g_start[1]) for sl in start_layers}

        if esc_b is not None and esc_b[2][0] in allowed_layers:
            g_goal = (esc_b[2][1], esc_b[2][2])
            goal_states = {esc_b[2]}
        else:
            g_goal = to_grid(pb.x, pb.y)
            goal_layers = {0, 1} if pb.layer_id == 12 else ({1} if pb.layer_id == 2 else {0})
            goal_layers &= allowed_layers
            goal_states = {(gl, g_goal[0], g_goal[1]) for gl in goal_layers}

        seed_nodes = start_seeds | steiner_seeds
        if not (seed_nodes & goal_states):
            # O(1) wall check: if every goal state is completely enclosed by foreign pad_owner/hard_blocked on the
            # coarse grid, bail immediately instead of burning 75k expansions (Stage C 7.5-mil rescue routes it cleanly).
            goal_open = False
            for gs in goal_states:
                gl_g, gx_g, gy_g = gs
                if len(allowed_layers) == 2 and (gx_g, gy_g) not in via_blocked:
                    og = (1 - gl_g, gx_g, gy_g)
                    if og not in hard_blocked and not (pad_owner.get(og, set()) - {net}):
                        goal_open = True
                        break
                for dx_g, dy_g, _ in DIRS_8:
                    nx_g, ny_g = gx_g + dx_g, gy_g + dy_g
                    if 0 <= nx_g < nx and 0 <= ny_g < ny:
                        nb_g = (gl_g, nx_g, ny_g)
                        if nb_g not in hard_blocked and not (pad_owner.get(nb_g, set()) - {net}):
                            goal_open = True
                            break
                if goal_open:
                    break
            if not goal_open:
                return None

        if corridor_pad_cells is not None:
            all_xs = [g_goal[0], *(st[1] for st in seed_nodes)]
            all_ys = [g_goal[1], *(st[2] for st in seed_nodes)]
            win_x0 = max(0, min(all_xs) - corridor_pad_cells)
            win_x1 = min(nx - 1, max(all_xs) + corridor_pad_cells)
            win_y0 = max(0, min(all_ys) - corridor_pad_cells)
            win_y1 = min(ny - 1, max(all_ys) + corridor_pad_cells)
            max_expansions = min(18_000, max(5_000, (win_x1 - win_x0 + 1) * (win_y1 - win_y0 + 1) * 2))
        else:
            win_x0, win_x1, win_y0, win_y1 = 0, nx - 1, 0, ny - 1
            max_expansions = min(36_000, max(12_000, nx * ny * 2))

        pq: list[tuple[float, float, tuple[int, int, int]]] = []
        g_score: dict[tuple[int, int, int], float] = {}
        came_from: dict[tuple[int, int, int], tuple[int, int, int]] = {}
        drills_on_path: dict[tuple[int, int, int], tuple[tuple[float, float], ...]] = {}
        fixed_drills = []
        if fabrication is not None:
            fixed_drills.extend((p.x, p.y, p.hole_d, None) for p in all_pads if p.hole_d > 0)
            for routed_net, _a, _b, path, _halos in routed_paths.values():
                for (left, _, _), (right, x, y) in zip(path, path[1:], strict=False):
                    if left != right:
                        vx, vy = to_world(x, y)
                        fixed_drills.append((vx, vy, via_hole, routed_net))

        for st in sorted(seed_nodes):
            g_score[st] = 0.0
            h0 = math.hypot(g_goal[0] - st[1], g_goal[1] - st[2])
            heapq.heappush(pq, (h0, 0.0, st))

        hoffs = _halo_offsets(w_mil)
        is_rf = bool(RF_NET_RE.search(net))
        visited = 0
        while pq and visited < max_expansions:
            _f, gc, cur = heapq.heappop(pq)
            if cur in goal_states:
                path = [cur]
                while cur in came_from:
                    cur = came_from[cur]
                    path.append(cur)
                path.reverse()
                return path
            if gc > g_score.get(cur, float("inf")) + 1e-5:
                continue
            visited += 1
            cl, cx, cy = cur

            for dx, dy, step_len in DIRS_8:
                nx_i, ny_i = cx + dx, cy + dy
                if nx_i < win_x0 or nx_i > win_x1 or ny_i < win_y0 or ny_i > win_y1:
                    continue
                nxt = (cl, nx_i, ny_i)
                if nxt in hard_blocked and nxt not in goal_states:
                    continue
                owners = pad_owner.get(nxt)
                if owners and (len(owners) > 1 or net not in owners) and nxt not in goal_states:
                    continue
                if dx != 0 and dy != 0:
                    c1 = node_usage.get((cl, cx + dx, cy))
                    c2 = node_usage.get((cl, cx, cy + dy))
                    if c1 and c2 and (len(c1) > 1 or net not in c1) and (len(c2) > 1 or net not in c2):
                        continue

                dir_bias = 1.0
                if cl == 0 and dx == 0 and dy != 0:
                    dir_bias = 1.28
                elif cl == 1 and dy == 0 and dx != 0:
                    dir_bias = 1.28

                foreign_occ = 0
                for hdx, hdy in hoffs:
                    hx, hy = nx_i + hdx, ny_i + hdy
                    if 0 <= hx < nx and 0 <= hy < ny:
                        occ = node_usage.get((cl, hx, hy))
                        if occ:
                            foreign_occ += len(occ) - (1 if net in occ else 0)
                cong_cost = foreign_occ * present_penalty * (1.0 + history_cost.get(nxt, 0.0))
                ng = gc + step_len * dir_bias + cong_cost
                if ng < g_score.get(nxt, float("inf")):
                    g_score[nxt] = ng
                    came_from[nxt] = cur
                    if fabrication is not None:
                        drills_on_path[nxt] = drills_on_path.get(cur, ())
                    oct_dx, oct_dy = abs(g_goal[0] - nx_i), abs(g_goal[1] - ny_i)
                    h = (max(oct_dx, oct_dy) - min(oct_dx, oct_dy)) + min(oct_dx, oct_dy) * math.sqrt(2.0)
                    heapq.heappush(pq, (ng + h, ng, nxt))

            if len(allowed_layers) == 2 and not is_rf and (cx, cy) not in via_blocked:
                previous = drills_on_path.get(cur, ())
                vx, vy = to_world(cx, cy)
                if fabrication is not None:
                    min_gap = fabrication.min_hole_gap_mil
                    if any(math.dist((vx, vy), point) + 0.001 < via_hole + min_gap for point in previous):
                        continue
                    if any(
                        math.dist((vx, vy), (x, y)) + 0.001 < (hole + via_hole) / 2.0 + min_gap
                        for x, y, hole, owner in fixed_drills
                        if (x, y, owner) != (vx, vy, net)
                    ):
                        continue
                ol = 1 - cl
                vnxt = (ol, cx, cy)
                owners_o = pad_owner.get(vnxt)
                if vnxt not in hard_blocked and not (owners_o and (len(owners_o) > 1 or net not in owners_o)):
                    occ_o = node_usage.get(vnxt)
                    foreign_o = (len(occ_o) - (1 if net in occ_o else 0)) if occ_o else 0
                    via_cost = 6.5 + foreign_o * present_penalty * (1.0 + history_cost.get(vnxt, 0.0))
                    ng_v = gc + via_cost
                    if ng_v < g_score.get(vnxt, float("inf")):
                        g_score[vnxt] = ng_v
                        came_from[vnxt] = cur
                        if fabrication is not None:
                            drills_on_path[vnxt] = (*previous, (vx, vy))
                        oct_dx, oct_dy = abs(g_goal[0] - cx), abs(g_goal[1] - cy)
                        h = (max(oct_dx, oct_dy) - min(oct_dx, oct_dy)) + min(oct_dx, oct_dy) * math.sqrt(2.0)
                        heapq.heappush(pq, (ng_v + h, ng_v, vnxt))

        return None

    corridor_cells = max(24, int(round(450.0 / grid_mil))) if nx * ny >= 18_000 else None
    if has_fine_pitch:
        eff_passes = min(max_passes, 4)
    elif len(connections) >= 120:
        eff_passes = min(max_passes, 6)
    else:
        eff_passes = max_passes
    failed_priority: set[int] = set()
    prev_failed_count = len(connections) + 1

    for p_idx in range(eff_passes):
        present_pen = 14.0 * (2.2 ** p_idx)
        ripped_nets: set[str] = set()
        # Route previously failed connections FIRST on retry passes so they claim corridors before longer nets
        cid_order = sorted(range(len(connections)), key=lambda idx_c: (0 if idx_c in failed_priority else 1, idx_c))
        for cid in cid_order:
            _prio, net, eidx, pa, pb = connections[cid]
            w_mil = width_for(net)
            if cid in routed_paths:
                _n, _a, _b, _old_p, old_halos = routed_paths[cid]
                has_conflict = any(len(node_usage.get(hc, set()) - {net}) > 0 for hc in old_halos)
                if not has_conflict and net not in ripped_nets:
                    continue
                for hc in old_halos:
                    s = node_usage.get(hc)
                    if s:
                        s.discard(net)
                routed_paths.pop(cid, None)
                ripped_nets.add(net)

            prior_tree: set[tuple[int, int, int]] = set()
            if eidx > 0:
                for r_cid, (r_n, _ra, _rb, r_p, _rh) in routed_paths.items():
                    if r_n == net and connections[r_cid][2] < eidx:
                        prior_tree.update(r_p)

            path = _astar_steiner(net, pa, pb, w_mil, present_pen, prior_tree, corridor_pad_cells=corridor_cells)
            if path is None and corridor_cells is not None and p_idx == 0:
                path = _astar_steiner(net, pa, pb, w_mil, present_pen, prior_tree, corridor_pad_cells=None)
            if path is not None:
                halos = list({hc for nd in path for hc in _halo_cells(nd, w_mil)})
                routed_paths[cid] = (net, pa, pb, path, halos)
                net_tree_nodes.setdefault(net, set()).update(path)
                for hc in halos:
                    node_usage.setdefault(hc, set()).add(net)

        congested_nodes = [nd for nd, nets_s in node_usage.items() if len(nets_s) > 1]
        failed_priority = {cid for cid in range(len(connections)) if cid not in routed_paths}
        if not congested_nodes and (not failed_priority or (p_idx >= 2 and len(failed_priority) >= prev_failed_count)):
            break
        prev_failed_count = len(failed_priority)
        for nd in congested_nodes:
            history_cost[nd] = history_cost.get(nd, 0.0) + 1.8

        # Targeted blocking-net rip-up around failed endpoints so next pass routes them unobstructed
        if failed_priority and p_idx < eff_passes - 1:
            block_nets: set[str] = set()
            for fcid in failed_priority:
                _fp, fnet, _fe, fpa, fpb = connections[fcid]
                for ep in (fpa, fpb):
                    esc_ep = pad_escapes.get(id(ep))
                    gex, gey = (esc_ep[2][1], esc_ep[2][2]) if esc_ep is not None else to_grid(ep.x, ep.y)
                    for li_b in (0, 1):
                        for ox_b in range(-2, 3):
                            for oy_b in range(-2, 3):
                                nd_b = (li_b, gex + ox_b, gey + oy_b)
                                occ_b = node_usage.get(nd_b)
                                if occ_b:
                                    block_nets.update(occ_b - {fnet})
                                history_cost[nd_b] = history_cost.get(nd_b, 0.0) + 1.0
            for r_cid in list(routed_paths.keys()):
                r_n, _ra, _rb, _rp, r_halos = routed_paths[r_cid]
                if r_n in block_nets:
                    for hc in r_halos:
                        s = node_usage.get(hc)
                        if s:
                            s.discard(r_n)
                    routed_paths.pop(r_cid, None)

    tracks_out: list[TrackSpec] = list(pre_routed_xtal_tracks)
    vias_out: list[ViaSpec] = []
    placed_vias: set[tuple[str, float, float]] = set()
    emitted_pad_escapes: set[int] = set()
    gnd_return_vias_added = 0
    unrouted: list[dict[str, Any]] = []
    rescue_candidates: list[tuple[str, PcbPad, PcbPad, float]] = []

    # Fast spatial collision guard for global emission (prevents any off-grid pad bridge or chamfer short!)
    G_BUCK = 120.0
    g_pad_b: dict[tuple[int, int], list[PcbPad]] = {}
    g_trk_b: dict[tuple[int, int, int], list[TrackSpec]] = {}
    g_via_b: dict[tuple[int, int], list[ViaSpec]] = {}

    def _gbr(lo: float, hi: float) -> range:
        return range(int(math.floor(lo / G_BUCK)), int(math.floor(hi / G_BUCK)) + 1)

    for p0 in all_pads:
        for bx in _gbr(p0.x - p0.width / 2.0 - 25.0, p0.x + p0.width / 2.0 + 25.0):
            for by in _gbr(p0.y - p0.height / 2.0 - 25.0, p0.y + p0.height / 2.0 + 25.0):
                g_pad_b.setdefault((bx, by), []).append(p0)

    def _g_idx_t(t: TrackSpec) -> None:
        m = t.width / 2.0 + 25.0
        for bx in _gbr(min(t.x1, t.x2) - m, max(t.x1, t.x2) + m):
            for by in _gbr(min(t.y1, t.y2) - m, max(t.y1, t.y2) + m):
                g_trk_b.setdefault((t.layer_id, bx, by), []).append(t)

    def _g_idx_v(v: ViaSpec) -> None:
        m = v.via_d / 2.0 + 25.0
        for bx in _gbr(v.x - m, v.x + m):
            for by in _gbr(v.y - m, v.y + m):
                g_via_b.setdefault((bx, by), []).append(v)

    for t0 in list(pre_tracks or ()) + tracks_out:
        _g_idx_t(t0)
    for v0 in list(pre_vias or ()) + [
        ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d) for v in pcb.footprint_vias
    ]:
        _g_idx_v(v0)

    def _global_batch_clear(cand_t: list[TrackSpec], cand_v: list[ViaSpec], net: str) -> bool:
        if fabrication is not None:
            clr_g = max(6.12, fabrication.copper_clearance_mil + 0.15)
            min_hole_gap = max(10.2, fabrication.min_hole_gap_mil + 0.2)
        else:
            clr_g = 6.12 if has_fine_pitch else max(10.0, clearance)
            min_hole_gap = 12.2
        for t in cand_t:
            hw = t.width / 2.0
            m = hw + clr_g + 20.0
            seen_p: set[int] = set()
            seen_t: set[int] = set()
            seen_v: set[int] = set()
            for bx in _gbr(min(t.x1, t.x2) - m, max(t.x1, t.x2) + m):
                for by in _gbr(min(t.y1, t.y2) - m, max(t.y1, t.y2) + m):
                    for op in g_pad_b.get((bx, by), ()):
                        oid = id(op)
                        if oid in seen_p or op.net == net or op.layer_id not in {t.layer_id, 12}:
                            continue
                        seen_p.add(oid)
                        if _seg_to_rect_dist(
                            t.x1, t.y1, t.x2, t.y2,
                            op.x - op.width / 2.0, op.y - op.height / 2.0,
                            op.x + op.width / 2.0, op.y + op.height / 2.0,
                        ) < hw + clr_g:
                            return False
                    for ot in g_trk_b.get((t.layer_id, bx, by), ()):
                        tid = id(ot)
                        if tid in seen_t or ot.net == net:
                            continue
                        seen_t.add(tid)
                        if _seg_to_seg_dist(t.x1, t.y1, t.x2, t.y2, ot.x1, ot.y1, ot.x2, ot.y2) < hw + ot.width / 2.0 + clr_g:
                            return False
                    for ov in g_via_b.get((bx, by), ()):
                        vid = id(ov)
                        if vid in seen_v or ov.net == net:
                            continue
                        seen_v.add(vid)
                        min_req = max(
                            hw + ov.via_d / 2.0 + clr_g,
                            (hw + ov.hole_d / 2.0 + max(7.2, clr_g)) if ov.hole_d > 0 else 0.0,
                        )
                        if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, ov.x, ov.y) < min_req:
                            return False
        for v_idx, v in enumerate(cand_v):
            vr = v.via_d / 2.0
            hr = v.hole_d / 2.0
            for prev_v in cand_v[:v_idx]:
                if math.hypot(v.x - prev_v.x, v.y - prev_v.y) < hr + prev_v.hole_d / 2.0 + min_hole_gap:
                    return False
            m = max(vr + clr_g, hr + 25.0 + min_hole_gap) + 5.0
            for bx in _gbr(v.x - m, v.x + m):
                for by in _gbr(v.y - m, v.y + m):
                    for op in g_pad_b.get((bx, by), ()):
                        if op.hole_d > 0 and math.hypot(v.x - op.x, v.y - op.y) < hr + op.hole_d / 2.0 + min_hole_gap:
                            return False
                        if op.net == net:
                            continue
                        if _point_to_rect_dist(
                            v.x, v.y,
                            op.x - op.width / 2.0, op.y - op.height / 2.0,
                            op.x + op.width / 2.0, op.y + op.height / 2.0,
                        ) < vr + clr_g:
                            return False
                    for lid_v in (1, 2):
                        for ot in g_trk_b.get((lid_v, bx, by), ()):
                            if ot.net == net:
                                continue
                            if _seg_to_point_dist(ot.x1, ot.y1, ot.x2, ot.y2, v.x, v.y) < vr + ot.width / 2.0 + clr_g:
                                return False
                    for ov in g_via_b.get((bx, by), ()):
                        dist_v = math.hypot(v.x - ov.x, v.y - ov.y)
                        if dist_v < hr + ov.hole_d / 2.0 + min_hole_gap:
                            return False
                        if ov.net == net:
                            continue
                        if dist_v < vr + ov.via_d / 2.0 + clr_g:
                            return False
        return True

    tapped_world_pts: set[tuple[str, int, float, float]] = set()
    for cid, (_prio, net, eidx, _pa, _pb) in enumerate(connections):
        if cid in routed_paths and eidx > 0:
            _n, _a, _b, gp, _h = routed_paths[cid]
            if gp:
                lid0 = 1 if gp[0][0] == 0 else 2
                wx, wy = to_world(gp[0][1], gp[0][2])
                tapped_world_pts.add((net, lid0, wx, wy))

    def _collect_pad_escape(pad_obj: PcbPad, net_name: str) -> list[TrackSpec]:
        pid_k = id(pad_obj)
        if pid_k in emitted_pad_escapes or pid_k not in pad_escapes:
            return []
        esc_pts, esc_w, anc = pad_escapes[pid_k]
        lid_e = 1 if anc[0] == 0 else 2
        return [
            TrackSpec(net=net_name, layer_id=lid_e, x1=ax, y1=ay, x2=bx, y2=by, width=esc_w)
            for (ax, ay), (bx, by) in zip(esc_pts, esc_pts[1:], strict=False)
            if math.hypot(bx - ax, by - ay) >= 0.05
        ]

    rejected_global_nets: set[str] = set()
    for cid, (_prio, net, _eidx, pa, pb) in enumerate(connections):
        w_mil = width_for(net)
        if cid not in routed_paths or net in rejected_global_nets:
            rescue_candidates.append((net, pa, pb, w_mil))
            rejected_global_nets.add(net)
            continue
        _n, _a, _b, gpath, halos = routed_paths[cid]
        if any(len(node_usage.get(hc, set()) - {net}) > 0 for hc in halos):
            rescue_candidates.append((net, pa, pb, w_mil))
            rejected_global_nets.add(net)
            continue

        esc_a = pad_escapes.get(id(pa))
        esc_b = pad_escapes.get(id(pb))
        started_at_pa = (
            (esc_a is not None and gpath[0] == esc_a[2])
            or (esc_a is None and to_grid(pa.x, pa.y) == (gpath[0][1], gpath[0][2]))
        )

        cand_tracks: list[TrackSpec] = []
        cand_vias: list[ViaSpec] = []
        cand_gnd_vias: list[tuple[ViaSpec, tuple[int, int]]] = []
        used_esc_ids: list[int] = []

        if started_at_pa and esc_a is not None:
            et = _collect_pad_escape(pa, net)
            if et:
                cand_tracks.extend(et)
                used_esc_ids.append(id(pa))
        if esc_b is not None:
            et = _collect_pad_escape(pb, net)
            if et:
                cand_tracks.extend(et)
                used_esc_ids.append(id(pb))

        runs: list[tuple[int, list[tuple[int, int]]]] = []
        for gl, ix, iy in gpath:
            lid = 1 if gl == 0 else 2
            if not runs or runs[-1][0] != lid:
                if runs:
                    vx, vy = to_world(ix, iy)
                    if (net, round(vx, 1), round(vy, 1)) not in placed_vias:
                        cand_vias.append(ViaSpec(net=net, x=vx, y=vy, via_d=via_diameter, hole_d=via_hole))
                    if board_plan is None and is_4layer and HS_NET_RE.search(net) and "GND" in pcb.nets:
                        for cdx, cdy in ((4, 0), (-4, 0), (0, 4), (0, -4)):
                            gix, giy = ix + cdx, iy + cdy
                            if 0 <= gix < nx and 0 <= giy < ny and (gix, giy) not in via_blocked:
                                if not node_usage.get((0, gix, giy)) and not node_usage.get((1, gix, giy)):
                                    gvx, gvy = to_world(gix, giy)
                                    cand_gnd_vias.append((ViaSpec(net="GND", x=gvx, y=gvy, via_d=24.2, hole_d=12.1), (gix, giy)))
                                    break
                runs.append((lid, [(ix, iy)]))
            else:
                runs[-1][1].append((ix, iy))

        for r_idx, (lid, g_coords) in enumerate(runs):
            w_pts = [to_world(ix, iy) for ix, iy in g_coords]
            if r_idx == 0 and started_at_pa and esc_a is None:
                w_pts = _octilinear_bridge((pa.x, pa.y), w_pts[0]) + w_pts[1:]
            if r_idx == len(runs) - 1 and esc_b is None:
                tail = list(reversed(_octilinear_bridge((pb.x, pb.y), w_pts[-1])))
                w_pts = w_pts[:-1] + tail
            layer_taps = {(px, py) for (tn, tl, px, py) in tapped_world_pts if tn == net and tl == lid}
            merged_pts = _merge_collinear_points(w_pts, preserve_pts=layer_taps)
            has_tap = any(pt in layer_taps for pt in merged_pts)
            clean_pts = merged_pts if has_tap else _chamfer_90deg_polyline(merged_pts, chamfer_mil=15.0)
            for (x1, y1), (x2, y2) in zip(clean_pts, clean_pts[1:], strict=False):
                if math.hypot(x2 - x1, y2 - y1) >= 0.05:
                    cand_tracks.append(TrackSpec(net=net, layer_id=lid, x1=x1, y1=y1, x2=x2, y2=y2, width=w_mil))

        if not _global_batch_clear(cand_tracks, cand_vias, net):
            rescue_candidates.append((net, pa, pb, w_mil))
            rejected_global_nets.add(net)
            continue

        emitted_pad_escapes.update(used_esc_ids)
        for v_ok in cand_vias:
            vkey_ok = (v_ok.net, round(v_ok.x, 1), round(v_ok.y, 1))
            if vkey_ok not in placed_vias:
                vias_out.append(v_ok)
                placed_vias.add(vkey_ok)
                _g_idx_v(v_ok)
        for gv_ok, gxy_ok in cand_gnd_vias:
            if _global_batch_clear([], [gv_ok], "GND"):
                vias_out.append(gv_ok)
                via_blocked.add(gxy_ok)
                _g_idx_v(gv_ok)
                gnd_return_vias_added += 1
        for t_ok in cand_tracks:
            tracks_out.append(t_ok)
            _g_idx_t(t_ok)

    # Stage C: Targeted 7.5 mil physical-geometry 2-layer A* rescue pass for any holdout nets!
    fine_rescued_count = 0
    if rescue_candidates:
        r_tracks, r_vias, unrouted = _rescue_unrouted_fine_grid(
            pcb,
            rescue_candidates,
            list(pre_tracks or ()) + tracks_out,
            list(pre_vias or ()) + vias_out,
            all_pads,
            via_diameter,
            via_hole,
            has_fine_pitch=has_fine_pitch,
            clearance_mil=clearance,
            fabrication=fabrication,
            plan_layers=plan_layers,
            plan_widths=plan_widths,
            deadline=monotonic() + rescue_seconds if rescue_seconds is not None else math.inf,
        )
        tracks_out.extend(r_tracks)
        vias_out.extend(r_vias)
        fine_rescued_count = len(rescue_candidates) - len(unrouted)

    # Run 135-deg Differential-Pair Trombone Skew Tuning (respecting pre-tracks & vias)
    diff_tuned = []
    if board_plan is None:
        tracks_out, diff_tuned = tune_diff_pair_lengths(
            tracks_out,
            all_pads,
            pcb.board_bbox,
            extra_tracks=pre_tracks,
            all_vias=list(pre_vias or ()) + vias_out,
        )

    conn_total = len(connections) + pre_routed_conn_count
    conn_routed = len(connections) - len(unrouted) + pre_routed_conn_count
    return {
        "ok": len(unrouted) == 0,
        "engine": "builtin_45deg_escape_pathfinder_rescue",
        "stackup": profile["stackup"],
        "grid_mil": grid_mil,
        "connections_total": conn_total,
        "connections_routed": conn_routed,
        "routing_completion_pct": round(100.0 * conn_routed / max(1, conn_total), 2),
        "fine_pitch_escapes_used": len(emitted_pad_escapes),
        "fine_pitch_escape_candidates": len(pad_escapes),
        "routing_corridor_cells": corridor_cells,
        "fine_grid_rescued": fine_rescued_count,
        "unrouted": unrouted,
        "tracks": tracks_out,
        "vias": vias_out,
        "companion_gnd_vias_added": gnd_return_vias_added,
        "diff_pairs_tuned": diff_tuned,
    }


def synthesize_post_route_fanout_and_pours(
    pcb: ParsedPcb,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    *,
    include_plane_fanout: bool = True,
    include_perimeter_stitch: bool = True,
    include_pours: bool = True,
) -> dict[str, Any]:
    """`v1.2.0` Inclusive Plane Dog-Bone Fanout (Pre-Route Belly-First for LQFP) + `EP` Thermal Vias + 4-Layer `POUR` Zones."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2, 15, 16}) or [1, 2]
    is_4layer = len(copper_layers) >= 4

    tracks = list(existing_tracks) if existing_tracks is not None else [
        TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width) for t in pcb.tracks
    ]
    vias = list(existing_vias) if existing_vias is not None else [
        ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d) for v in pcb.vias
    ]

    via_records: list[tuple[float, float, float, str]] = [
        (v.x, v.y, max(v.via_d / 2.0, v.hole_d / 2.0), v.net) for v in vias
    ] + [
        (v.x, v.y, max(v.via_d / 2.0, v.hole_d / 2.0), v.net) for v in pcb.footprint_vias
    ]
    all_pads: list[PcbPad] = [p for c in pcb.components.values() for p in c.pads]
    hole_records: list[tuple[float, float, float]] = [
        (v.x, v.y, v.hole_d) for v in vias if v.hole_d > 0
    ] + [
        (v.x, v.y, v.hole_d) for v in pcb.footprint_vias if v.hole_d > 0
    ] + [
        (p.x, p.y, p.hole_d) for p in all_pads if p.hole_d > 0
    ]
    fanout_tracks: list[TrackSpec] = []
    fanout_vias: list[ViaSpec] = []

    BUCKET = 160.0
    pad_buckets: dict[tuple[int, int], list[PcbPad]] = {}
    via_buckets: dict[tuple[int, int], list[tuple[float, float, float, str]]] = {}
    track_all_buckets: dict[tuple[int, int], list[TrackSpec]] = {}
    track_layer_buckets: dict[tuple[int, int, int], list[TrackSpec]] = {}

    def _b_range(lo: float, hi: float) -> range:
        return range(int(math.floor(lo / BUCKET)), int(math.floor(hi / BUCKET)) + 1)

    for p_item in all_pads:
        m_pad = 36.0
        for bix in _b_range(p_item.x - p_item.width / 2.0 - m_pad, p_item.x + p_item.width / 2.0 + m_pad):
            for biy in _b_range(p_item.y - p_item.height / 2.0 - m_pad, p_item.y + p_item.height / 2.0 + m_pad):
                pad_buckets.setdefault((bix, biy), []).append(p_item)

    def _index_via(vx_i: float, vy_i: float, vr_i: float, vnet_i: str) -> None:
        via_buckets.setdefault((int(math.floor(vx_i / BUCKET)), int(math.floor(vy_i / BUCKET))), []).append((vx_i, vy_i, vr_i, vnet_i))

    def _index_track(tr_i: TrackSpec) -> None:
        hw = tr_i.width / 2.0 + 30.0
        for bix in _b_range(min(tr_i.x1, tr_i.x2) - hw, max(tr_i.x1, tr_i.x2) + hw):
            for biy in _b_range(min(tr_i.y1, tr_i.y2) - hw, max(tr_i.y1, tr_i.y2) + hw):
                track_all_buckets.setdefault((bix, biy), []).append(tr_i)
                track_layer_buckets.setdefault((tr_i.layer_id, bix, biy), []).append(tr_i)

    for vx0, vy0, vr0, vn0 in via_records:
        _index_via(vx0, vy0, vr0, vn0)
    for t0 in tracks:
        _index_track(t0)

    def _record_fanout_track(ts_new: TrackSpec) -> None:
        fanout_tracks.append(ts_new)
        _index_track(ts_new)

    def _record_fanout_via(vs_new: ViaSpec, rad_new: float) -> None:
        fanout_vias.append(vs_new)
        via_records.append((vs_new.x, vs_new.y, rad_new, vs_new.net))
        if vs_new.hole_d > 0:
            hole_records.append((vs_new.x, vs_new.y, vs_new.hole_d))
        _index_via(vs_new.x, vs_new.y, rad_new, vs_new.net)

    hv_pads_all = [p for c in pcb.components.values() for p in c.pads if is_hv_net_name(p.net)]

    def _via_legal(vx: float, vy: float, via_r: float, net: str, min_smd_dam: float = 8.0) -> bool:
        if vx < bx1 + 35.0 or vx > bx2 - 35.0 or vy < by1 + 35.0 or vy > by2 - 35.0:
            return False
        if not is_hv_net_name(net):
            for hp in hv_pads_all:
                hdx = max(0.0, abs(vx - hp.x) - hp.width / 2.0)
                hdy = max(0.0, abs(vy - hp.y) - hp.height / 2.0)
                if math.hypot(hdx, hdy) - via_r < 110.0:
                    return False
        cbx, cby = int(math.floor(vx / BUCKET)), int(math.floor(vy / BUCKET))
        for dbx in (-1, 0, 1):
            for dby in (-1, 0, 1):
                for ox, oy, orad, _onet in via_buckets.get((cbx + dbx, cby + dby), ()):
                    if math.hypot(vx - ox, vy - oy) < via_r + orad + 8.0:
                        return False
        for p in pad_buckets.get((cbx, cby), ()):
            if p.hole_d > 0 and math.hypot(vx - p.x, vy - p.y) < (12.1 + p.hole_d) / 2.0 + 12.6:
                return False
            dx = max(0.0, abs(vx - p.x) - p.width / 2.0)
            dy = max(0.0, abs(vy - p.y) - p.height / 2.0)
            edge_dist = math.hypot(dx, dy) - via_r
            req = min_smd_dam if p.net == net else 9.0
            if edge_dist < req:
                return False
        for t in track_all_buckets.get((cbx, cby), ()):
            if t.net == net:
                continue
            if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, vx, vy) < via_r + t.width / 2.0 + 7.5:
                return False
        return True

    def _stub_legal(
        pts: list[tuple[float, float]],
        layer_id: int,
        stub_w: float,
        net: str,
        *,
        pad_clr: float = 7.5,
        track_clr: float = 7.0,
    ) -> bool:
        half_w = stub_w / 2.0
        for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
            rx_s = _b_range(min(x1, x2) - half_w - 25.0, max(x1, x2) + half_w + 25.0)
            ry_s = _b_range(min(y1, y2) - half_w - 25.0, max(y1, y2) + half_w + 25.0)
            seen_t: set[int] = set()
            seen_p: set[int] = set()
            for bix in rx_s:
                for biy in ry_s:
                    for t in track_layer_buckets.get((layer_id, bix, biy), ()):
                        tid = id(t)
                        if tid in seen_t or t.net == net:
                            continue
                        seen_t.add(tid)
                        if _seg_to_seg_dist(x1, y1, x2, y2, t.x1, t.y1, t.x2, t.y2) < half_w + t.width / 2.0 + track_clr:
                            return False
                    for ox, oy, orad, onet in via_buckets.get((bix, biy), ()):
                        if onet == net:
                            continue
                        if _seg_to_point_dist(x1, y1, x2, y2, ox, oy) < half_w + orad + max(6.4, pad_clr):
                            return False
            for bix in rx_s:
                for biy in ry_s:
                    for p_oth in pad_buckets.get((bix, biy), ()):
                        pid_o = id(p_oth)
                        if pid_o in seen_p or p_oth.net == net or p_oth.layer_id not in {layer_id, 12}:
                            continue
                        seen_p.add(pid_o)
                        rx = p_oth.width / 2.0 + half_w + pad_clr
                        ry = p_oth.height / 2.0 + half_w + pad_clr
                        if max(x1, x2) < p_oth.x - rx or min(x1, x2) > p_oth.x + rx:
                            continue
                        if max(y1, y2) < p_oth.y - ry or min(y1, y2) > p_oth.y + ry:
                            continue
                        if _seg_to_rect_dist(
                            x1, y1, x2, y2,
                            p_oth.x - p_oth.width / 2.0, p_oth.y - p_oth.height / 2.0,
                            p_oth.x + p_oth.width / 2.0, p_oth.y + p_oth.height / 2.0,
                        ) < half_w + pad_clr:
                            return False
        return True

    ep_vias_added = 0
    dogbones_added = 0
    stitch_vias_added = 0
    plane_pads_total = 0
    plane_pads_connected = 0
    pad_gaps = _compute_component_pad_gaps(pcb)
    two_pin_smd_ids = _collect_two_pin_smd_pad_ids(pcb)

    for des, comp in sorted(pcb.components.items()):
        if not des.upper().startswith("U"):
            continue
        for p in comp.pads:
            if p.net.upper() in {"GND", "PGND", "AGND"} and p.layer_id in {1, 2} and p.width >= 75.0 and p.height >= 75.0:
                has_ep = any(math.hypot(vx - p.x, vy - p.y) <= max(p.width, p.height) * 0.6 for vx, vy, _, _ in via_records)
                if not has_ep:
                    for ox in (-20.0, 20.0):
                        for oy in (-20.0, 20.0):
                            vx, vy = round(p.x + ox, 2), round(p.y + oy, 2)
                            if any(math.hypot(vx - hx, vy - hy) < (12.1 + hd) / 2.0 + 12.6 for hx, hy, hd in hole_records):
                                continue
                            _record_fanout_via(ViaSpec(net=p.net, x=vx, y=vy, via_d=24.2, hole_d=12.1), 12.1)
                            ep_vias_added += 1

    primary_4l_pwr = _select_primary_4l_power_net(all_pads) if is_4layer else None
    gnd_plane_set = {"GND", "AGND", "PGND", "DGND"}
    if is_4layer and include_plane_fanout:
        cand_offsets: list[tuple[float, float]] = []
        for rad in (44.0, 56.0, 70.0, 88.0, 108.0, 132.0, 160.0):
            d_diag = round(rad * 0.7071, 1)
            cand_offsets.extend(
                [
                    (rad, 0.0), (-rad, 0.0), (0.0, rad), (0.0, -rad),
                    (d_diag, d_diag), (-d_diag, d_diag), (d_diag, -d_diag), (-d_diag, -d_diag),
                ]
            )
        for comp in pcb.components.values():
            cx_comp, cy_comp = comp.x, comp.y
            has_big_ep = any(pp.width >= 75.0 and pp.height >= 75.0 for pp in comp.pads)
            prefer_inward_belly = len(comp.pads) >= 24 and not has_big_ep
            for p in comp.pads:
                if not p.net or p.layer_id not in {1, 2}:
                    continue
                if p.net.upper() not in gnd_plane_set and (primary_4l_pwr is None or p.net != primary_4l_pwr):
                    continue
                plane_pads_total += 1
                if any(
                    vnet == p.net and abs(vx - p.x) <= p.width / 2.0 and abs(vy - p.y) <= p.height / 2.0
                    for vx, vy, _vr, vnet in via_records
                ):
                    plane_pads_connected += 1
                    continue

                sib_gap = pad_gaps.get(id(p), 999.0)
                is_fine_pad = sib_gap < 22.0 or min(p.width, p.height) <= 16.0
                if is_fine_pad:
                    stub_w = 7.0
                    p_clr = 6.3
                    t_clr = 6.3
                else:
                    stub_w = 20.0 if p.net.upper() in {"GND", "VDD24V", "VDD24V_IN", "VDD24V_SENSED", "VPP24V", "VCC3V8"} else 16.0
                    p_clr = 7.5
                    t_clr = 7.0
                connected = False

                nearby_same_vias = sorted(
                    [
                        (math.hypot(vx - p.x, vy - p.y), vx, vy)
                        for vx, vy, _vr, vnet in via_records
                        if vnet == p.net and math.hypot(vx - p.x, vy - p.y) <= 140.0
                    ]
                )
                for _dist, svx, svy in nearby_same_vias:
                    pts = _merge_collinear_points(_octilinear_bridge((p.x, p.y), (svx, svy)))
                    if len(pts) >= 2 and _stub_legal(pts, p.layer_id, stub_w, p.net, pad_clr=p_clr, track_clr=t_clr):
                        for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
                            _record_fanout_track(TrackSpec(net=p.net, layer_id=p.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=stub_w))
                        connected = True
                        break
                if connected:
                    plane_pads_connected += 1
                    continue

                # Inward hollow-belly candidates FIRST for LQFP ICs (keeps outer perimeter 100% open for signals!)
                local_cands: list[tuple[float, float]] = []
                if is_fine_pad:
                    ddx, ddy = p.x - cx_comp, p.y - cy_comp
                    if p.width > p.height * 1.15:
                        onx, ony = (1.0 if ddx >= 0 else -1.0), 0.0
                    elif p.height > p.width * 1.15:
                        onx, ony = 0.0, (1.0 if ddy >= 0 else -1.0)
                    elif abs(ddx) >= abs(ddy):
                        onx, ony = (1.0 if ddx >= 0 else -1.0), 0.0
                    else:
                        onx, ony = 0.0, (1.0 if ddy >= 0 else -1.0)
                    for r_out in (44.0, 56.0, 70.0, 86.0, 106.0, 128.0, 152.0):
                        if prefer_inward_belly:
                            local_cands.append((round(-onx * r_out, 1), round(-ony * r_out, 1)))
                            local_cands.append((round(onx * r_out, 1), round(ony * r_out, 1)))
                        else:
                            local_cands.append((round(onx * r_out, 1), round(ony * r_out, 1)))
                            local_cands.append((round(-onx * r_out, 1), round(-ony * r_out, 1)))
                local_cands.extend(cand_offsets)

                for dam_req in (8.0, 6.4):
                    for odx, ody in local_cands:
                        scale_r = 1.0 if is_fine_pad else max(1.0, (max(p.width, p.height) / 2.0 + 22.0) / 44.0)
                        vx = round(p.x + odx * scale_r, 2)
                        vy = round(p.y + ody * scale_r, 2)
                        if not _via_legal(vx, vy, 12.1, p.net, min_smd_dam=dam_req):
                            continue
                        pts = _merge_collinear_points(_octilinear_bridge((p.x, p.y), (vx, vy)))
                        if not _stub_legal(pts, p.layer_id, stub_w, p.net, pad_clr=p_clr, track_clr=t_clr):
                            continue
                        for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
                            _record_fanout_track(TrackSpec(net=p.net, layer_id=p.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=stub_w))
                        _record_fanout_via(ViaSpec(net=p.net, x=vx, y=vy, via_d=24.2, hole_d=12.1), 12.1)
                        dogbones_added += 1
                        connected = True
                        break
                    if connected:
                        break

                if not connected:
                    esc_w = 6.0 if is_fine_pad else min(stub_w, 10.0)
                    step_e = 8.0 if is_fine_pad else 15.0
                    max_steps_e = 26 if is_fine_pad else 18
                    q_bfs: list[tuple[int, int]] = [(0, 0)]
                    parent_e: dict[tuple[int, int], tuple[int, int] | None] = {(0, 0): None}
                    hit_goal: tuple[str, tuple[int, int], tuple[float, float]] | None = None
                    qi = 0
                    while qi < len(q_bfs) and hit_goal is None:
                        ix_e, iy_e = q_bfs[qi]
                        qi += 1
                        wx_e = round(p.x + ix_e * step_e, 2)
                        wy_e = round(p.y + iy_e * step_e, 2)
                        if (ix_e, iy_e) != (0, 0):
                            cbx_e, cby_e = int(math.floor(wx_e / BUCKET)), int(math.floor(wy_e / BUCKET))
                            for dbx_e in (-1, 0, 1):
                                for dby_e in (-1, 0, 1):
                                    for vx_s, vy_s, _vr_s, vnet_s in via_buckets.get((cbx_e + dbx_e, cby_e + dby_e), ()):
                                        if vnet_s == p.net and math.hypot(vx_s - wx_e, vy_s - wy_e) <= step_e * 1.4:
                                            br = _merge_collinear_points(_octilinear_bridge((wx_e, wy_e), (vx_s, vy_s)))
                                            if _stub_legal(br, p.layer_id, esc_w, p.net, pad_clr=p_clr, track_clr=t_clr):
                                                hit_goal = ("reuse_via", (ix_e, iy_e), (vx_s, vy_s))
                                                break
                                    if hit_goal is not None:
                                        break
                                if hit_goal is not None:
                                    break
                            if hit_goal is not None:
                                break
                            if _via_legal(wx_e, wy_e, 12.1, p.net, min_smd_dam=6.4):
                                hit_goal = ("drop_via", (ix_e, iy_e), (wx_e, wy_e))
                                break
                        if abs(ix_e) >= max_steps_e or abs(iy_e) >= max_steps_e:
                            continue
                        for dx_e, dy_e, _c in DIRS_8:
                            nxt_e = (ix_e + dx_e, iy_e + dy_e)
                            if nxt_e in parent_e:
                                continue
                            nwx = round(p.x + nxt_e[0] * step_e, 2)
                            nwy = round(p.y + nxt_e[1] * step_e, 2)
                            if nwx < bx1 + 35.0 or nwx > bx2 - 35.0 or nwy < by1 + 35.0 or nwy > by2 - 35.0:
                                continue
                            if not _stub_legal([(wx_e, wy_e), (nwx, nwy)], p.layer_id, esc_w, p.net, pad_clr=p_clr, track_clr=t_clr):
                                continue
                            parent_e[nxt_e] = (ix_e, iy_e)
                            q_bfs.append(nxt_e)

                    if hit_goal is not None:
                        g_kind, g_cell, g_xy = hit_goal
                        chain_pts: list[tuple[float, float]] = []
                        cur_c: tuple[int, int] | None = g_cell
                        while cur_c is not None:
                            chain_pts.append((round(p.x + cur_c[0] * step_e, 2), round(p.y + cur_c[1] * step_e, 2)))
                            cur_c = parent_e[cur_c]
                        chain_pts.reverse()
                        if g_kind == "reuse_via":
                            chain_pts.extend(_octilinear_bridge(chain_pts[-1], g_xy)[1:])
                        clean_e = _merge_collinear_points(chain_pts)
                        for (x1, y1), (x2, y2) in zip(clean_e, clean_e[1:], strict=False):
                            _record_fanout_track(TrackSpec(net=p.net, layer_id=p.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=esc_w))
                        if g_kind == "drop_via":
                            _record_fanout_via(ViaSpec(net=p.net, x=g_xy[0], y=g_xy[1], via_d=24.2, hole_d=12.1), 12.1)
                        dogbones_added += 1
                        connected = True

                if not connected:
                    dam_fallback = 6.4 if id(p) in two_pin_smd_ids else -999.0
                    span_r = 144 if id(p) in two_pin_smd_ids else 90
                    pocket_pts = sorted(
                        [(ox_p, oy_p) for ox_p in range(-span_r + 6, span_r, 6) for oy_p in range(-span_r + 6, span_r, 6)],
                        key=lambda xy: math.hypot(xy[0], xy[1]),
                    )
                    for ox_p, oy_p in pocket_pts:
                        vx_p, vy_p = round(p.x + ox_p, 2), round(p.y + oy_p, 2)
                        if not _via_legal(vx_p, vy_p, 12.1, p.net, min_smd_dam=dam_fallback):
                            continue
                        br_p = _merge_collinear_points(_octilinear_bridge((p.x, p.y), (vx_p, vy_p)))
                        if len(br_p) >= 2 and not _stub_legal(br_p, p.layer_id, 6.0 if is_fine_pad else 10.0, p.net, pad_clr=6.3, track_clr=6.3):
                            continue
                        for (x1, y1), (x2, y2) in zip(br_p, br_p[1:], strict=False):
                            _record_fanout_track(TrackSpec(net=p.net, layer_id=p.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=6.0 if is_fine_pad else 10.0))
                        _record_fanout_via(ViaSpec(net=p.net, x=vx_p, y=vy_p, via_d=24.2, hole_d=12.1), 12.1)
                        dogbones_added += 1
                        connected = True
                        break

                if connected:
                    plane_pads_connected += 1

    if include_perimeter_stitch and "GND" in pcb.nets and (bx2 - bx1) >= 600.0 and (by2 - by1) >= 600.0:
        hv_pads = [p for c in pcb.components.values() for p in c.pads if is_hv_net_name(p.net)]
        step_mil = 300.0
        ring_pts: list[tuple[float, float]] = []
        x_cur = bx1 + 60.0
        while x_cur <= bx2 - 60.0:
            ring_pts.append((x_cur, by1 + 55.0))
            ring_pts.append((x_cur, by2 - 55.0))
            x_cur += step_mil
        y_cur = by1 + 60.0 + step_mil
        while y_cur <= by2 - 60.0 - step_mil:
            ring_pts.append((bx1 + 55.0, y_cur))
            ring_pts.append((bx2 - 55.0, y_cur))
            y_cur += step_mil

        for rvx, rvy in ring_pts:
            if any(math.hypot(rvx - hp.x, rvy - hp.y) < 140.0 for hp in hv_pads):
                continue
            if _via_legal(rvx, rvy, 12.1, "GND", min_smd_dam=10.0):
                _record_fanout_via(ViaSpec(net="GND", x=round(rvx, 2), y=round(rvy, 2), via_d=24.2, hole_d=12.1), 12.1)
                stitch_vias_added += 1

    pours: list[PourSpec] = []
    p_in = 30.0
    full_poly = [
        (bx1 + p_in, by1 + p_in),
        (bx2 - p_in, by1 + p_in),
        (bx2 - p_in, by2 - p_in),
        (bx1 + p_in, by2 - p_in),
    ]
    if include_pours and "GND" in pcb.nets:
        pours.append(PourSpec(net="GND", layer_id=1, polygon=full_poly, name="POUR_L1_GND", order=8))
        pours.append(PourSpec(net="GND", layer_id=2, polygon=full_poly, name="POUR_L4_GND", order=8))
        if is_4layer:
            pours.append(PourSpec(net="GND", layer_id=15, polygon=full_poly, name="POUR_L2_SOLID_GND", order=0))
            if primary_4l_pwr is not None:
                rpads = [p for p in all_pads if p.net == primary_4l_pwr]
                rvias = [v for v in (vias + fanout_vias) if v.net == primary_4l_pwr]
                r_xs = [p.x for p in rpads] + [v.x for v in rvias]
                r_ys = [p.y for p in rpads] + [v.y for v in rvias]
                if len(rpads) >= 2 and r_xs and r_ys:
                    px1 = max(bx1 + 35.0, min(r_xs) - 100.0)
                    py1 = max(by1 + 35.0, min(r_ys) - 100.0)
                    px2 = min(bx2 - 35.0, max(r_xs) + 100.0)
                    py2 = min(by2 - 35.0, max(r_ys) + 100.0)
                    pours.append(
                        PourSpec(
                            net=primary_4l_pwr,
                            layer_id=16,
                            polygon=[(px1, py1), (px2, py1), (px2, py2), (px1, py2)],
                            name=f"POUR_L3_{primary_4l_pwr}",
                            order=0,
                        )
                    )
            pours.append(PourSpec(net="GND", layer_id=16, polygon=full_poly, name="POUR_L3_GND_SHIELD", order=10))

    return {
        "fanout_tracks": fanout_tracks,
        "fanout_vias": fanout_vias,
        "pours": pours,
        "stats": {
            "ep_thermal_vias_added": ep_vias_added,
            "dogbone_fanouts_added": dogbones_added,
            "perimeter_stitch_vias_added": stitch_vias_added,
            "pour_zones_created": len(pours),
            "plane_pads_total": plane_pads_total,
            "plane_pads_connected": plane_pads_connected,
            "plane_pads_unconnected": max(0, plane_pads_total - plane_pads_connected),
        },
    }


def _centered_launch_conflicts(pcb: ParsedPcb, board_plan: BoardPlan) -> list[dict[str, Any]]:
    """Detect explicit widths the builtin center-of-pad launch physically cannot achieve."""
    widths = {rule.name: rule.min_width_mil for rule in board_plan.nets}
    clearance = board_plan.fabrication.copper_clearance_mil
    conflicts = []
    for component in pcb.components.values():
        for pad in component.pads:
            minimum = widths.get(pad.net, 0.0)
            if not minimum:
                continue
            obstacles = (
                (_point_to_rect_dist(
                    pad.x, pad.y, peer.x - peer.width / 2, peer.y - peer.height / 2,
                    peer.x + peer.width / 2, peer.y + peer.height / 2,
                ), peer.num)
                for peer in component.pads if peer is not pad and peer.net != pad.net
                and (pad.layer_id == peer.layer_id or 12 in {pad.layer_id, peer.layer_id})
            )
            distance, peer_pin = min(obstacles, default=(math.inf, ""))
            available = max(0.0, 2 * (distance - clearance))
            if available + 0.001 < minimum:
                conflicts.append({
                    "ref": component.designator, "pin": pad.num, "adjacent_pin": peer_pin,
                    "net": pad.net, "required_width_mil": minimum,
                    "centered_launch_max_width_mil": round(available, 3),
                })
    return conflicts


def _routing_plan_report(pcb: ParsedPcb, plan: BoardPlan | None) -> dict[str, Any]:
    if plan is None:
        return {"passed": True}
    from .board_plan import verify_board_plan

    report = verify_board_plan(pcb, plan)
    return {
        "passed": report["passed"],
        "checks_count": len(report["checks"]),
        "violations": [check for check in report["checks"] if not check["passed"]],
    }


def run_pcb_route_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    engine: str = "builtin",
    grid_mil: float = 15.0,
    with_fanout_and_pour: bool = True,
    freerouting_jar: Path | None = None,
    stackup_code: str = "JLC04161H-7628",
    rescue_seconds: float | None = None,
    board_plan: BoardPlan | None = None,
) -> dict[str, Any]:
    """High-level PCB routing orchestrator (`builtin` 45° Escape+PathFinder+5mil Rescue, `freerouting`, `client`, or 3-tier `hybrid`)."""
    from .quality_gate import audit_project_electrical_rules, audit_project_quality

    design_quality = audit_project_quality(project_path)
    if design_quality is not None and not design_quality["ok"]:
        return {"ok": False, "stage": "design-quality", "design_quality": design_quality}
    elec_quality = audit_project_electrical_rules(project_path)
    if not elec_quality["ok"]:
        return {"ok": False, "stage": "electrical-rules", "design_quality": elec_quality}
    if design_quality is not None and board_plan is None:
        return {"ok": False, "stage": "board-plan", "error": "Datasheet-profile routing requires a BoardPlan"}

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    is_4layer = sum(1 for lid in pcb.layers if lid in {1, 2, 15, 16}) >= 4
    if board_plan is not None:
        stackup_code = board_plan.stackup

    if engine == "client":
        raise ValueError(
            "Forbidden: EasyEDA Pro native auto-routing (`--engine client`) is disabled by architecture policy. "
            "All routing MUST be performed by the AI Agent using project rules and Knowledge Base manuals via "
            "`--engine builtin`, `freerouting`, or `hybrid` (`freerouting -> builtin`)."
        )

    if engine == "hybrid":
        from .env_paths import detect_external_autorouters

        ext = detect_external_autorouters()
        resolved_jar = freerouting_jar or ext.freerouting_jar
        if resolved_jar:
            fr_try = run_pcb_route_file(
                project_path,
                out_path=out_path,
                engine="freerouting",
                grid_mil=grid_mil,
                with_fanout_and_pour=with_fanout_and_pour,
                freerouting_jar=Path(resolved_jar),
                stackup_code=stackup_code,
                board_plan=board_plan,
            )
            if fr_try.get("ok"):
                if with_fanout_and_pour and board_plan is None:
                    tgt = Path(fr_try.get("written_path") or (out_path or project_path))
                    run_pcb_pour_file(tgt)
                return {**fr_try, "engine": "hybrid_freerouting_plus_4layer_fanout"}

    if engine == "freerouting":
        fr_timeout = max(300, min(900, len(pcb.components) * 2 + 120))
        with tempfile.TemporaryDirectory(prefix="agent_eda_freerouting_") as tmp_dir:
            tmp_dsn = Path(tmp_dir) / f"{pcb.title}_route.dsn"
            tmp_ses = Path(tmp_dir) / f"{pcb.title}_route.ses"
            export_pcb_to_dsn(
                pcb, tmp_dsn, skip_plane_nets_on_4layer=is_4layer and board_plan is None,
                board_plan=board_plan,
            )
            fr_res = run_freerouting_headless(
                tmp_dsn,
                tmp_ses,
                freerouting_jar=freerouting_jar,
                timeout_s=fr_timeout,
            )
            if not fr_res["ok"]:
                return {"ok": False, "engine": "freerouting", "details": fr_res}
            imp = import_ses_to_project(project_path, tmp_ses, out_path=out_path)
            from .provenance import record_build_provenance

            fab_extra: dict[str, Any] | None = None
            if board_plan is not None:
                fab = board_plan.fabrication
                fab_extra = {
                    "fabrication": {
                        "stackup": board_plan.stackup,
                        "min_track_mil": fab.min_track_mil,
                        "copper_clearance_mil": fab.copper_clearance_mil,
                        "edge_clearance_mil": fab.edge_clearance_mil,
                        "min_drill_mil": fab.min_drill_mil,
                        "min_hole_gap_mil": fab.min_hole_gap_mil,
                        "min_annular_ring_mil": fab.min_annular_ring_mil,
                    }
                }
            written_fr = Path(imp.get("written_path") or (out_path or project_path))
            record_build_provenance(written_fr, stage="pcb-route", extra=fab_extra)
            post_pcb = parse_pcb_from_docs(load_project_docs(written_fr), pcb_title=pcb.title)
            unr_check = compute_unrouted_nets(post_pcb)
            plan_check = _routing_plan_report(post_pcb, board_plan)
            return {
                **imp,
                "ok": unr_check["unrouted_net_count"] == 0 and plan_check["passed"],
                "board_plan_check": plan_check if board_plan else None,
                "engine": "freerouting",
                "unrouted_net_count": unr_check["unrouted_net_count"],
                "unrouted_nets": unr_check["unrouted_nets"],
                "zero_track_nets": unr_check["zero_track_nets"],
            }

    if board_plan is not None and (launch_conflicts := _centered_launch_conflicts(pcb, board_plan)):
        return {
            "ok": False, "stage": "pad-escape-feasibility", "engine": "builtin",
            "launch_conflicts": launch_conflicts,
            "error": "Explicit track minima cannot leave these centered pads at the plan clearance. Review the placement and a separately qualified local fanout before retrying.",
        }

    # v1.2.0 Industrial 4-Layer Order: Fan out plane power/GND pads FIRST on empty copper (100% connection,
    # LQFP inward-belly fanout keeps outer perimeter open), then route signals cleanly around those fanouts!
    pre_fanout_tracks: list[TrackSpec] = []
    pre_fanout_vias: list[ViaSpec] = []
    pre_fanout_stats: dict[str, Any] = {}
    use_4l_plane_fanout = is_4layer and with_fanout_and_pour and (board_plan is None or not board_plan.nets)
    do_pre_plane_fanout = use_4l_plane_fanout
    if do_pre_plane_fanout:
        # Preserve only pad-valid AN2867 crystal tracks as obstacles during pre-route plane fanout so adjacent VDD/GND
        # pins fan inward cleanly without phantom-blocking pads crossed by invalid candidate crystal tracks.
        raw_xtal = synthesize_an2867_crystal_tracks(pcb, width_mil=10.0)
        all_p_check = [p for c in pcb.components.values() for p in c.pads]
        pre_xtal_obstacles = [
            sg
            for sg in raw_xtal
            if all(
                op.net == sg.net
                or op.layer_id not in {sg.layer_id, 12}
                or _seg_to_rect_dist(
                    sg.x1,
                    sg.y1,
                    sg.x2,
                    sg.y2,
                    op.x - op.width / 2.0,
                    op.y - op.height / 2.0,
                    op.x + op.width / 2.0,
                    op.y + op.height / 2.0,
                )
                >= sg.width / 2.0 + 3.8
                for op in all_p_check
            )
        ]
        pre_fp = synthesize_post_route_fanout_and_pours(
            pcb,
            existing_tracks=pre_xtal_obstacles,
            existing_vias=[],
            include_plane_fanout=True,
            include_perimeter_stitch=False,
            include_pours=False,
        )
        pre_fanout_tracks = list(pre_fp["fanout_tracks"])
        pre_fanout_vias = list(pre_fp["fanout_vias"])
        pre_fanout_stats = dict(pre_fp["stats"])

    r_res = route_pcb_builtin(
        pcb,
        grid_mil=grid_mil,
        skip_plane_nets_on_4layer=do_pre_plane_fanout,
        stackup_code=stackup_code,
        board_plan=board_plan,
        rescue_seconds=rescue_seconds,
        pre_tracks=pre_fanout_tracks,
        pre_vias=pre_fanout_vias,
    )
    all_tracks = pre_fanout_tracks + list(r_res["tracks"])
    all_vias = pre_fanout_vias + list(r_res["vias"])
    pours: list[PourSpec] = []
    pour_stats: dict[str, Any] = {}

    if with_fanout_and_pour and board_plan is not None and not use_4l_plane_fanout:
        if any(p.net == "GND" for c in pcb.components.values() for p in c.pads):
            x1, y1, x2, y2 = pcb.board_bbox
            inset = max(30.0, board_plan.fabrication.edge_clearance_mil)
            polygon = [(x1 + inset, y1 + inset), (x2 - inset, y1 + inset),
                       (x2 - inset, y2 - inset), (x1 + inset, y2 - inset)]
            layer = 15 if is_4layer else 2
            pours.append(PourSpec(net="GND", layer_id=layer, polygon=polygon, name="GND_REFERENCE", order=0))
        pour_stats = {"pour_zones_created": len(pours), "explicit_copper_routing": True}
    elif with_fanout_and_pour:
        fp_res = synthesize_post_route_fanout_and_pours(
            pcb,
            all_tracks,
            all_vias,
            include_plane_fanout=(not do_pre_plane_fanout),
            include_perimeter_stitch=True,
            include_pours=True,
        )
        all_tracks.extend(fp_res["fanout_tracks"])
        all_vias.extend(fp_res["fanout_vias"])
        pours = fp_res["pours"]
        pour_stats = {
            **fp_res["stats"],
            "ep_thermal_vias_added": pre_fanout_stats.get("ep_thermal_vias_added", 0) + fp_res["stats"].get("ep_thermal_vias_added", 0),
            "dogbone_fanouts_added": pre_fanout_stats.get("dogbone_fanouts_added", 0) + fp_res["stats"].get("dogbone_fanouts_added", 0),
            "plane_pads_total": pre_fanout_stats.get("plane_pads_total", fp_res["stats"].get("plane_pads_total", 0)),
            "plane_pads_connected": pre_fanout_stats.get("plane_pads_connected", fp_res["stats"].get("plane_pads_connected", 0)),
            "plane_pads_unconnected": pre_fanout_stats.get("plane_pads_unconnected", fp_res["stats"].get("plane_pads_unconnected", 0)),
        }

    # Deduplicate any coincident via drills (prevents DRILL_DUPLICATE_HIT in Excellon signoff)
    dedup_vias: list[ViaSpec] = []
    seen_via_xy: set[tuple[int, int]] = set()
    for v_item in all_vias:
        vkey = (int(round(v_item.x / 0.5)), int(round(v_item.y / 0.5)))
        if vkey in seen_via_xy:
            continue
        seen_via_xy.add(vkey)
        dedup_vias.append(v_item)
    all_vias = dedup_vias

    patch = PcbPatch(
        clear_existing_tracks=True,
        clear_existing_vias=True,
        clear_existing_pours=with_fanout_and_pour,
        tracks=all_tracks,
        vias=all_vias,
        pours=pours,
    )
    from .provenance import check_artifact_freshness, record_build_provenance

    provenance = check_artifact_freshness(project_path)
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    fab_extra: dict[str, Any] | None = None
    if board_plan is not None:
        fab = board_plan.fabrication
        fab_extra = {
            "fabrication": {
                "stackup": board_plan.stackup,
                "min_track_mil": fab.min_track_mil,
                "copper_clearance_mil": fab.copper_clearance_mil,
                "edge_clearance_mil": fab.edge_clearance_mil,
                "min_drill_mil": fab.min_drill_mil,
                "min_hole_gap_mil": fab.min_hole_gap_mil,
                "min_annular_ring_mil": fab.min_annular_ring_mil,
            }
        }
    record_build_provenance(written, stage="pcb-route", extra=fab_extra)

    # Re-read written PCB from disk and compute true physical unrouted nets (zero fake green lights!)
    post_pcb = parse_pcb_from_docs(load_project_docs(written), pcb_title=pcb.title)
    unr_check = compute_unrouted_nets(post_pcb)

    used_engine = r_res["engine"]
    plan_check = _routing_plan_report(post_pcb, board_plan)
    out_payload: dict[str, Any] = {
        "ok": bool(r_res["ok"]) and unr_check["unrouted_net_count"] == 0 and plan_check["passed"],
        "board_plan_check": plan_check if board_plan else None,
        "engine": used_engine,
        "stackup": r_res["stackup"],
        "written_path": str(written),
        "provenance": provenance,
        "stale_warnings": provenance.get("warnings") or [],
        "connections_total": r_res["connections_total"],
        "connections_routed": r_res["connections_routed"],
        "routing_completion_pct": r_res["routing_completion_pct"],
        "fine_pitch_escapes_used": r_res.get("fine_pitch_escapes_used", 0),
        "fine_pitch_escape_candidates": r_res.get("fine_pitch_escape_candidates", 0),
        "routing_corridor_cells": r_res.get("routing_corridor_cells"),
        "fine_grid_rescued": r_res.get("fine_grid_rescued", 0),
        "unrouted": r_res["unrouted"],
        "unrouted_net_count": unr_check["unrouted_net_count"],
        "unrouted_nets": unr_check["unrouted_nets"],
        "zero_track_nets": unr_check["zero_track_nets"],
        "tracks_written": len(all_tracks),
        "vias_written": len(all_vias),
        "companion_gnd_vias_added": r_res["companion_gnd_vias_added"],
        "diff_pairs_tuned": r_res["diff_pairs_tuned"],
        "post_route_fanout_and_pours": pour_stats,
    }
    return out_payload


def run_pcb_pour_file(project_path: Path, *, out_path: Path | None = None) -> dict[str, Any]:
    from .provenance import record_build_provenance

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    fp_res = synthesize_post_route_fanout_and_pours(pcb)
    patch = PcbPatch(
        clear_existing_pours=True,
        tracks=fp_res["fanout_tracks"],
        vias=fp_res["fanout_vias"],
        pours=fp_res["pours"],
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    record_build_provenance(written, stage="pcb-pour")
    return {"ok": True, "written_path": str(written), "stats": fp_res["stats"]}
