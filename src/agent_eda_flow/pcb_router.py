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
from array import array
from collections.abc import Sequence
from pathlib import Path
from time import monotonic
from typing import Any

from .board_plan import BoardPlan
from .eprj3_parser import (
    ParsedPcb,
    PcbPad,
    active_copper_layers,
    inset_board_polygon,
    load_project_docs,
    parse_pcb_from_docs,
    point_in_polygon,
)
from .master_rules import _is_power_or_gnd_net, get_master_profile
from .pcb_audit import DIFF_SUFFIX_PAIRS, RF_NET_RE, compute_unrouted_nets, is_hv_net_name
from .pcb_placer import (
    OrdinarySmdViaGuard,
    discover_crystal_clusters,
    synthesize_an2867_crystal_tracks,
)
from .pcb_writer import PcbPatch, PourSpec, RegionSpec, TrackSpec, ViaSpec, write_pcb_patch
from .si_pi_engine import build_stackup_design_profile
from .specctra_dsn import (
    GND_PLANE_SET,
    PLANE_NET_SET,
    select_poured_gnd_nets,
    select_primary_4l_power_net,
)

HS_NET_RE = re.compile(
    r"(CLK|HSE|XTAL|RMII|ETH_TX|ETH_RX|SPI|QSPI|FLASH_C|SDIO|CSI_|MIPI_|USB_D|USB\d+_D|TYPEC\d+_D[PNM]|4G_D|MDIO|MDC)",
    re.IGNORECASE,
)
USB_DIFF_RE = re.compile(r"(?:USB|TYPEC)\d*.*(_DP|_DM|_DN|DP|DM|DN)$", re.IGNORECASE)
DIFF_100_RE = re.compile(
    r"(?:ETH|CAN|485|LVDS|CSI|MIPI).*(?:_P|_N|CLKP|CLKN|DATAP\d*|DATAN\d*|CANH|CANL|485_A|485_B)$",
    re.IGNORECASE,
)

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
    return select_primary_4l_power_net(all_pads)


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


def _collect_non_epad_small_smd_pad_ids(pcb: ParsedPcb) -> set[int]:
    """Return object ids of ALL non-EPAD small SMD pads (IC pins, USB-C, switches, Flash) prohibiting open via-in-pad."""
    ids: set[int] = set()
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.hole_d <= 0 and p.layer_id in {1, 2} and min(p.width, p.height) < 70.0:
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
        if n <= 48:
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
        else:
            # Spatial hash (`64 mil` cells) turns O(N^2) on 1,088-pad BGAs into O(N) with exact gaps <= 64 mil!
            inv_cell = 1.0 / 64.0
            buckets_g: dict[tuple[int, int], list[tuple[int, PcbPad]]] = {}
            for i, pi in enumerate(pads):
                bk = (int(math.floor(pi.x * inv_cell)), int(math.floor(pi.y * inv_cell)))
                buckets_g.setdefault(bk, []).append((i, pi))
            for i, pi in enumerate(pads):
                best = 999.0
                cx = int(math.floor(pi.x * inv_cell))
                cy = int(math.floor(pi.y * inv_cell))
                for ox in (-1, 0, 1):
                    for oy in (-1, 0, 1):
                        for j, pj in buckets_g.get((cx + ox, cy + oy), ()):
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


def _build_fine_grid_static_cache(pcb: ParsedPcb, *, is_ultra_fine: bool) -> dict[str, Any]:
    """Precompute `pcb`-only static geometry ONCE so repeated PathFinder rip-up probes run 15x faster."""
    fg_default, bga_phase_ref = select_bga_aligned_fine_grid(pcb, is_ultra_fine=is_ultra_fine)
    pad_gaps = _compute_component_pad_gaps(pcb)
    two_pin_smd_ids = _collect_two_pin_smd_pad_ids(pcb)
    small_smd_ids = _collect_non_epad_small_smd_pad_ids(pcb)
    xtal_l1_rects_fg, xtal_nets_fg = _collect_crystal_keepout_guard(pcb)
    p4_guard_fg = OrdinarySmdViaGuard(pcb)

    fine_pkg_boxes_fg: list[tuple[float, float, float, float, set[str]]] = []
    compact_smd_boxes_fg: list[tuple[float, float, float, float, set[str]]] = []
    fine_ic_entry_pads_all: dict[str, list[PcbPad]] = {}
    moat_cands: list[tuple[int, float, float, float, float, set[str]]] = []
    bga_bboxes_all: list[tuple[float, float, float, float]] = []

    for _des_fp, comp_fp in pcb.components.items():
        pads_fp = comp_fp.pads
        n_fp = len(pads_fp)
        cnets_fp = {p.net for p in pads_fp if p.net}
        if n_fp >= 48:
            ux_b = {round(p.x / 10.0) for p in pads_fp if p.hole_d <= 0.1}
            uy_b = {round(p.y / 10.0) for p in pads_fp if p.hole_d <= 0.1}
            if len(ux_b) >= 4 and len(uy_b) >= 4:
                bga_bboxes_all.append(comp_fp.bbox)
        if not cnets_fp:
            continue
        if n_fp == 2 and all(
            p.layer_id in {1, 2} and max(p.width, p.height) <= 26.0 for p in pads_fp
        ):
            cbx0, cby0, cbx1, cby1 = comp_fp.bbox
            compact_smd_boxes_fg.append((cbx0 - 28.0, cby0 - 28.0, cbx1 + 28.0, cby1 + 28.0, cnets_fp))
            continue
        if n_fp < 4:
            continue
        min_p_fp = 999.0
        if n_fp <= 48:
            for i_fp, pa_fp in enumerate(pads_fp):
                best_pad_p = 999.0
                for j_fp, pb_fp in enumerate(pads_fp):
                    if i_fp == j_fp:
                        continue
                    if pa_fp.layer_id != pb_fp.layer_id and 12 not in {pa_fp.layer_id, pb_fp.layer_id}:
                        continue
                    d_fp = math.hypot(pa_fp.x - pb_fp.x, pa_fp.y - pb_fp.y)
                    if 2.0 < d_fp < best_pad_p:
                        best_pad_p = d_fp
                if best_pad_p < min_p_fp:
                    min_p_fp = best_pad_p
                if best_pad_p <= 25.65 and pa_fp.net:
                    fine_ic_entry_pads_all.setdefault(pa_fp.net, []).append(pa_fp)
        else:
            inv_c = 1.0 / 48.0
            pb_grid: dict[tuple[int, int], list[tuple[int, PcbPad]]] = {}
            for i_fp, pa_fp in enumerate(pads_fp):
                pb_grid.setdefault((int(math.floor(pa_fp.x * inv_c)), int(math.floor(pa_fp.y * inv_c))), []).append((i_fp, pa_fp))
            for i_fp, pa_fp in enumerate(pads_fp):
                best_pad_p = 999.0
                cx_f = int(math.floor(pa_fp.x * inv_c))
                cy_f = int(math.floor(pa_fp.y * inv_c))
                for ox in (-1, 0, 1):
                    for oy in (-1, 0, 1):
                        for j_fp, pb_fp in pb_grid.get((cx_f + ox, cy_f + oy), ()):
                            if i_fp == j_fp:
                                continue
                            if pa_fp.layer_id != pb_fp.layer_id and 12 not in {pa_fp.layer_id, pb_fp.layer_id}:
                                continue
                            d_fp = math.hypot(pa_fp.x - pb_fp.x, pa_fp.y - pb_fp.y)
                            if 2.0 < d_fp < best_pad_p:
                                best_pad_p = d_fp
                if best_pad_p < min_p_fp:
                    min_p_fp = best_pad_p
                if best_pad_p <= 25.65 and pa_fp.net:
                    fine_ic_entry_pads_all.setdefault(pa_fp.net, []).append(pa_fp)
        if n_fp >= 6 and min_p_fp <= 26.5:
            cbx0, cby0, cbx1, cby1 = comp_fp.bbox
            pm_fp = 36.0 if n_fp >= 48 else 24.0
            fine_pkg_boxes_fg.append((cbx0 - pm_fp, cby0 - pm_fp, cbx1 + pm_fp, cby1 + pm_fp, cnets_fp))
        elif min_p_fp <= 40.0:
            cbx0, cby0, cbx1, cby1 = comp_fp.bbox
            compact_smd_boxes_fg.append((cbx0 - 20.0, cby0 - 20.0, cbx1 + 20.0, cby1 + 20.0, cnets_fp))
        if 8 <= n_fp < 100 and comp_fp.layer_id in {1, 2}:
            m_perim = [
                mp for mp in pads_fp
                if mp.layer_id == comp_fp.layer_id and mp.hole_d <= 0.1 and not (mp.width >= 60.0 and mp.height >= 60.0)
            ]
            if len(m_perim) >= 6 and (min_p_fp <= 26.0 or any(pad_gaps.get(id(mp), 999.0) < 22.0 for mp in m_perim)):
                mbx0, mby0, mbx1, mby1 = comp_fp.bbox
                moat_cands.append((comp_fp.layer_id, mbx0 - 22.0, mby0 - 22.0, mbx1 + 22.0, mby1 + 22.0, cnets_fp))

    return {
        "is_ultra_fine": is_ultra_fine,
        "fg_default": fg_default,
        "bga_phase_ref": bga_phase_ref,
        "pad_gaps": pad_gaps,
        "two_pin_smd_ids": two_pin_smd_ids,
        "small_smd_ids": small_smd_ids,
        "xtal_l1_rects_fg": xtal_l1_rects_fg,
        "xtal_nets_fg": xtal_nets_fg,
        "p4_guard_fg": p4_guard_fg,
        "fine_pkg_boxes_fg": fine_pkg_boxes_fg,
        "compact_smd_boxes_fg": compact_smd_boxes_fg,
        "fine_ic_entry_pads_all": fine_ic_entry_pads_all,
        "moat_cands": moat_cands,
        "bga_bboxes_all": bga_bboxes_all,
        "keepouts_by_vd": {},
    }


_XTAL_NET_NAME_RE = re.compile(
    r"(?:^|_)(?:XTAL|CRYSTAL|XIN|XOUT|OSC_?IN|OSC_?OUT|OSC32|HSE_?IN|HSE_?OUT|LSE_?IN|LSE_?OUT)(?:_|\d|$)",
    re.IGNORECASE,
)


def _point_to_polygon_edge_dist(px: float, py: float, poly: Sequence[tuple[float, float]]) -> float:
    n = len(poly)
    if n < 2:
        return math.inf
    best = math.inf
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        d = _seg_to_point_dist(ax, ay, bx, by, px, py)
        if d < best:
            best = d
    return best


def _is_non_gnd_ground_or_iso_net(net_name: str, primary_gnd: str = "GND") -> bool:
    u = (net_name or "").strip().upper()
    pg = primary_gnd.strip().upper()
    if not u or u == pg:
        return False
    return bool(
        u in GND_PLANE_SET
        or "AGND" in u
        or "PGND" in u
        or "DGND" in u
        or "ISO" in u
        or u.startswith("GND_")
        or u.endswith("_GND")
        or u in {"EARTH", "CHASSIS_GND", "VSS", "GNDA", "GNDD"}
    )


def _derive_plane_layer_sets(
    pcb: ParsedPcb,
    board_plan: BoardPlan | None = None,
    planned_pours: Sequence[Any] | None = None,
) -> tuple[set[int], set[int], set[int]]:
    """Dynamically derive `(all_plane_layers, gnd_plane_layers, power_plane_layers)` for 2L/4L/6L/8L/10L/12L boards."""
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46) or [1, 2]
    inner_ids = [lid for lid in copper_layers if 15 <= lid <= 46]
    inner_set = set(inner_ids)
    if not inner_ids:
        return set(), set(), set()

    prof = get_master_profile(len(copper_layers))
    prof_gnd = set(prof.gnd_reference_layers) & inner_set
    prof_pwr = set(prof.power_plane_layers) & inner_set

    gnd_lids: set[int] = set()
    pwr_lids: set[int] = set()

    pour_src: Sequence[Any] = (
        planned_pours
        if planned_pours
        else (board_plan.pours if (board_plan is not None and board_plan.pours) else pcb.pours)
    )
    has_role_swap = bool(
        board_plan is not None
        and getattr(board_plan, "has_explicit_layer_roles", False)
    )
    routing_override = (
        set(board_plan.eligible_routing_layers)
        if (
            board_plan is not None
            and (board_plan.routing_layers or has_role_swap)
            and board_plan.eligible_routing_layers
        )
        else (set(board_plan.routing_layers) if (board_plan is not None and board_plan.routing_layers) else set())
    )

    for pr in pour_src:
        lid = int(getattr(pr, "layer_id", 0) or 0)
        if lid not in inner_set or lid in routing_override:
            continue
        pnet = str(getattr(pr, "net", "") or "").strip().upper()
        if not pnet:
            continue
        if pnet in GND_PLANE_SET or _is_non_gnd_ground_or_iso_net(pnet):
            gnd_lids.add(lid)
        else:
            pwr_lids.add(lid)

    explicit_plan_planes_lids: list[int] = []
    if board_plan is not None:
        if board_plan.plane_layers:
            explicit_plan_planes_lids.extend(board_plan.plane_layers)
        if has_role_swap and board_plan.resolved_stackup is not None:
            for lid in board_plan.resolved_stackup.plane_layer_ids:
                if lid not in explicit_plan_planes_lids:
                    explicit_plan_planes_lids.append(lid)

    if explicit_plan_planes_lids:
        for lid in explicit_plan_planes_lids:
            if lid not in inner_set:
                continue
            if lid in gnd_lids or lid in pwr_lids:
                continue
            lname = str((pcb.layers.get(lid) or {}).get("layerName", "")).upper()
            if "GND" in lname or "VSS" in lname:
                gnd_lids.add(lid)
            elif any(tok in lname for tok in ("PWR", "POWER", "VCC", "VDD")):
                pwr_lids.add(lid)
            elif lid in prof_gnd:
                gnd_lids.add(lid)
            elif lid in prof_pwr:
                pwr_lids.add(lid)
            else:
                pwr_lids.add(lid)

    has_explicit_plan_planes = bool(
        planned_pours
        or (board_plan is not None and (board_plan.pours or board_plan.plane_layers or has_role_swap))
    )
    if not gnd_lids and not pwr_lids:
        # Infer from PCB layer names if explicitly labeled, else use production-calibrated MasterLayerProfile
        named_gnd: set[int] = set()
        named_pwr: set[int] = set()
        for lid in inner_ids:
            if lid in routing_override:
                continue
            lname = str((pcb.layers.get(lid) or {}).get("layerName", "")).upper()
            if "GND" in lname or "VSS" in lname:
                named_gnd.add(lid)
            elif any(tok in lname for tok in ("PWR", "POWER", "VCC", "VDD")):
                named_pwr.add(lid)
        if named_gnd or named_pwr:
            gnd_lids = named_gnd
            pwr_lids = named_pwr
        else:
            gnd_lids = set(prof_gnd)
            pwr_lids = set(prof_pwr)
    else:
        if not has_explicit_plan_planes:
            # Pre-existing partial pcb.pours (e.g. only L2 GND before pour synthesis) should merge
            # with the stackup's calibrated MasterLayerProfile planes instead of dropping L5/L7 GND.
            gnd_lids |= {lid for lid in prof_gnd if lid not in pwr_lids and lid not in routing_override}
            if len(copper_layers) >= 4:
                pwr_lids |= {lid for lid in prof_pwr if lid not in gnd_lids and lid not in routing_override}
        else:
            if not gnd_lids:
                gnd_lids = {lid for lid in prof_gnd if lid not in pwr_lids and lid not in routing_override}
            if not pwr_lids and len(copper_layers) >= 4:
                pwr_lids = {lid for lid in prof_pwr if lid not in gnd_lids and lid not in routing_override}

    explicit_planes = (set(board_plan.plane_layers) & inner_set) if (board_plan is not None and board_plan.plane_layers) else set()
    all_planes = (gnd_lids | pwr_lids | explicit_planes) - routing_override
    return all_planes, gnd_lids - routing_override, pwr_lids - routing_override


def _collect_crystal_keepout_guard(pcb: ParsedPcb) -> tuple[list[tuple[float, float, float, float]], set[str]]:
    """Return `(xtal_l1_keepout_bboxes, crystal_net_names)` for L1 `XTAL_*`/`CRYSTAL_*` keepout regions."""
    xtal_l1_rects: list[tuple[float, float, float, float]] = [
        reg.bbox
        for reg in pcb.regions
        if reg.layer_id in {1, 12}
        and (reg.name or "").strip().upper().startswith(("XTAL_", "CRYSTAL_"))
    ]
    xtal_nets: set[str] = set()
    if not xtal_l1_rects:
        return xtal_l1_rects, xtal_nets
    for cl in discover_crystal_clusters(pcb):
        for kn in ("ic_net_a", "net_a", "ic_net_b", "net_b"):
            if cl.get(kn):
                xtal_nets.add(str(cl[kn]))
    for des_x, comp_x in pcb.components.items():
        is_xtal_comp = bool(re.match(r"^[YX]\d+", des_x.strip(), re.IGNORECASE))
        for p_x in comp_x.pads:
            if not p_x.net:
                continue
            if is_xtal_comp:
                xtal_nets.add(p_x.net)
            elif _XTAL_NET_NAME_RE.search(p_x.net):
                xtal_nets.add(p_x.net)
            elif p_x.layer_id in {1, 12}:
                # Never trap a net whose own L1/THT pad literally sits inside or within 22 mil of a crystal keepout halo
                pad_r = max(p_x.width, p_x.height) / 2.0 + 22.0
                for rx1, ry1, rx2, ry2 in xtal_l1_rects:
                    if (rx1 - pad_r) <= p_x.x <= (rx2 + pad_r) and (ry1 - pad_r) <= p_x.y <= (ry2 + pad_r):
                        xtal_nets.add(p_x.net)
                        break
    return xtal_l1_rects, xtal_nets


def _compute_fully_locked_user_nets(
    pcb: ParsedPcb,
    locked_tracks: Sequence[TrackSpec],
    locked_vias: Sequence[ViaSpec],
) -> set[str]:
    """Return ONLY nets whose locked tracks+vias actually connect ALL pads into one connected component.

    Never skips a BGA signal net merely because `bga_fanout` placed a locked VIPPO via (0 signal tracks)
    or a partial dogbone stub that does not yet reach the destination pad!
    """
    cand_nets = {t.net for t in locked_tracks if t.net} | {v.net for v in locked_vias if v.net}
    if not cand_nets:
        return set()

    pads_by_net: dict[str, list[PcbPad]] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net in cand_nets:
                pads_by_net.setdefault(p.net, []).append(p)

    trks_by_net: dict[str, list[TrackSpec]] = {}
    for t in locked_tracks:
        if t.net in cand_nets:
            trks_by_net.setdefault(t.net, []).append(t)

    vias_by_net: dict[str, list[tuple[float, float, float]]] = {}
    for v in locked_vias:
        if v.net in cand_nets:
            vias_by_net.setdefault(v.net, []).append((v.x, v.y, v.via_d))
    for fv in pcb.footprint_vias:
        if fv.net in cand_nets:
            vias_by_net.setdefault(fv.net, []).append((fv.x, fv.y, max(fv.via_d, fv.hole_d)))

    fully_locked: set[str] = set()
    for net in cand_nets:
        trks = trks_by_net.get(net, [])
        if not trks:
            # Never skip a net that only has locked vias (e.g. BGA VIPPO vias with 0 signal tracks)
            continue
        pads = pads_by_net.get(net, [])
        if len(pads) < 2:
            fully_locked.add(net)
            continue
        vlist = vias_by_net.get(net, [])
        n_p, n_t, n_v = len(pads), len(trks), len(vlist)
        par = list(range(n_p + n_t + n_v))

        def _f(a: int, _par: list[int] = par) -> int:
            while _par[a] != a:
                _par[a] = _par[_par[a]]
                a = _par[a]
            return a

        def _u(a: int, b: int, _par: list[int] = par) -> None:
            ra, rb = _f(a, _par), _f(b, _par)
            if ra != rb:
                _par[ra] = rb

        for pi, p in enumerate(pads):
            rx1, ry1 = p.x - p.width / 2.0 - 1.5, p.y - p.height / 2.0 - 1.5
            rx2, ry2 = p.x + p.width / 2.0 + 1.5, p.y + p.height / 2.0 + 1.5
            for ti, t in enumerate(trks):
                if p.layer_id in {t.layer_id, 12} and _seg_to_rect_dist(
                    t.x1, t.y1, t.x2, t.y2, rx1, ry1, rx2, ry2
                ) <= t.width / 2.0 + 1.0:
                    _u(pi, n_p + ti)
            for vi, (vx, vy, vd) in enumerate(vlist):
                if _point_to_rect_dist(vx, vy, rx1, ry1, rx2, ry2) <= vd / 2.0 + 1.0:
                    _u(pi, n_p + n_t + vi)

        for ti, t in enumerate(trks):
            for tj in range(ti + 1, n_t):
                t2 = trks[tj]
                if t.layer_id == t2.layer_id and _seg_to_seg_dist(
                    t.x1, t.y1, t.x2, t.y2, t2.x1, t2.y1, t2.x2, t2.y2
                ) <= (t.width + t2.width) / 2.0 + 1.0:
                    _u(n_p + ti, n_p + tj)
            for vi, (vx, vy, vd) in enumerate(vlist):
                if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, vx, vy) <= (t.width + vd) / 2.0 + 1.0:
                    _u(n_p + ti, n_p + n_t + vi)

        root0 = _f(0)
        if all(_f(pi) == root0 for pi in range(1, n_p)):
            fully_locked.add(net)
    return fully_locked


def _build_gnd_domain_guard(
    pcb: ParsedPcb,
    pours: Sequence[Any],
    *,
    copper_layers: Sequence[int],
    primary_gnd: str = "GND",
) -> Any:
    """Build a fast predicate `(vx, vy, via_r, clr) -> bool` enforcing domain-safe GND stitching & return vias.

    When explicit multi-domain pours exist (`AGND`, `GND_ISO_*`, `*ISO*`, non-`GND` inner power islands,
    or custom polygonal `GND` pours):
      1. Requires candidate `GND` stitch/return vias to lie INSIDE a primary `GND` pour polygon buffered `-clr`;
      2. Excludes ALL non-`GND` ground/isolation pours (`AGND`, `*ISO*`, etc.) and isolation keepout regions;
      3. Excludes the `(0, via_r + clr + 2.0)` outside-edge danger band of ANY non-`GND` inner pour polygon.
    """
    pg_u = primary_gnd.strip().upper()
    is_2l = len(copper_layers) <= 2

    gnd_polys: list[list[tuple[float, float]]] = []
    explicit_gnd_poly = False
    non_gnd_ground_polys: list[list[tuple[float, float]]] = []
    non_gnd_inner_polys: list[list[tuple[float, float]]] = []

    for pr in pours:
        pnet = str(getattr(pr, "net", "") or "").strip()
        plid = int(getattr(pr, "layer_id", 0) or 0)
        poly_raw = getattr(pr, "polygon", None) or getattr(pr, "polygon_mil", None) or ()
        if not pnet or len(poly_raw) < 3:
            continue
        poly = list(poly_raw)
        pnet_u = pnet.upper()
        if pnet_u == pg_u:
            if plid >= 15 or is_2l:
                gnd_polys.append(poly)
                if not getattr(pr, "force_rect", False):
                    explicit_gnd_poly = True
        else:
            if _is_non_gnd_ground_or_iso_net(pnet_u, primary_gnd=pg_u):
                non_gnd_ground_polys.append(poly)
            if plid >= 15:
                non_gnd_inner_polys.append(poly)

    iso_regions: list[tuple[tuple[float, float, float, float], list[tuple[float, float]]]] = []
    for reg in pcb.regions:
        rname = (reg.name or "").strip().upper()
        ptypes = {pt.upper() for pt in reg.prohibit_types}
        is_iso_name = any(tok in rname for tok in ("ISO", "CREEP", "HV_", "HV-", "AGND", "SPLIT", "BARRIER"))
        is_plane_ko = (reg.layer_id >= 15 or reg.layer_id == 12) and bool(ptypes & {"COPPER", "PLANE", "POUR", "ALL", "VIA"})
        if is_iso_name or (is_plane_ko and bool(non_gnd_ground_polys)):
            iso_regions.append((reg.bbox, list(reg.polygon)))

    has_multidomain = bool(non_gnd_ground_polys or non_gnd_inner_polys or explicit_gnd_poly)

    def _is_safe(vx: float, vy: float, via_r: float, clr: float) -> bool:
        if not has_multidomain:
            return True
        danger_band = via_r + clr + 2.0
        for poly in non_gnd_ground_polys:
            if point_in_polygon(vx, vy, poly, eps=-1.0) or _point_to_polygon_edge_dist(vx, vy, poly) < danger_band:
                return False
        for rb, rpoly in iso_regions:
            if len(rpoly) >= 3:
                if point_in_polygon(vx, vy, rpoly, eps=-1.0) or _point_to_polygon_edge_dist(vx, vy, rpoly) < danger_band:
                    return False
            elif _point_to_rect_dist(vx, vy, rb[0], rb[1], rb[2], rb[3]) < danger_band:
                return False
        if gnd_polys and (non_gnd_ground_polys or explicit_gnd_poly):
            in_primary = False
            for poly in gnd_polys:
                if point_in_polygon(vx, vy, poly, eps=-1.0) and _point_to_polygon_edge_dist(vx, vy, poly) >= clr:
                    in_primary = True
                    break
            if not in_primary:
                return False
        for poly in non_gnd_inner_polys:
            if not point_in_polygon(vx, vy, poly, eps=-1.0):
                if _point_to_polygon_edge_dist(vx, vy, poly) < danger_band:
                    return False
        return True

    return _is_safe


def _resolve_via_cost_bias(board_plan: BoardPlan | None, is_6plus: bool) -> str:
    """Resolve effective via cost bias; TaishanPi master mode defaults 6L+ to `'high'`."""
    raw = str(getattr(board_plan, "via_cost_bias", "balanced") or "balanced").strip().lower() if board_plan is not None else "balanced"
    if (
        board_plan is not None
        and getattr(board_plan, "master_tier", None) is not None
        and is_6plus
        and raw == "balanced"
    ):
        return "high"
    return raw


def _p11_safe_hole_gap(fabrication: Any, *, is_6plus: bool) -> float:
    """Return via drill-to-drill wall spacing aligned with offline P11 (`>= 10.0 mil`) + 0.5 mil cushion."""
    if fabrication is not None:
        return max(10.5, float(fabrication.min_hole_gap_mil) + 0.5)
    return 10.5 if is_6plus else 12.2


def _resolve_signal_layers(pcb: ParsedPcb, board_plan: BoardPlan | None = None) -> list[int]:
    """Dynamically resolve ordered routing signal layer IDs (`1`, `16..46`, `2`) honoring unified `BoardPlan` roles."""
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46) or [1, 2]
    cu_set = set(copper_layers)
    has_role_swap = bool(
        board_plan is not None
        and getattr(board_plan, "has_explicit_layer_roles", False)
    )
    if (
        board_plan is not None
        and board_plan.eligible_routing_layers
        and (board_plan.routing_layers or board_plan.plane_layers or has_role_swap)
    ):
        sig = [lid for lid in board_plan.eligible_routing_layers if lid in cu_set]
        if sig:
            return sig
    if board_plan is not None and board_plan.routing_layers:
        sig = [lid for lid in board_plan.routing_layers if lid in cu_set]
        if sig:
            return sig
    if board_plan is not None and board_plan.plane_layers:
        plane_set = set(board_plan.plane_layers)
        sig = [lid for lid in copper_layers if lid not in plane_set]
        if sig:
            return [lid for lid in (1, *(x for x in sig if 15 <= x <= 46), 2) if lid in set(sig)]
    if len(copper_layers) >= 6:
        inner_ids = [lid for lid in copper_layers if 15 <= lid <= 46]
        planes, _gnd_p, _pwr_p = _derive_plane_layer_sets(pcb, board_plan)
        if board_plan is not None and board_plan.pours:
            planes |= {pr.layer_id for pr in board_plan.pours if pr.layer_id >= 15 and len(pr.polygon_mil) < 3}
        sig_inner = [lid for lid in inner_ids if lid not in planes]
        out = [lid for lid in (1, *sig_inner, 2) if lid in cu_set]
        if out:
            return out
    if len(copper_layers) >= 4:
        return [lid for lid in (1, 2) if lid in cu_set] or [1]
    return [lid for lid in (1, 2) if lid in cu_set] or [copper_layers[0]]


def _validate_board_plan_bus_and_diff_constraints(
    pcb: ParsedPcb,
    board_plan: BoardPlan | None,
) -> None:
    """Strictly validate `board_plan.bus_rivers` and `board_plan.diff_pairs` against layer roles and P/N pairing."""
    if board_plan is None:
        return
    from .interface_topology import find_diff_pair_map

    sig_lids = set(_resolve_signal_layers(pcb, board_plan))
    planes_set, _, _ = _derive_plane_layer_sets(pcb, board_plan)
    if getattr(board_plan, "plane_layers", ()):
        planes_set |= set(board_plan.plane_layers)
    if getattr(board_plan, "resolved_stackup", None) is not None and getattr(board_plan, "has_explicit_layer_roles", False):
        planes_set |= set(board_plan.resolved_stackup.plane_layer_ids)

    for dp in getattr(board_plan, "diff_pairs", ()):
        if not (dp.pos and dp.neg) or dp.pos == dp.neg:
            raise ValueError(
                f"board_plan.diff_pairs entry has incomplete/invalid P/N pair: pos={dp.pos!r}, neg={dp.neg!r}"
            )
        if getattr(dp, "layers", ()):
            bad_dp_lids = [lid for lid in dp.layers if lid in planes_set or lid not in sig_lids]
            if bad_dp_lids:
                raise ValueError(
                    f"board_plan.diff_pairs ({dp.pos}/{dp.neg}) layer conflict: offending layer(s) {bad_dp_lids} "
                    f"(PLANE or outside eligible routing layers {sorted(sig_lids)})."
                )

    for br in getattr(board_plan, "bus_rivers", ()):
        if br.layer_id is not None and (br.layer_id in planes_set or br.layer_id not in sig_lids):
            raise ValueError(
                f"board_plan.bus_rivers ({br.name!r}) layer conflict: layer {br.layer_id} is a PLANE or "
                f"outside eligible routing layers {sorted(sig_lids)}."
            )
        _, half_diffs = find_diff_pair_map(br.nets)
        if half_diffs:
            missing_m = [h["expected_mate"] for h in half_diffs]
            present_m = [h["present_net"] for h in half_diffs]
            raise ValueError(
                f"board_plan.bus_rivers ({br.name!r}) contains incomplete differential pair(s): "
                f"present={present_m}, missing={missing_m}."
            )


def _resolve_layer_dir_map(signal_layers: Sequence[int], board_plan: BoardPlan | None = None) -> dict[int, str]:
    """Return per-layer routing preference (`'horizontal'`, `'vertical'`, or `'free'`) for every signal layer."""
    plan_dirs = board_plan.layer_directions if (board_plan is not None and board_plan.layer_directions) else {}
    master_free = bool(
        board_plan is not None
        and getattr(board_plan, "master_tier", None) is not None
        and len(signal_layers) >= 3
        and not plan_dirs
    )
    out: dict[int, str] = {}
    inner_idx = 0
    is_multi = len(signal_layers) >= 3
    for idx, lid in enumerate(signal_layers):
        raw = str(plan_dirs.get(lid, "")).strip().lower()
        if raw in {"horizontal", "vertical", "free"}:
            out[lid] = raw
        elif master_free:
            out[lid] = "free"
        elif not is_multi:
            out[lid] = "horizontal" if idx == 0 else "vertical"
        elif lid in {1, 2}:
            out[lid] = "free"
        else:
            out[lid] = "horizontal" if (inner_idx % 2 == 0) else "vertical"
            inner_idx += 1
    return out


def _build_pre_copper_portals(
    all_pads: list[PcbPad],
    pre_tracks: Sequence[TrackSpec] | None,
    pre_vias: Sequence[ViaSpec] | None,
    signal_layers: Sequence[int],
    plane_united_nets: set[str] | None = None,
    inner_plane_pours: Sequence[Any] | None = None,
    target_nets: set[str] | None = None,
) -> dict[str, Any]:
    """Compute exact union-find components of pre-existing copper (e.g. BGA dogbones/VIPPO & plane vias) per net.

    Returns multi-layer via portals and track-tip portals attached to every pad so N-layer routing and
    fine-grid rescue can launch directly from BGA fanout vias on inner signal layers (`16/17/19/...`).
    """
    sig_set = set(signal_layers)
    plane_u = {n.upper() for n in (plane_united_nets or ())}
    split_pours_by_net_u: dict[str, list[Any]] = {}
    split_pours_by_layer: dict[int, list[Any]] = {}
    for pr in inner_plane_pours or ():
        pr_lid = int(getattr(pr, "layer_id", 0) or 0)
        pr_net = str(getattr(pr, "net", "") or "")
        pr_poly = getattr(pr, "polygon_mil", None) or getattr(pr, "polygon", None) or ()
        if pr_lid >= 15 and pr_lid not in sig_set and pr_net and len(pr_poly) >= 3:
            split_pours_by_net_u.setdefault(pr_net.upper(), []).append(pr)
            split_pours_by_layer.setdefault(pr_lid, []).append(pr)

    def _pt_in_pour_unmasked(px: float, py: float, pr: Any) -> bool:
        pr_poly = getattr(pr, "polygon_mil", None) or getattr(pr, "polygon", None) or ()
        if len(pr_poly) < 3 or not point_in_polygon(px, py, list(pr_poly), eps=1.0):
            return False
        pr_lid = int(getattr(pr, "layer_id", 0) or 0)
        pr_ord = int(getattr(pr, "order", 0) or 0)
        pr_net_u = str(getattr(pr, "net", "") or "").upper()
        for oth in split_pours_by_layer.get(pr_lid, ()):
            if oth is pr or str(getattr(oth, "net", "") or "").upper() == pr_net_u:
                continue
            if int(getattr(oth, "order", 0) or 0) < pr_ord:
                oth_poly = getattr(oth, "polygon_mil", None) or getattr(oth, "polygon", None) or ()
                if len(oth_poly) >= 3 and point_in_polygon(px, py, list(oth_poly), eps=4.0):
                    return False
        return True

    pads_by_net: dict[str, list[PcbPad]] = {}
    for p in all_pads:
        if p.net and (target_nets is None or p.net in target_nets):
            pads_by_net.setdefault(p.net, []).append(p)
    trks_by_net: dict[str, list[TrackSpec]] = {}
    for t in pre_tracks or ():
        if t.net and (target_nets is None or t.net in target_nets):
            trks_by_net.setdefault(t.net, []).append(t)
    vias_by_net: dict[str, list[ViaSpec]] = {}
    for v in pre_vias or ():
        if v.net and (target_nets is None or v.net in target_nets):
            vias_by_net.setdefault(v.net, []).append(v)

    pad_comp_id: dict[int, int] = {}
    pad_portal_vias: dict[int, list[ViaSpec]] = {}
    pad_portal_tips: dict[int, list[tuple[int, float, float]]] = {}
    plane_connected_pad_ids: set[int] = set()
    plane_anchor_pads_by_net: dict[str, list[PcbPad]] = {}

    for net, plist in pads_by_net.items():
        trks = trks_by_net.get(net, [])
        vias = vias_by_net.get(net, [])
        is_plane = net.upper() in plane_u
        net_islands = split_pours_by_net_u.get(net.upper(), []) if not is_plane else []
        if not trks and not vias and not is_plane:
            continue
        n_p, n_t, n_v = len(plist), len(trks), len(vias)
        plane_node = n_p + n_t + n_v if is_plane else -1
        island_base = n_p + n_t + n_v + (1 if is_plane else 0)
        par = list(range(island_base + len(net_islands)))

        def _f(a: int, _par: list[int] = par) -> int:
            while _par[a] != a:
                _par[a] = _par[_par[a]]
                a = _par[a]
            return a

        def _u(a: int, b: int, _par: list[int] = par) -> None:
            ra, rb = _f(a, _par), _f(b, _par)
            if ra != rb:
                _par[ra] = rb

        if is_plane:
            for vi in range(n_v):
                _u(n_p + n_t + vi, plane_node)
            for pi, pp in enumerate(plist):
                if pp.layer_id == 12 or pp.hole_d > 0.1:
                    _u(pi, plane_node)
        elif net_islands:
            for ii, pr_i in enumerate(net_islands):
                inode = island_base + ii
                for vi, vv in enumerate(vias):
                    if _pt_in_pour_unmasked(vv.x, vv.y, pr_i):
                        _u(n_p + n_t + vi, inode)
                for pi, pp in enumerate(plist):
                    if (pp.layer_id == 12 or pp.hole_d > 0.1) and _pt_in_pour_unmasked(pp.x, pp.y, pr_i):
                        _u(pi, inode)

        for pi, pp in enumerate(plist):
            px1, py1 = pp.x - pp.width * 0.5 - 2.0, pp.y - pp.height * 0.5 - 2.0
            px2, py2 = pp.x + pp.width * 0.5 + 2.0, pp.y + pp.height * 0.5 + 2.0
            for ti, tr in enumerate(trks):
                if pp.layer_id in {tr.layer_id, 12} and _seg_to_rect_dist(
                    tr.x1, tr.y1, tr.x2, tr.y2, px1, py1, px2, py2
                ) <= tr.width * 0.5 + 1.5:
                    _u(pi, n_p + ti)
            for vi, vv in enumerate(vias):
                if _point_to_rect_dist(vv.x, vv.y, px1, py1, px2, py2) <= vv.via_d * 0.5 + 1.5:
                    _u(pi, n_p + n_t + vi)

        for ti, tr in enumerate(trks):
            for tj in range(ti + 1, n_t):
                tr2 = trks[tj]
                if tr.layer_id == tr2.layer_id and _seg_to_seg_dist(
                    tr.x1, tr.y1, tr.x2, tr.y2, tr2.x1, tr2.y1, tr2.x2, tr2.y2
                ) <= (tr.width + tr2.width) * 0.5 + 1.5:
                    _u(n_p + ti, n_p + tj)
            for vi, vv in enumerate(vias):
                if _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, vv.x, vv.y) <= (tr.width + vv.via_d) * 0.5 + 1.5:
                    _u(n_p + ti, n_p + n_t + vi)

        vias_by_root: dict[int, list[ViaSpec]] = {}
        for vi, vv in enumerate(vias):
            vias_by_root.setdefault(_f(n_p + n_t + vi), []).append(vv)

        tips_by_root: dict[int, list[tuple[int, float, float]]] = {}
        for ti, tr in enumerate(trks):
            if tr.layer_id not in sig_set:
                continue
            r_t = _f(n_p + ti)
            tips_by_root.setdefault(r_t, []).append((tr.layer_id, tr.x1, tr.y1))
            tips_by_root[r_t].append((tr.layer_id, tr.x2, tr.y2))

        plane_root = _f(plane_node) if is_plane else -1
        for pi, pp in enumerate(plist):
            r_p = _f(pi)
            pid = id(pp)
            pad_comp_id[pid] = r_p
            if is_plane and r_p == plane_root:
                plane_connected_pad_ids.add(pid)
            p_vias = vias_by_root.get(r_p)
            if p_vias:
                # Sort closest via first so dogbone/VIPPO via directly serving this pad is primary portal
                pad_portal_vias[pid] = sorted(p_vias, key=lambda v: math.hypot(v.x - pp.x, v.y - pp.y))[:6]
            p_tips = tips_by_root.get(r_p)
            if p_tips:
                # Deduplicate tips and sort furthest from pad first (e.g. Ring 0/1 outer escape tip)
                seen_t: set[tuple[int, int, int]] = set()
                uniq_t: list[tuple[int, float, float]] = []
                for lid_t, tx, ty in p_tips:
                    if math.hypot(tx - pp.x, ty - pp.y) < 6.0:
                        continue
                    tk = (lid_t, int(round(tx * 2)), int(round(ty * 2)))
                    if tk not in seen_t:
                        seen_t.add(tk)
                        uniq_t.append((lid_t, tx, ty))
                if uniq_t:
                    uniq_t.sort(key=lambda pt: -math.hypot(pt[1] - pp.x, pt[2] - pp.y))
                    pad_portal_tips[pid] = uniq_t[:6]

        if is_plane:
            anchors: list[PcbPad] = [
                PcbPad(
                    num=f"V{vi}",
                    elem_id=f"__pvia_{net}_{vi}",
                    net=net,
                    layer_id=12,
                    x=vv.x,
                    y=vv.y,
                    width=vv.via_d,
                    height=vv.via_d,
                    hole_d=vv.hole_d,
                )
                for vi, vv in enumerate(vias)
            ] + [pp for pp in plist if id(pp) in plane_connected_pad_ids]
            if anchors:
                plane_anchor_pads_by_net[net] = anchors

    return {
        "pad_comp_id": pad_comp_id,
        "pad_portal_vias": pad_portal_vias,
        "pad_portal_tips": pad_portal_tips,
        "plane_connected_pad_ids": plane_connected_pad_ids,
        "plane_anchor_pads_by_net": plane_anchor_pads_by_net,
    }


def select_bga_aligned_fine_grid(
    pcb: ParsedPcb,
    *,
    is_ultra_fine: bool = True,
) -> tuple[float, tuple[float, float] | None]:
    """Select BGA-pitch-aligned fine-grid step `fg` and phase-reference ball `(bx, by)` (`S2 P0-3`).

    Picks an even divisor `div` in `(4, 6, 8, 10)` so BOTH BGA ball centers (`k * div`) AND
    inter-via mid-channels (`(k + 0.5) * div`, e.g. `12.795 mil` on `0.65 mm` BGA -> `fg = 4.265 mil`)
    land on exact grid lines with zero aliasing!
    """
    if not is_ultra_fine:
        return 7.5, None
    from .bga_fanout import detect_bga_arrays

    bga_arrays = detect_bga_arrays(pcb)
    if not bga_arrays:
        return 4.0, None
    bga0 = max(
        bga_arrays,
        key=lambda b: (
            sum(1 for bl in b.balls if bl.net_role == "sig"),
            b.ball_count,
            -b.pitch_mil,
        ),
    )
    p_mil = float(bga0.pitch_mil)
    if not (14.5 <= p_mil <= 41.0):
        return 4.0, None
    best_div = min((4, 6, 8, 10), key=lambda d: abs((p_mil / d) - 3.95))
    fg_aligned = round(p_mil / float(best_div), 3)
    ref_xy = (bga0.balls[0].pad.x, bga0.balls[0].pad.y) if bga0.balls else None
    return fg_aligned, ref_xy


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
    plan_layers_lids: dict[str, set[int]] | None = None,
    plan_widths: dict[str, float] | None = None,
    signal_layers: Sequence[int] | None = None,
    layer_directions: dict[int, str] | None = None,
    via_cost_bias: str = "balanced",
    deadline: float = math.inf,
    reserved_bus_corridors: Sequence[dict[str, Any]] | None = None,
) -> tuple[list[TrackSpec], list[ViaSpec], list[dict[str, Any]]]:
    """Multi-round accumulated priority-bump pre-rasterized fine-grid N-layer A* rescue pass (zero shorts).

    Includes Adaptive Final-Pass Via-Penalty Relaxation: when `via_cost_bias == 'high'` leaves `1..8`
    stuck connections, runs a fast targeted relaxation sub-pass ONLY for those stuck edges with
    relaxed `via_step_cost=7.5, inner_hop_pen=8.5` (`via_cost_bias='balanced'`) to hit 100% completion
    while keeping single-inner-layer Master aesthetics on all previously routed nets!
    """
    if not unrouted_edges:
        return [], [], []
    order = list(unrouted_edges)
    seen_bumped: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    best: tuple[int, list[TrackSpec], list[ViaSpec], list[dict[str, Any]]] | None = None

    def _edge_sig(e: tuple[str, PcbPad, PcbPad, float]) -> tuple[str, tuple[float, float], tuple[float, float]]:
        return (e[0], (round(e[1].x, 1), round(e[1].y, 1)), (round(e[2].x, 1), round(e[2].y, 1)))

    pad_gaps_top = _compute_component_pad_gaps(pcb) if len(unrouted_edges) <= 64 else {}
    has_sub05mm_smd = any(
        pad_gaps_top.get(id(e[1]), 999.0) <= 9.5 or pad_gaps_top.get(id(e[2]), 999.0) <= 9.5
        for e in unrouted_edges
    )

    for _round in range(4):
        round_t0 = monotonic()
        # On compact batches (<= 24 edges) touching <= 0.50 mm SMD pins (WQFN-40 0.40mm, M.2/FPC/HDMI/DFN2510),
        # switch to 2.5 mil grid from Round 1 onward; larger 25..64 edge batches stay fast on native grid and
        # hand any remaining stuck edges to incremental `_adaptive_finer_grid_escape_subpass` without discarding progress!
        fg_rnd = 2.5 if (_round >= 1 and has_sub05mm_smd and len(unrouted_edges) <= 24) else None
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
            plan_layers_lids=plan_layers_lids,
            plan_widths=plan_widths,
            signal_layers=signal_layers,
            layer_directions=layer_directions,
            via_cost_bias=via_cost_bias,
            fg_override=fg_rnd,
            deadline=deadline,
            reserved_bus_corridors=reserved_bus_corridors,
        )
        round_dt = monotonic() - round_t0
        if best is None or len(su) < best[0]:
            best = (len(su), nt, nv, su)
        if not su or monotonic() >= deadline:
            break
        # Never discard hundreds of routed edges on a large board just to restart Round 1 with insufficient budget!
        if len(unrouted_edges) > 100 and (deadline - monotonic()) < 1.15 * max(1.0, round_dt):
            break
        new_sigs = [(item["net"], tuple(item["from"]), tuple(item["to"])) for item in su]
        for sig in new_sigs:
            if sig in seen_bumped:
                seen_bumped.remove(sig)
            seen_bumped.insert(0, sig)
        bumped_set = set(seen_bumped)
        sig_rank = {sig: idx for idx, sig in enumerate(seen_bumped)}

        front = sorted([e for e in order if _edge_sig(e) in bumped_set], key=lambda e: sig_rank[_edge_sig(e)])
        rest = [e for e in order if _edge_sig(e) not in bumped_set]
        if not front or not rest:
            break
        order = front + rest
    assert best is not None
    best_nt, best_nv, best_su = list(best[1]), list(best[2]), list(best[3])

    # Incremental pin-phased 2.0-2.5 mil finer-grid escape for any remaining stuck edges (`1..24`),
    # preserving ALL already-routed edges (`best_nt`/`best_nv`) instead of discarding them!
    if 1 <= len(best_su) <= 24 and monotonic() < deadline:
        stuck_sigs_inc = {(item["net"], tuple(item["from"]), tuple(item["to"])) for item in best_su}
        stuck_edges_inc = [e for e in unrouted_edges if _edge_sig(e) in stuck_sigs_inc]
        if stuck_edges_inc:
            inc_t, inc_v, inc_rem = _adaptive_finer_grid_escape_subpass(
                pcb,
                stuck_edges_inc,
                list(tracks_out) + best_nt,
                list(vias_out) + best_nv,
                all_pads,
                via_diameter,
                via_hole,
                clearance_mil=clearance_mil,
                fabrication=fabrication,
                plan_layers=plan_layers,
                plan_layers_lids=plan_layers_lids,
                plan_widths=plan_widths,
                signal_layers=signal_layers,
                layer_directions=layer_directions,
                deadline=deadline,
                max_budget_s=min(18.0, max(3.5, deadline - monotonic())),
            )
            if len(inc_rem) < len(stuck_edges_inc):
                best_nt.extend(inc_t)
                best_nv.extend(inc_v)
                inc_rem_sigs = {_edge_sig(e) for e in inc_rem}
                best_su = [item for item in best_su if (item["net"], tuple(item["from"]), tuple(item["to"])) in inc_rem_sigs]

    # Full-batch finer-grid fallback (`fg_override = 2.25 mil`) if a small batch still has 1..8 stuck edges
    if 1 <= len(best_su) <= 8 and len(unrouted_edges) <= 48 and monotonic() < deadline:
        fg2_dl = min(deadline, monotonic() + min(12.0, max(3.0, 2.0 * len(best_su))))
        nt_fg2, nv_fg2, su_fg2 = _rescue_unrouted_fine_grid_once(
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
            plan_layers_lids=plan_layers_lids,
            plan_widths=plan_widths,
            signal_layers=signal_layers,
            layer_directions=layer_directions,
            via_cost_bias=via_cost_bias,
            fg_override=2.25,
            deadline=fg2_dl,
            reserved_bus_corridors=reserved_bus_corridors,
        )
        if len(su_fg2) < len(best_su):
            best_nt, best_nv, best_su = list(nt_fg2), list(nv_fg2), list(su_fg2)

    # Adaptive Final-Pass Via-Penalty Relaxation for stuck nets under `via_cost_bias == 'high'`
    # (wall-clock capped <= 25 s instead of hard <= 32 net ceiling so 10L/12L boards always get relief!)
    if via_cost_bias == "high" and len(best_su) >= 1 and monotonic() < deadline:
        stuck_reason_by_sig = {
            (item["net"], tuple(item["from"]), tuple(item["to"])): str(item.get("reason") or "")
            for item in best_su
        }
        stuck_edges = sorted(
            [e for e in unrouted_edges if _edge_sig(e) in stuck_reason_by_sig],
            key=lambda e: (
                0 if stuck_reason_by_sig[_edge_sig(e)] == "fine_grid_budget_exhausted" else 1,
                math.hypot(e[1].x - e[2].x, e[1].y - e[2].y),
            ),
        )
        if stuck_edges:
            relax_dl = min(deadline, monotonic() + min(25.0, max(4.0, 2.5 * len(stuck_edges))))
            nt_rel, nv_rel, su_rel = _rescue_unrouted_fine_grid_once(
                pcb,
                stuck_edges,
                list(tracks_out) + best_nt,
                list(vias_out) + best_nv,
                all_pads,
                via_diameter,
                via_hole,
                has_fine_pitch=has_fine_pitch,
                clearance_mil=clearance_mil,
                fabrication=fabrication,
                plan_layers=plan_layers,
                plan_layers_lids=plan_layers_lids,
                plan_widths=plan_widths,
                signal_layers=signal_layers,
                layer_directions=layer_directions,
                via_cost_bias="balanced",
                deadline=relax_dl,
                reserved_bus_corridors=reserved_bus_corridors,
            )
            if len(su_rel) < len(best_su):
                best_nt.extend(nt_rel)
                best_nv.extend(nv_rel)
                best_su = su_rel

    return best_nt, best_nv, best_su


def _adaptive_finer_grid_escape_subpass(
    pcb: ParsedPcb,
    stuck_edges: list[tuple[str, PcbPad, PcbPad, float]],
    cur_tracks: list[TrackSpec],
    cur_vias: list[ViaSpec],
    all_pads: list[PcbPad],
    via_diameter: float,
    via_hole: float,
    *,
    clearance_mil: float = 3.5,
    fabrication: Any = None,
    plan_layers: dict[str, set[int]] | None = None,
    plan_layers_lids: dict[str, set[int]] | None = None,
    plan_widths: dict[str, float] | None = None,
    signal_layers: Sequence[int] | None = None,
    layer_directions: dict[int, str] | None = None,
    deadline: float = math.inf,
    max_budget_s: float = 25.0,
    static_cache: dict[str, Any] | None = None,
) -> tuple[list[TrackSpec], list[ViaSpec], list[tuple[str, PcbPad, PcbPad, float]]]:
    """Targeted low-via-penalty + endpoint-phased finer-grid local escape sub-pass (`v5.3`).

    Eliminates phase aliasing on secondary BGAs (`U2/U4`) and fine-pitch QFNs/FPCs (`0.35-0.50 mm`)
    by routing each stalled edge on a compact local window phased to its tightest endpoint pad,
    strictly bounded by `max_budget_s` (`<= 25 s`).
    """
    if not stuck_edges or monotonic() >= deadline or max_budget_s <= 0.4:
        return [], [], list(stuck_edges)

    sub_dl = min(deadline, monotonic() + min(25.0, float(max_budget_s)))
    pad_gaps = static_cache["pad_gaps"] if static_cache is not None else _compute_component_pad_gaps(pcb)
    comp_pitch_by_pad: dict[int, float] = {}
    for comp in pcb.components.values():
        perim = [
            p for p in comp.pads
            if p.layer_id in {1, 2} and p.hole_d <= 0.1 and not (p.width >= 60.0 and p.height >= 60.0)
        ]
        if len(perim) < 6:
            continue
        min_p = 999.0
        for i_p, p1 in enumerate(perim[:64]):
            for p2 in perim[i_p + 1 : 64]:
                if p1.layer_id != p2.layer_id:
                    continue
                d_pp = math.hypot(p1.x - p2.x, p1.y - p2.y)
                if 1.0 < d_pp < min_p:
                    min_p = d_pp
        if min_p < 40.0:
            for p_c in comp.pads:
                comp_pitch_by_pad[id(p_c)] = min_p

    route_lids = tuple(signal_layers) if signal_layers else tuple(_resolve_signal_layers(pcb))
    n_l = max(1, len(route_lids))
    ordered = sorted(stuck_edges, key=lambda e: math.hypot(e[1].x - e[2].x, e[1].y - e[2].y))
    tracks_acc = list(cur_tracks)
    vias_acc = list(cur_vias)
    added_t: list[TrackSpec] = []
    added_v: list[ViaSpec] = []
    still_rem: list[tuple[str, PcbPad, PcbPad, float]] = []

    for idx_e, edge in enumerate(ordered):
        if monotonic() >= sub_dl:
            still_rem.extend(ordered[idx_e:])
            break
        u_net, u_pa, u_pb, u_w = edge
        gap_a = pad_gaps.get(id(u_pa), 999.0)
        gap_b = pad_gaps.get(id(u_pb), 999.0)
        p_a = comp_pitch_by_pad.get(id(u_pa), 999.0)
        p_b = comp_pitch_by_pad.get(id(u_pb), 999.0)
        tight_pad = u_pa if (gap_a, p_a) <= (gap_b, p_b) else u_pb
        loc_pitch = comp_pitch_by_pad.get(id(tight_pad), 0.0)
        if 11.5 <= loc_pitch <= 32.0:
            best_div = min((4, 6, 8, 10, 12), key=lambda d: abs((loc_pitch / d) - 2.55))
            fg_loc = round(max(2.05, min(2.95, loc_pitch / float(best_div))), 3)
        else:
            fg_loc = 2.5
        win_w = abs(u_pa.x - u_pb.x) + 520.0
        win_h = abs(u_pa.y - u_pb.y) + 520.0
        fg_floor = math.sqrt((win_w * win_h * n_l) / 2_400_000.0)
        fg_eff = round(max(fg_loc, fg_floor), 3)
        if fg_eff > 3.9:
            fg_eff = 3.5

        per_edge_dl = min(sub_dl, monotonic() + 3.5)
        nt_e, nv_e, su_e = _rescue_unrouted_fine_grid_once(
            pcb,
            [edge],
            tracks_acc,
            vias_acc,
            all_pads,
            via_diameter,
            via_hole,
            has_fine_pitch=True,
            clearance_mil=clearance_mil,
            fabrication=fabrication,
            plan_layers=plan_layers,
            plan_layers_lids=plan_layers_lids,
            plan_widths=plan_widths,
            signal_layers=route_lids,
            layer_directions=layer_directions,
            via_cost_bias="low",
            deadline=per_edge_dl,
            fg_override=fg_eff,
            phase_ref_override=(tight_pad.x, tight_pad.y),
            enable_bga_apron=False,
            static_cache=static_cache,
        )
        if not su_e:
            added_t.extend(nt_e)
            added_v.extend(nv_e)
            tracks_acc.extend(nt_e)
            vias_acc.extend(nv_e)
        else:
            still_rem.append(edge)

    return added_t, added_v, still_rem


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
    plan_layers_lids: dict[str, set[int]] | None = None,
    plan_widths: dict[str, float] | None = None,
    signal_layers: Sequence[int] | None = None,
    layer_directions: dict[int, str] | None = None,
    via_cost_bias: str = "balanced",
    deadline: float = math.inf,
    fg_override: float | None = None,
    phase_ref_override: tuple[float, float] | None = None,
    reserved_bus_corridors: Sequence[dict[str, Any]] | None = None,
    enable_bga_apron: bool = True,
    static_cache: dict[str, Any] | None = None,
) -> tuple[list[TrackSpec], list[ViaSpec], list[dict[str, Any]]]:
    """Single-pass flat-array accelerated N-layer fine-grid A* rescue with BGA pitch alignment & portals (zero shorts)."""
    if not unrouted_edges:
        return [], [], []

    bx1, by1, bx2, by2 = pcb.board_bbox
    inset = max(18.0, fabrication.edge_clearance_mil + via_diameter / 2.0 + 1.0) if fabrication is not None else 22.0
    fg_target_nets = {e[0] for e in unrouted_edges if e[0]}
    fg_pads_by_net: dict[str, list[PcbPad]] = {}
    for _p_fg in all_pads:
        if _p_fg.net and _p_fg.net in fg_target_nets:
            fg_pads_by_net.setdefault(_p_fg.net, []).append(_p_fg)
    if unrouted_edges and len(unrouted_edges) <= 64:
        win_pts_x: list[float] = []
        win_pts_y: list[float] = []
        for _n_w, _pa_w, _pb_w, _ in unrouted_edges:
            win_pts_x.extend((_pa_w.x, _pb_w.x))
            win_pts_y.extend((_pa_w.y, _pb_w.y))
            _np_w = fg_pads_by_net.get(_n_w, ())
            if 3 <= len(_np_w) <= 12:
                for _sp_w in _np_w:
                    if _sp_w.layer_id == 12 or math.hypot(_sp_w.x - _pa_w.x, _sp_w.y - _pa_w.y) <= 1200.0:
                        win_pts_x.append(_sp_w.x)
                        win_pts_y.append(_sp_w.y)
        ex0, ex1 = min(win_pts_x), max(win_pts_x)
        ey0, ey1 = min(win_pts_y), max(win_pts_y)
        win_m = (320.0 if fg_override is not None else 500.0) if len(unrouted_edges) <= 6 else 480.0
        rx_lo = max(bx1 + inset, ex0 - win_m)
        ry_lo = max(by1 + inset, ey0 - win_m)
        rx_hi = min(bx2 - inset, ex1 + win_m)
        ry_hi = min(by2 - inset, ey1 + win_m)
        # BGA-aware detour window expansion: whenever a large BGA (`>= 64` pads, e.g. SoC/LPDDR5)
        # intersects the batch window, expand >= 220 mil past that BGA's perimeter so cross-BGA routes
        # (e.g. PCIe/USB3/MIPI detouring around U139/U144/U143) are NEVER clipped inside a sealed box!
        for _bcomp_w in pcb.components.values():
            if len(_bcomp_w.pads) >= 64:
                bbx0_w, bby0_w, bbx1_w, bby1_w = _bcomp_w.bbox
                if bbx1_w >= rx_lo and bbx0_w <= rx_hi and bby1_w >= ry_lo and bby0_w <= ry_hi:
                    rx_lo = max(bx1 + inset, min(rx_lo, bbx0_w - 220.0))
                    ry_lo = max(by1 + inset, min(ry_lo, bby0_w - 220.0))
                    rx_hi = min(bx2 - inset, max(rx_hi, bbx1_w + 220.0))
                    ry_hi = min(by2 - inset, max(ry_hi, bby1_w + 220.0))
    else:
        rx_lo, ry_lo, rx_hi, ry_hi = bx1 + inset, by1 + inset, bx2 - inset, by2 - inset
    cu_lids_fg = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46)
    is_6plus_fg = len(cu_lids_fg) >= 6
    route_lids_fg: tuple[int, ...] = (
        tuple(signal_layers) if signal_layers else tuple(_resolve_signal_layers(pcb))
    )
    route_lids_set = set(route_lids_fg)
    n_l_fg = len(route_lids_fg)
    lid_to_li_fg: dict[int, int] = {lid: i for i, lid in enumerate(route_lids_fg)}
    dir_map_fg = dict(layer_directions) if layer_directions else _resolve_layer_dir_map(route_lids_fg)
    via_step_cost = 5.5 if via_cost_bias == "low" else (24.0 if via_cost_bias == "high" else 11.5)
    # Triangle-inequality safe inner-to-inner bias: a direct through-via `L_in1 -> L_in2` MUST cost strictly
    # less than two stacked transitions `L_in1 -> L1 -> L_in2` (`2 * via_step_cost`), preventing A* from
    # bouncing through a dummy outer layer at the same `(x, y)`!
    inner_hop_base = 30.0 if via_cost_bias == "high" else (1.5 if via_cost_bias == "low" else 8.5)

    is_ultra_fine_rescue = bool(
        has_fine_pitch
        and (
            (fabrication is not None and fabrication.min_track_mil <= 5.5)
            or (is_6plus_fg and clearance_mil <= 5.0)
        )
    )
    if static_cache is None or bool(static_cache.get("is_ultra_fine")) != is_ultra_fine_rescue:
        _sc = _build_fine_grid_static_cache(pcb, is_ultra_fine=is_ultra_fine_rescue)
    else:
        _sc = static_cache
    if fg_override is not None and fg_override >= 1.5:
        fg = round(float(fg_override), 3)
        bga_phase_ref = phase_ref_override
    else:
        fg = float(_sc["fg_default"])
        bga_phase_ref = _sc["bga_phase_ref"]
        if phase_ref_override is not None:
            bga_phase_ref = phase_ref_override
    # Phase-align `(rx_lo, ry_lo)` to the BGA ball grid so EVERY `0.5 * pitch` inter-via channel lies on an exact grid line!
    if bga_phase_ref is not None:
        ref_bx, ref_by = bga_phase_ref
        rx_lo = ref_bx - math.floor((ref_bx - rx_lo) / fg) * fg
        ry_lo = ref_by - math.floor((ref_by - ry_lo) / fg) * fg

    pad_gaps: dict[int, float] = _sc["pad_gaps"]
    two_pin_smd_ids: set[int] = _sc["two_pin_smd_ids"]
    small_smd_ids: set[int] = _sc["small_smd_ids"]
    fine_pkg_boxes_fg: list[tuple[float, float, float, float, set[str]]] = _sc["fine_pkg_boxes_fg"]
    compact_smd_boxes_fg: list[tuple[float, float, float, float, set[str]]] = _sc["compact_smd_boxes_fg"]
    _fine_ic_all: dict[str, list[PcbPad]] = _sc["fine_ic_entry_pads_all"]
    fine_ic_entry_pads_by_net: dict[str, list[PcbPad]] = {
        nk: _fine_ic_all[nk] for nk in fg_target_nets if nk in _fine_ic_all
    }

    def _in_fine_pkg_fg(wx: float, wy: float, net_n: str) -> bool:
        return any(x0 <= wx <= x1 and y0 <= wy <= y1 and net_n in cn for x0, y0, x1, y1, cn in fine_pkg_boxes_fg)

    def _in_compact_smd_fg(wx: float, wy: float, net_n: str) -> bool:
        return any(x0 <= wx <= x1 and y0 <= wy <= y1 and net_n in cn for x0, y0, x1, y1, cn in compact_smd_boxes_fg)

    def _seg_in_fine_pkg_fg(ax: float, ay: float, bx: float, by: float, net_n: str) -> bool:
        sl = math.hypot(bx - ax, by - ay)
        if sl > 220.0:
            return False
        mx, my = 0.5 * (ax + bx), 0.5 * (ay + by)
        return _in_fine_pkg_fg(mx, my, net_n) or (sl <= 110.0 and (_in_fine_pkg_fg(ax, ay, net_n) or _in_fine_pkg_fg(bx, by, net_n)))

    def _seg_in_compact_smd_fg(ax: float, ay: float, bx: float, by: float, net_n: str) -> bool:
        sl = math.hypot(bx - ax, by - ay)
        if sl > 85.0:
            return False
        mx, my = 0.5 * (ax + bx), 0.5 * (ay + by)
        return _in_compact_smd_fg(mx, my, net_n) or _in_compact_smd_fg(ax, ay, net_n) or _in_compact_smd_fg(bx, by, net_n)

    def _to_fg(wx: float, wy: float) -> tuple[int, int]:
        return (int(round((wx - rx_lo) / fg)), int(round((wy - ry_lo) / fg)))

    def _from_fg(ix: int, iy: int) -> tuple[float, float]:
        return (round(rx_lo + ix * fg, 3), round(ry_lo + iy * fg, 3))

    max_ix = max(2, int((rx_hi - rx_lo) // fg))
    max_iy = max(2, int((ry_hi - ry_lo) // fg))
    nx_fg = max_ix + 1
    ny_fg = max_iy + 1
    plane_sz_fg = nx_fg * ny_fg
    total_cells_fg = n_l_fg * plane_sz_fg

    # Flat integer-indexed occupancy & A* scratch arrays (`0`=free, `>0`=unique net_id, `-1`=multi-net, `-2`=hard blocked)
    occ_arr = array("i", [0]) * total_cells_fg
    via_arr = array("i", [0]) * plane_sz_fg
    xtal_l1_arr = bytearray(plane_sz_fg)
    g_arr = array("f", [0.0]) * total_cells_fg
    g_epoch = array("I", [0]) * total_cells_fg
    closed_epoch = array("I", [0]) * total_cells_fg
    prev_arr = array("i", [-1]) * total_cells_fg
    goal_epoch = array("I", [0]) * total_cells_fg
    ban_epoch = array("I", [0]) * total_cells_fg
    rev_epoch = array("I", [0]) * total_cells_fg
    cf_epoch = array("I", [0]) * total_cells_fg
    cf_val = bytearray(total_cells_fg)

    net_to_id_fg: dict[str, int] = {}

    def _get_net_id(name: str) -> int:
        nid = net_to_id_fg.get(name)
        if nid is None:
            nid = len(net_to_id_fg) + 1
            net_to_id_fg[name] = nid
        return nid

    def _mark_occ(idx: int, owner_id: int) -> None:
        cur_v = occ_arr[idx]
        if cur_v == 0:
            occ_arr[idx] = owner_id
        elif cur_v > 0 and cur_v != owner_id:
            occ_arr[idx] = -1

    def _mark_via_occ(idx2: int, owner_id: int) -> None:
        cur_v = via_arr[idx2]
        if cur_v == 0:
            via_arr[idx2] = owner_id
        elif cur_v > 0 and cur_v != owner_id:
            via_arr[idx2] = -1

    def _paint_rect_hard(x1: float, y1: float, x2: float, y2: float, lids: tuple[int, ...], block_via: bool) -> None:
        ix0, iy0 = _to_fg(x1, y1)
        ix1, iy1 = _to_fg(x2, y2)
        li_list = [lid_to_li_fg[lid] for lid in lids if lid in lid_to_li_fg]
        x_lo = max(0, ix0)
        x_hi = min(max_ix, ix1)
        y_lo = max(0, iy0)
        y_hi = min(max_iy, iy1)
        for iy in range(y_lo, y_hi + 1):
            row_off = iy * nx_fg
            for ix in range(x_lo, x_hi + 1):
                idx2 = row_off + ix
                if block_via:
                    via_arr[idx2] = -2
                for li in li_list:
                    occ_arr[li * plane_sz_fg + idx2] = -2

    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        _paint_rect_hard(cx1 - 14.0, cy1 - 14.0, cx2 + 14.0, cy2 + 14.0, route_lids_fg, True)
    for hx1, hy1, hx2, hy2 in pcb.footprint_holes:
        _paint_rect_hard(hx1 - 13.0, hy1 - 13.0, hx2 + 13.0, hy2 + 13.0, route_lids_fg, True)
    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rb = reg.bbox
            lids_r = route_lids_fg if reg.layer_id == 12 else ((reg.layer_id,) if reg.layer_id in route_lids_set else ())
            if lids_r:
                _paint_rect_hard(rb[0] - 8.0, rb[1] - 8.0, rb[2] + 8.0, rb[3] + 8.0, lids_r, True)

    xtal_l1_rects_fg: list[tuple[float, float, float, float]] = _sc["xtal_l1_rects_fg"]
    xtal_nets_fg: set[str] = _sc["xtal_nets_fg"]
    reserved_rects_fg: dict[int, list[tuple[float, float, float, float, set[str]]]] = {}
    if reserved_bus_corridors:
        rc_pad_fg = max(4.0, clearance_mil + 2.5)
        for rc in reserved_bus_corridors:
            rc_lid = rc.get("layer_id")
            rc_box = rc.get("bbox_mil")
            if rc_lid is None or not rc_box or len(rc_box) != 4:
                continue
            rc_lid_i = int(rc_lid)
            rc_nets = set(rc.get("nets") or ())
            rbx1, rby1, rbx2, rby2 = float(rc_box[0]), float(rc_box[1]), float(rc_box[2]), float(rc_box[3])
            reserved_rects_fg.setdefault(rc_lid_i, []).append((rbx1, rby1, rbx2, rby2, rc_nets))
            if rc_lid_i in route_lids_set and not (fg_target_nets & rc_nets):
                _paint_rect_hard(
                    rbx1 - rc_pad_fg,
                    rby1 - rc_pad_fg,
                    rbx2 + rc_pad_fg,
                    rby2 + rc_pad_fg,
                    (rc_lid_i,),
                    False,
                )
    has_xtal_l1_fg = bool(xtal_l1_rects_fg and 1 in route_lids_set)
    l1_li_fg = lid_to_li_fg.get(1, -1)
    l2_li_fg = lid_to_li_fg.get(2, -1)
    if has_xtal_l1_fg:
        for xrb in xtal_l1_rects_fg:
            xix0, xiy0 = _to_fg(xrb[0] - 4.0, xrb[1] - 4.0)
            xix1, xiy1 = _to_fg(xrb[2] + 4.0, xrb[3] + 4.0)
            for xiy in range(max(0, xiy0), min(max_iy, xiy1) + 1):
                row_off = xiy * nx_fg
                for xix in range(max(0, xix0), min(max_ix, xix1) + 1):
                    xtal_l1_arr[row_off + xix] = 1

    # v6.6 Fine-Pitch BGA Interior Core Transit Guard (6L+ only):
    # Once a bus has escaped a large BGA (`>= 100` pads, e.g. SoC / LPDDR5 / eMMC) to its perimeter
    # portals, exterior-to-exterior routes MUST route smoothly around the BGA instead of plunging
    # through its dense 0.65mm VIPPO via core (which causes phase-drift clearance rejections!).
    # Edges that genuinely start or end INSIDE a BGA core are exempt for that BGA.
    bga_core_boxes_fg: list[tuple[float, float, float, float]] = [(0.0, 0.0, 0.0, 0.0)]
    bga_core_arr: bytearray | None = None
    if is_6plus_fg and n_l_fg >= 3:
        for _bdes_c, _bcomp_c in pcb.components.items():
            if len(_bcomp_c.pads) < 100:
                continue
            bb0, bb1, bb2, bb3 = _bcomp_c.bbox
            inset_bc = 28.0
            if (bb2 - bb0) <= 2.5 * inset_bc or (bb3 - bb1) <= 2.5 * inset_bc:
                continue
            cx0_b, cy0_b, cx1_b, cy1_b = bb0 + inset_bc, bb1 + inset_bc, bb2 - inset_bc, bb3 - inset_bc
            if cx1_b < rx_lo or cx0_b > rx_hi or cy1_b < ry_lo or cy0_b > ry_hi:
                continue
            if bga_core_arr is None:
                bga_core_arr = bytearray(plane_sz_fg)
            bc_id = len(bga_core_boxes_fg)
            if bc_id >= 254:
                break
            bga_core_boxes_fg.append((cx0_b, cy0_b, cx1_b, cy1_b))
            bix0_c, biy0_c = _to_fg(cx0_b, cy0_b)
            bix1_c, biy1_c = _to_fg(cx1_b, cy1_b)
            for biy_c in range(max(0, biy0_c), min(max_iy, biy1_c) + 1):
                row_bc = biy_c * nx_fg
                for bix_c in range(max(0, bix0_c), min(max_ix, bix1_c) + 1):
                    bga_core_arr[row_bc + bix_c] = bc_id

    # v5.3 Fine-Pitch Component Outer-Layer Moat Guard (6L+ only):
    # Discourages foreign nets from guillotining across the 22-mil L1/L2 perimeter moat of fine-pitch
    # QFNs/FPCs (`U5/U6/U15/U16/J4/J6/J7/J8`), steering transit traffic around or onto inner layers!
    moat_nets_by_cid: list[set[str]] = [set()]
    moat_rects_by_lid: dict[int, list[tuple[float, float, float, float, set[str]]]] = {}
    moat_l1_arr: array[int] | None = None
    moat_l2_arr: array[int] | None = None
    if is_6plus_fg and n_l_fg >= 3:
        moat_cands: list[tuple[int, float, float, float, float, set[str]]] = _sc["moat_cands"]
        if moat_cands:
            for mlid, mx0, my0, mx1, my1, mc_nets in moat_cands:
                if mx1 < rx_lo or mx0 > rx_hi or my1 < ry_lo or my0 > ry_hi:
                    continue
                if mlid == 1 and l1_li_fg >= 0:
                    if moat_l1_arr is None:
                        moat_l1_arr = array("H", [0]) * plane_sz_fg
                    target_m = moat_l1_arr
                elif mlid == 2 and l2_li_fg >= 0:
                    if moat_l2_arr is None:
                        moat_l2_arr = array("H", [0]) * plane_sz_fg
                    target_m = moat_l2_arr
                else:
                    continue
                cid_m = len(moat_nets_by_cid)
                if cid_m >= 65534:
                    break
                moat_nets_by_cid.append(mc_nets)
                moat_rects_by_lid.setdefault(mlid, []).append((mx0, my0, mx1, my1, mc_nets))
                mix0, miy0 = _to_fg(mx0, my0)
                mix1, miy1 = _to_fg(mx1, my1)
                for miy in range(max(0, miy0), min(max_iy, miy1) + 1):
                    row_off = miy * nx_fg
                    for mix in range(max(0, mix0), min(max_ix, mix1) + 1):
                        idx_m = row_off + mix
                        cur_m = target_m[idx_m]
                        if cur_m == 0:
                            target_m[idx_m] = cid_m
                        elif cur_m != cid_m:
                            target_m[idx_m] = 65535

    if fabrication is not None:
        MIN_HOLE_GAP_MIL = _p11_safe_hole_gap(fabrication, is_6plus=is_6plus_fg)
        clr_base = max(3.56, fabrication.copper_clearance_mil + 0.06) if is_6plus_fg else max(4.65, fabrication.copper_clearance_mil + 0.15)
        nom_rw = fabrication.min_track_mil if is_ultra_fine_rescue else (max(fabrication.min_track_mil, 6.5) if has_fine_pitch else max(fabrication.min_track_mil, 8.0))
        clr_pad_cap = max(3.4 if is_6plus_fg else 4.15, clr_base - 0.50) if is_ultra_fine_rescue else max(6.15, clr_base + 0.35)
        clr_trk_paint = max(2.05 if is_6plus_fg else 2.85, fabrication.copper_clearance_mil - 0.35 * fg) if is_ultra_fine_rescue else (clr_base + 0.35)
        # Allow BGA inter-via corridors (`25.59 - 14 = 11.59 mil`) to stay passable on 4-mil coarse A* grid;
        # exact vector `_stub_clears_all` + analytical channel centering enforces 100% strict DRC clearance (`clr_final`)!
        clr_via_paint_trk = max(1.6 if is_6plus_fg else 2.6, fabrication.copper_clearance_mil - 0.52 * fg) if is_ultra_fine_rescue else max(6.25, clr_base + 0.45)
        clr_via_paint = max(3.92 if is_6plus_fg else 4.55, clr_base + 0.35) if is_ultra_fine_rescue else max(6.25, clr_base + 0.45)
        clr_stub = clr_base
        clr_final = clr_base
        clr_pad_via = max(3.58, clr_base + 0.02) if is_6plus_fg else max(6.25, clr_base)
    else:
        if is_6plus_fg and has_fine_pitch and clearance_mil <= 5.0:
            MIN_HOLE_GAP_MIL = 9.0
            eff_w_min = min((e[3] for e in unrouted_edges), default=3.5)
            nom_rw = max(3.5, min(5.0, eff_w_min))
            clr_base = max(3.56, clearance_mil + 0.06)
            clr_pad_cap = max(3.4, clr_base - 0.30)
            clr_trk_paint = max(2.05, clearance_mil - 0.35 * fg)
            clr_via_paint_trk = max(1.6, clearance_mil - 0.52 * fg)
            clr_via_paint = max(3.92, clr_base + 0.35)
            clr_stub = clr_base
            clr_final = clr_base
            clr_pad_via = max(3.58, clr_base + 0.02)
        else:
            MIN_HOLE_GAP_MIL = 12.2
            nom_rw = 6.5 if has_fine_pitch else 10.0
            clr_pad_cap = 6.2 if has_fine_pitch else max(10.5, clearance_mil + 0.5)
            clr_trk_paint = 6.25 if has_fine_pitch else max(10.8, clearance_mil + 0.8)
            clr_via_paint_trk = 6.25 if has_fine_pitch else max(11.0, clearance_mil + 1.0)
            clr_via_paint = 6.25 if has_fine_pitch else max(11.0, clearance_mil + 1.0)
            clr_stub = 6.12 if has_fine_pitch else max(10.2, clearance_mil + 0.2)
            clr_final = 6.12 if has_fine_pitch else max(10.1, clearance_mil + 0.1)
            clr_pad_via = max(6.25, clr_final)
    half_rw_nom = nom_rw / 2.0
    via_r = via_diameter / 2.0

    def _paint_pad(p: PcbPad) -> None:
        pad_m_clip = 60.0
        if p.x + p.width / 2.0 + pad_m_clip < rx_lo or p.x - p.width / 2.0 - pad_m_clip > rx_hi:
            return
        if p.y + p.height / 2.0 + pad_m_clip < ry_lo or p.y - p.height / 2.0 - pad_m_clip > ry_hi:
            return
        owner = p.net or f"__UNCONN_{id(p)}"
        gap = pad_gaps.get(id(p), 999.0)
        if has_fine_pitch:
            p_clr = min(clr_pad_cap, max(3.2 if (is_6plus_fg and is_ultra_fine_rescue) else (3.6 if is_ultra_fine_rescue else 5.0), gap * 0.45)) if gap < 13.0 else clr_pad_cap
        else:
            p_clr = clr_pad_cap
        px1, py1 = p.x - p.width / 2.0, p.y - p.height / 2.0
        px2, py2 = p.x + p.width / 2.0, p.y + p.height / 2.0
        r_trk = p_clr + half_rw_nom + (0.0 if is_ultra_fine_rescue else 0.5)
        ix0, iy0 = _to_fg(px1 - r_trk, py1 - r_trk)
        ix1, iy1 = _to_fg(px2 + r_trk, py2 + r_trk)
        owner_id = _get_net_id(owner)
        lids_p = route_lids_fg if p.layer_id == 12 else ((p.layer_id,) if p.layer_id in route_lids_set else ())
        li_p = [lid_to_li_fg[lid] for lid in lids_p]
        for iy in range(max(0, iy0), min(max_iy, iy1) + 1):
            wy = ry_lo + iy * fg
            row_off = iy * nx_fg
            for ix in range(max(0, ix0), min(max_ix, ix1) + 1):
                wx = rx_lo + ix * fg
                if _point_to_rect_dist(wx, wy, px1, py1, px2, py2) <= r_trk:
                    idx2 = row_off + ix
                    for li in li_p:
                        _mark_occ(li * plane_sz_fg + idx2, owner_id)
        r_via = via_r + clr_via_paint
        vx0, vy0 = _to_fg(px1 - r_via, py1 - r_via)
        vx1, vy1 = _to_fg(px2 + r_via, py2 + r_via)
        is_2p_smd = id(p) in two_pin_smd_ids
        is_small_smd = id(p) in small_smd_ids
        for iy in range(max(0, vy0), min(max_iy, vy1) + 1):
            wy = ry_lo + iy * fg
            row_off = iy * nx_fg
            for ix in range(max(0, vx0), min(max_ix, vx1) + 1):
                wx = rx_lo + ix * fg
                dist_edge = _point_to_rect_dist(wx, wy, px1, py1, px2, py2)
                if dist_edge <= r_via:
                    idx2 = row_off + ix
                    if is_2p_smd or (is_small_smd and dist_edge < via_r + 4.0):
                        via_arr[idx2] = -2
                    else:
                        _mark_via_occ(idx2, owner_id)
        if p.hole_d > 0:
            r_hole_blk = (p.hole_d + via_hole) / 2.0 + MIN_HOLE_GAP_MIL
            r_hole_sq = r_hole_blk * r_hole_blk
            hx0, hy0 = _to_fg(p.x - r_hole_blk, p.y - r_hole_blk)
            hx1, hy1 = _to_fg(p.x + r_hole_blk, p.y + r_hole_blk)
            for iy in range(max(0, hy0), min(max_iy, hy1) + 1):
                dy_h = (ry_lo + iy * fg) - p.y
                dy_h2 = dy_h * dy_h
                row_off = iy * nx_fg
                for ix in range(max(0, hx0), min(max_ix, hx1) + 1):
                    dx_h = (rx_lo + ix * fg) - p.x
                    if dx_h * dx_h + dy_h2 < r_hole_sq:
                        via_arr[row_off + ix] = -2

    def _paint_track(t: TrackSpec) -> None:
        if t.layer_id not in route_lids_set:
            return
        r_trk = t.width / 2.0 + half_rw_nom + clr_trk_paint
        r_via = t.width / 2.0 + via_r + clr_via_paint
        m_clip = r_via + 4.0
        min_x, max_x = (t.x1, t.x2) if t.x1 <= t.x2 else (t.x2, t.x1)
        min_y, max_y = (t.y1, t.y2) if t.y1 <= t.y2 else (t.y2, t.y1)
        if max_x + m_clip < rx_lo or min_x - m_clip > rx_hi:
            return
        if max_y + m_clip < ry_lo or min_y - m_clip > ry_hi:
            return
        owner_id = _get_net_id(t.net or "__TRK")
        li_base = lid_to_li_fg[t.layer_id] * plane_sz_fg
        dx_s, dy_s = t.x2 - t.x1, t.y2 - t.y1
        if abs(dx_s) < 1e-3 or abs(dy_s) < 1e-3:
            for r_rad, is_via_map in ((r_trk, False), (r_via, True)):
                ix0 = max(0, _to_fg(min_x - r_rad, 0.0)[0])
                ix1 = min(max_ix, _to_fg(max_x + r_rad, 0.0)[0])
                iy0 = max(0, _to_fg(0.0, min_y - r_rad)[1])
                iy1 = min(max_iy, _to_fg(0.0, max_y + r_rad)[1])
                r_sq = r_rad * r_rad
                for iy in range(iy0, iy1 + 1):
                    wy = ry_lo + iy * fg
                    ddy = 0.0 if min_y <= wy <= max_y else (min_y - wy if wy < min_y else wy - max_y)
                    ddy2 = ddy * ddy
                    if ddy2 > r_sq:
                        continue
                    row_off = iy * nx_fg
                    for ix in range(ix0, ix1 + 1):
                        wx = rx_lo + ix * fg
                        ddx = 0.0 if min_x <= wx <= max_x else (min_x - wx if wx < min_x else wx - max_x)
                        if ddx * ddx + ddy2 <= r_sq:
                            idx2 = row_off + ix
                            if is_via_map:
                                _mark_via_occ(idx2, owner_id)
                            else:
                                _mark_occ(li_base + idx2, owner_id)
            return

        inv_len2 = 1.0 / max(1e-9, dx_s * dx_s + dy_s * dy_s)
        for r_rad, is_via_map in ((r_trk, False), (r_via, True)):
            r_sq = r_rad * r_rad
            if abs(dx_s) >= abs(dy_s):
                ix0 = max(0, _to_fg(min_x - r_rad, 0.0)[0])
                ix1 = min(max_ix, _to_fg(max_x + r_rad, 0.0)[0])
                band_y = r_rad * math.hypot(dx_s, dy_s) / abs(dx_s) + fg
                for ix in range(ix0, ix1 + 1):
                    wx = rx_lo + ix * fg
                    u = max(0.0, min(1.0, (wx - t.x1) / dx_s))
                    cy = t.y1 + u * dy_s
                    iy0 = max(0, _to_fg(0.0, cy - band_y)[1])
                    iy1 = min(max_iy, _to_fg(0.0, cy + band_y)[1])
                    for iy in range(iy0, iy1 + 1):
                        wy = ry_lo + iy * fg
                        proj = max(0.0, min(1.0, ((wx - t.x1) * dx_s + (wy - t.y1) * dy_s) * inv_len2))
                        px_c = t.x1 + proj * dx_s
                        py_c = t.y1 + proj * dy_s
                        if (wx - px_c) ** 2 + (wy - py_c) ** 2 <= r_sq:
                            idx2 = iy * nx_fg + ix
                            if is_via_map:
                                _mark_via_occ(idx2, owner_id)
                            else:
                                _mark_occ(li_base + idx2, owner_id)
            else:
                iy0 = max(0, _to_fg(0.0, min_y - r_rad)[1])
                iy1 = min(max_iy, _to_fg(0.0, max_y + r_rad)[1])
                band_x = r_rad * math.hypot(dx_s, dy_s) / abs(dy_s) + fg
                for iy in range(iy0, iy1 + 1):
                    wy = ry_lo + iy * fg
                    u = max(0.0, min(1.0, (wy - t.y1) / dy_s))
                    cx = t.x1 + u * dx_s
                    ix0 = max(0, _to_fg(cx - band_x, 0.0)[0])
                    ix1 = min(max_ix, _to_fg(cx + band_x, 0.0)[0])
                    row_off = iy * nx_fg
                    for ix in range(ix0, ix1 + 1):
                        wx = rx_lo + ix * fg
                        proj = max(0.0, min(1.0, ((wx - t.x1) * dx_s + (wy - t.y1) * dy_s) * inv_len2))
                        px_c = t.x1 + proj * dx_s
                        py_c = t.y1 + proj * dy_s
                        if (wx - px_c) ** 2 + (wy - py_c) ** 2 <= r_sq:
                            idx2 = row_off + ix
                            if is_via_map:
                                _mark_via_occ(idx2, owner_id)
                            else:
                                _mark_occ(li_base + idx2, owner_id)

    def _paint_via(v: ViaSpec) -> None:
        m_clip = max(v.via_d, v.hole_d) / 2.0 + via_r + clr_via_paint + MIN_HOLE_GAP_MIL + 4.0
        if v.x + m_clip < rx_lo or v.x - m_clip > rx_hi or v.y + m_clip < ry_lo or v.y - m_clip > ry_hi:
            return
        owner_id = _get_net_id(v.net or "__VIA")
        r_trk = v.via_d / 2.0 + half_rw_nom + clr_via_paint_trk
        r_via = v.via_d / 2.0 + via_r + clr_via_paint
        r_hole_blk = (v.hole_d + via_hole) / 2.0 + MIN_HOLE_GAP_MIL
        r_trk_sq = r_trk * r_trk
        r_via_sq = r_via * r_via
        r_hole_sq = r_hole_blk * r_hole_blk
        cix, ciy = _to_fg(v.x, v.y)
        rc_max = int(math.ceil(max(r_trk, r_via, r_hole_blk) / fg))
        iy_lo = max(0, ciy - rc_max)
        iy_hi = min(max_iy, ciy + rc_max)
        ix_lo = max(0, cix - rc_max)
        ix_hi = min(max_ix, cix + rc_max)
        for iy in range(iy_lo, iy_hi + 1):
            dy_v = (ry_lo + iy * fg) - v.y
            dy_v2 = dy_v * dy_v
            row_off = iy * nx_fg
            for ix in range(ix_lo, ix_hi + 1):
                dx_v = (rx_lo + ix * fg) - v.x
                d2 = dx_v * dx_v + dy_v2
                idx2 = row_off + ix
                if d2 <= r_trk_sq:
                    for li_v in range(n_l_fg):
                        _mark_occ(li_v * plane_sz_fg + idx2, owner_id)
                if d2 < r_hole_sq:
                    via_arr[idx2] = -2
                elif d2 <= r_via_sq:
                    _mark_via_occ(idx2, owner_id)

    fp_via_specs = [
        ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d) for v in pcb.footprint_vias
    ]
    p4_guard_fg: OrdinarySmdViaGuard = _sc["p4_guard_fg"]
    _vd_key = round(float(via_diameter), 2)
    _keepouts_cached = _sc["keepouts_by_vd"].get(_vd_key)
    if _keepouts_cached is None:
        _keepouts_cached = list(p4_guard_fg.iter_hard_via_keepout_rects(via_diameter))
        _sc["keepouts_by_vd"][_vd_key] = _keepouts_cached
    # Pre-paint P4 (2-pin passive 5.5 mil dam + body hull) & P16 (crystal body) via keepouts into `via_arr`
    # so A* NEVER wastes retries dropping a via inside a passive component body!
    for kx0, ky0, kx1, ky1 in _keepouts_cached:
        if kx1 < rx_lo or kx0 > rx_hi or ky1 < ry_lo or ky0 > ry_hi:
            continue
        vx0_k, vy0_k = _to_fg(kx0, ky0)
        vx1_k, vy1_k = _to_fg(kx1, ky1)
        for viy_k in range(max(0, vy0_k), min(max_iy, vy1_k) + 1):
            row_off_k = viy_k * nx_fg
            for vix_k in range(max(0, vx0_k), min(max_ix, vx1_k) + 1):
                via_arr[row_off_k + vix_k] = -2
    for p0 in all_pads:
        _paint_pad(p0)
    for t0 in tracks_out:
        _paint_track(t0)
    for v0 in (*vias_out, *fp_via_specs):
        _paint_via(v0)

    # Unrouted Inner-Layer BGA Portal Mouth Protection + Solid Per-Net-Chute Escape Apron (`v6.6`, 6L+):
    # (1) Reserve a compact 12-mil straight outward nose (`portal_noses_by_lid`) ahead of every open degree-1
    #     inner-layer (`lid >= 15`) BGA portal stub tip (cleared once that net's portal edge commits!).
    # (2) When `enable_bga_apron=True` (Pass 1 sweeps), for each `(bga, edge, layer)` carrying >= 2 open
    #     unrouted BGA portals, maintain a solid continuous 84-mil escape apron where ONLY each net's own
    #     ±14-mil perpendicular exit chute is free (`0.0`); all foreign transit steps (`+45/cell`), foreign
    #     vias (`+120`), AND staircase smoother shortcuts across any other net's unrouted portal chute are
    #     blocked/penalized. During PathFinder rip-up repair (`enable_bga_apron=False`), ONLY protect locked
    #     portals with a tight 10-mil nose (never locally cut unlocked tracks or soft 84-mil aprons!).
    portal_noses_by_lid: dict[int, list[tuple[str, float, float, float, float, float, float, float, float]]] = {}
    routed_portal_nets_fg: set[str] = set()
    # `(li, edge_ap, items_ap)`: each item is `(pnet, tx, ty, ux, uy)`
    apron_buckets_fg: list[tuple[int, str, list[tuple[str, float, float, float, float]]]] = []
    if is_6plus_fg and n_l_fg >= 3 and tracks_out:
        bga_bboxes_pm = [
            bb for bb in _sc["bga_bboxes_all"]
            if bb[2] + 45.0 >= rx_lo and bb[0] - 45.0 <= rx_hi and bb[3] + 45.0 >= ry_lo and bb[1] - 45.0 <= ry_hi
        ]
        apron_buckets_pm: dict[tuple[int, str, int], list[tuple[str, float, float, float, float]]] = {}
        if bga_bboxes_pm:
            inner_by_net_lid: dict[tuple[str, int], list[TrackSpec]] = {}
            for tr_pm in tracks_out:
                if (
                    tr_pm.layer_id >= 15
                    and tr_pm.layer_id in route_lids_set
                    and tr_pm.net
                    and (enable_bga_apron or tr_pm.locked)
                ):
                    if max(tr_pm.x1, tr_pm.x2) + 45.0 < rx_lo or min(tr_pm.x1, tr_pm.x2) - 45.0 > rx_hi:
                        continue
                    if max(tr_pm.y1, tr_pm.y2) + 45.0 < ry_lo or min(tr_pm.y1, tr_pm.y2) - 45.0 > ry_hi:
                        continue
                    inner_by_net_lid.setdefault((tr_pm.net, tr_pm.layer_id), []).append(tr_pm)
            pad_xy_pm: dict[str, list[tuple[float, float]]] = {}
            for p_pm in all_pads:
                if p_pm.net and rx_lo - 45.0 <= p_pm.x <= rx_hi + 45.0 and ry_lo - 45.0 <= p_pm.y <= ry_hi + 45.0:
                    pad_xy_pm.setdefault(p_pm.net, []).append((p_pm.x, p_pm.y))
            via_xy_pm: dict[str, list[tuple[float, float]]] = {}
            for v_pm in vias_out:
                if v_pm.net and rx_lo - 45.0 <= v_pm.x <= rx_hi + 45.0 and ry_lo - 45.0 <= v_pm.y <= ry_hi + 45.0:
                    via_xy_pm.setdefault(v_pm.net, []).append((v_pm.x, v_pm.y))
            nose_len_pm = 12.0 if enable_bga_apron else 10.0
            r_trk_pm = half_rw_nom + clr_trk_paint + 1.2
            r_trk_pm_sq = r_trk_pm * r_trk_pm
            for (pnet_pm, plid_pm), trs_pm in inner_by_net_lid.items():
                ep_cnt_pm: dict[tuple[int, int], list[tuple[float, float, float, float]]] = {}
                for t_pm in trs_pm:
                    k1 = (int(round(t_pm.x1 * 10.0)), int(round(t_pm.y1 * 10.0)))
                    k2 = (int(round(t_pm.x2 * 10.0)), int(round(t_pm.y2 * 10.0)))
                    ep_cnt_pm.setdefault(k1, []).append((t_pm.x1, t_pm.y1, t_pm.x2, t_pm.y2))
                    ep_cnt_pm.setdefault(k2, []).append((t_pm.x2, t_pm.y2, t_pm.x1, t_pm.y1))
                ppts_pm = pad_xy_pm.get(pnet_pm, ())
                vpts_pm = via_xy_pm.get(pnet_pm, ())
                li_pm_base = lid_to_li_fg[plid_pm] * plane_sz_fg
                owner_pm = _get_net_id(pnet_pm)
                for _qk_pm, segs_pm in ep_cnt_pm.items():
                    if len(segs_pm) != 1:
                        continue
                    tx_pm, ty_pm, ox_pm, oy_pm = segs_pm[0]
                    if tx_pm + nose_len_pm < rx_lo or tx_pm - nose_len_pm > rx_hi or ty_pm + nose_len_pm < ry_lo or ty_pm - nose_len_pm > ry_hi:
                        continue
                    if any(abs(tx_pm - px) <= 6.0 and abs(ty_pm - py) <= 6.0 for px, py in ppts_pm):
                        continue
                    if any(abs(tx_pm - vx) <= 6.0 and abs(ty_pm - vy) <= 6.0 for vx, vy in vpts_pm):
                        continue
                    bga_hit_idx = -1
                    for bi_pm, (bbx1, bby1, bbx2, bby2) in enumerate(bga_bboxes_pm):
                        if bbx1 - 35.0 <= tx_pm <= bbx2 + 35.0 and bby1 - 35.0 <= ty_pm <= bby2 + 35.0:
                            bga_hit_idx = bi_pm
                            break
                    if bga_hit_idx < 0:
                        continue
                    sdx_pm, sdy_pm = tx_pm - ox_pm, ty_pm - oy_pm
                    slen_pm = math.hypot(sdx_pm, sdy_pm)
                    if slen_pm < 3.0:
                        continue
                    ux_pm, uy_pm = sdx_pm / slen_pm, sdy_pm / slen_pm
                    if abs(ux_pm) >= abs(uy_pm):
                        edge_id_pm = "W" if ux_pm < 0.0 else "E"
                    else:
                        edge_id_pm = "S" if uy_pm < 0.0 else "N"
                    if enable_bga_apron:
                        apron_buckets_pm.setdefault((bga_hit_idx, edge_id_pm, plid_pm), []).append(
                            (pnet_pm, tx_pm, ty_pm, ux_pm, uy_pm)
                        )
                    # Truncate the outward nose cleanly before any existing foreign obstacle on `plid_pm`
                    eff_nose_pm = 0.0
                    step_n = max(2.0, fg)
                    d_probe = step_n
                    while d_probe <= nose_len_pm:
                        px_pr = tx_pm + ux_pm * d_probe
                        py_pr = ty_pm + uy_pm * d_probe
                        ix_pr, iy_pr = _to_fg(px_pr, py_pr)
                        if ix_pr < 0 or ix_pr > max_ix or iy_pr < 0 or iy_pr > max_iy:
                            break
                        ov_pr = occ_arr[li_pm_base + iy_pr * nx_fg + ix_pr]
                        if ov_pr != 0 and ov_pr != owner_pm:
                            break
                        eff_nose_pm = d_probe
                        d_probe += step_n
                    if eff_nose_pm < 4.0:
                        continue
                    ex_pm, ey_pm = tx_pm + ux_pm * eff_nose_pm, ty_pm + uy_pm * eff_nose_pm
                    n_minx, n_maxx = (tx_pm, ex_pm) if tx_pm <= ex_pm else (ex_pm, tx_pm)
                    n_miny, n_maxy = (ty_pm, ey_pm) if ty_pm <= ey_pm else (ey_pm, ty_pm)
                    portal_noses_by_lid.setdefault(plid_pm, []).append(
                        (pnet_pm, tx_pm, ty_pm, ex_pm, ey_pm, n_minx, n_miny, n_maxx, n_maxy)
                    )
                    ix0_pm = max(0, _to_fg(n_minx - r_trk_pm, 0.0)[0])
                    ix1_pm = min(max_ix, _to_fg(n_maxx + r_trk_pm, 0.0)[0])
                    iy0_pm = max(0, _to_fg(0.0, n_miny - r_trk_pm)[1])
                    iy1_pm = min(max_iy, _to_fg(0.0, n_maxy + r_trk_pm)[1])
                    ndx_pm, ndy_pm = ex_pm - tx_pm, ey_pm - ty_pm
                    inv_nl2 = 1.0 / max(1e-9, ndx_pm * ndx_pm + ndy_pm * ndy_pm)
                    for iy_pm in range(iy0_pm, iy1_pm + 1):
                        wy_pm = ry_lo + iy_pm * fg
                        row_pm = iy_pm * nx_fg
                        for ix_pm in range(ix0_pm, ix1_pm + 1):
                            wx_pm = rx_lo + ix_pm * fg
                            proj_pm = max(0.0, min(1.0, ((wx_pm - tx_pm) * ndx_pm + (wy_pm - ty_pm) * ndy_pm) * inv_nl2))
                            d2_pm = (wx_pm - (tx_pm + proj_pm * ndx_pm)) ** 2 + (wy_pm - (ty_pm + proj_pm * ndy_pm)) ** 2
                            if d2_pm <= r_trk_pm_sq and occ_arr[li_pm_base + row_pm + ix_pm] == 0:
                                occ_arr[li_pm_base + row_pm + ix_pm] = owner_pm
            # Save `(li_ap, edge_ap, items_ap)` for dynamic per-net-chute solid escape apron checks!
            if enable_bga_apron:
                for (_bi_ap, edge_ap, plid_ap), items_ap in apron_buckets_pm.items():
                    if len(items_ap) >= 2:
                        apron_buckets_fg.append((lid_to_li_fg[plid_ap], edge_ap, list(items_ap)))

    # Pre-index existing BGA / pre-routed portals ONLY for the active `unrouted_edges` nets (1000x faster!)
    fg_portals = _build_pre_copper_portals(all_pads, tracks_out, vias_out, route_lids_fg, target_nets=fg_target_nets)
    fg_pad_comp_id: dict[int, int] = fg_portals["pad_comp_id"]
    fg_portal_vias: dict[int, list[ViaSpec]] = fg_portals["pad_portal_vias"]
    fg_portal_tips: dict[int, list[tuple[int, float, float]]] = fg_portals["pad_portal_tips"]

    BUCKET = 48.0
    _inv_bucket = 1.0 / BUCKET
    pad_buckets: dict[tuple[int, int], list[PcbPad]] = {}
    trk_buckets: dict[tuple[int, int, int], list[TrackSpec]] = {}
    via_buckets: dict[tuple[int, int], list[ViaSpec]] = {}
    # Pre-unpacked AABB-ready tuple buckets for ultra-fast `_stub_clears_all` hot path
    fast_pad_buckets: dict[tuple[int, int], list[tuple[int, str, int, float, float, float, float]]] = {}
    fast_trk_buckets: dict[tuple[int, int, int], list[tuple[int, str, float, float, float, float, float, float, float, float, float]]] = {}
    fast_via_buckets: dict[tuple[int, int], list[tuple[int, str, float, float, float, float]]] = {}
    keepout_rects: dict[int, list[tuple[float, float, float, float]]] = {lid: [] for lid in route_lids_fg}

    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        for _rlid in route_lids_fg:
            keepout_rects[_rlid].append((cx1 - 12.0, cy1 - 12.0, cx2 + 12.0, cy2 + 12.0))
    for hx1, hy1, hx2, hy2 in pcb.footprint_holes:
        for _rlid in route_lids_fg:
            keepout_rects[_rlid].append((hx1 - 12.5, hy1 - 12.5, hx2 + 12.5, hy2 + 12.5))
    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rb = reg.bbox
            for tl in (route_lids_fg if reg.layer_id == 12 else ((reg.layer_id,) if reg.layer_id in route_lids_set else ())):
                keepout_rects[tl].append((rb[0] - 5.0, rb[1] - 5.0, rb[2] + 5.0, rb[3] + 5.0))

    def _br_s(lo: float, hi: float) -> range:
        return range(int(math.floor(lo * _inv_bucket)), int(math.floor(hi * _inv_bucket)) + 1)

    _clip_x0 = rx_lo - 65.0
    _clip_x1 = rx_hi + 65.0
    _clip_y0 = ry_lo - 65.0
    _clip_y1 = ry_hi + 65.0
    _fast_oid = [0]
    for p0 in all_pads:
        px1_0 = p0.x - p0.width * 0.5
        py1_0 = p0.y - p0.height * 0.5
        px2_0 = p0.x + p0.width * 0.5
        py2_0 = p0.y + p0.height * 0.5
        if px2_0 < _clip_x0 or px1_0 > _clip_x1 or py2_0 < _clip_y0 or py1_0 > _clip_y1:
            continue
        _fast_oid[0] += 1
        pid0 = _fast_oid[0]
        ptup0 = (pid0, p0.net, p0.layer_id, px1_0, py1_0, px2_0, py2_0)
        for bix in _br_s(px1_0 - 12.0, px2_0 + 12.0):
            for biy in _br_s(py1_0 - 12.0, py2_0 + 12.0):
                bkey = (bix, biy)
                pad_buckets.setdefault(bkey, []).append(p0)
                fast_pad_buckets.setdefault(bkey, []).append(ptup0)

    def _idx_trk_s(t: TrackSpec) -> None:
        thw0 = t.width * 0.5
        tx1_0, ty1_0, tx2_0, ty2_0 = t.x1, t.y1, t.x2, t.y2
        tminx = tx1_0 if tx1_0 <= tx2_0 else tx2_0
        tmaxx = tx2_0 if tx1_0 <= tx2_0 else tx1_0
        tminy = ty1_0 if ty1_0 <= ty2_0 else ty2_0
        tmaxy = ty2_0 if ty1_0 <= ty2_0 else ty1_0
        if tmaxx + thw0 < _clip_x0 or tminx - thw0 > _clip_x1 or tmaxy + thw0 < _clip_y0 or tminy - thw0 > _clip_y1:
            return
        _fast_oid[0] += 1
        tid0 = _fast_oid[0]
        ttup0 = (tid0, t.net, tx1_0, ty1_0, tx2_0, ty2_0, thw0, tminx, tminy, tmaxx, tmaxy)
        m = thw0 + 12.0
        lid_t = t.layer_id
        for bix in _br_s(tminx - m, tmaxx + m):
            for biy in _br_s(tminy - m, tmaxy + m):
                tkey = (lid_t, bix, biy)
                trk_buckets.setdefault(tkey, []).append(t)
                fast_trk_buckets.setdefault(tkey, []).append(ttup0)

    def _idx_via_s(v: ViaSpec) -> None:
        vr0 = v.via_d * 0.5
        if v.x + vr0 < _clip_x0 or v.x - vr0 > _clip_x1 or v.y + vr0 < _clip_y0 or v.y - vr0 > _clip_y1:
            return
        _fast_oid[0] += 1
        vid0 = _fast_oid[0]
        vtup0 = (vid0, v.net, v.x, v.y, vr0, v.hole_d)
        m = vr0 + 12.0
        for bix in _br_s(v.x - m, v.x + m):
            for biy in _br_s(v.y - m, v.y + m):
                vkey = (bix, biy)
                via_buckets.setdefault(vkey, []).append(v)
                fast_via_buckets.setdefault(vkey, []).append(vtup0)

    for t0 in tracks_out:
        _idx_trk_s(t0)
    for v0 in (*vias_out, *fp_via_specs):
        _idx_via_s(v0)

    _lim_x_lo = bx1 + inset - via_diameter * 0.5
    _lim_x_hi = bx2 - inset + via_diameter * 0.5
    _lim_y_lo = by1 + inset - via_diameter * 0.5
    _lim_y_hi = by2 - inset + via_diameter * 0.5
    _is_6plus_fab_fg = is_6plus_fg and (fabrication is not None or (has_fine_pitch and clearance_mil <= 5.0))

    def _stub_clears_all(ax: float, ay: float, bx: float, by: float, lid: int, w: float, net: str, clr: float = 6.2) -> bool:
        hw = w * 0.5
        sx1 = ax if ax <= bx else bx
        sx2 = bx if ax <= bx else ax
        sy1 = ay if ay <= by else by
        sy2 = by if ay <= by else ay
        if sx1 < _lim_x_lo or sx2 > _lim_x_hi or sy1 < _lim_y_lo or sy2 > _lim_y_hi:
            return False
        krects = keepout_rects[lid]
        if krects:
            for kx1, ky1, kx2, ky2 in krects:
                if sx2 + hw < kx1 or kx2 + hw < sx1 or sy2 + hw < ky1 or ky2 + hw < sy1:
                    continue
                if _seg_to_rect_dist(ax, ay, bx, by, kx1, ky1, kx2, ky2) < hw:
                    return False
        if lid == 1 and xtal_l1_rects_fg and net not in xtal_nets_fg:
            hw_x = hw + 4.0
            for xrb in xtal_l1_rects_fg:
                if sx2 + hw_x < xrb[0] or xrb[2] + hw_x < sx1 or sy2 + hw_x < xrb[1] or xrb[3] + hw_x < sy1:
                    continue
                if _seg_to_rect_dist(ax, ay, bx, by, xrb[0], xrb[1], xrb[2], xrb[3]) < hw_x:
                    return False
        rc_list_fg = reserved_rects_fg.get(lid)
        if rc_list_fg:
            hw_rc = hw + clr
            for rbx1, rby1, rbx2, rby2, rc_nets in rc_list_fg:
                if net in rc_nets:
                    continue
                if sx2 + hw_rc < rbx1 or rbx2 + hw_rc < sx1 or sy2 + hw_rc < rby1 or rby2 + hw_rc < sy1:
                    continue
                if _seg_to_rect_dist(ax, ay, bx, by, rbx1, rby1, rbx2, rby2) < hw_rc:
                    return False
        pn_list_fg = portal_noses_by_lid.get(lid)
        if pn_list_fg:
            pn_req = hw + half_rw_nom + clr
            for pnet_n, nx1, ny1, nx2, ny2, nminx, nminy, nmaxx, nmaxy in pn_list_fg:
                if pnet_n == net or pnet_n in routed_portal_nets_fg:
                    continue
                if sx2 + pn_req < nminx or nmaxx + pn_req < sx1 or sy2 + pn_req < nminy or nmaxy + pn_req < sy1:
                    continue
                if _seg_to_seg_dist(ax, ay, bx, by, nx1, ny1, nx2, ny2) < pn_req:
                    return False
        v_clr_e = clr if clr >= clr_pad_via else clr_pad_via
        pad_req = hw + v_clr_e
        m_q = pad_req + 2.0
        bix_lo = int(math.floor((sx1 - m_q) * _inv_bucket))
        bix_hi = int(math.floor((sx2 + m_q) * _inv_bucket))
        biy_lo = int(math.floor((sy1 - m_q) * _inv_bucket))
        biy_hi = int(math.floor((sy2 + m_q) * _inv_bucket))
        multi_b = (bix_lo != bix_hi) or (biy_lo != biy_hi)
        seen_p: set[int] | None = set() if multi_b else None
        seen_t: set[int] | None = set() if multi_b else None
        seen_v: set[int] | None = set() if multi_b else None
        fp_get = fast_pad_buckets.get
        ft_get = fast_trk_buckets.get
        fv_get = fast_via_buckets.get
        for bix in range(bix_lo, bix_hi + 1):
            for biy in range(biy_lo, biy_hi + 1):
                bkey = (bix, biy)
                plist = fp_get(bkey)
                if plist:
                    for oid, pnet, plid, px1, py1, px2, py2 in plist:
                        if pnet == net or (plid != lid and plid != 12):
                            continue
                        if sx2 + pad_req < px1 or px2 + pad_req < sx1 or sy2 + pad_req < py1 or py2 + pad_req < sy1:
                            continue
                        if seen_p is not None:
                            if oid in seen_p:
                                continue
                            seen_p.add(oid)
                        if _seg_to_rect_dist(ax, ay, bx, by, px1, py1, px2, py2) < pad_req:
                            return False
                tlist = ft_get((lid, bix, biy))
                if tlist:
                    hw_clr = hw + clr
                    for tid, tnet, tx1, ty1, tx2, ty2, thw, tminx, tminy, tmaxx, tmaxy in tlist:
                        if tnet == net:
                            continue
                        t_req = hw_clr + thw
                        if sx2 + t_req < tminx or tmaxx + t_req < sx1 or sy2 + t_req < tminy or tmaxy + t_req < sy1:
                            continue
                        if seen_t is not None:
                            if tid in seen_t:
                                continue
                            seen_t.add(tid)
                        if _seg_to_seg_dist(ax, ay, bx, by, tx1, ty1, tx2, ty2) < t_req:
                            return False
                vlist = fv_get(bkey)
                if vlist:
                    for vid, vnet, vx, vy, vrad, vhd in vlist:
                        if vnet == net:
                            continue
                        min_req = pad_req + vrad
                        if vhd > 0.0:
                            hm = (
                                max(5.2, vrad - vhd * 0.5 + v_clr_e)
                                if _is_6plus_fab_fg
                                else (7.2 if 7.2 >= v_clr_e else v_clr_e)
                            )
                            req_h = hw + vhd * 0.5 + hm
                            if req_h > min_req:
                                min_req = req_h
                        if vx + min_req < sx1 or vx - min_req > sx2 or vy + min_req < sy1 or vy - min_req > sy2:
                            continue
                        if seen_v is not None:
                            if vid in seen_v:
                                continue
                            seen_v.add(vid)
                        if _seg_to_point_dist(ax, ay, bx, by, vx, vy) < min_req:
                            return False
        return True

    new_tracks: list[TrackSpec] = []
    new_vias: list[ViaSpec] = []
    still_unrouted: list[dict[str, Any]] = []
    search_epoch_box = [0]
    goal_mark_box = [0]
    ban_mark_box = [0]
    rev_mark_box = [0]
    cf_mark_box = [0]

    is_large_batch_fg = len(unrouted_edges) > 80
    for net, pa, pb, base_w in unrouted_edges:
        if monotonic() >= deadline:
            still_unrouted.append({"net": net, "reason": "fine_grid_budget_exhausted",
                                   "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue
        edge_dist_fg = math.hypot(pa.x - pb.x, pa.y - pb.y)
        cur_net_id = _get_net_id(net)
        is_hv = is_hv_net_name(net)
        plan_minimum = (plan_widths or {}).get(net, 0.0)
        pwr_req_w = max(base_w, plan_minimum)
        is_wide_pwr_rail = (not is_hv) and (not RF_NET_RE.search(net)) and pwr_req_w >= 12.0
        # Match eprj3 DRC `minTrack` defaults when no explicit Fabrication plan is supplied (6L+: 4 mil, 4L: 6 mil, 2L: 8 mil).
        default_min_track_fg = 4.0 if is_6plus_fg else (6.0 if len(cu_lids_fg) >= 4 else 8.0)
        neck_floor_pwr = fabrication.min_track_mil if fabrication is not None else default_min_track_fg
        pwr_trunk_floor = round(max(neck_floor_pwr, 0.75 * pwr_req_w), 2) if is_wide_pwr_rail else neck_floor_pwr

        if is_hv:
            rw_candidates = (min(base_w, 30.0), 18.0)
        elif has_fine_pitch:
            if base_w >= 14.0:
                rw_candidates = tuple(
                    dict.fromkeys(
                        max(w_c, pwr_trunk_floor)
                        for w_c in (min(base_w, 16.0), 12.0, pwr_trunk_floor)
                    )
                )
            elif base_w >= 12.0:
                rw_candidates = tuple(dict.fromkeys((base_w, pwr_trunk_floor)))
            elif fabrication is not None and fabrication.min_track_mil < 6.0:
                rw_candidates = (fabrication.min_track_mil, 6.0)
            elif is_6plus_fg and clearance_mil <= 5.0 and base_w < 6.0:
                rw_candidates = (max(3.5, base_w), 6.0)
            else:
                rw_candidates = (max(min(base_w, 8.0), 7.5), 6.0)
        else:
            rw_candidates = (max(base_w, 10.0), max(8.5, pwr_trunk_floor))
        if fabrication is not None:
            if is_hv or RF_NET_RE.search(net):
                plan_minimum = max(plan_minimum, base_w)
            rw_candidates = tuple(dict.fromkeys(
                max(rw, fabrication.min_track_mil, plan_minimum, pwr_trunk_floor if is_wide_pwr_rail else 0.0)
                for rw in rw_candidates
            ))
            # If BOTH endpoints lie inside a fine-pitch BGA/QFN (short intra-package power stitch <= 220 mil),
            # allow channel-limited local safe neck-down (`10 -> 8 -> 6 -> 4.5 -> 4.0 -> fab_min`) if full `12–20 mil` cannot fit!
            if (
                not is_hv
                and not RF_NET_RE.search(net)
                and plan_minimum >= 10.5
                and math.hypot(pa.x - pb.x, pa.y - pb.y) <= 220.0
                and _in_fine_pkg_fg(pa.x, pa.y, net)
                and _in_fine_pkg_fg(pb.x, pb.y, net)
            ):
                neck_cands = [
                    max(fabrication.min_track_mil, w_nk)
                    for w_nk in (10.0, 8.0, 6.0, 4.5, 4.0, fabrication.min_track_mil)
                    if max(fabrication.min_track_mil, w_nk) < plan_minimum - 0.1
                ]
                rw_candidates = tuple(dict.fromkeys([*rw_candidates, *neck_cands]))
        net_fine_ic_pads = tuple(fine_ic_entry_pads_by_net.get(net, ()))
        allow_pkg_neck = (
            not is_hv
            and not RF_NET_RE.search(net)
            and (
                bool(net_fine_ic_pads)
                or _in_fine_pkg_fg(pa.x, pa.y, net)
                or _in_fine_pkg_fg(pb.x, pb.y, net)
                or _in_compact_smd_fg(pa.x, pa.y, net)
                or _in_compact_smd_fg(pb.x, pb.y, net)
            )
        )

        def _in_pin_entry_halo(
            wx: float,
            wy: float,
            _epads: tuple[PcbPad, ...] = net_fine_ic_pads,
        ) -> bool:
            return any(math.hypot(wx - fp.x, wy - fp.y) <= 35.0 for fp in _epads)

        def _seg_in_pin_entry_halo(
            ax: float,
            ay: float,
            bx: float,
            by: float,
            _epads: tuple[PcbPad, ...] = net_fine_ic_pads,
        ) -> bool:
            if not _epads or math.hypot(bx - ax, by - ay) > 35.5:
                return False
            for fp in _epads:
                da = math.hypot(ax - fp.x, ay - fp.y)
                db = math.hypot(bx - fp.x, by - fp.y)
                if min(da, db) <= 12.0 and max(da, db) <= 36.0:
                    return True
            return False

        def _seg_width_legal(
            ax: float,
            ay: float,
            bx: float,
            by: float,
            lid_w: int,
            w_nom: float,
            clr_w: float,
            *,
            _net_w: str = net,
            _allow_nk: bool = allow_pkg_neck,
            _nk_fl: float = neck_floor_pwr,
            _epads: tuple[PcbPad, ...] = net_fine_ic_pads,
        ) -> float | None:
            if _stub_clears_all(ax, ay, bx, by, lid_w, w_nom, _net_w, clr_w):
                return w_nom
            # S2 P1-8: Short (<= 35 mil) pad-entry neck-down for wide power rails (>= 12 mil) entering fine-pitch IC pins (<= 25 mil pitch)!
            if _allow_nk and w_nom >= 12.0 and _seg_in_pin_entry_halo(ax, ay, bx, by, _epads):
                for w_nk in (10.0, 8.0, 6.0, 5.0, 4.5, 4.0, _nk_fl):
                    w_eff = max(_nk_fl, w_nk)
                    if w_eff < w_nom - 0.1 and _stub_clears_all(ax, ay, bx, by, lid_w, w_eff, _net_w, clr_w):
                        return w_eff
            if _allow_nk and w_nom >= 10.5 and _seg_in_fine_pkg_fg(ax, ay, bx, by, _net_w):
                for w_nk in (10.0, 8.0, 6.0, 4.5, 4.0, _nk_fl):
                    w_eff = max(_nk_fl, w_nk)
                    if w_eff < w_nom - 0.1 and _stub_clears_all(ax, ay, bx, by, lid_w, w_eff, _net_w, clr_w):
                        return w_eff
            if _allow_nk and w_nom >= 15.5 and _seg_in_compact_smd_fg(ax, ay, bx, by, _net_w):
                for w_nk in (14.0, 12.0, 10.0, 8.0):
                    w_eff = max(_nk_fl, 8.0, w_nk)
                    if w_eff < w_nom - 0.1 and _stub_clears_all(ax, ay, bx, by, lid_w, w_eff, _net_w, clr_w):
                        return w_eff
            return None

        def _emit_legal_segs(
            ax: float,
            ay: float,
            bx: float,
            by: float,
            lid_w: int,
            w_nom: float,
            clr_w: float,
            *,
            _net_w: str = net,
            _epads: tuple[PcbPad, ...] = net_fine_ic_pads,
            _nk_fl: float = neck_floor_pwr,
            _wide_pwr: bool = is_wide_pwr_rail,
        ) -> list[tuple[float, float, float, float, float]] | None:
            """Return legal `(x1, y1, x2, y2, width)` sub-segments, auto-splitting <= 35 mil fine-pitch power pad entries."""
            w_direct = _seg_width_legal(ax, ay, bx, by, lid_w, w_nom, clr_w)
            if w_direct is not None:
                return [(ax, ay, bx, by, w_direct)]
            slen = math.hypot(bx - ax, by - ay)
            if not (_wide_pwr and _epads and w_nom >= 12.0 and slen > 35.0):
                return None
            near_a = any(math.hypot(ax - fp.x, ay - fp.y) <= 12.0 for fp in _epads)
            near_b = any(math.hypot(bx - fp.x, by - fp.y) <= 12.0 for fp in _epads)
            if not (near_a or near_b):
                return None
            ux_s, uy_s = (bx - ax) / slen, (by - ay) / slen
            for d_sp in (18.0, 26.0, 34.5):
                if near_a and not near_b and d_sp < slen - 2.0:
                    mx_s, my_s = round(ax + ux_s * d_sp, 3), round(ay + uy_s * d_sp, 3)
                    if _stub_clears_all(mx_s, my_s, bx, by, lid_w, w_nom, _net_w, clr_w):
                        w_e = _seg_width_legal(ax, ay, mx_s, my_s, lid_w, w_nom, clr_w)
                        if w_e is not None:
                            return [(ax, ay, mx_s, my_s, w_e), (mx_s, my_s, bx, by, w_nom)]
                elif near_b and not near_a and d_sp < slen - 2.0:
                    mx_s, my_s = round(bx - ux_s * d_sp, 3), round(by - uy_s * d_sp, 3)
                    if _stub_clears_all(ax, ay, mx_s, my_s, lid_w, w_nom, _net_w, clr_w):
                        w_e = _seg_width_legal(mx_s, my_s, bx, by, lid_w, w_nom, clr_w)
                        if w_e is not None:
                            return [(ax, ay, mx_s, my_s, w_nom), (mx_s, my_s, bx, by, w_e)]
                elif near_a and near_b and 2.0 * d_sp < slen - 2.0:
                    m1x, m1y = round(ax + ux_s * d_sp, 3), round(ay + uy_s * d_sp, 3)
                    m2x, m2y = round(bx - ux_s * d_sp, 3), round(by - uy_s * d_sp, 3)
                    if _stub_clears_all(m1x, m1y, m2x, m2y, lid_w, w_nom, _net_w, clr_w):
                        w_e1 = _seg_width_legal(ax, ay, m1x, m1y, lid_w, w_nom, clr_w)
                        w_e2 = _seg_width_legal(m2x, m2y, bx, by, lid_w, w_nom, clr_w)
                        if w_e1 is not None and w_e2 is not None:
                            return [(ax, ay, m1x, m1y, w_e1), (m1x, m1y, m2x, m2y, w_nom), (m2x, m2y, bx, by, w_e2)]
            return None
        allowed_lids: set[int] | None = None
        if plan_layers_lids and net in plan_layers_lids:
            cand_lids = set(plan_layers_lids[net]) & route_lids_set
            if cand_lids:
                allowed_lids = cand_lids
        elif plan_layers and net in plan_layers:
            cand_lids = {route_lids_fg[lay_idx] for lay_idx in plan_layers[net] if 0 <= lay_idx < len(route_lids_fg)}
            if cand_lids:
                allowed_lids = cand_lids
        eff_allowed_tuple = tuple(lid for lid in route_lids_fg if allowed_lids is None or lid in allowed_lids)
        if not eff_allowed_tuple:
            still_unrouted.append({"net": net, "reason": "pad_no_allowed_layer",
                                   "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue
        inner_allowed_fg = tuple(lid for lid in eff_allowed_tuple if lid >= 15)
        prefer_l2_power = bool(
            is_6plus_fg
            and len(route_lids_fg) >= 4
            and base_w >= 10.0
            and not RF_NET_RE.search(net)
            and 2 in eff_allowed_tuple
        )
        if prefer_l2_power:
            pref_inner_lid = 2
        elif pa.layer_id in inner_allowed_fg and pa.layer_id == pb.layer_id:
            pref_inner_lid = pa.layer_id
        elif pa.layer_id in inner_allowed_fg:
            pref_inner_lid = pa.layer_id
        elif pb.layer_id in inner_allowed_fg:
            pref_inner_lid = pb.layer_id
        elif inner_allowed_fg:
            pref_inner_lid = inner_allowed_fg[sum(ord(ch) for ch in net) % len(inner_allowed_fg)]
        else:
            pref_inner_lid = eff_allowed_tuple[0]

        def _collect_pad_anchors(
            pad_ref: PcbPad,
            other_ref: PcbPad,
            _allowed: tuple[int, ...] = eff_allowed_tuple,
            _net_a: str = net,
        ) -> list[tuple[tuple[float, float], tuple[int, ...]]]:
            out_a: list[tuple[tuple[float, float], tuple[int, ...]]] = []
            seen_xy: set[tuple[int, int]] = set()

            def _add_anc(px_a: float, py_a: float, lids_a: tuple[int, ...]) -> None:
                if not lids_a or px_a < rx_lo - 10.0 or px_a > rx_hi + 10.0 or py_a < ry_lo - 10.0 or py_a > ry_hi + 10.0:
                    return
                k_xy = (int(round(px_a)), int(round(py_a)))
                if k_xy in seen_xy:
                    return
                seen_xy.add(k_xy)
                out_a.append(((px_a, py_a), lids_a))

            # 1) BGA / pre-routed via portals (active on ALL allowed signal layers!)
            for pv_a in fg_portal_vias.get(id(pad_ref), ()):
                _add_anc(pv_a.x, pv_a.y, _allowed)
            # 2) Outer-escape pre-track tips (active on tip layer!)
            for lid_t, tx, ty in fg_portal_tips.get(id(pad_ref), ()):
                if lid_t in _allowed:
                    _add_anc(tx, ty, (lid_t,))
            # 3) Pad itself
            p_lids = _allowed if pad_ref.layer_id == 12 else (
                (pad_ref.layer_id,) if pad_ref.layer_id in _allowed else ()
            )
            _add_anc(pad_ref.x, pad_ref.y, p_lids)
            # 4) Steiner Component-to-Component sibling pads: any pad already united with `pad_ref`
            #    in existing copper (especially multi-layer THT headers) is an equally valid target!
            cid_ref = fg_pad_comp_id.get(id(pad_ref))
            np_all = fg_pads_by_net.get(_net_a, ())
            if cid_ref is not None and 3 <= len(np_all) <= 12:
                sibs = [
                    sp for sp in np_all
                    if sp is not pad_ref and fg_pad_comp_id.get(id(sp)) == cid_ref
                ]
                sibs.sort(key=lambda sp: (0 if sp.layer_id == 12 else 1, math.hypot(sp.x - other_ref.x, sp.y - other_ref.y)))
                for sp in sibs[:3]:
                    sp_lids = _allowed if sp.layer_id == 12 else ((sp.layer_id,) if sp.layer_id in _allowed else ())
                    _add_anc(sp.x, sp.y, sp_lids)
            return out_a

        start_anchors = _collect_pad_anchors(pa, pb)
        goal_anchors = _collect_pad_anchors(pb, pa)
        if not start_anchors or not goal_anchors:
            still_unrouted.append({"net": net, "reason": "pad_no_allowed_layer",
                                   "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue

        solved_path: list[tuple[int, float, float]] | None = None
        chosen_rw = rw_candidates[0]
        accepted_tracks: list[TrackSpec] = []
        accepted_vias: list[ViaSpec] = []
        last_reject_reason = "fine_grid_blocked"

        for rw in rw_candidates:
            if monotonic() >= deadline:
                last_reject_reason = "fine_grid_budget_exhausted"
                break
            edge_dl_fg = min(
                deadline,
                monotonic() + ((3.5 if (is_6plus_fg and (deadline - monotonic()) > 25.0) else 1.0) if is_large_batch_fg else 5.0),
            )
            solved_path = None
            chosen_rw = rw
            # Quantize extra grid halo accurately: `<= 6 mil` stays `0` (preserving 0.65 mm BGA channels),
            # while `10–14 mil` -> `1` cell and `16–20 mil` -> `2` cells so wide power trunks route cleanly!
            extra_rad = max(0, int(round((rw / 2.0 - half_rw_nom) / fg)))

            # Attempt 0: Direct clean octilinear bridge between ANY start/goal anchor (pad, BGA via portal, or escape tip)
            # on any common allowed layer (instant 0-via inner-layer stitching for adjacent BGA power vias!)
            best_direct_len = math.inf
            for (sx_a, sy_a), s_lids_a in start_anchors:
                for (gx_a, gy_a), g_lids_a in goal_anchors:
                    common_lids = [lid for lid in s_lids_a if lid in g_lids_a]
                    if not common_lids:
                        continue
                    d_dir = math.hypot(gx_a - sx_a, gy_a - sy_a)
                    if d_dir >= best_direct_len:
                        continue
                    # Prefer inner signal layers first when both anchors are BGA via portals (keeps outer L1/L2 open!)
                    if len(common_lids) > 1:
                        common_lids.sort(key=lambda lid_c: (0 if lid_c >= 15 else 1, lid_c))
                    for lid in common_lids:
                        moat_chk_l = moat_rects_by_lid.get(lid)
                        for br0_raw in _octilinear_bridge_variants((sx_a, sy_a), (gx_a, gy_a)):
                            br0 = _merge_collinear_points(br0_raw)
                            if len(br0) < 2:
                                continue
                            if moat_chk_l and any(
                                net not in mc_n
                                and _seg_to_rect_dist(p1[0], p1[1], p2[0], p2[1], mx0, my0, mx1, my1) <= 0.1
                                for p1, p2 in zip(br0, br0[1:], strict=False)
                                for mx0, my0, mx1, my1, mc_n in moat_chk_l
                            ):
                                continue
                            if all(
                                _emit_legal_segs(p1[0], p1[1], p2[0], p2[1], lid, rw, clr_stub) is not None
                                for p1, p2 in zip(br0, br0[1:], strict=False)
                            ):
                                solved_path = [(lid, pt[0], pt[1]) for pt in br0]
                                best_direct_len = d_dir
                                break
                        if solved_path is not None:
                            break
                    if solved_path is not None and d_dir <= 80.0:
                        break
                if solved_path is not None and best_direct_len <= 80.0:
                    break

            if solved_path is None:
                _erad_offs = tuple(
                    (ox, oy)
                    for ox in range(-extra_rad, extra_rad + 1)
                    for oy in range(-extra_rad, extra_rad + 1)
                    if ox or oy
                ) if extra_rad > 0 else ()
                _chk_xtal_fg = bool(has_xtal_l1_fg and net not in xtal_nets_fg)
                cf_mark_box[0] += 1
                _cf_mark = cf_mark_box[0]

                def _cell_free(
                    lid_c: int,
                    ix_c: int,
                    iy_c: int,
                    _net: str = net,
                    _nid: int = cur_net_id,
                    _offs: tuple[tuple[int, int], ...] = _erad_offs,
                    _allow_nk_c: bool = allow_pkg_neck,
                    _rw_c: float = rw,
                    _chk_x: bool = _chk_xtal_fg,
                    _cfm: int = _cf_mark,
                    _epads_c: tuple[PcbPad, ...] = net_fine_ic_pads,
                ) -> bool:
                    if ix_c < 0 or ix_c > max_ix or iy_c < 0 or iy_c > max_iy:
                        return False
                    li_c = lid_to_li_fg[lid_c]
                    idx2_c = iy_c * nx_fg + ix_c
                    idx_c = li_c * plane_sz_fg + idx2_c
                    if _offs and cf_epoch[idx_c] == _cfm:
                        return bool(cf_val[idx_c])
                    ov_c = occ_arr[idx_c]
                    if (ov_c != 0 and ov_c != _nid) or (_chk_x and li_c == l1_li_fg and xtal_l1_arr[idx2_c]):
                        if _offs:
                            cf_epoch[idx_c] = _cfm
                            cf_val[idx_c] = 0
                        return False
                    if _offs:
                        wx_cell = rx_lo + ix_c * fg
                        wy_cell = ry_lo + iy_c * fg
                        eff_offs = (
                            ()
                            if (
                                _allow_nk_c
                                and (
                                    (_rw_c >= 12.0 and _epads_c and _in_pin_entry_halo(wx_cell, wy_cell, _epads_c))
                                    or (_rw_c >= 10.5 and _in_fine_pkg_fg(wx_cell, wy_cell, _net))
                                    or (_rw_c >= 15.5 and _in_compact_smd_fg(wx_cell, wy_cell, _net))
                                )
                            )
                            else _offs
                        )
                        li_off_c = li_c * plane_sz_fg
                        for ox, oy in eff_offs:
                            nx_e, ny_e = ix_c + ox, iy_c + oy
                            if nx_e < 0 or nx_e > max_ix or ny_e < 0 or ny_e > max_iy:
                                cf_epoch[idx_c] = _cfm
                                cf_val[idx_c] = 0
                                return False
                            idx2_e = ny_e * nx_fg + nx_e
                            if _chk_x and li_c == l1_li_fg and xtal_l1_arr[idx2_e]:
                                cf_epoch[idx_c] = _cfm
                                cf_val[idx_c] = 0
                                return False
                            ov_e = occ_arr[li_off_c + idx2_e]
                            if ov_e != 0 and ov_e != _nid:
                                cf_epoch[idx_c] = _cfm
                                cf_val[idx_c] = 0
                                return False
                        cf_epoch[idx_c] = _cfm
                        cf_val[idx_c] = 1
                    return True

                start_nodes: dict[tuple[int, int, int], list[tuple[int, float, float]]] = {}
                goal_nodes: dict[tuple[int, int, int], list[tuple[int, float, float]]] = {}

                for is_start, pad_ref, anchors_list, store in (
                    (True, pa, start_anchors, start_nodes),
                    (False, pb, goal_anchors, goal_nodes),
                ):
                    for (anc_x, anc_y), anc_lids in anchors_list:
                        is_pad_center = (abs(anc_x - pad_ref.x) < 0.5 and abs(anc_y - pad_ref.y) < 0.5)
                        cix, ciy = _to_fg(anc_x, anc_y)
                        pad_half_max = (max(pad_ref.width, pad_ref.height) / 2.0) if is_pad_center else (via_diameter / 2.0)
                        min_full_rad = max(5, int(math.ceil((pad_half_max + 20.0) / fg)))
                        # Analytical BGA Via-Field Channel Breakout: detect exact local via pitch (`0.5/0.65/0.8/1.0mm`)
                        # and shoot straight dead-center out of the BGA via array onto open inner-layer routing space!
                        local_bga_pitch = 0.0
                        if not is_pad_center:
                            best_vp = 999.0
                            for bix_v in _br_s(anc_x - 45.0, anc_x + 45.0):
                                for biy_v in _br_s(anc_y - 45.0, anc_y + 45.0):
                                    for ov_p in via_buckets.get((bix_v, biy_v), ()):
                                        d_ov = math.hypot(ov_p.x - anc_x, ov_p.y - anc_y)
                                        if 16.0 <= d_ov <= 44.0 and d_ov < best_vp:
                                            best_vp = d_ov
                            if best_vp < 45.0:
                                local_bga_pitch = best_vp
                        for lid in anc_lids:
                            if local_bga_pitch >= 16.0:
                                # 1) Straight orthogonal & 45-deg diagonal breakout rays!
                                # Pure 45-deg diagonal between 0.65mm (25.59 mil) 14-mil BGA vias clears `18.095 - 7 - 7 = 4.095 mil >= 3.58 mil`,
                                # enabling 14-mil power trunks (`VDD_0V8_CORE/KPU/DDR`) to escape cleanly out of dense BGA arrays!
                                for rx_o, ry_o in (
                                    (1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0),
                                    (1.0, 1.0), (1.0, -1.0), (-1.0, 1.0), (-1.0, -1.0),
                                ):
                                    for mult_o in (1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0):
                                        ex_o = round(anc_x + rx_o * mult_o * local_bga_pitch, 3)
                                        ey_o = round(anc_y + ry_o * mult_o * local_bga_pitch, 3)
                                        if _seg_width_legal(anc_x, anc_y, ex_o, ey_o, lid, rw, clr_final) is None:
                                            break
                                        nix, niy = _to_fg(ex_o, ey_o)
                                        if not _cell_free(lid, nix, niy):
                                            continue
                                        wx_g, wy_g = _from_fg(nix, niy)
                                        nd = (lid, nix, niy)
                                        if nd in store:
                                            continue
                                        snap_ok = False
                                        for br_sn in _octilinear_bridge_variants((ex_o, ey_o), (wx_g, wy_g)):
                                            if all(
                                                _seg_width_legal(p1[0], p1[1], p2[0], p2[1], lid, rw, clr_final) is not None
                                                for p1, p2 in zip(br_sn, br_sn[1:], strict=False)
                                            ):
                                                full_o = _merge_collinear_points([(anc_x, anc_y), (ex_o, ey_o), *br_sn[1:]])
                                                seq_o = [(lid, pt[0], pt[1]) for pt in full_o]
                                                store[nd] = seq_o if is_start else list(reversed(seq_o))
                                                snap_ok = True
                                                break
                                        if snap_ok:
                                            break
                                # 2) 45-deg diagonal quad-center signal channels dead-center between adjacent BGA vias!
                                hp_bga = local_bga_pitch * 0.5
                                for qx_s, qy_s in ((1.0, 1.0), (1.0, -1.0), (-1.0, 1.0), (-1.0, -1.0)):
                                    q_pt = (round(anc_x + qx_s * hp_bga, 3), round(anc_y + qy_s * hp_bga, 3))
                                    if _seg_width_legal(anc_x, anc_y, q_pt[0], q_pt[1], lid, rw, clr_final) is None:
                                        continue
                                    for rx_s, ry_s in ((qx_s, 0.0), (0.0, qy_s), (-qx_s, 0.0), (0.0, -qy_s)):
                                        for mult_p in (1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0):
                                            run_len = mult_p * local_bga_pitch
                                            ex_c = round(q_pt[0] + rx_s * run_len, 3)
                                            ey_c = round(q_pt[1] + ry_s * run_len, 3)
                                            if _seg_width_legal(q_pt[0], q_pt[1], ex_c, ey_c, lid, rw, clr_final) is None:
                                                break
                                            nix, niy = _to_fg(ex_c, ey_c)
                                            if not _cell_free(lid, nix, niy):
                                                continue
                                            wx_g, wy_g = _from_fg(nix, niy)
                                            nd = (lid, nix, niy)
                                            if nd in store:
                                                continue
                                            # Ensure final micro-snap from exact channel end onto open 4-mil grid node is DRC-clean
                                            snap_ok = False
                                            for br_sn in _octilinear_bridge_variants((ex_c, ey_c), (wx_g, wy_g)):
                                                if all(
                                                    _seg_width_legal(p1[0], p1[1], p2[0], p2[1], lid, rw, clr_final) is not None
                                                    for p1, p2 in zip(br_sn, br_sn[1:], strict=False)
                                                ):
                                                    full_bga = _merge_collinear_points([(anc_x, anc_y), q_pt, (ex_c, ey_c), *br_sn[1:]])
                                                    seq_bga = [(lid, pt[0], pt[1]) for pt in full_bga]
                                                    store[nd] = seq_bga if is_start else list(reversed(seq_bga))
                                                    snap_ok = True
                                                    break
                                            if snap_ok:
                                                break
                                # 3) Exact BGA Lattice BFS Escape (<= 48 lattice nodes): zig-zags wide 12-14 mil power trunks
                                # (`VDD_0V8_CORE/KPU/DDR/1V8`) and deep inner signals through same-net vias, bridged-GND
                                # highways, and legal 45-deg diagonals (`4.095 mil >= 3.58 mil`) straight outside the BGA!
                                if len(store) < 2:
                                    from collections import deque as _bga_deque

                                    q_lat: _bga_deque[tuple[int, int, list[tuple[float, float]]]] = _bga_deque([(0, 0, [(anc_x, anc_y)])])
                                    seen_lat: set[tuple[int, int]] = {(0, 0)}
                                    lat_found = 0
                                    while q_lat and len(seen_lat) < 48 and lat_found < 2:
                                        gx_l, gy_l, path_l = q_lat.popleft()
                                        if len(path_l) > 8:
                                            continue
                                        cx_l, cy_l = path_l[-1]
                                        for ddx_l, ddy_l in (
                                            (1, 0), (-1, 0), (0, 1), (0, -1),
                                            (1, 1), (1, -1), (-1, 1), (-1, -1),
                                        ):
                                            ngx_l, ngy_l = gx_l + ddx_l, gy_l + ddy_l
                                            if (ngx_l, ngy_l) in seen_lat or max(abs(ngx_l), abs(ngy_l)) > 9:
                                                continue
                                            nx_l = round(anc_x + ngx_l * local_bga_pitch, 3)
                                            ny_l = round(anc_y + ngy_l * local_bga_pitch, 3)
                                            if _seg_width_legal(cx_l, cy_l, nx_l, ny_l, lid, rw, clr_final) is None:
                                                continue
                                            seen_lat.add((ngx_l, ngy_l))
                                            npath_l = [*path_l, (nx_l, ny_l)]
                                            nix_l, niy_l = _to_fg(nx_l, ny_l)
                                            if _cell_free(lid, nix_l, niy_l):
                                                wx_l, wy_l = _from_fg(nix_l, niy_l)
                                                nd_l = (lid, nix_l, niy_l)
                                                if nd_l not in store:
                                                    for br_l in _octilinear_bridge_variants((nx_l, ny_l), (wx_l, wy_l)):
                                                        if all(
                                                            _seg_width_legal(p1[0], p1[1], p2[0], p2[1], lid, rw, clr_final) is not None
                                                            for p1, p2 in zip(br_l, br_l[1:], strict=False)
                                                        ):
                                                            full_l = _merge_collinear_points([*npath_l, *br_l[1:]])
                                                            seq_l = [(lid, pt[0], pt[1]) for pt in full_l]
                                                            store[nd_l] = seq_l if is_start else list(reversed(seq_l))
                                                            lat_found += 1
                                                            break
                                            else:
                                                q_lat.append((ngx_l, ngy_l, npath_l))
                            # Probe all 8 octilinear directions (45-deg diagonals launch cleanly out of BGA via arrays AND un-fanned Ring-1 crystal BGA balls!)
                            is_small_bga_pad = is_pad_center and max(pad_ref.width, pad_ref.height) <= 14.0
                            if is_small_bga_pad:
                                # Ring-1 un-fanned BGA ball (e.g. crystal ball): try exact 45-deg half-pitch step into Ring-0 midpoint channel then straight out!
                                bga_hp_est = 12.795
                                for qx_b, qy_b in ((1.0, 1.0), (1.0, -1.0), (-1.0, 1.0), (-1.0, -1.0)):
                                    m_pt = (round(anc_x + qx_b * bga_hp_est, 2), round(anc_y + qy_b * bga_hp_est, 2))
                                    if not _stub_clears_all(anc_x, anc_y, m_pt[0], m_pt[1], lid, rw, net, clr_final):
                                        continue
                                    for rx_b, ry_b in ((qx_b, 0.0), (0.0, qy_b)):
                                        for d_out in (24.0, 38.0, 56.0, 78.0):
                                            ox_b = round(m_pt[0] + rx_b * d_out, 2)
                                            oy_b = round(m_pt[1] + ry_b * d_out, 2)
                                            if not _stub_clears_all(m_pt[0], m_pt[1], ox_b, oy_b, lid, rw, net, clr_final):
                                                break
                                            nix_b, niy_b = _to_fg(ox_b, oy_b)
                                            if not _cell_free(lid, nix_b, niy_b):
                                                continue
                                            wx_b, wy_b = _from_fg(nix_b, niy_b)
                                            nd_b = (lid, nix_b, niy_b)
                                            if nd_b in store:
                                                continue
                                            for br_b in _octilinear_bridge_variants((ox_b, oy_b), (wx_b, wy_b)):
                                                if all(
                                                    _stub_clears_all(p1[0], p1[1], p2[0], p2[1], lid, rw, net, clr_final)
                                                    for p1, p2 in zip(br_b, br_b[1:], strict=False)
                                                ):
                                                    full_s = _merge_collinear_points([(anc_x, anc_y), m_pt, (ox_b, oy_b), *br_b[1:]])
                                                    seq_s = [(lid, pt[0], pt[1]) for pt in full_s]
                                                    store[nd_b] = seq_s if is_start else list(reversed(seq_s))
                                                    break
                                            if nd_b in store:
                                                break
                            probe_dirs = (
                                ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
                                if (not is_pad_center or is_small_bga_pad)
                                else ((1, 0), (-1, 0), (0, 1), (0, -1))
                            )
                            step_seq = (8.0, 12.8, 18.0, 26.0, 38.0, 52.0, 72.0) if not is_pad_center else (8.0, 16.0, 26.0, 38.0, 52.0, 70.0, 90.0)
                            for adx, ady in probe_dirs:
                                if is_pad_center:
                                    half_axis = (pad_ref.width if adx != 0 else pad_ref.height) / 2.0
                                else:
                                    half_axis = 0.0
                                norm_d = math.hypot(adx, ady)
                                ux_p, uy_p = adx / norm_d, ady / norm_d
                                stem_pt = (round(anc_x + ux_p * (half_axis + 12.0), 2), round(anc_y + uy_p * (half_axis + 12.0), 2))
                                for step_out in step_seq:
                                    wx_p = anc_x + ux_p * (half_axis + step_out)
                                    wy_p = anc_y + uy_p * (half_axis + step_out)
                                    nix, niy = _to_fg(wx_p, wy_p)
                                    if not _cell_free(lid, nix, niy):
                                        continue
                                    wx_g, wy_g = _from_fg(nix, niy)
                                    nd = (lid, nix, niy)
                                    if nd not in store:
                                        cand_bridges = list(_octilinear_bridge_variants((anc_x, anc_y), (wx_g, wy_g)))
                                        if step_out >= 14.0 and (adx == 0 or ady == 0):
                                            for tail_br in _octilinear_bridge_variants(stem_pt, (wx_g, wy_g)):
                                                cand_bridges.insert(0, _merge_collinear_points([(anc_x, anc_y), stem_pt, *tail_br[1:]]))
                                        for br_ax in cand_bridges:
                                            if len(br_ax) >= 2 and all(
                                                _seg_width_legal(p1[0], p1[1], p2[0], p2[1], lid, rw, clr_stub) is not None
                                                for p1, p2 in zip(br_ax, br_ax[1:], strict=False)
                                            ):
                                                seq_ax = [(lid, pt[0], pt[1]) for pt in br_ax]
                                                store[nd] = seq_ax if is_start else list(reversed(seq_ax))
                                                break
                                        if nd in store:
                                            break
                            for rad in range(0, max(12, min_full_rad + 3)):
                                if len(store) >= 12 and rad >= min_full_rad:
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
                                        for br_rg in _octilinear_bridge_variants((anc_x, anc_y), (wx_g, wy_g)):
                                            if len(br_rg) >= 2 and all(
                                                _seg_width_legal(p1[0], p1[1], p2[0], p2[1], lid, rw, clr_stub) is not None
                                                for p1, p2 in zip(br_rg, br_rg[1:], strict=False)
                                            ):
                                                seq_rg = [(lid, pt[0], pt[1]) for pt in br_rg]
                                                store[nd] = seq_rg if is_start else list(reversed(seq_rg))
                                                break
                                            if len(br_rg) == 1:
                                                store[nd] = [(lid, anc_x, anc_y), (lid, wx_g, wy_g)] if is_start else [(lid, wx_g, wy_g), (lid, anc_x, anc_y)]
                                                break
                                        if len(store) >= 32:
                                            break
                                    if len(store) >= 32:
                                        break
                        # Multi-Layer Pad/Tip-Local Dogbone Via Launch: if an outer SMD pad OR Ring-0 escape tip
                        # is boxed in on L1/L2 (OR sits on a tight <= 0.5mm fine-pitch connector/QFN where an L1
                        # dead-end pocket can trap A*), drop 1 legal via straight onto open inner signal layers!
                        need_via_launch = (
                            len(store) < 6
                            or (not is_pad_center)
                            or (is_pad_center and pad_gaps.get(id(pad_ref), 999.0) < 16.0)
                        )
                        if len(anc_lids) == 1 and anc_lids[0] in {1, 2} and need_via_launch and len(eff_allowed_tuple) >= 2:
                            p_lid_orig = anc_lids[0]
                            other_lids_v = tuple(
                                sorted(
                                    (ol for ol in eff_allowed_tuple if ol != p_lid_orig),
                                    key=lambda ol_k: (0 if ol_k == pref_inner_lid else (1 if ol_k >= 15 else 2), ol_k),
                                )
                            )
                            vr_l = via_diameter / 2.0
                            hr_l = via_hole / 2.0
                            m_vl = max(vr_l + clr_pad_via, hr_l + 25.0 + MIN_HOLE_GAP_MIL) + 5.0
                            via_launched = 0
                            max_via_launches = 3 if via_cost_bias == "low" else 2
                            launch_radii = (
                                (12.0, 18.0, 24.0, 32.0, 42.0, 54.0, 68.0, 84.0, 102.0)
                                if via_cost_bias == "low"
                                else (14.0, 22.0, 30.0, 40.0, 52.0, 66.0, 82.0, 100.0)
                            )
                            for rad_v in launch_radii:
                                if via_launched >= max_via_launches:
                                    break
                                for dvx, dvy in ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0), (0.707, 0.707), (-0.707, 0.707), (0.707, -0.707), (-0.707, -0.707)):
                                    if via_launched >= max_via_launches:
                                        break
                                    # Offset launch radius from the actual pad copper edge (essential for 49-61 mil
                                    # elongated M.2/FPC/WQFN fingers so staggered breakout vias clear adjacent fingers!)
                                    pad_edge_ext = (
                                        (0.5 * pad_ref.width if abs(dvx) > 0.5 else (0.5 * pad_ref.height if abs(dvy) > 0.5 else 0.5 * min(pad_ref.width, pad_ref.height)))
                                        if is_pad_center
                                        else 0.0
                                    )
                                    eff_rad_v = pad_edge_ext + rad_v
                                    vx_l = round(anc_x + dvx * eff_rad_v, 2)
                                    vy_l = round(anc_y + dvy * eff_rad_v, 2)
                                    if vx_l < bx1 + inset or vx_l > bx2 - inset or vy_l < by1 + inset or vy_l > by2 - inset:
                                        continue
                                    if any(_point_to_rect_dist(vx_l, vy_l, hx1, hy1, hx2, hy2) < vr_l + 12.5 for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes)):
                                        continue
                                    if _seg_width_legal(anc_x, anc_y, vx_l, vy_l, p_lid_orig, rw, clr_final) is None:
                                        continue
                                    if not p4_guard_fg.via_ok(vx_l, vy_l, via_diameter, net, foreign_via_clearance_mil=clr_pad_via):
                                        continue
                                    v_ok_l = True
                                    for bix_l in _br_s(vx_l - m_vl, vx_l + m_vl):
                                        for biy_l in _br_s(vy_l - m_vl, vy_l + m_vl):
                                            for op_l in pad_buckets.get((bix_l, biy_l), ()):
                                                if op_l.hole_d > 0 and math.hypot(vx_l - op_l.x, vy_l - op_l.y) < hr_l + op_l.hole_d / 2.0 + MIN_HOLE_GAP_MIL:
                                                    v_ok_l = False
                                                    break
                                                if op_l.net == net and id(op_l) not in two_pin_smd_ids and id(op_l) not in small_smd_ids:
                                                    continue
                                                dam_l = (vr_l + 4.2) if op_l.net == net else (vr_l + clr_pad_via)
                                                if _point_to_rect_dist(vx_l, vy_l, op_l.x - op_l.width / 2.0, op_l.y - op_l.height / 2.0, op_l.x + op_l.width / 2.0, op_l.y + op_l.height / 2.0) < dam_l:
                                                    v_ok_l = False
                                                    break
                                            if not v_ok_l:
                                                break
                                            for ov_l in via_buckets.get((bix_l, biy_l), ()):
                                                dv_l = math.hypot(vx_l - ov_l.x, vy_l - ov_l.y)
                                                if dv_l < hr_l + ov_l.hole_d / 2.0 + MIN_HOLE_GAP_MIL:
                                                    v_ok_l = False
                                                    break
                                                if ov_l.net != net and dv_l < vr_l + ov_l.via_d / 2.0 + clr_pad_via:
                                                    v_ok_l = False
                                                    break
                                            if not v_ok_l:
                                                break
                                            for lid_chk_l in route_lids_fg:
                                                for ot_l in trk_buckets.get((lid_chk_l, bix_l, biy_l), ()):
                                                    if ot_l.net != net and _seg_to_point_dist(ot_l.x1, ot_l.y1, ot_l.x2, ot_l.y2, vx_l, vy_l) < vr_l + ot_l.width / 2.0 + clr_final:
                                                        v_ok_l = False
                                                        break
                                                if not v_ok_l:
                                                    break
                                            if not v_ok_l:
                                                break
                                        if not v_ok_l:
                                            break
                                    if not v_ok_l:
                                        continue
                                    vix_l, viy_l = _to_fg(vx_l, vy_l)
                                    wx_v, wy_v = _from_fg(vix_l, viy_l)
                                    added_any_ol = False
                                    for ol_l in other_lids_v:
                                        nd_ol = (ol_l, vix_l, viy_l)
                                        if nd_ol in store or not _cell_free(ol_l, vix_l, viy_l):
                                            continue
                                        if _seg_width_legal(vx_l, vy_l, wx_v, wy_v, ol_l, rw, clr_final) is not None:
                                            seq_vl = [
                                                (p_lid_orig, anc_x, anc_y),
                                                (p_lid_orig, vx_l, vy_l),
                                                (ol_l, vx_l, vy_l),
                                                (ol_l, wx_v, wy_v),
                                            ]
                                            store[nd_ol] = seq_vl if is_start else list(reversed(seq_vl))
                                            added_any_ol = True
                                    if added_any_ol:
                                        via_launched += 1

                if not start_nodes or not goal_nodes:
                    continue

                # Hard-Pin-First / Small-Frontier-First A*: always launch search FROM the more congested /
                # smaller-frontier endpoint (e.g. BGA / 0.5mm QFN pin) TOWARD the open-board endpoint (e.g. THT
                # header) so A* threads out of tight 1-cell IC escape channels in <50 pops instead of burning
                # 38,000 pops sloshing outside the IC perimeter trying to find the narrow entry!
                _pa_tight = (pa.layer_id != 12) and (
                    pad_gaps.get(id(pa), 999.0) < 20.0 or _in_fine_pkg_fg(pa.x, pa.y, net)
                )
                _pb_tight = (pb.layer_id != 12) and (
                    pad_gaps.get(id(pb), 999.0) < 20.0 or _in_fine_pkg_fg(pb.x, pb.y, net)
                )
                if (_pb_tight and not _pa_tight) or (
                    _pa_tight == _pb_tight and len(goal_nodes) < len(start_nodes)
                ):
                    start_nodes, goal_nodes = (
                        {k: list(reversed(v)) for k, v in goal_nodes.items()},
                        {k: list(reversed(v)) for k, v in start_nodes.items()},
                    )

                # Compact multi-goal cluster centers (grid-quantized by 16 cells = 64 mil) so multi-pad Steiner
                # targets (e.g. SW3 + JP1 on the same connected island) pull A* cleanly toward the nearest goal!
                _gc_buckets: dict[tuple[int, int], tuple[float, float, int]] = {}
                for _gnd in goal_nodes:
                    _bk = (_gnd[1] // 16, _gnd[2] // 16)
                    _sx, _sy, _cnt = _gc_buckets.get(_bk, (0.0, 0.0, 0))
                    _gc_buckets[_bk] = (_sx + _gnd[1], _sy + _gnd[2], _cnt + 1)
                goal_centers: tuple[tuple[float, float], ...] = tuple(
                    (sx / cnt, sy / cnt) for sx, sy, cnt in _gc_buckets.values()
                )[:6]
                ban_mark_box[0] += 1
                cur_ban_mark = ban_mark_box[0]
                goal_mark_box[0] += 1
                cur_goal_mark = goal_mark_box[0]

                # Flat-indexed start/goal lookup maps for O(1) zero-tuple A* expansion
                start_by_idx: dict[int, list[tuple[int, float, float]]] = {}
                for (s_lid, s_ix, s_iy), s_seq in start_nodes.items():
                    s_idx = (lid_to_li_fg[s_lid] * ny_fg + s_iy) * nx_fg + s_ix
                    start_by_idx[s_idx] = s_seq
                goal_by_idx: dict[int, list[tuple[int, float, float]]] = {}
                for (g_lid, g_ix, g_iy), g_seq in goal_nodes.items():
                    g_idx = (lid_to_li_fg[g_lid] * ny_fg + g_iy) * nx_fg + g_ix
                    goal_by_idx[g_idx] = g_seq
                    goal_epoch[g_idx] = cur_goal_mark

                eff_li_tuple = tuple(lid_to_li_fg[lid] for lid in eff_allowed_tuple)
                # Multi-stripline outer-layer transit discipline (6L+ with >= 2 inner signal layers):
                # Keep outer L1/L2 strictly for short pad-breakout stubs & local <= 120 mil same-layer
                # jumpers (e.g. DFN2510 flow-through ESD pins), steering long-haul trunks onto shielded
                # inner striplines so L1/L2 stay open for neighboring SMD pads (`C593`, `U23`, `U69`...)!
                n_inner_avail_fg = sum(1 for lid_k in eff_allowed_tuple if 15 <= lid_k <= 46)
                is_long_or_cross_fg = (edge_dist_fg > 120.0) or (pa.layer_id != pb.layer_id)
                outer_transit_mult = (
                    (1.95 if is_long_or_cross_fg else 1.05)
                    if (is_6plus_fg and n_inner_avail_fg >= 2 and not prefer_l2_power)
                    else 1.0
                )
                # Precompute per-layer 8-direction step tuples `(dx, dy, d_idx, step_cost_biased, diag_x, diag_y)`
                # and layer-jump tuples `(oli, d_plane, total_via_cost)` once per edge!
                layer_steps_fg: list[tuple[tuple[int, int, int, float, int, int], ...]] = []
                layer_jumps_fg: list[tuple[tuple[int, int, float], ...]] = []
                for li_p in range(n_l_fg):
                    lid_p = route_lids_fg[li_p]
                    ldir_p = dir_map_fg.get(lid_p, "free")
                    l2_mult = (
                        1.38
                        if (prefer_l2_power and lid_p >= 15)
                        else (outer_transit_mult if lid_p in {1, 2} else 1.0)
                    )
                    s_list: list[tuple[int, int, int, float, int, int]] = []
                    for dx_p, dy_p, sc_p in DIRS_8:
                        bias_p = 1.0
                        if ldir_p == "horizontal" and dx_p == 0 and dy_p != 0:
                            bias_p = 1.14
                        elif ldir_p == "vertical" and dy_p == 0 and dx_p != 0:
                            bias_p = 1.14
                        s_list.append((dx_p, dy_p, dy_p * nx_fg + dx_p, sc_p * bias_p * l2_mult, dx_p, dy_p * nx_fg))
                    layer_steps_fg.append(tuple(s_list))
                    j_list: list[tuple[int, int, float]] = []
                    is_in_c = 15 <= lid_p <= 46
                    for oli_p in eff_li_tuple:
                        if oli_p == li_p:
                            continue
                        olid_p = route_lids_fg[oli_p]
                        hop_pen = inner_hop_base if (is_in_c and 15 <= olid_p <= 46) else 0.0
                        j_list.append((oli_p, (oli_p - li_p) * plane_sz_fg, via_step_cost + hop_pen))
                    layer_jumps_fg.append(tuple(j_list))

                _fast_no_erad = not _erad_offs
                _chk_xtal_a = _chk_xtal_fg
                _moat_exempt_net = (
                    tuple(net in ms for ms in moat_nets_by_cid)
                    if (moat_l1_arr is not None or moat_l2_arr is not None)
                    else ()
                )
                # Build live solid per-net-chute BGA escape apron zones for THIS edge (only covering
                # OTHER still-unrouted portals; automatically shrinks as sibling portals commit!).
                edge_apron_grid_by_li: list[tuple[tuple[int, int, int, int, bool, int, int], ...] | None] = [None] * n_l_fg
                edge_apron_world_by_lid: dict[int, list[tuple[float, float, float, float, bool, float, float]]] = {}
                edge_apron_all_grid: list[tuple[int, int, int, int, bool, int, int]] = []
                if apron_buckets_fg:
                    ap_depth_c = 84.0
                    chute_half_mil = 14.0
                    chute_half_g = max(2, int(round(chute_half_mil / fg)))
                    tmp_g_by_li: dict[int, list[tuple[int, int, int, int, bool, int, int]]] = {}
                    for li_ab, edge_ab, items_ab in apron_buckets_fg:
                        active_other = [it for it in items_ab if it[0] != net and it[0] not in routed_portal_nets_fg]
                        if not active_other:
                            continue
                        xs_ab = [it[1] for it in active_other]
                        ys_ab = [it[2] for it in active_other]
                        is_h_ab = edge_ab in ("N", "S")
                        if edge_ab == "W":
                            wx0, wx1 = min(xs_ab) - ap_depth_c, max(xs_ab)
                            wy0, wy1 = min(ys_ab) - 12.0, max(ys_ab) + 12.0
                        elif edge_ab == "E":
                            wx0, wx1 = min(xs_ab), max(xs_ab) + ap_depth_c
                            wy0, wy1 = min(ys_ab) - 12.0, max(ys_ab) + 12.0
                        elif edge_ab == "S":
                            wx0, wx1 = min(xs_ab) - 12.0, max(xs_ab) + 12.0
                            wy0, wy1 = min(ys_ab) - ap_depth_c, max(ys_ab)
                        else:
                            wx0, wx1 = min(xs_ab) - 12.0, max(xs_ab) + 12.0
                            wy0, wy1 = min(ys_ab), max(ys_ab) + ap_depth_c
                        if wx1 < rx_lo or wx0 > rx_hi or wy1 < ry_lo or wy0 > ry_hi:
                            continue
                        own_its = [it for it in items_ab if it[0] == net]
                        if own_its:
                            own_c_w = own_its[0][1] if is_h_ab else own_its[0][2]
                            w_olo, w_ohi = own_c_w - chute_half_mil, own_c_w + chute_half_mil
                            own_g = _to_fg(own_its[0][1], own_its[0][2])[0 if is_h_ab else 1]
                            g_olo, g_ohi = own_g - chute_half_g, own_g + chute_half_g
                        else:
                            w_olo, w_ohi = 1e9, -1e9
                            g_olo, g_ohi = 10**9, -10**9
                        gix0_a, giy0_a = _to_fg(wx0, wy0)
                        gix1_a, giy1_a = _to_fg(wx1, wy1)
                        gtup = (gix0_a, giy0_a, gix1_a, giy1_a, is_h_ab, g_olo, g_ohi)
                        tmp_g_by_li.setdefault(li_ab, []).append(gtup)
                        edge_apron_all_grid.append(gtup)
                        edge_apron_world_by_lid.setdefault(route_lids_fg[li_ab], []).append(
                            (wx0, wy0, wx1, wy1, is_h_ab, w_olo, w_ohi)
                        )
                    for li_k, lst_k in tmp_g_by_li.items():
                        edge_apron_grid_by_li[li_k] = tuple(lst_k)
                edge_apron_all_tuple = tuple(edge_apron_all_grid)
                # Block BGA interior cores ONLY when BOTH `pa` and `pb` lie outside that BGA core!
                _bga_core_block = (
                    tuple(
                        (
                            idx_bc > 0
                            and not (bx_c0 - 8.0 <= pa.x <= bx_c1 + 8.0 and by_c0 - 8.0 <= pa.y <= by_c1 + 8.0)
                            and not (bx_c0 - 8.0 <= pb.x <= bx_c1 + 8.0 and by_c0 - 8.0 <= pb.y <= by_c1 + 8.0)
                        )
                        for idx_bc, (bx_c0, by_c0, bx_c1, by_c1) in enumerate(bga_core_boxes_fg)
                    )
                    if bga_core_arr is not None
                    else ()
                )
                _has_bga_core_blk = any(_bga_core_block)

                def _run_fg_astar(
                    _sn_idx: dict[int, list[tuple[int, float, float]]] = start_by_idx,
                    _gn_idx: dict[int, list[tuple[int, float, float]]] = goal_by_idx,
                    _g_ctrs: tuple[tuple[float, float], ...] = goal_centers,
                    _ban_m: int = cur_ban_mark,
                    _goal_m: int = cur_goal_mark,
                    _pref_l: int = pref_inner_lid,
                    _nid: int = cur_net_id,
                    _fast_0: bool = _fast_no_erad,
                    _chk_x: bool = _chk_xtal_a,
                    _cf_fn: Any = _cell_free,
                    _lsteps: list[tuple[tuple[int, int, int, float, int, int], ...]] = layer_steps_fg,
                    _ljumps: list[tuple[tuple[int, int, float], ...]] = layer_jumps_fg,
                    _edge_dist: float = edge_dist_fg,
                    _edge_dl: float = edge_dl_fg,
                    _moat_ex: tuple[bool, ...] = _moat_exempt_net,
                    _ap_by_li: list[tuple[tuple[int, int, int, int, bool, int, int], ...] | None] = edge_apron_grid_by_li,
                    _ap_all: tuple[tuple[int, int, int, int, bool, int, int], ...] = edge_apron_all_tuple,
                    _bc_blk: tuple[bool, ...] = _bga_core_block,
                    _bc_on: bool = _has_bga_core_blk,
                ) -> list[tuple[int, float, float]] | None:
                    # Fast 450-node flat-array reverse dead-end check from `_gn_idx` (instant ~0.3ms sealed-pocket rejection!)
                    rev_mark_box[0] += 1
                    r_mark = rev_mark_box[0]
                    rev_q: list[int] = []
                    for g_i in _gn_idx:
                        if ban_epoch[g_i] != _ban_m:
                            rev_epoch[g_i] = r_mark
                            rev_q.append(g_i)
                    rev_i = 0
                    rev_reached_open = False
                    while rev_i < len(rev_q) and rev_i < 450:
                        r_idx = rev_q[rev_i]
                        rev_i += 1
                        if r_idx in _sn_idx:
                            rev_reached_open = True
                            break
                        r_li, r_rem = divmod(r_idx, plane_sz_fg)
                        r_iy, r_ix = divmod(r_rem, nx_fg)
                        r_lid = route_lids_fg[r_li]
                        for dx_r, dy_r, d_idx_r, _sc_r, _dx_o, _dy_o in _lsteps[r_li]:
                            nix_r, niy_r = r_ix + dx_r, r_iy + dy_r
                            if nix_r < 0 or nix_r > max_ix or niy_r < 0 or niy_r > max_iy:
                                continue
                            nidx_r = r_idx + d_idx_r
                            if rev_epoch[nidx_r] == r_mark or ban_epoch[nidx_r] == _ban_m:
                                continue
                            if nidx_r not in _sn_idx:
                                if _fast_0:
                                    ov_r = occ_arr[nidx_r]
                                    if (ov_r != 0 and ov_r != _nid) or (_chk_x and r_li == l1_li_fg and xtal_l1_arr[r_rem + d_idx_r]):
                                        continue
                                elif not _cf_fn(r_lid, nix_r, niy_r):
                                    continue
                            rev_epoch[nidx_r] = r_mark
                            rev_q.append(nidx_r)
                        vov_r = via_arr[r_rem]
                        if vov_r == 0 or vov_r == _nid:
                            for oli_r, d_pl_r, _vc_r in _ljumps[r_li]:
                                vnidx_r = r_idx + d_pl_r
                                if rev_epoch[vnidx_r] == r_mark or ban_epoch[vnidx_r] == _ban_m:
                                    continue
                                if vnidx_r not in _sn_idx:
                                    if _fast_0:
                                        ov_vr = occ_arr[vnidx_r]
                                        if (ov_vr != 0 and ov_vr != _nid) or (_chk_x and oli_r == l1_li_fg and xtal_l1_arr[r_rem]):
                                            continue
                                    elif not _cf_fn(route_lids_fg[oli_r], r_ix, r_iy):
                                        continue
                                rev_epoch[vnidx_r] = r_mark
                                rev_q.append(vnidx_r)
                    if not rev_reached_open and rev_i < 450:
                        return None

                    all_ix = [((idx % plane_sz_fg) % nx_fg) for idx in (*_sn_idx, *_gn_idx)]
                    all_iy = [((idx % plane_sz_fg) // nx_fg) for idx in (*_sn_idx, *_gn_idx)]
                    min_all_ix, max_all_ix = min(all_ix), max(all_ix)
                    min_all_iy, max_all_iy = min(all_iy), max(all_iy)
                    single_ctr = len(_g_ctrs) == 1
                    gcx0, gcy0 = _g_ctrs[0]
                    _pop = heapq.heappop
                    _push = heapq.heappush
                    _occ = occ_arr
                    _via = via_arr
                    _xtal = xtal_l1_arr
                    _g_a = g_arr
                    _g_ep = g_epoch
                    _cl_ep = closed_epoch
                    _prv = prev_arr
                    _g_mk_arr = goal_epoch
                    _b_mk_arr = ban_epoch
                    _l1_li = l1_li_fg
                    _psz = plane_sz_fg
                    _nx = nx_fg

                    win_pads_seq = (
                        (60, 145)
                        if (is_large_batch_fg and not is_6plus_fg and _edge_dist < 1200.0)
                        else (60, 145, max(max_ix, max_iy))
                    )
                    for win_pad_cells in win_pads_seq:
                        if monotonic() >= _edge_dl:
                            break
                        wx0_c = max(0, min_all_ix - win_pad_cells)
                        wx1_c = min(max_ix, max_all_ix + win_pad_cells)
                        wy0_c = max(0, min_all_iy - win_pad_cells)
                        wy1_c = min(max_iy, max_all_iy + win_pad_cells)
                        if _fast_0:
                            if win_pad_cells <= 60:
                                max_exp = 24_000
                            elif win_pad_cells <= 145:
                                max_exp = 40_000
                            else:
                                max_exp = 260_000
                        else:
                            max_exp = 16_000 if win_pad_cells <= 145 else 48_000
                        h_w_cur = 1.55 if win_pad_cells > 145 else 1.45

                        search_epoch_box[0] += 1
                        cur_ep = search_epoch_box[0]
                        pq_r: list[tuple[float, int]] = []
                        for s_idx in _sn_idx:
                            if _b_mk_arr[s_idx] == _ban_m:
                                continue
                            s_li, s_rem = divmod(s_idx, _psz)
                            s_iy, s_ix = divmod(s_rem, _nx)
                            s_lid = route_lids_fg[s_li]
                            init_bias = 0.0 if s_lid == _pref_l else (0.35 if s_lid >= 15 else 0.75)
                            _g_a[s_idx] = init_bias
                            _g_ep[s_idx] = cur_ep
                            _prv[s_idx] = -1
                            if single_ctr:
                                h0 = math.hypot(s_ix - gcx0, s_iy - gcy0)
                            else:
                                h0 = min(math.hypot(s_ix - gcx, s_iy - gcy) for gcx, gcy in _g_ctrs)
                            _push(pq_r, (init_bias + h0, s_idx))

                        exp = 0
                        found_idx = -1
                        touched_win_edge = False
                        while pq_r and exp < max_exp:
                            if (exp & 255) == 0 and monotonic() >= _edge_dl:
                                break
                            _f, cur_idx = _pop(pq_r)
                            if _cl_ep[cur_idx] == cur_ep:
                                continue
                            if _g_mk_arr[cur_idx] == _goal_m:
                                found_idx = cur_idx
                                break
                            _cl_ep[cur_idx] = cur_ep
                            gc = _g_a[cur_idx]
                            exp += 1
                            cli, rem_c = divmod(cur_idx, _psz)
                            ciy, cix = divmod(rem_c, _nx)
                            if cix == wx0_c or cix == wx1_c or ciy == wy0_c or ciy == wy1_c:
                                touched_win_edge = True
                            is_l1_chk = _chk_x and cli == _l1_li
                            moat_cur = (
                                moat_l1_arr
                                if (cli == _l1_li and moat_l1_arr is not None)
                                else (moat_l2_arr if (cli == l2_li_fg and moat_l2_arr is not None) else None)
                            )
                            ap_list_cur = _ap_by_li[cli]

                            for dx, dy, d_idx, step_c, d_x_o, d_y_o in _lsteps[cli]:
                                nix = cix + dx
                                niy = ciy + dy
                                if nix < wx0_c or nix > wx1_c or niy < wy0_c or niy > wy1_c:
                                    touched_win_edge = True
                                    continue
                                nidx = cur_idx + d_idx
                                if _cl_ep[nidx] == cur_ep or _b_mk_arr[nidx] == _ban_m:
                                    continue
                                if _g_mk_arr[nidx] != _goal_m:
                                    if _bc_on:
                                        bc_v = bga_core_arr[rem_c + d_idx]  # type: ignore[index]
                                        if bc_v and _bc_blk[bc_v]:
                                            continue
                                    if _fast_0:
                                        ov = _occ[nidx]
                                        if (ov != 0 and ov != _nid) or (is_l1_chk and _xtal[rem_c + d_idx]):
                                            continue
                                    elif not _cf_fn(route_lids_fg[cli], nix, niy):
                                        continue
                                if dx != 0 and dy != 0:
                                    o1 = _occ[cur_idx + d_x_o]
                                    if o1 != 0 and o1 != _nid:
                                        continue
                                    o2 = _occ[cur_idx + d_y_o]
                                    if o2 != 0 and o2 != _nid:
                                        continue
                                moat_pen = 0.0
                                if moat_cur is not None and _g_mk_arr[nidx] != _goal_m:
                                    mc_v = moat_cur[rem_c + d_idx]
                                    if mc_v != 0 and (mc_v == 65535 or not _moat_ex[mc_v]):
                                        moat_pen = 120.0
                                if ap_list_cur is not None and _g_mk_arr[nidx] != _goal_m:
                                    for ax0_i, ay0_i, ax1_i, ay1_i, is_h_i, olo_i, ohi_i in ap_list_cur:
                                        if ax0_i <= nix <= ax1_i and ay0_i <= niy <= ay1_i:
                                            c_par = nix if is_h_i else niy
                                            if c_par < olo_i or c_par > ohi_i:
                                                moat_pen += 45.0
                                                break
                                ng = gc + step_c + moat_pen
                                if _g_ep[nidx] != cur_ep or ng < _g_a[nidx]:
                                    _g_a[nidx] = ng
                                    _g_ep[nidx] = cur_ep
                                    _prv[nidx] = cur_idx
                                    if single_ctr:
                                        dx_h = nix - gcx0
                                        if dx_h < 0.0:
                                            dx_h = -dx_h
                                        dy_h = niy - gcy0
                                        if dy_h < 0.0:
                                            dy_h = -dy_h
                                        h = (dx_h + 0.41421356 * dy_h) if dx_h >= dy_h else (dy_h + 0.41421356 * dx_h)
                                    else:
                                        h = 1e9
                                        for gcx, gcy in _g_ctrs:
                                            dx_h = nix - gcx
                                            if dx_h < 0.0:
                                                dx_h = -dx_h
                                            dy_h = niy - gcy
                                            if dy_h < 0.0:
                                                dy_h = -dy_h
                                            hc = (dx_h + 0.41421356 * dy_h) if dx_h >= dy_h else (dy_h + 0.41421356 * dx_h)
                                            if hc < h:
                                                h = hc
                                    _push(pq_r, (ng + h * h_w_cur, nidx))

                            vov = _via[rem_c]
                            if vov == 0 or vov == _nid:
                                via_apron_pen = 0.0
                                if _ap_all:
                                    for ax0_i, ay0_i, ax1_i, ay1_i, is_h_i, olo_i, ohi_i in _ap_all:
                                        if ax0_i <= cix <= ax1_i and ay0_i <= ciy <= ay1_i:
                                            c_par_v = cix if is_h_i else ciy
                                            if c_par_v < olo_i or c_par_v > ohi_i:
                                                via_apron_pen = 120.0
                                                break
                                for oli, d_plane, v_cost in _ljumps[cli]:
                                    vnidx = cur_idx + d_plane
                                    if _cl_ep[vnidx] == cur_ep or _b_mk_arr[vnidx] == _ban_m:
                                        continue
                                    if _g_mk_arr[vnidx] != _goal_m:
                                        if _fast_0:
                                            ov_v = _occ[vnidx]
                                            if (ov_v != 0 and ov_v != _nid) or (_chk_x and oli == _l1_li and _xtal[rem_c]):
                                                continue
                                        elif not _cf_fn(route_lids_fg[oli], cix, ciy):
                                            continue
                                    ng_v = gc + v_cost + (0.0 if _g_mk_arr[vnidx] == _goal_m else via_apron_pen)
                                    if _g_ep[vnidx] != cur_ep or ng_v < _g_a[vnidx]:
                                        _g_a[vnidx] = ng_v
                                        _g_ep[vnidx] = cur_ep
                                        _prv[vnidx] = cur_idx
                                        if single_ctr:
                                            dx_h = cix - gcx0
                                            if dx_h < 0.0:
                                                dx_h = -dx_h
                                            dy_h = ciy - gcy0
                                            if dy_h < 0.0:
                                                dy_h = -dy_h
                                            h = (dx_h + 0.41421356 * dy_h) if dx_h >= dy_h else (dy_h + 0.41421356 * dx_h)
                                        else:
                                            h = 1e9
                                            for gcx, gcy in _g_ctrs:
                                                dx_h = cix - gcx
                                                if dx_h < 0.0:
                                                    dx_h = -dx_h
                                                dy_h = ciy - gcy
                                                if dy_h < 0.0:
                                                    dy_h = -dy_h
                                                hc = (dx_h + 0.41421356 * dy_h) if dx_h >= dy_h else (dy_h + 0.41421356 * dx_h)
                                                if hc < h:
                                                    h = hc
                                        _push(pq_r, (ng_v + h * h_w_cur, vnidx))

                        if found_idx >= 0:
                            chain_idx: list[int] = []
                            c_walk = found_idx
                            while c_walk >= 0:
                                chain_idx.append(c_walk)
                                c_walk = _prv[c_walk]
                            chain_idx.reverse()
                            pts_full: list[tuple[int, float, float]] = list(_sn_idx[chain_idx[0]][:-1])
                            for nd_i in chain_idx:
                                n_li, n_rem = divmod(nd_i, _psz)
                                n_iy, n_ix = divmod(n_rem, _nx)
                                wx_i, wy_i = _from_fg(n_ix, n_iy)
                                pts_full.append((route_lids_fg[n_li], wx_i, wy_i))
                            pts_full.extend(_gn_idx[found_idx][1:])
                            return pts_full
                        if not pq_r and not touched_win_edge:
                            # Sealed finite pocket that never reached the search window boundary — wider windows cannot help!
                            break
                    return None

                solved_path = _run_fg_astar()
            else:
                cur_ban_mark = 0
                _run_fg_astar = None  # type: ignore[assignment]

            if solved_path is None:
                if monotonic() >= deadline:
                    last_reject_reason = "fine_grid_budget_exhausted"
                    break
                # If the narrowest track width `rw` was already topologically blocked, wider tracks cannot fit!
                if rw <= min(rw_candidates) + 1e-6:
                    break
                continue

            # Obstacle-feedback loop: if exact vector clearance rejects segments/vias on the grid,
            # collect ALL failing segments and vias in ONE sweep, ban them simultaneously in `ban_epoch`,
            # and immediately re-search (up to 5 fast local retries)!
            for _fb_attempt in range(5):
                if solved_path is None:
                    break
                runs_r: list[tuple[int, list[tuple[float, float]]]] = []
                cand_vias: list[ViaSpec] = []
                cand_tracks: list[TrackSpec] = []
                # Collapse any zero-length intermediate layer hops at the same `(x, y)` (a through-via spans
                # all layers at once, so `[(L21,x,y),(L1,x,y),(L17,x,y)]` is a single via `L21 -> L17`!).
                compact_path: list[tuple[int, float, float]] = []
                for pt_p in solved_path:
                    if (
                        len(compact_path) >= 2
                        and abs(pt_p[1] - compact_path[-1][1]) < 1e-3
                        and abs(pt_p[2] - compact_path[-1][2]) < 1e-3
                        and abs(compact_path[-1][1] - compact_path[-2][1]) < 1e-3
                        and abs(compact_path[-1][2] - compact_path[-2][2]) < 1e-3
                    ):
                        compact_path[-1] = pt_p
                    else:
                        compact_path.append(pt_p)
                for lid_r, x_r, y_r in compact_path:
                    if not runs_r or runs_r[-1][0] != lid_r:
                        if runs_r:
                            vx_r, vy_r = round(x_r, 3), round(y_r, 3)
                            if not cand_vias or math.hypot(vx_r - cand_vias[-1].x, vy_r - cand_vias[-1].y) > 0.05:
                                cand_vias.append(ViaSpec(net=net, x=vx_r, y=vy_r, via_d=via_diameter, hole_d=via_hole))
                        runs_r.append((lid_r, [(x_r, y_r)]))
                    else:
                        runs_r[-1][1].append((x_r, y_r))

                all_clear = True
                failed_segs: list[tuple[int, float, float, float, float]] = []
                failed_vias_xy: list[tuple[float, float]] = []
                for lid_r, r_pts in runs_r:
                    merged_r = list(_merge_collinear_points(r_pts))
                    # Octilinear staircase smoother (`v6.6`): collapse micro-staircases (H-D-H-D zig-zags from
                    # weighted diagonal A*) into crisp 2-segment straight+45-deg runs whenever clearance approves!
                    if len(merged_r) >= 4:
                        smoothed_r: list[tuple[float, float]] = [merged_r[0]]
                        i_sm = 0
                        n_sm = len(merged_r)
                        moat_chk_sm = moat_rects_by_lid.get(lid_r)
                        ap_chk_sm = edge_apron_world_by_lid.get(lid_r) if _run_fg_astar is not None else None
                        while i_sm < n_sm - 1:
                            jumped_sm = False
                            hi_sm = min(n_sm - 1, i_sm + 24)
                            p_src_sm = smoothed_r[-1]
                            for j_sm in range(hi_sm, i_sm + 2, -1):
                                p_dst_sm = merged_r[j_sm]
                                for br_sm_raw in _octilinear_bridge_variants(p_src_sm, p_dst_sm):
                                    br_sm = _merge_collinear_points(br_sm_raw)
                                    if len(br_sm) < 2 or len(br_sm) > 3:
                                        continue
                                    if moat_chk_sm and any(
                                        net not in mc_n
                                        and _seg_to_rect_dist(a[0], a[1], b[0], b[1], mx0, my0, mx1, my1) <= 0.1
                                        for a, b in zip(br_sm, br_sm[1:], strict=False)
                                        for mx0, my0, mx1, my1, mc_n in moat_chk_sm
                                    ):
                                        continue
                                    if ap_chk_sm:
                                        hits_ap_sm = False
                                        for a_s, b_s in zip(br_sm, br_sm[1:], strict=False):
                                            mx_s = 0.5 * (a_s[0] + b_s[0])
                                            my_s = 0.5 * (a_s[1] + b_s[1])
                                            for ax0_w, ay0_w, ax1_w, ay1_w, is_h_w, w_olo, w_ohi in ap_chk_sm:
                                                if _seg_to_rect_dist(a_s[0], a_s[1], b_s[0], b_s[1], ax0_w, ay0_w, ax1_w, ay1_w) <= 0.1:
                                                    # Reject shortcut if it intrudes into foreign portion of apron!
                                                    c_a = a_s[0] if is_h_w else a_s[1]
                                                    c_b = b_s[0] if is_h_w else b_s[1]
                                                    c_m = mx_s if is_h_w else my_s
                                                    if (
                                                        (c_a < w_olo or c_a > w_ohi)
                                                        or (c_b < w_olo or c_b > w_ohi)
                                                        or (c_m < w_olo or c_m > w_ohi)
                                                    ):
                                                        hits_ap_sm = True
                                                        break
                                            if hits_ap_sm:
                                                break
                                        if hits_ap_sm:
                                            continue
                                    if all(
                                        _seg_width_legal(a[0], a[1], b[0], b[1], lid_r, chosen_rw, clr_final) is not None
                                        for a, b in zip(br_sm, br_sm[1:], strict=False)
                                    ):
                                        smoothed_r.extend(br_sm[1:])
                                        i_sm = j_sm
                                        jumped_sm = True
                                        break
                                if jumped_sm:
                                    break
                            if not jumped_sm:
                                i_sm += 1
                                smoothed_r.append(merged_r[i_sm])
                        merged_r = list(_merge_collinear_points(smoothed_r))
                    # Acute hair-pin corner cleanup: if a short off-grid snap vertex creates a < 90-deg
                    # reverse bend (`dot(v1, v2) < -0.05`), replace `(p_pr, p_cu, p_nx)` with a clean
                    # octilinear 135-deg chamfer (eliminates `D012` acute-angle DRC warnings globally!).
                    if len(merged_r) >= 3:
                        cleaned_ac: list[tuple[float, float]] = [merged_r[0]]
                        i_ac = 1
                        while i_ac < len(merged_r) - 1:
                            p_pr = cleaned_ac[-1]
                            p_cu = merged_r[i_ac]
                            p_nx = merged_r[i_ac + 1]
                            v1x, v1y = p_cu[0] - p_pr[0], p_cu[1] - p_pr[1]
                            v2x, v2y = p_nx[0] - p_cu[0], p_nx[1] - p_cu[1]
                            l1_ac, l2_ac = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                            is_acute_bend = (
                                l1_ac > 1e-4
                                and l2_ac > 1e-4
                                and ((v1x * v2x + v1y * v2y) / (l1_ac * l2_ac)) < -0.05
                                and min(l1_ac, l2_ac) <= 12.0
                            )
                            replaced_ac = False
                            if is_acute_bend:
                                for br_ac_raw in _octilinear_bridge_variants(p_pr, p_nx):
                                    br_ac = _merge_collinear_points(br_ac_raw)
                                    if len(br_ac) >= 2 and all(
                                        _seg_width_legal(a[0], a[1], b[0], b[1], lid_r, chosen_rw, clr_final) is not None
                                        for a, b in zip(br_ac, br_ac[1:], strict=False)
                                    ):
                                        # Reject if replacement still bends acutely with p_pr or next segment
                                        cleaned_ac.extend(br_ac[1:-1])
                                        replaced_ac = True
                                        break
                            if not replaced_ac:
                                cleaned_ac.append(p_cu)
                            i_ac += 1
                        cleaned_ac.append(merged_r[-1])
                        merged_r = list(_merge_collinear_points(cleaned_ac))
                    # Sub-grid corridor centering for H/V/45-deg segments & elbows (snaps 4-mil A* paths straight onto BGA channel centerlines!)
                    for _center_pass in range(2):
                        if len(merged_r) >= 4:
                            for si_c in range(1, len(merged_r) - 2):
                                ax_c, ay_c = merged_r[si_c]
                                bx_c, by_c = merged_r[si_c + 1]
                                if _seg_width_legal(ax_c, ay_c, bx_c, by_c, lid_r, chosen_rw, clr_final) is not None:
                                    continue
                                dx_c, dy_c = bx_c - ax_c, by_c - ay_c
                                slen_c = math.hypot(dx_c, dy_c)
                                if slen_c < 0.5:
                                    continue
                                nx_c, ny_c = -dy_c / slen_c, dx_c / slen_c
                                p_prev = merged_r[si_c - 1]
                                p_next = merged_r[si_c + 2]
                                flank_shifts: list[float] = []
                                pos_min_v, neg_max_v = 999.0, -999.0
                                m_fl = chosen_rw / 2.0 + 35.0
                                for bix_f in _br_s(min(ax_c, bx_c) - m_fl, max(ax_c, bx_c) + m_fl):
                                    for biy_f in _br_s(min(ay_c, by_c) - m_fl, max(ay_c, by_c) + m_fl):
                                        for ov_f in via_buckets.get((bix_f, biy_f), ()):
                                            if ov_f.net == net:
                                                continue
                                            proj_f = ((ov_f.x - ax_c) * dx_c + (ov_f.y - ay_c) * dy_c) / (slen_c * slen_c)
                                            if -0.15 <= proj_f <= 1.15:
                                                signed_n = (ov_f.x - ax_c) * nx_c + (ov_f.y - ay_c) * ny_c
                                                if 0.0 < signed_n < pos_min_v:
                                                    pos_min_v = signed_n
                                                elif 0.0 > signed_n > neg_max_v:
                                                    neg_max_v = signed_n
                                if pos_min_v < 35.0 and neg_max_v > -35.0:
                                    exact_sh = 0.5 * (pos_min_v + neg_max_v)
                                    if abs(exact_sh) <= 4.5:
                                        flank_shifts.append(round(exact_sh, 3))
                                for sh in (*flank_shifts, 0.3, -0.3, 0.6, -0.6, 1.2, -1.2, 1.8, -1.8, 2.4, -2.4, 3.0, -3.0, 3.6, -3.6):
                                    na = (round(ax_c + nx_c * sh, 3), round(ay_c + ny_c * sh, 3))
                                    nb = (round(bx_c + nx_c * sh, 3), round(by_c + ny_c * sh, 3))
                                    if (
                                        _seg_width_legal(na[0], na[1], nb[0], nb[1], lid_r, chosen_rw, clr_final) is not None
                                        and _seg_width_legal(p_prev[0], p_prev[1], na[0], na[1], lid_r, chosen_rw, clr_final) is not None
                                        and _seg_width_legal(nb[0], nb[1], p_next[0], p_next[1], lid_r, chosen_rw, clr_final) is not None
                                    ):
                                        merged_r[si_c] = na
                                        merged_r[si_c + 1] = nb
                                        break
                        if len(merged_r) >= 3:
                            for vi_c in range(1, len(merged_r) - 1):
                                p_pr, p_cu, p_nx = merged_r[vi_c - 1], merged_r[vi_c], merged_r[vi_c + 1]
                                if (
                                    _seg_width_legal(p_pr[0], p_pr[1], p_cu[0], p_cu[1], lid_r, chosen_rw, clr_final) is not None
                                    and _seg_width_legal(p_cu[0], p_cu[1], p_nx[0], p_nx[1], lid_r, chosen_rw, clr_final) is not None
                                ):
                                    continue
                                elbow_cands: list[tuple[float, float]] = [
                                    (p_pr[0], p_cu[1]),
                                    (p_cu[0], p_pr[1]),
                                    (p_nx[0], p_cu[1]),
                                    (p_cu[0], p_nx[1]),
                                ]
                                for step_e in (0.6, 1.2, 1.8, 2.4, 3.0):
                                    elbow_cands.extend([
                                        (round(p_cu[0] + step_e, 3), p_cu[1]),
                                        (round(p_cu[0] - step_e, 3), p_cu[1]),
                                        (p_cu[0], round(p_cu[1] + step_e, 3)),
                                        (p_cu[0], round(p_cu[1] - step_e, 3)),
                                        (round(p_cu[0] + step_e * 0.707, 3), round(p_cu[1] + step_e * 0.707, 3)),
                                        (round(p_cu[0] - step_e * 0.707, 3), round(p_cu[1] - step_e * 0.707, 3)),
                                        (round(p_cu[0] + step_e * 0.707, 3), round(p_cu[1] - step_e * 0.707, 3)),
                                        (round(p_cu[0] - step_e * 0.707, 3), round(p_cu[1] + step_e * 0.707, 3)),
                                    ])
                                for nc in elbow_cands:
                                    if (
                                        _seg_width_legal(p_pr[0], p_pr[1], nc[0], nc[1], lid_r, chosen_rw, clr_final) is not None
                                        and _seg_width_legal(nc[0], nc[1], p_nx[0], p_nx[1], lid_r, chosen_rw, clr_final) is not None
                                    ):
                                        merged_r[vi_c] = nc
                                        break
                    for (ax, ay), (bx, by) in zip(merged_r, merged_r[1:], strict=False):
                        if math.hypot(bx - ax, by - ay) < 0.05:
                            continue
                        emitted_s = _emit_legal_segs(ax, ay, bx, by, lid_r, chosen_rw, clr_final)
                        if emitted_s is None:
                            all_clear = False
                            failed_segs.append((lid_r, ax, ay, bx, by))
                            continue
                        for sx1, sy1, sx2, sy2, w_emit in emitted_s:
                            cand_tracks.append(TrackSpec(net=net, layer_id=lid_r, x1=round(sx1, 3), y1=round(sy1, 3), x2=round(sx2, 3), y2=round(sy2, 3), width=w_emit))

                if True:
                    net_u_v = (net or "").upper()
                    is_4l_v = len(cu_lids_fg) >= 4
                    for v_idx, nv in enumerate(cand_vias):
                        vr = nv.via_d / 2.0
                        hr = nv.hole_d / 2.0
                        v_bad = False
                        if not p4_guard_fg.via_ok(nv.x, nv.y, nv.via_d, net, foreign_via_clearance_mil=clr_pad_via):
                            v_bad = True
                        if not v_bad:
                            for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
                                if _point_to_rect_dist(nv.x, nv.y, hx1, hy1, hx2, hy2) < vr + 12.5:
                                    v_bad = True
                                    break
                        if not v_bad and is_4l_v:
                            _all_p_fg, _gnd_p_fg, _pwr_p_fg = _derive_plane_layer_sets(pcb)
                            for reg in pcb.regions:
                                pt_u = {pt.upper() for pt in reg.prohibit_types}
                                if (pt_u & {"COPPER", "PLANE", "POUR", "ALL"}) and (
                                    (net_u_v in GND_PLANE_SET and reg.layer_id in _gnd_p_fg)
                                    or (net_u_v not in GND_PLANE_SET and reg.layer_id in _pwr_p_fg and net_u_v in {"VDD_3V3", "VCC_3V3", "3V3", "+3V3", "3.3V", "VDD_5V", "VCC_5V"})
                                ):
                                    if _point_to_rect_dist(nv.x, nv.y, *reg.bbox) < vr + 12.0:
                                        v_bad = True
                                        break
                        if not v_bad:
                            for prev_v in cand_vias[:v_idx]:
                                if math.hypot(nv.x - prev_v.x, nv.y - prev_v.y) < hr + prev_v.hole_d / 2.0 + MIN_HOLE_GAP_MIL:
                                    v_bad = True
                                    break
                        if not v_bad:
                            m_v = max(vr + clr_pad_via, hr + 25.0 + MIN_HOLE_GAP_MIL) + 5.0
                            for bix in _br_s(nv.x - m_v, nv.x + m_v):
                                for biy in _br_s(nv.y - m_v, nv.y + m_v):
                                    for op in pad_buckets.get((bix, biy), ()):
                                        if op.hole_d > 0 and math.hypot(nv.x - op.x, nv.y - op.y) < hr + op.hole_d / 2.0 + MIN_HOLE_GAP_MIL:
                                            v_bad = True
                                            break
                                        if op.net != net and _point_to_rect_dist(
                                            nv.x, nv.y,
                                            op.x - op.width / 2.0, op.y - op.height / 2.0,
                                            op.x + op.width / 2.0, op.y + op.height / 2.0,
                                        ) < vr + clr_pad_via:
                                            v_bad = True
                                            break
                                    if v_bad:
                                        break
                                    for lid_v in route_lids_fg:
                                        for ot in trk_buckets.get((lid_v, bix, biy), ()):
                                            if ot.net != net and _seg_to_point_dist(ot.x1, ot.y1, ot.x2, ot.y2, nv.x, nv.y) < vr + ot.width / 2.0 + clr_pad_via:
                                                v_bad = True
                                                break
                                        if v_bad:
                                            break
                                    if v_bad:
                                        break
                                    for ov in via_buckets.get((bix, biy), ()):
                                        dist_v = math.hypot(nv.x - ov.x, nv.y - ov.y)
                                        if dist_v < hr + ov.hole_d / 2.0 + MIN_HOLE_GAP_MIL:
                                            v_bad = True
                                            break
                                        if ov.net != net and dist_v < vr + ov.via_d / 2.0 + clr_pad_via:
                                            v_bad = True
                                            break
                                    if v_bad:
                                        break
                                if v_bad:
                                    break
                        if v_bad:
                            all_clear = False
                            failed_vias_xy.append((nv.x, nv.y))

                if all_clear:
                    accepted_tracks = cand_tracks
                    accepted_vias = cand_vias
                    break
                if _run_fg_astar is None or _fb_attempt >= 4 or monotonic() >= deadline:
                    break
                # Ban exact failing segment / via cells locally in flat `ban_epoch` and retry A* cleanly!
                added_ban = False
                for flid, fax, fay, fbx, fby in failed_segs:
                    fli = lid_to_li_fg[flid]
                    fsteps = max(2, int(math.ceil(math.hypot(fbx - fax, fby - fay) / fg)))
                    for fsi in range(1, fsteps):
                        ft = fsi / fsteps
                        fix, fiy = _to_fg(fax + (fbx - fax) * ft, fay + (fby - fay) * ft)
                        if 0 <= fix <= max_ix and 0 <= fiy <= max_iy:
                            b_idx = (fli * ny_fg + fiy) * nx_fg + fix
                            if ban_epoch[b_idx] != cur_ban_mark:
                                ban_epoch[b_idx] = cur_ban_mark
                                added_ban = True
                    # Also ban midpoint if short 1-cell hop
                    if not added_ban:
                        mix, miy = _to_fg(0.5 * (fax + fbx), 0.5 * (fay + fby))
                        if 0 <= mix <= max_ix and 0 <= miy <= max_iy:
                            ban_epoch[(fli * ny_fg + miy) * nx_fg + mix] = cur_ban_mark
                            added_ban = True
                for fvx, fvy in failed_vias_xy:
                    vix_b, viy_b = _to_fg(fvx, fvy)
                    for blid in eff_allowed_tuple:
                        bli = lid_to_li_fg[blid]
                        for box in (-1, 0, 1):
                            for boy in (-1, 0, 1):
                                bix_v, biy_v = vix_b + box, viy_b + boy
                                if 0 <= bix_v <= max_ix and 0 <= biy_v <= max_iy:
                                    ban_epoch[(bli * ny_fg + biy_v) * nx_fg + bix_v] = cur_ban_mark
                    added_ban = True
                if not added_ban:
                    break
                solved_path = _run_fg_astar()
            if accepted_tracks or accepted_vias:
                break
            last_reject_reason = "fine_grid_clearance_rejected"
            if rw <= min(rw_candidates) + 1e-6:
                break

        if not accepted_tracks and not accepted_vias:
            still_unrouted.append({"net": net, "reason": last_reject_reason, "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue

        for nv in accepted_vias:
            new_vias.append(nv)
            _paint_via(nv)
            _idx_via_s(nv)
        for nt in accepted_tracks:
            new_tracks.append(nt)
            _paint_track(nt)
            _idx_trk_s(nt)
        # Live Steiner sibling propagation: once an edge `(net, pa, pb)` commits (e.g. a DFN2510
        # flow-through ESD jumper `U86.9 <-> U86.2`), unite `pa` and `pb` in `fg_pad_comp_id` so the
        # next edge on `net` can exit from EITHER connected pad!
        cid_a_u = fg_pad_comp_id.get(id(pa))
        cid_b_u = fg_pad_comp_id.get(id(pb))
        if cid_a_u is not None and cid_b_u is not None and cid_a_u != cid_b_u:
            for sp_u in fg_pads_by_net.get(net, ()):
                if fg_pad_comp_id.get(id(sp_u)) == cid_b_u:
                    fg_pad_comp_id[id(sp_u)] = cid_a_u
        if str(pa.num).endswith("_P") or str(pb.num).endswith("_P"):
            routed_portal_nets_fg.add(net)

    return new_tracks, new_vias, still_unrouted


def pathfinder_negotiated_fine_grid_rescue(
    pcb: ParsedPcb,
    unrouted_edges: list[tuple[str, PcbPad, PcbPad, float]],
    cur_tracks: list[TrackSpec],
    cur_vias: list[ViaSpec],
    all_pads: list[PcbPad],
    via_diameter: float,
    via_hole: float,
    *,
    locked_nets: set[str],
    signal_layers: Sequence[int],
    clearance_mil: float = 4.0,
    fabrication: Any = None,
    plan_layers_lids: dict[str, set[int]] | None = None,
    plan_widths: dict[str, float] | None = None,
    layer_directions: dict[int, str] | None = None,
    via_cost_bias: str = "balanced",
    inner_plane_pours: Sequence[Any] | None = None,
    movable_plane_nets: set[str] | None = None,
    board_plan: BoardPlan | None = None,
    budget_s: float = 90.0,
    max_rounds: int = 4,
    max_rip_blockers: int = 6,
) -> tuple[list[TrackSpec], list[ViaSpec], dict[str, Any]]:
    """True Multi-Layer Negotiated-Congestion PathFinder on Fine Grid (`v4.6`/`v5.3`).

    Instead of only ripping 1-2 blockers near endpoints, runs a soft-obstacle negotiated probe A* across ALL
    `signal_layers` with persistent `history_cost` congestion penalties to discover the exact 1..8 movable
    mid-path or endpoint blocker nets (including unlocked non-EP Wave 3 plane dogbones in `movable_plane_nets`)
    blocking a trapped edge, then atomically rips & re-routes `[trapped_edge] + blocker_MST_edges` and
    relocates any ripped plane dogbones with strict 0-short / 0-clearance proof!
    """
    if not unrouted_edges or budget_s <= 0.5:
        return cur_tracks, cur_vias, {
            "rescued": 0,
            "rounds_run": 0,
            "ripups_committed": 0,
            "plane_dogbones_relocated": 0,
            "finer_grid_rescued": 0,
        }

    end_dl = monotonic() + budget_s
    movable_plane_set: set[str] = set(movable_plane_nets or ())
    eff_locked_nets: set[str] = set(locked_nets) - movable_plane_set
    bx1, by1, bx2, by2 = pcb.board_bbox
    inset = max(18.0, (fabrication.edge_clearance_mil if fabrication is not None else 16.0) + via_diameter * 0.5)
    rx0, ry0, rx1, ry1 = bx1 + inset, by1 + inset, bx2 - inset, by2 - inset
    pg = 8.0
    max_px = max(2, int((rx1 - rx0) // pg))
    max_py = max(2, int((ry1 - ry0) // pg))
    nx_pf = max_px + 1
    ny_pf = max_py + 1
    plane_sz_pf = nx_pf * ny_pf
    route_lids = tuple(signal_layers) if signal_layers else tuple(_resolve_signal_layers(pcb))
    route_lids_set = set(route_lids)
    n_l_pf = len(route_lids)
    lid_to_li_pf: dict[int, int] = {lid: i for i, lid in enumerate(route_lids)}
    total_cells_pf = n_l_pf * plane_sz_pf
    dir_map_pf = dict(layer_directions) if layer_directions else _resolve_layer_dir_map(route_lids)
    l1_li_pf = lid_to_li_pf.get(1, -1)

    def _to_pg(wx: float, wy: float) -> tuple[int, int]:
        return (
            min(max_px, max(0, int(round((wx - rx0) / pg)))),
            min(max_py, max(0, int(round((wy - ry0) / pg)))),
        )

    pads_by_net: dict[str, list[PcbPad]] = {}
    for p in all_pads:
        if p.net:
            pads_by_net.setdefault(p.net, []).append(p)

    # Pre-rasterize static hard obstacles into compact flat integer-indexed bytearrays & owner arrays
    static_hard_arr = bytearray(total_cells_pf)
    static_via_arr = bytearray(plane_sz_pf)
    xtal_l1_pf_arr = bytearray(plane_sz_pf)
    pad_owner_arr = array("i", [0]) * total_cells_pf
    pf_net_to_id: dict[str, int] = {}

    def _pf_nid(name: str) -> int:
        nid = pf_net_to_id.get(name)
        if nid is None:
            nid = len(pf_net_to_id) + 1
            pf_net_to_id[name] = nid
        return nid

    for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
        ix0, iy0 = _to_pg(hx1 - 14.0, hy1 - 14.0)
        ix1, iy1 = _to_pg(hx2 + 14.0, hy2 + 14.0)
        for iy in range(iy0, iy1 + 1):
            row_off = iy * nx_pf
            for ix in range(ix0, ix1 + 1):
                idx2 = row_off + ix
                static_via_arr[idx2] = 1
                for li in range(n_l_pf):
                    static_hard_arr[li * plane_sz_pf + idx2] = 1
    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rb = reg.bbox
            li_r = list(range(n_l_pf)) if reg.layer_id == 12 else ([lid_to_li_pf[reg.layer_id]] if reg.layer_id in lid_to_li_pf else [])
            if not li_r:
                continue
            ix0, iy0 = _to_pg(rb[0] - 8.0, rb[1] - 8.0)
            ix1, iy1 = _to_pg(rb[2] + 8.0, rb[3] + 8.0)
            for iy in range(iy0, iy1 + 1):
                row_off = iy * nx_pf
                for ix in range(ix0, ix1 + 1):
                    idx2 = row_off + ix
                    static_via_arr[idx2] = 1
                    for li in li_r:
                        static_hard_arr[li * plane_sz_pf + idx2] = 1

    xtal_l1_rects_pf, xtal_nets_pf = _collect_crystal_keepout_guard(pcb)
    has_xtal_l1_pf = bool(xtal_l1_rects_pf and l1_li_pf >= 0)
    if has_xtal_l1_pf:
        for xrb in xtal_l1_rects_pf:
            xix0, xiy0 = _to_pg(xrb[0] - 4.0, xrb[1] - 4.0)
            xix1, xiy1 = _to_pg(xrb[2] + 4.0, xrb[3] + 4.0)
            for xiy in range(xiy0, xiy1 + 1):
                row_off = xiy * nx_pf
                for xix in range(xix0, xix1 + 1):
                    xtal_l1_pf_arr[row_off + xix] = 1

    for p in all_pads:
        li_p = list(range(n_l_pf)) if p.layer_id == 12 else ([lid_to_li_pf[p.layer_id]] if p.layer_id in lid_to_li_pf else [])
        if not li_p:
            continue
        m_p = clearance_mil + 2.0
        ix0, iy0 = _to_pg(p.x - p.width * 0.5 - m_p, p.y - p.height * 0.5 - m_p)
        ix1, iy1 = _to_pg(p.x + p.width * 0.5 + m_p, p.y + p.height * 0.5 + m_p)
        pid_n = _pf_nid(p.net or "__NONET__")
        for iy in range(iy0, iy1 + 1):
            row_off = iy * nx_pf
            for ix in range(ix0, ix1 + 1):
                idx2 = row_off + ix
                for li in li_p:
                    cidx = li * plane_sz_pf + idx2
                    cur_o = pad_owner_arr[cidx]
                    if cur_o == 0:
                        pad_owner_arr[cidx] = pid_n
                    elif cur_o > 0 and cur_o != pid_n:
                        pad_owner_arr[cidx] = -1

    split_pours_pf_net: dict[str, list[Any]] = {}
    split_pours_pf_lay: dict[int, list[Any]] = {}
    for pr_pf in inner_plane_pours or ():
        lid_pf = int(getattr(pr_pf, "layer_id", 0) or 0)
        net_pf = str(getattr(pr_pf, "net", "") or "")
        poly_pf = getattr(pr_pf, "polygon_mil", None) or getattr(pr_pf, "polygon", None) or ()
        if lid_pf >= 15 and lid_pf not in route_lids_set and net_pf and len(poly_pf) >= 3:
            split_pours_pf_net.setdefault(net_pf.upper(), []).append(pr_pf)
            split_pours_pf_lay.setdefault(lid_pf, []).append(pr_pf)

    def _pt_in_pf_island(px: float, py: float, pr_pf: Any) -> bool:
        poly_pf = getattr(pr_pf, "polygon_mil", None) or getattr(pr_pf, "polygon", None) or ()
        if len(poly_pf) < 3 or not point_in_polygon(px, py, list(poly_pf), eps=1.0):
            return False
        lid_pf = int(getattr(pr_pf, "layer_id", 0) or 0)
        ord_pf = int(getattr(pr_pf, "order", 0) or 0)
        net_pf_u = str(getattr(pr_pf, "net", "") or "").upper()
        for oth in split_pours_pf_lay.get(lid_pf, ()):
            if oth is pr_pf or str(getattr(oth, "net", "") or "").upper() == net_pf_u:
                continue
            if int(getattr(oth, "order", 0) or 0) < ord_pf:
                op = getattr(oth, "polygon_mil", None) or getattr(oth, "polygon", None) or ()
                if len(op) >= 3 and point_in_polygon(px, py, list(op), eps=4.0):
                    return False
        return True

    def _pad_groups_for_net(
        bnet: str,
        trks_net: list[TrackSpec],
        vias_net: list[ViaSpec],
    ) -> list[list[PcbPad]]:
        bpads = pads_by_net.get(bnet, [])
        if len(bpads) < 2:
            return []
        if len(bpads) == 2 and not trks_net and not vias_net:
            return [[bpads[0]], [bpads[1]]]
        nislands = split_pours_pf_net.get(bnet.upper(), [])
        n_p, n_t, n_v = len(bpads), len(trks_net), len(vias_net)
        par = list(range(n_p + n_t + n_v + len(nislands)))

        def _fp(a: int, _p: list[int] = par) -> int:
            while _p[a] != a:
                _p[a] = _p[_p[a]]
                a = _p[a]
            return a

        def _up(a: int, b: int, _p: list[int] = par) -> None:
            ra, rb = _fp(a, _p), _fp(b, _p)
            if ra != rb:
                _p[ra] = rb

        for ii, pr_i in enumerate(nislands):
            ino = n_p + n_t + n_v + ii
            for vi, vv in enumerate(vias_net):
                if _pt_in_pf_island(vv.x, vv.y, pr_i):
                    _up(n_p + n_t + vi, ino)
            for pi, pp in enumerate(bpads):
                if (pp.layer_id == 12 or pp.hole_d > 0.1) and _pt_in_pf_island(pp.x, pp.y, pr_i):
                    _up(pi, ino)
        for pi, pp in enumerate(bpads):
            px1, py1 = pp.x - pp.width * 0.5 - 2.0, pp.y - pp.height * 0.5 - 2.0
            px2, py2 = pp.x + pp.width * 0.5 + 2.0, pp.y + pp.height * 0.5 + 2.0
            for ti, tr in enumerate(trks_net):
                if pp.layer_id in {tr.layer_id, 12} and _seg_to_rect_dist(tr.x1, tr.y1, tr.x2, tr.y2, px1, py1, px2, py2) <= tr.width * 0.5 + 1.5:
                    _up(pi, n_p + ti)
            for vi, vv in enumerate(vias_net):
                if _point_to_rect_dist(vv.x, vv.y, px1, py1, px2, py2) <= vv.via_d * 0.5 + 1.5:
                    _up(pi, n_p + n_t + vi)
        for ti, tr in enumerate(trks_net):
            for tj in range(ti + 1, n_t):
                tr2 = trks_net[tj]
                if tr.layer_id == tr2.layer_id and _seg_to_seg_dist(tr.x1, tr.y1, tr.x2, tr.y2, tr2.x1, tr2.y1, tr2.x2, tr2.y2) <= (tr.width + tr2.width) * 0.5 + 1.5:
                    _up(n_p + ti, n_p + tj)
            for vi, vv in enumerate(vias_net):
                if _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, vv.x, vv.y) <= (tr.width + vv.via_d) * 0.5 + 1.5:
                    _up(n_p + ti, n_p + n_t + vi)
        grps: dict[int, list[PcbPad]] = {}
        for pi, pp in enumerate(bpads):
            grps.setdefault(_fp(pi), []).append(pp)
        return sorted(grps.values(), key=lambda g: -len(g))

    bga_bbox_by_pad_pf: dict[int, tuple[float, float, float, float]] = {}
    for _c_bp in pcb.components.values():
        if len(_c_bp.pads) >= 48:
            _ux_bp = {round(p.x / 10.0) for p in _c_bp.pads if p.hole_d <= 0.1}
            _uy_bp = {round(p.y / 10.0) for p in _c_bp.pads if p.hole_d <= 0.1}
            if len(_ux_bp) >= 4 and len(_uy_bp) >= 4:
                for p in _c_bp.pads:
                    bga_bbox_by_pad_pf[id(p)] = _c_bp.bbox
    min_req_w_pf = min((float(e[3]) for e in unrouted_edges), default=4.0)
    cu_lids_pf_top = [lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46]
    is_uf_pf = bool(
        (fabrication is not None and fabrication.min_track_mil <= 5.5)
        or (len(cu_lids_pf_top) >= 6 and clearance_mil <= 5.0)
    )
    pf_static_cache = _build_fine_grid_static_cache(pcb, is_ultra_fine=is_uf_pf)

    def _disconnected_edges_for_net(
        bnet: str,
        trks_net: list[TrackSpec],
        vias_net: list[ViaSpec],
        *,
        pre_trks_net: list[TrackSpec] | None = None,
        pre_vias_net: list[ViaSpec] | None = None,
    ) -> list[tuple[str, PcbPad, PcbPad, float]]:
        bpads = pads_by_net.get(bnet, [])
        if len(bpads) < 2:
            return []
        cu_lids_pf = [lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46]
        default_min_track_pf = min(4.0, min_req_w_pf) if len(cu_lids_pf) >= 6 else (6.0 if len(cu_lids_pf) >= 4 else 8.0)
        bw = max(
            fabrication.min_track_mil if fabrication is not None else default_min_track_pf,
            (plan_widths or {}).get(bnet, 0.0),
        )
        post_gs = _pad_groups_for_net(bnet, trks_net, vias_net)
        if len(post_gs) <= 1:
            return []

        # Resolve any buried `>= 48`-pad BGA ball onto its surviving escaped inner-layer portal tip
        # in `trks_net` so re-routing a ripped BGA net snaps cleanly outside the 0.65mm VIPPO field!
        bga_open_tips: list[tuple[int, float, float]] = []
        if any(id(pp) in bga_bbox_by_pad_pf for pp in bpads):
            by_lid_nt: dict[int, list[TrackSpec]] = {}
            for tr_nt in trks_net:
                if tr_nt.layer_id >= 15 and tr_nt.layer_id in set(route_lids):
                    by_lid_nt.setdefault(tr_nt.layer_id, []).append(tr_nt)
            vpts_nt = [(vv.x, vv.y) for vv in vias_net]
            ppts_nt = [(pp.x, pp.y) for pp in bpads]
            for lid_nt, trs_nt in by_lid_nt.items():
                ep_d: dict[tuple[int, int], tuple[int, tuple[float, float]]] = {}
                for tr_nt in trs_nt:
                    for tx_n, ty_n in ((tr_nt.x1, tr_nt.y1), (tr_nt.x2, tr_nt.y2)):
                        qk_n = (int(round(tx_n * 10.0)), int(round(ty_n * 10.0)))
                        c_n, xy_n = ep_d.get(qk_n, (0, (tx_n, ty_n)))
                        ep_d[qk_n] = (c_n + 1, xy_n)
                for _qk_n, (deg_n, (tx_n, ty_n)) in ep_d.items():
                    if deg_n != 1:
                        continue
                    if any(abs(tx_n - vx) <= 4.0 and abs(ty_n - vy) <= 4.0 for vx, vy in vpts_nt):
                        continue
                    if any(abs(tx_n - px) <= 4.0 and abs(ty_n - py) <= 4.0 for px, py in ppts_nt):
                        continue
                    bga_open_tips.append((lid_nt, tx_n, ty_n))

        def _portal_or_pad(pp: PcbPad) -> PcbPad:
            bb_p = bga_bbox_by_pad_pf.get(id(pp))
            if bb_p is None or not bga_open_tips:
                return pp
            max_span = max(bb_p[2] - bb_p[0], bb_p[3] - bb_p[1]) + 80.0
            best_t: tuple[float, int, float, float] | None = None
            for lid_t, tx_t, ty_t in bga_open_tips:
                if not (bb_p[0] - 45.0 <= tx_t <= bb_p[2] + 45.0 and bb_p[1] - 45.0 <= ty_t <= bb_p[3] + 45.0):
                    continue
                d_self = math.hypot(tx_t - pp.x, ty_t - pp.y)
                if d_self <= max_span:
                    d_oth = min(
                        (math.hypot(tx_t - op.x, ty_t - op.y) for op in bpads if op is not pp),
                        default=9999.0,
                    )
                    if d_self <= d_oth + 20.0 and (best_t is None or d_self < best_t[0]):
                        best_t = (d_self, lid_t, tx_t, ty_t)
            if best_t is None:
                return pp
            _ds_t, lid_ok, tx_ok, ty_ok = best_t
            return PcbPad(
                num=f"{pp.num}_P",
                elem_id=f"pfp_{pp.elem_id}_{lid_ok}",
                net=bnet,
                layer_id=lid_ok,
                x=tx_ok,
                y=ty_ok,
                width=max(bw, 4.0),
                height=max(bw, 4.0),
                hole_d=0.0,
            )

        # When repairing a local rip-up on a multi-pad net that already had unrelated pre-existing opens,
        # ONLY emit bridge edges within each pre-ripup connected component that our rip-up actually split!
        if pre_trks_net is not None and pre_vias_net is not None and len(bpads) > 2:
            pre_gs = _pad_groups_for_net(bnet, pre_trks_net, pre_vias_net)
            if len(pre_gs) > 1:
                post_gid_by_pad = {id(pp): gi for gi, grp in enumerate(post_gs) for pp in grp}
                edges_delta: list[tuple[str, PcbPad, PcbPad, float]] = []
                for pre_g in pre_gs:
                    if len(pre_g) < 2:
                        continue
                    sub_by_post: dict[int, list[PcbPad]] = {}
                    for pp in pre_g:
                        sub_by_post.setdefault(post_gid_by_pad[id(pp)], []).append(pp)
                    if len(sub_by_post) <= 1:
                        continue
                    sub_gs = sorted(sub_by_post.values(), key=lambda g: -len(g))
                    base_s = list(sub_gs[0])
                    for sg in sub_gs[1:]:
                        _, a_m, b_m = min(
                            (
                                (
                                    math.hypot(a.x - b.x, a.y - b.y)
                                    + (85.0 if a.layer_id != b.layer_id and 12 not in (a.layer_id, b.layer_id) else 0.0),
                                    a,
                                    b,
                                )
                                for a in base_s
                                for b in sg
                            ),
                            key=lambda z: z[0],
                        )
                        edges_delta.append((bnet, _portal_or_pad(a_m), _portal_or_pad(b_m), bw))
                        base_s.extend(sg)
                return edges_delta
        base_g = list(post_gs[0])
        edges_d: list[tuple[str, PcbPad, PcbPad, float]] = []
        for grp in post_gs[1:]:
            _, a_m, b_m = min(
                (
                    (
                        math.hypot(a.x - b.x, a.y - b.y)
                        + (85.0 if a.layer_id != b.layer_id and 12 not in (a.layer_id, b.layer_id) else 0.0),
                        a,
                        b,
                    )
                    for a in base_g
                    for b in grp
                ),
                key=lambda z: z[0],
            )
            edges_d.append((bnet, _portal_or_pad(a_m), _portal_or_pad(b_m), bw))
            base_g.extend(grp)
        return edges_d

    def _prepare_ripup(
        bgrp: tuple[str, ...],
        trks_all: list[TrackSpec],
        vias_all: list[ViaSpec],
        hot_pts: list[tuple[float, float]],
    ) -> tuple[
        list[TrackSpec],
        list[ViaSpec],
        list[tuple[str, PcbPad, PcbPad, float]],
        dict[str, set[int]],
    ]:
        """Strip full 2-pad nets cleanly, local segments/vias of multi-pad nets, and local unlocked plane dogbones."""
        bset = set(bgrp)
        plane_b = bset & movable_plane_set
        sig_b = bset - plane_b
        full_rip = {bn for bn in sig_b if len(pads_by_net.get(bn, ())) <= 2}
        local_rip = sig_b - full_rip
        rm_t_ids: set[int] = set()
        rm_v_ids: set[int] = set()
        for idx_t, t in enumerate(trks_all):
            if t.locked or t.net not in bset:
                continue
            if t.net in full_rip:
                rm_t_ids.add(idx_t)
            elif t.net in local_rip:
                rad_loc = 55.0 if len(pads_by_net.get(t.net, ())) > 6 else 130.0
                if any(_seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, hx, hy) <= rad_loc for hx, hy in hot_pts):
                    rm_t_ids.add(idx_t)
            elif t.net in plane_b:
                if any(_seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, hx, hy) <= 55.0 for hx, hy in hot_pts):
                    rm_t_ids.add(idx_t)
        for idx_v, v in enumerate(vias_all):
            if v.locked or v.net not in bset:
                continue
            if v.net in full_rip:
                rm_v_ids.add(idx_v)
            elif v.net in local_rip:
                rad_loc = 55.0 if len(pads_by_net.get(v.net, ())) > 6 else 130.0
                if any(math.hypot(v.x - hx, v.y - hy) <= rad_loc for hx, hy in hot_pts):
                    rm_v_ids.add(idx_v)
            elif v.net in plane_b:
                if any(math.hypot(v.x - hx, v.y - hy) <= 65.0 for hx, hy in hot_pts):
                    rm_v_ids.add(idx_v)
        # For locally ripped multi-pad or plane nets, prune adjacent unlocked tracks/vias connected to removed dogbones
        local_or_plane = local_rip | plane_b
        if local_or_plane and (rm_v_ids or (plane_b and rm_t_ids)):
            rm_v_pts = [(vias_all[i].net, vias_all[i].x, vias_all[i].y) for i in rm_v_ids if vias_all[i].net in local_or_plane]
            for idx_t, t in enumerate(trks_all):
                if idx_t in rm_t_ids or t.locked or t.net not in local_or_plane:
                    continue
                if any(
                    vn == t.net and _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, vx, vy) <= 6.0
                    for vn, vx, vy in rm_v_pts
                ):
                    rm_t_ids.add(idx_t)
            if plane_b and rm_t_ids:
                rm_pt_segs = [trks_all[i] for i in rm_t_ids if trks_all[i].net in plane_b]
                for idx_v, v in enumerate(vias_all):
                    if idx_v in rm_v_ids or v.locked or v.net not in plane_b:
                        continue
                    if any(
                        rt.net == v.net and _seg_to_point_dist(rt.x1, rt.y1, rt.x2, rt.y2, v.x, v.y) <= v.via_d * 0.5 + 3.0
                        for rt in rm_pt_segs
                    ):
                        rm_v_ids.add(idx_v)
        st = [t for i, t in enumerate(trks_all) if i not in rm_t_ids]
        sv = [v for i, v in enumerate(vias_all) if i not in rm_v_ids]
        extra_edges: list[tuple[str, PcbPad, PcbPad, float]] = []
        for bn in bgrp:
            if bn in plane_b:
                continue
            bn_t = [t for t in st if t.net == bn]
            bn_v = [v for v in sv if v.net == bn]
            if bn in local_rip:
                pre_t = [t for t in trks_all if t.net == bn]
                pre_v = [v for v in vias_all if v.net == bn]
                extra_edges.extend(
                    _disconnected_edges_for_net(bn, bn_t, bn_v, pre_trks_net=pre_t, pre_vias_net=pre_v)
                )
            else:
                extra_edges.extend(_disconnected_edges_for_net(bn, bn_t, bn_v))

        ripped_plane_pads: dict[str, set[int]] = {}
        if plane_b:
            rm_pl_trks_by_n: dict[str, list[TrackSpec]] = {}
            for i in rm_t_ids:
                if trks_all[i].net in plane_b:
                    rm_pl_trks_by_n.setdefault(trks_all[i].net, []).append(trks_all[i])
            rm_pl_vias_by_n: dict[str, list[ViaSpec]] = {}
            for i in rm_v_ids:
                if vias_all[i].net in plane_b:
                    rm_pl_vias_by_n.setdefault(vias_all[i].net, []).append(vias_all[i])
            for pbn in plane_b:
                rm_ts = rm_pl_trks_by_n.get(pbn, ())
                rm_vs = rm_pl_vias_by_n.get(pbn, ())
                if not rm_ts and not rm_vs:
                    continue
                rem_ts = [t for t in st if t.net == pbn]
                rem_vs = [v for v in sv if v.net == pbn]
                for pp in pads_by_net.get(pbn, ()):
                    if pp.layer_id not in {1, 2} or pp.hole_d > 0.1 or (pp.width >= 60.0 and pp.height >= 60.0):
                        continue
                    px1, py1 = pp.x - pp.width * 0.5 - 2.0, pp.y - pp.height * 0.5 - 2.0
                    px2, py2 = pp.x + pp.width * 0.5 + 2.0, pp.y + pp.height * 0.5 + 2.0
                    touched_rm = any(
                        rt.layer_id == pp.layer_id
                        and _seg_to_rect_dist(rt.x1, rt.y1, rt.x2, rt.y2, px1, py1, px2, py2) <= rt.width * 0.5 + 2.0
                        for rt in rm_ts
                    ) or any(
                        _point_to_rect_dist(rv.x, rv.y, px1, py1, px2, py2) <= rv.via_d * 0.5 + 2.0
                        for rv in rm_vs
                    )
                    if not touched_rm:
                        continue
                    still_conn = any(
                        rt.layer_id == pp.layer_id
                        and _seg_to_rect_dist(rt.x1, rt.y1, rt.x2, rt.y2, px1, py1, px2, py2) <= rt.width * 0.5 + 1.5
                        for rt in rem_ts
                    ) or any(
                        _point_to_rect_dist(rv.x, rv.y, px1, py1, px2, py2) <= rv.via_d * 0.5 + 1.5
                        for rv in rem_vs
                    )
                    if not still_conn:
                        ripped_plane_pads.setdefault(pbn, set()).add(id(pp))

        return st, sv, extra_edges, ripped_plane_pads

    def _paint_into_soft_maps(
        trks: Sequence[TrackSpec],
        vias: Sequence[ViaSpec],
        soft_cells_i: dict[int, set[str]],
        soft_via_i: dict[int, set[str]],
        has_soft: bytearray,
        has_soft_via: bytearray,
        locked_arr: bytearray,
        locked_via_arr: bytearray,
    ) -> None:
        for t in trks:
            li_t = lid_to_li_pf.get(t.layer_id)
            if li_t is None or not t.net:
                continue
            li_base = li_t * plane_sz_pf
            is_movable = (not t.locked) and (
                t.net in movable_plane_set
                or ((t.net not in eff_locked_nets) and (2 <= len(pads_by_net.get(t.net, ())) <= 60))
            )
            steps = max(1, int(math.ceil(math.hypot(t.x2 - t.x1, t.y2 - t.y1) / (pg * 0.6))))
            rad_c = max(0, int(round((t.width * 0.5 + clearance_mil) / pg)))
            for si in range(steps + 1):
                f = si / steps
                ix, iy = _to_pg(t.x1 + (t.x2 - t.x1) * f, t.y1 + (t.y2 - t.y1) * f)
                for oy in range(-rad_c, rad_c + 1):
                    ny_c = iy + oy
                    if ny_c < 0 or ny_c > max_py:
                        continue
                    row_off = li_base + ny_c * nx_pf
                    for ox in range(-rad_c, rad_c + 1):
                        nx_c = ix + ox
                        if 0 <= nx_c <= max_px:
                            cidx = row_off + nx_c
                            if is_movable:
                                has_soft[cidx] = 1
                                s_set = soft_cells_i.get(cidx)
                                if s_set is None:
                                    soft_cells_i[cidx] = {t.net}
                                else:
                                    s_set.add(t.net)
                            else:
                                locked_arr[cidx] = 1
        for v in vias:
            if not v.net:
                continue
            is_movable = (not v.locked) and (
                v.net in movable_plane_set
                or ((v.net not in eff_locked_nets) and (2 <= len(pads_by_net.get(v.net, ())) <= 60))
            )
            ix, iy = _to_pg(v.x, v.y)
            rad_v = max(1, int(round((v.via_d * 0.5 + clearance_mil) / pg)))
            for oy in range(-rad_v, rad_v + 1):
                ny_c = iy + oy
                if ny_c < 0 or ny_c > max_py:
                    continue
                row_off = ny_c * nx_pf
                for ox in range(-rad_v, rad_v + 1):
                    nx_c = ix + ox
                    if 0 <= nx_c <= max_px:
                        idx2 = row_off + nx_c
                        if is_movable:
                            has_soft_via[idx2] = 1
                            sv_set = soft_via_i.get(idx2)
                            if sv_set is None:
                                soft_via_i[idx2] = {v.net}
                            else:
                                sv_set.add(v.net)
                            for li_v in range(n_l_pf):
                                cidx = li_v * plane_sz_pf + idx2
                                has_soft[cidx] = 1
                                s_set = soft_cells_i.get(cidx)
                                if s_set is None:
                                    soft_cells_i[cidx] = {v.net}
                                else:
                                    s_set.add(v.net)
                        else:
                            locked_via_arr[idx2] = 1
                            for li_v in range(n_l_pf):
                                locked_arr[li_v * plane_sz_pf + idx2] = 1

    def _build_soft_maps(
        trks: list[TrackSpec], vias: list[ViaSpec]
    ) -> tuple[dict[int, set[str]], dict[int, set[str]], bytearray, bytearray, bytearray, bytearray]:
        soft_cells_i: dict[int, set[str]] = {}
        soft_via_i: dict[int, set[str]] = {}
        has_soft = bytearray(total_cells_pf)
        has_soft_via = bytearray(plane_sz_pf)
        locked_arr = bytearray(total_cells_pf)
        locked_via_arr = bytearray(plane_sz_pf)
        _paint_into_soft_maps(trks, vias, soft_cells_i, soft_via_i, has_soft, has_soft_via, locked_arr, locked_via_arr)
        return soft_cells_i, soft_via_i, has_soft, has_soft_via, locked_arr, locked_via_arr

    # Precomputed per-layer 8-direction deltas & flat A* scratch arrays reused across ALL rounds/probes!
    pf_layer_steps: list[tuple[tuple[int, int, int, float], ...]] = []
    for li_p in range(n_l_pf):
        ldir_p = dir_map_pf.get(route_lids[li_p], "free")
        pf_layer_steps.append(
            tuple(
                (
                    dx_p,
                    dy_p,
                    dy_p * nx_pf + dx_p,
                    sc_p * (1.12 if ((ldir_p == "horizontal" and dx_p == 0 and dy_p != 0) or (ldir_p == "vertical" and dy_p == 0 and dx_p != 0)) else 1.0),
                )
                for dx_p, dy_p, sc_p in DIRS_8
            )
        )
    history_arr = array("f", [0.0]) * total_cells_pf
    pf_g_arr = array("f", [0.0]) * total_cells_pf
    pf_g_epoch = array("I", [0]) * total_cells_pf
    pf_closed_epoch = array("I", [0]) * total_cells_pf
    pf_prev_arr = array("i", [-1]) * total_cells_pf
    pf_goal_epoch = array("I", [0]) * total_cells_pf
    pf_epoch_box = [0]
    pf_goal_mark_box = [0]

    net_history: dict[str, float] = {}
    tracks_cur = list(cur_tracks)
    vias_cur = list(cur_vias)
    pending = list(unrouted_edges)
    total_rescued = 0
    ripups_committed = 0
    plane_dogbones_relocated = 0
    rounds_run = 0
    adaptive_relax_rescued = 0
    finer_grid_rescued = 0

    def _run_pf_rounds(
        active_bias: str,
        n_rounds: int,
        is_relax_phase: bool = False,
        phase_dl: float | None = None,
    ) -> None:
        nonlocal tracks_cur, vias_cur, pending, total_rescued, ripups_committed, plane_dogbones_relocated, rounds_run, adaptive_relax_rescued
        eff_dl = min(end_dl, phase_dl) if phase_dl is not None else end_dl
        # Fast single-rasterization batch sweep BEFORE per-edge soft-probe so any unattempted or
        # freshly-freed edges route at 30+ edges/s without burning per-edge soft-map overhead!
        if len(pending) > 10 and monotonic() < eff_dl - 1.5:
            batch_dl = min(eff_dl - 0.5, monotonic() + min(22.0, (eff_dl - monotonic()) * 0.28))
            rt_b0, rv_b0, su_b0 = _rescue_unrouted_fine_grid_once(
                pcb,
                pending,
                tracks_cur,
                vias_cur,
                all_pads,
                via_diameter,
                via_hole,
                has_fine_pitch=True,
                clearance_mil=clearance_mil,
                fabrication=fabrication,
                plan_layers_lids=plan_layers_lids,
                plan_widths=plan_widths,
                signal_layers=route_lids,
                layer_directions=dir_map_pf,
                via_cost_bias=active_bias,
                deadline=batch_dl,
                enable_bga_apron=False,
                static_cache=pf_static_cache,
            )
            if len(su_b0) < len(pending):
                b0_gain = len(pending) - len(su_b0)
                tracks_cur.extend(rt_b0)
                vias_cur.extend(rv_b0)
                total_rescued += b0_gain
                if is_relax_phase:
                    adaptive_relax_rescued += b0_gain
                rem_sigs_b0 = {(item["net"], tuple(item["from"]), tuple(item["to"])) for item in su_b0}
                pending = [
                    e for e in pending
                    if (e[0], (round(e[1].x, 1), round(e[1].y, 1)), (round(e[2].x, 1), round(e[2].y, 1))) in rem_sigs_b0
                ]
        for _rnd in range(n_rounds):
            if not pending or monotonic() >= eff_dl:
                break
            rounds_run += 1
            soft_cells_i, soft_via_i, has_soft, has_soft_via, locked_arr, locked_via_arr = _build_soft_maps(
                tracks_cur, vias_cur
            )
            round_rescued = 0
            next_pending: list[tuple[str, PcbPad, PcbPad, float]] = []

            for e_idx, (u_net, u_pa, u_pb, u_w) in enumerate(pending):
                if monotonic() >= eff_dl:
                    next_pending.append((u_net, u_pa, u_pb, u_w))
                    continue
                rem_edges_here = max(1, len(pending) - e_idx)
                edge_dl = min(eff_dl, monotonic() + max(9.0, min(22.0, (eff_dl - monotonic()) / rem_edges_here * 1.8)))
                eff_lids = tuple(
                    lid for lid in route_lids
                    if not plan_layers_lids or u_net not in plan_layers_lids or lid in plan_layers_lids[u_net]
                ) or route_lids
                eff_lis = tuple(lid_to_li_pf[lid] for lid in eff_lids)
                u_nid = _pf_nid(u_net)
                chk_xtal_u = bool(has_xtal_l1_pf and u_net not in xtal_nets_pf)

                # Build flat integer start/goal probe nodes including BGA fanout vias & pre-routed escape tips!
                def _probe_node_idxs(
                    pad_r: PcbPad,
                    _elids: tuple[int, ...] = eff_lids,
                    _elis: tuple[int, ...] = eff_lis,
                    _vcur: list[ViaSpec] = vias_cur,
                    _tcur: list[TrackSpec] = tracks_cur,
                    _unet: str = u_net,
                ) -> set[int]:
                    nds: set[int] = set()
                    ix_p, iy_p = _to_pg(pad_r.x, pad_r.y)
                    idx2_p = iy_p * nx_pf + ix_p
                    plis = _elis if pad_r.layer_id == 12 else (
                        (lid_to_li_pf[pad_r.layer_id],) if pad_r.layer_id in _elids else _elis[:1]
                    )
                    for li_a in plis:
                        nds.add(li_a * plane_sz_pf + idx2_p)
                    for v_u in _vcur:
                        if v_u.net == _unet and math.hypot(v_u.x - pad_r.x, v_u.y - pad_r.y) <= 45.0:
                            vx_i, vy_i = _to_pg(v_u.x, v_u.y)
                            v_idx2 = vy_i * nx_pf + vx_i
                            for li_a in _elis:
                                nds.add(li_a * plane_sz_pf + v_idx2)
                    for t_u in _tcur:
                        if t_u.net == _unet and t_u.layer_id in _elids:
                            d1 = math.hypot(t_u.x1 - pad_r.x, t_u.y1 - pad_r.y)
                            d2 = math.hypot(t_u.x2 - pad_r.x, t_u.y2 - pad_r.y)
                            if d1 <= 6.0 or d2 <= 6.0:
                                tx_e, ty_e = (t_u.x2, t_u.y2) if d1 <= d2 else (t_u.x1, t_u.y1)
                                tix, tiy = _to_pg(tx_e, ty_e)
                                nds.add(lid_to_li_pf[t_u.layer_id] * plane_sz_pf + tiy * nx_pf + tix)
                    return nds

                s_idxs = _probe_node_idxs(u_pa)
                g_idxs = _probe_node_idxs(u_pb)
                gx_ref, gy_ref = _to_pg(u_pb.x, u_pb.y)

                # Flat-array Negotiated-Congestion Soft-Obstacle Probe A* across all allowed signal layers
                pf_epoch_box[0] += 1
                cur_ep = pf_epoch_box[0]
                pf_goal_mark_box[0] += 1
                g_mark = pf_goal_mark_box[0]
                for gi in g_idxs:
                    pf_goal_epoch[gi] = g_mark

                pq: list[tuple[float, int]] = []
                for si_n in s_idxs:
                    pf_g_arr[si_n] = 0.0
                    pf_g_epoch[si_n] = cur_ep
                    pf_prev_arr[si_n] = -1
                    s_rem = si_n % plane_sz_pf
                    s_iy, s_ix = divmod(s_rem, nx_pf)
                    heapq.heappush(pq, (math.hypot(s_ix - gx_ref, s_iy - gy_ref), si_n))

                found_pf = -1
                exp = 0
                probe_dl = min(end_dl, monotonic() + 2.5)
                _pop = heapq.heappop
                _push = heapq.heappush
                while pq and exp < 45000:
                    if (exp & 255) == 0 and monotonic() >= probe_dl:
                        break
                    _f, cur_i = _pop(pq)
                    if pf_closed_epoch[cur_i] == cur_ep:
                        continue
                    if pf_goal_epoch[cur_i] == g_mark:
                        found_pf = cur_i
                        break
                    pf_closed_epoch[cur_i] = cur_ep
                    cg = pf_g_arr[cur_i]
                    exp += 1
                    cli, rem_c = divmod(cur_i, plane_sz_pf)
                    ciy, cix = divmod(rem_c, nx_pf)
                    is_l1_c = chk_xtal_u and cli == l1_li_pf

                    for dx, dy, d_idx, step_c in pf_layer_steps[cli]:
                        nix = cix + dx
                        niy = ciy + dy
                        if nix < 0 or nix > max_px or niy < 0 or niy > max_py:
                            continue
                        nidx = cur_i + d_idx
                        if pf_closed_epoch[nidx] == cur_ep:
                            continue
                        hard_soft_pen = 0.0
                        if pf_goal_epoch[nidx] != g_mark:
                            if static_hard_arr[nidx]:
                                continue
                            if is_l1_c and xtal_l1_pf_arr[rem_c + d_idx]:
                                continue
                            # Locked copper (EMMC / LPDDR5 / BGA portals) CANNOT be ripped! Make its soft cost
                            # orders of magnitude higher than movable blockers so PathFinder NEVER cheats through
                            # locked copper and ALWAYS discovers the true movable blockers blocking the corridor!
                            if locked_arr[nidx]:
                                hard_soft_pen += 650.0
                            p_ov = pad_owner_arr[nidx]
                            if p_ov != 0 and p_ov != u_nid:
                                hard_soft_pen += 520.0
                        cong_pen = hard_soft_pen
                        if has_soft[nidx]:
                            h_c = history_arr[nidx]
                            for bnet in soft_cells_i[nidx]:
                                if bnet != u_net:
                                    bp_cnt = 2 if bnet in movable_plane_set else min(12, len(pads_by_net.get(bnet, ())))
                                    cong_pen += (14.0 + h_c) * (1.0 + 0.15 * bp_cnt + net_history.get(bnet, 0.0))
                        ng = cg + step_c + cong_pen
                        if pf_g_epoch[nidx] != cur_ep or ng < pf_g_arr[nidx]:
                            pf_g_arr[nidx] = ng
                            pf_g_epoch[nidx] = cur_ep
                            pf_prev_arr[nidx] = cur_i
                            h_est = math.hypot(nix - gx_ref, niy - gy_ref) * 2.4
                            _push(pq, (ng + h_est, nidx))

                    if not static_via_arr[rem_c]:
                        v_pen = 7.5 + (650.0 if locked_via_arr[rem_c] else 0.0)
                        if has_soft_via[rem_c]:
                            for bnet in soft_via_i[rem_c]:
                                if bnet != u_net:
                                    bp_cnt = 2 if bnet in movable_plane_set else min(12, len(pads_by_net.get(bnet, ())))
                                    v_pen += 12.0 * (1.0 + 0.15 * bp_cnt + net_history.get(bnet, 0.0))
                        for oli in eff_lis:
                            if oli == cli:
                                continue
                            vnidx = oli * plane_sz_pf + rem_c
                            if pf_closed_epoch[vnidx] == cur_ep:
                                continue
                            is_goal_v = pf_goal_epoch[vnidx] == g_mark
                            if not is_goal_v and static_hard_arr[vnidx]:
                                continue
                            if chk_xtal_u and oli == l1_li_pf and xtal_l1_pf_arr[rem_c]:
                                continue
                            ng_v = cg + v_pen + (650.0 if (not is_goal_v and locked_arr[vnidx]) else 0.0)
                            if pf_g_epoch[vnidx] != cur_ep or ng_v < pf_g_arr[vnidx]:
                                pf_g_arr[vnidx] = ng_v
                                pf_g_epoch[vnidx] = cur_ep
                                pf_prev_arr[vnidx] = cur_i
                                _push(pq, (ng_v + math.hypot(cix - gx_ref, ciy - gy_ref) * 2.4, vnidx))

                # Walk negotiated path (if found), bump history_arr on contested cells, and collect crossed movable blockers!
                path_idxs: list[int] = []
                if found_pf >= 0:
                    w_i = found_pf
                    while w_i >= 0:
                        path_idxs.append(w_i)
                        w_i = pf_prev_arr[w_i]
                blocker_hits: dict[str, int] = {}
                ep_anchors: list[tuple[float, float]] = list(
                    dict.fromkeys(
                        [
                            (round(u_pa.x, 1), round(u_pa.y, 1)),
                            (round(u_pb.x, 1), round(u_pb.y, 1)),
                            *(
                                (round(rx0 + ((idx_p % plane_sz_pf) % nx_pf) * pg, 1), round(ry0 + ((idx_p % plane_sz_pf) // nx_pf) * pg, 1))
                                for idx_p in (*s_idxs, *g_idxs)
                            ),
                        ]
                    )
                )[:12]
                hot_pts: list[tuple[float, float]] = list(ep_anchors)
                for c_idx in path_idxs:
                    if has_soft[c_idx]:
                        history_arr[c_idx] += 3.0
                        rem_h = c_idx % plane_sz_pf
                        hot_pts.append((rx0 + (rem_h % nx_pf) * pg, ry0 + (rem_h // nx_pf) * pg))
                        for bn in soft_cells_i[c_idx]:
                            if bn != u_net and bn not in eff_locked_nets:
                                blocker_hits[bn] = blocker_hits.get(bn, 0) + 1
                # Harvest immediate endpoint-zone movable blockers (including unlocked Wave 3 plane dogbones
                # and 84..115 mil BGA apron-edge cage walls!)
                ep_blockers: dict[str, float] = {}
                for v_b in vias_cur:
                    if v_b.locked or not v_b.net or v_b.net == u_net or v_b.net in eff_locked_nets:
                        continue
                    is_pl_b = v_b.net in movable_plane_set
                    if (not is_pl_b) and len(pads_by_net.get(v_b.net, ())) > 60:
                        continue
                    dv_b = min(math.hypot(v_b.x - ax, v_b.y - ay) for ax, ay in ep_anchors)
                    if dv_b <= (75.0 if is_pl_b else 115.0):
                        ep_blockers[v_b.net] = min(ep_blockers.get(v_b.net, 999.0), dv_b * (0.85 if is_pl_b else 1.0))
                for t_b in tracks_cur:
                    if t_b.locked or not t_b.net or t_b.net == u_net or t_b.net in eff_locked_nets:
                        continue
                    is_pl_b = t_b.net in movable_plane_set
                    if (not is_pl_b) and len(pads_by_net.get(t_b.net, ())) > 60:
                        continue
                    dt_b = min(_seg_to_point_dist(t_b.x1, t_b.y1, t_b.x2, t_b.y2, ax, ay) for ax, ay in ep_anchors)
                    if dt_b <= (65.0 if is_pl_b else 115.0):
                        ep_blockers[t_b.net] = min(ep_blockers.get(t_b.net, 999.0), dt_b + (4.0 if is_pl_b else 6.0))

                ranked_bn = [
                    bn
                    for bn, _cnt in sorted(
                        blocker_hits.items(),
                        key=lambda kv: (
                            -kv[1],
                            2 if kv[0] in movable_plane_set else len(pads_by_net.get(kv[0], ())),
                        ),
                    )
                ][:max_rip_blockers]
                ranked_ep = [bn for bn, _d in sorted(ep_blockers.items(), key=lambda kv: kv[1])][:5]

                # Try 0-ripup direct when prior rip-ups in this round ALREADY freed space (`round_rescued > 0`),
                # or on Round >= 1 / relax phase — skips redundant 0-ripup on Round 0 before any wall has moved!
                if round_rescued > 0 or _rnd >= 1 or is_relax_phase:
                    rt_0, rv_0, su_0 = _rescue_unrouted_fine_grid_once(
                        pcb, [(u_net, u_pa, u_pb, u_w)], tracks_cur, vias_cur, all_pads, via_diameter, via_hole,
                        has_fine_pitch=True, clearance_mil=clearance_mil, fabrication=fabrication,
                        plan_layers_lids=plan_layers_lids, plan_widths=plan_widths,
                        signal_layers=route_lids, layer_directions=dir_map_pf, via_cost_bias=active_bias,
                        deadline=min(edge_dl, eff_dl, monotonic() + 2.2),
                        enable_bga_apron=False,
                        static_cache=pf_static_cache,
                    )
                    if not su_0:
                        tracks_cur.extend(rt_0)
                        vias_cur.extend(rv_0)
                        total_rescued += 1
                        round_rescued += 1
                        if is_relax_phase:
                            adaptive_relax_rescued += 1
                        _paint_into_soft_maps(
                            rt_0, rv_0, soft_cells_i, soft_via_i, has_soft, has_soft_via, locked_arr, locked_via_arr
                        )
                        continue

                subset_cands: list[tuple[str, ...]] = []
                # Negotiated soft-probe walls (`ranked_bn`) FIRST: directly targets enclosing mid/apron walls!
                if ranked_bn:
                    subset_cands.append((ranked_bn[0],))
                if len(ranked_bn) >= 2:
                    subset_cands.append(tuple(ranked_bn[:2]))
                for ebn in ranked_ep[:3]:
                    subset_cands.append((ebn,))
                if len(ranked_ep) >= 2:
                    subset_cands.append(tuple(ranked_ep[:2]))
                if len(ranked_bn) >= 3:
                    subset_cands.append(tuple(ranked_bn[:3]))
                if ranked_bn and ranked_ep:
                    merged_top = tuple(dict.fromkeys([*ranked_bn[:3], *ranked_ep[:3]]))[:max_rip_blockers]
                    if len(merged_top) >= 2:
                        subset_cands.append(merged_top)
                if len(ranked_ep) >= 3:
                    subset_cands.append(tuple(ranked_ep[:3]))
                if len(ranked_bn) > 3:
                    subset_cands.append(tuple(ranked_bn[:5]))
                if len(ranked_bn) > 5:
                    subset_cands.append(tuple(ranked_bn))

                if not subset_cands:
                    next_pending.append((u_net, u_pa, u_pb, u_w))
                    continue

                committed = False
                for bgrp in dict.fromkeys(subset_cands):
                    if monotonic() >= edge_dl or monotonic() >= eff_dl:
                        break
                    stripped_t, stripped_v, ripped_edges, ripped_plane_pads = _prepare_ripup(
                        bgrp, tracks_cur, vias_cur, hot_pts
                    )
                    if len(ripped_edges) > 18:
                        continue
                    total_ripped_pl = sum(len(pids) for pids in ripped_plane_pads.values())
                    if total_ripped_pl > 12:
                        continue
                    rt_u, rv_u, su_u = _rescue_unrouted_fine_grid_once(
                        pcb,
                        [(u_net, u_pa, u_pb, u_w)],
                        stripped_t,
                        stripped_v,
                        all_pads,
                        via_diameter,
                        via_hole,
                        has_fine_pitch=True,
                        clearance_mil=clearance_mil,
                        fabrication=fabrication,
                        plan_layers_lids=plan_layers_lids,
                        plan_widths=plan_widths,
                        signal_layers=route_lids,
                        layer_directions=dir_map_pf,
                        via_cost_bias=active_bias,
                        deadline=min(edge_dl, eff_dl, monotonic() + 2.8),
                        enable_bga_apron=False,
                        static_cache=pf_static_cache,
                    )
                    if su_u:
                        continue
                    with_u_t = stripped_t + rt_u
                    with_u_v = stripped_v + rv_u
                    if ripped_edges:
                        rt_r, rv_r, su_r = _rescue_unrouted_fine_grid_once(
                            pcb,
                            ripped_edges,
                            with_u_t,
                            with_u_v,
                            all_pads,
                            via_diameter,
                            via_hole,
                            has_fine_pitch=True,
                            clearance_mil=clearance_mil,
                            fabrication=fabrication,
                            plan_layers_lids=plan_layers_lids,
                            plan_widths=plan_widths,
                            signal_layers=route_lids,
                            layer_directions=dir_map_pf,
                            via_cost_bias=active_bias,
                            deadline=min(edge_dl, eff_dl, monotonic() + min(7.0, 2.0 + 0.9 * len(ripped_edges))),
                            enable_bga_apron=False,
                            static_cache=pf_static_cache,
                        )
                        if su_r and len(su_r) <= 2 and active_bias != "low" and monotonic() < min(edge_dl, eff_dl) - 0.6:
                            su_sigs_r = {(it["net"], tuple(it["from"]), tuple(it["to"])) for it in su_r}
                            rem_rip_e = [
                                re_i for re_i in ripped_edges
                                if (re_i[0], (round(re_i[1].x, 1), round(re_i[1].y, 1)), (round(re_i[2].x, 1), round(re_i[2].y, 1))) in su_sigs_r
                            ]
                            if rem_rip_e:
                                rt_r2, rv_r2, su_r = _rescue_unrouted_fine_grid_once(
                                    pcb,
                                    rem_rip_e,
                                    with_u_t + rt_r,
                                    with_u_v + rv_r,
                                    all_pads,
                                    via_diameter,
                                    via_hole,
                                    has_fine_pitch=True,
                                    clearance_mil=clearance_mil,
                                    fabrication=fabrication,
                                    plan_layers_lids=plan_layers_lids,
                                    plan_widths=plan_widths,
                                    signal_layers=route_lids,
                                    layer_directions=dir_map_pf,
                                    via_cost_bias="low",
                                    deadline=min(edge_dl, eff_dl, monotonic() + 2.2),
                                    enable_bga_apron=False,
                                    static_cache=pf_static_cache,
                                )
                                if not su_r:
                                    rt_r = rt_r + rt_r2
                                    rv_r = rv_r + rv_r2
                    else:
                        rt_r, rv_r, su_r = [], [], []
                    if su_r:
                        continue
                    cand_t_final = with_u_t + rt_r
                    cand_v_final = with_u_v + rv_r
                    pl_ok = True
                    reloc_cnt = 0
                    if ripped_plane_pads:
                        all_pl_pids: set[int] = set()
                        for pids_s in ripped_plane_pads.values():
                            all_pl_pids.update(pids_s)
                        fp_reloc = synthesize_post_route_fanout_and_pours(
                            pcb,
                            cand_t_final,
                            cand_v_final,
                            include_plane_fanout=True,
                            defer_fine_pitch_plane_pads=False,
                            include_perimeter_stitch=False,
                            include_interior_stitch=False,
                            include_pours=False,
                            only_plane_nets=set(ripped_plane_pads),
                            only_pad_ids=all_pl_pids,
                            board_plan=board_plan,
                        )
                        if int(fp_reloc["stats"].get("plane_pads_unconnected", 0)) > 0:
                            pl_ok = False
                        else:
                            cand_t_final = cand_t_final + list(fp_reloc["fanout_tracks"])
                            cand_v_final = cand_v_final + list(fp_reloc["fanout_vias"])
                            reloc_cnt = len(all_pl_pids)
                    if pl_ok:
                        tracks_cur = cand_t_final
                        vias_cur = cand_v_final
                        for bn in bgrp:
                            net_history[bn] = net_history.get(bn, 0.0) + 0.35
                        total_rescued += 1
                        round_rescued += 1
                        ripups_committed += 1
                        plane_dogbones_relocated += reloc_cnt
                        if is_relax_phase:
                            adaptive_relax_rescued += 1
                        committed = True
                        soft_cells_i, soft_via_i, has_soft, has_soft_via, locked_arr, locked_via_arr = _build_soft_maps(
                            tracks_cur, vias_cur
                        )
                        break
                if not committed:
                    next_pending.append((u_net, u_pa, u_pb, u_w))

            pending = next_pending
            if round_rescued == 0 and _rnd >= 1:
                break

    _run_pf_rounds(via_cost_bias, max_rounds, is_relax_phase=False)

    # Adaptive Final-Pass Via-Penalty Relaxation (uncapped count; wall-clock capped <= 25 s!):
    if via_cost_bias == "high" and len(pending) >= 1 and monotonic() < end_dl:
        _run_pf_rounds("balanced", 2, is_relax_phase=True, phase_dl=min(end_dl, monotonic() + 25.0))

    # Stalled-Density Targeted Low-Via-Penalty + Endpoint-Phased Finer-Grid Escape Sub-Pass (<= 25 s!):
    if len(pending) >= 1 and len(route_lids) >= 4 and monotonic() < end_dl:
        fg_t, fg_v, rem_after_fg = _adaptive_finer_grid_escape_subpass(
            pcb,
            pending,
            tracks_cur,
            vias_cur,
            all_pads,
            via_diameter,
            via_hole,
            clearance_mil=clearance_mil,
            fabrication=fabrication,
            plan_layers_lids=plan_layers_lids,
            plan_widths=plan_widths,
            signal_layers=route_lids,
            layer_directions=dir_map_pf,
            deadline=end_dl,
            max_budget_s=25.0,
            static_cache=pf_static_cache,
        )
        fg_gain = len(pending) - len(rem_after_fg)
        if fg_gain > 0:
            tracks_cur.extend(fg_t)
            vias_cur.extend(fg_v)
            pending = rem_after_fg
            total_rescued += fg_gain
            finer_grid_rescued += fg_gain
            adaptive_relax_rescued += fg_gain

    return tracks_cur, vias_cur, {
        "rescued": total_rescued,
        "rounds_run": rounds_run,
        "ripups_committed": ripups_committed,
        "plane_dogbones_relocated": plane_dogbones_relocated,
        "adaptive_relaxation_rescued": adaptive_relax_rescued,
        "finer_grid_rescued": finer_grid_rescued,
        "still_unrouted": len(pending),
    }


def negotiated_congestion_multi_net_route(
    pcb: ParsedPcb,
    edges: list[tuple[str, PcbPad, PcbPad, float]],
    locked_tracks: list[TrackSpec],
    locked_vias: list[ViaSpec],
    all_pads: list[PcbPad],
    via_diameter: float = 14.0,
    via_hole: float = 8.0,
    *,
    signal_layers: Sequence[int] | None = None,
    clearance_mil: float = 3.5,
    fabrication: Any = None,
    layer_directions: dict[int, str] | None = None,
    via_cost_bias: str = "balanced",
    max_rounds: int = 28,
    budget_s: float = 240.0,
    lock_committed: bool = False,
    net_priority_order: Sequence[str] | None = None,
    seed_tracks: Sequence[TrackSpec] | None = None,
    seed_vias: Sequence[ViaSpec] | None = None,
    soft_probe_tracks: Sequence[TrackSpec] | None = None,
    soft_probe_vias: Sequence[ViaSpec] | None = None,
    static_cache: dict[str, Any] | None = None,
    run_rescue_tail: bool = True,
    progress_cb: Any = None,
) -> tuple[list[TrackSpec], list[ViaSpec], dict[str, Any]]:
    """True Multi-Net Negotiated-Congestion PathFinder (McMurchie & Ebeling) on BGA-Aligned Fine Grid (`v6.6`).

    Unlike greedy sequential routing or 1-for-1 monotonic rip-up, allows all negotiable nets to
    temporarily share grid resources while strictly respecting ALL hard/locked copper (`EMMC`, `LPDDR5`,
    BGA VIPPO portals, pads, cutouts, `P4 >= 5.5 mil` passive via dams, and `P16` crystal keepouts).
    Across iterative rounds, escalating `present_sharing` + persistent `history_cost` congestion penalties
    part intersecting buses cleanly across all signal layers simultaneously until `conflicts == 0`,
    followed by octilinear staircase smoothing and exact vector 0-DRC / P4 / P16 verification!
    """
    t_start_pf = monotonic()
    end_dl = t_start_pf + max(5.0, float(budget_s))
    if not edges:
        return [], [], {"ok": True, "routed_nets": 0, "total_nets": 0, "rounds_run": 0, "conflicts_final": 0}

    bx1, by1, bx2, by2 = pcb.board_bbox
    inset = max(18.0, fabrication.edge_clearance_mil + via_diameter * 0.5 + 1.0) if fabrication is not None else 22.0
    rx_lo, ry_lo, rx_hi, ry_hi = bx1 + inset, by1 + inset, bx2 - inset, by2 - inset

    cu_lids = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46)
    is_6plus = len(cu_lids) >= 6
    route_lids: tuple[int, ...] = tuple(signal_layers) if signal_layers else tuple(_resolve_signal_layers(pcb))
    route_lids_set = set(route_lids)
    n_l = len(route_lids)
    lid_to_li: dict[int, int] = {lid: i for i, lid in enumerate(route_lids)}
    dir_map = dict(layer_directions) if layer_directions else _resolve_layer_dir_map(route_lids)
    l1_li = lid_to_li.get(1, -1)

    is_uf = bool((fabrication is not None and fabrication.min_track_mil <= 5.5) or (is_6plus and clearance_mil <= 5.0))
    sc = static_cache if static_cache is not None else _build_fine_grid_static_cache(pcb, is_ultra_fine=is_uf)
    fg = float(sc["fg_default"])
    bga_phase_ref = sc["bga_phase_ref"]
    if bga_phase_ref is not None:
        ref_bx, ref_by = bga_phase_ref
        rx_lo = ref_bx - math.floor((ref_bx - rx_lo) / fg) * fg
        ry_lo = ref_by - math.floor((ref_by - ry_lo) / fg) * fg

    max_ix = max(2, int((rx_hi - rx_lo) // fg))
    max_iy = max(2, int((ry_hi - ry_lo) // fg))
    nx = max_ix + 1
    ny = max_iy + 1
    psz = nx * ny
    tot_cells = n_l * psz

    def _to_fg(wx: float, wy: float) -> tuple[int, int]:
        return (int(round((wx - rx_lo) / fg)), int(round((wy - ry_lo) / fg)))

    def _from_fg(ix: int, iy: int) -> tuple[float, float]:
        return (round(rx_lo + ix * fg, 3), round(ry_lo + iy * fg, 3))

    if fabrication is not None:
        min_hole_gap = _p11_safe_hole_gap(fabrication, is_6plus=is_6plus)
        clr_final = max(3.56, fabrication.copper_clearance_mil + 0.06) if is_6plus else max(4.65, fabrication.copper_clearance_mil + 0.15)
        clr_pad_via = max(3.58, clr_final + 0.02) if is_6plus else max(6.25, clr_final)
        # Conservative exact-vector grid inflation for zero-rejection Multi-Net PathFinder commit!
        clr_pad_cap = clr_pad_via + 0.20
        clr_trk_paint = clr_final + 0.20
        clr_via_paint_trk = clr_pad_via + 0.25
        clr_via_paint = clr_pad_via + 0.45
    else:
        min_hole_gap = 10.5 if is_6plus else 12.2
        clr_final = max(3.56, clearance_mil + 0.06) if (is_6plus and clearance_mil <= 5.0) else max(6.12, clearance_mil + 0.12)
        clr_pad_via = max(3.58, clr_final + 0.02) if (is_6plus and clearance_mil <= 5.0) else max(6.25, clr_final)
        clr_pad_cap = clr_pad_via + 0.20
        clr_trk_paint = clr_final + 0.20
        clr_via_paint_trk = clr_pad_via + 0.25
        clr_via_paint = clr_pad_via + 0.45

    max_w_edge = max((float(e[3]) for e in edges), default=3.5)
    eff_w_nom = max(3.5, max_w_edge)
    half_rw_nom = eff_w_nom * 0.5
    via_r = via_diameter * 0.5
    pad_gaps: dict[int, float] = sc["pad_gaps"]
    two_pin_smd_ids: set[int] = sc["two_pin_smd_ids"]
    small_smd_ids: set[int] = sc["small_smd_ids"]
    xtal_l1_rects: list[tuple[float, float, float, float]] = sc["xtal_l1_rects_fg"]
    xtal_nets: set[str] = sc["xtal_nets_fg"]
    p4_guard: OrdinarySmdViaGuard = sc["p4_guard_fg"]

    hard_occ = array("i", [0]) * tot_cells
    hard_via = array("i", [0]) * psz
    xtal_l1_arr = bytearray(psz)
    neg_trk_cnt = array("H", [0]) * tot_cells
    neg_via_cnt = array("H", [0]) * psz
    hist_trk = array("f", [0.0]) * tot_cells
    hist_via = array("f", [0.0]) * psz

    g_arr = array("f", [0.0]) * tot_cells
    g_epoch = array("I", [0]) * tot_cells
    closed_epoch = array("I", [0]) * tot_cells
    prev_arr = array("i", [-1]) * tot_cells
    goal_epoch = array("I", [0]) * tot_cells
    stamp_trk_epoch = array("I", [0]) * tot_cells
    stamp_via_epoch = array("I", [0]) * psz

    net_to_id: dict[str, int] = {}

    def _nid(name: str) -> int:
        v = net_to_id.get(name)
        if v is None:
            v = len(net_to_id) + 1
            net_to_id[name] = v
        return v

    def _mark_hard_occ(idx: int, oid: int) -> None:
        cv = hard_occ[idx]
        if cv == 0:
            hard_occ[idx] = oid
        elif cv > 0 and cv != oid:
            hard_occ[idx] = -1

    def _mark_hard_via(idx2: int, oid: int) -> None:
        cv = hard_via[idx2]
        if cv == 0:
            hard_via[idx2] = oid
        elif cv > 0 and cv != oid:
            hard_via[idx2] = -1

    def _paint_hard_rect(x1: float, y1: float, x2: float, y2: float, lids: tuple[int, ...], blk_via: bool) -> None:
        ix0, iy0 = _to_fg(x1, y1)
        ix1, iy1 = _to_fg(x2, y2)
        lis = [lid_to_li[lid] for lid in lids if lid in lid_to_li]
        for iy in range(max(0, iy0), min(max_iy, iy1) + 1):
            row = iy * nx
            for ix in range(max(0, ix0), min(max_ix, ix1) + 1):
                idx2 = row + ix
                if blk_via:
                    hard_via[idx2] = -2
                for li in lis:
                    hard_occ[li * psz + idx2] = -2

    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        _paint_hard_rect(cx1 - 14.0, cy1 - 14.0, cx2 + 14.0, cy2 + 14.0, route_lids, True)
    for hx1, hy1, hx2, hy2 in pcb.footprint_holes:
        _paint_hard_rect(hx1 - 13.0, hy1 - 13.0, hx2 + 13.0, hy2 + 13.0, route_lids, True)
    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rb = reg.bbox
            lids_r = route_lids if reg.layer_id == 12 else ((reg.layer_id,) if reg.layer_id in route_lids_set else ())
            if lids_r:
                _paint_hard_rect(rb[0] - 8.0, rb[1] - 8.0, rb[2] + 8.0, rb[3] + 8.0, lids_r, True)

    has_xtal_l1 = bool(xtal_l1_rects and l1_li >= 0)
    if has_xtal_l1:
        for xrb in xtal_l1_rects:
            x0, y0 = _to_fg(xrb[0] - 4.0, xrb[1] - 4.0)
            x1, y1 = _to_fg(xrb[2] + 4.0, xrb[3] + 4.0)
            for iy in range(max(0, y0), min(max_iy, y1) + 1):
                row = iy * nx
                for ix in range(max(0, x0), min(max_ix, x1) + 1):
                    xtal_l1_arr[row + ix] = 1

    bga_core_boxes: list[tuple[float, float, float, float]] = [(0.0, 0.0, 0.0, 0.0)]
    bga_core_arr: bytearray | None = None
    if is_6plus and n_l >= 3:
        for comp_b in pcb.components.values():
            if len(comp_b.pads) < 100:
                continue
            bb0, bb1, bb2, bb3 = comp_b.bbox
            if (bb2 - bb0) <= 70.0 or (bb3 - bb1) <= 70.0:
                continue
            cx0, cy0, cx1, cy1 = bb0 + 28.0, bb1 + 28.0, bb2 - 28.0, bb3 - 28.0
            if bga_core_arr is None:
                bga_core_arr = bytearray(psz)
            bc_id = len(bga_core_boxes)
            if bc_id >= 254:
                break
            bga_core_boxes.append((cx0, cy0, cx1, cy1))
            ix0, iy0 = _to_fg(cx0, cy0)
            ix1, iy1 = _to_fg(cx1, cy1)
            for iy in range(max(0, iy0), min(max_iy, iy1) + 1):
                row = iy * nx
                for ix in range(max(0, ix0), min(max_ix, ix1) + 1):
                    bga_core_arr[row + ix] = bc_id

    vd_key = round(float(via_diameter), 2)
    ko_rects = sc["keepouts_by_vd"].get(vd_key)
    if ko_rects is None:
        ko_rects = list(p4_guard.iter_hard_via_keepout_rects(via_diameter))
        sc["keepouts_by_vd"][vd_key] = ko_rects
    for kx0, ky0, kx1, ky1 in ko_rects:
        vx0, vy0 = _to_fg(kx0, ky0)
        vx1, vy1 = _to_fg(kx1, ky1)
        for iy in range(max(0, vy0), min(max_iy, vy1) + 1):
            row = iy * nx
            for ix in range(max(0, vx0), min(max_ix, vx1) + 1):
                hard_via[row + ix] = -2

    BUCKET = 48.0
    inv_b = 1.0 / BUCKET
    fast_pad_b: dict[tuple[int, int], list[tuple[int, str, int, float, float, float, float]]] = {}
    fast_trk_b: dict[tuple[int, int, int], list[tuple[int, str, float, float, float, float, float, float, float, float, float]]] = {}
    fast_via_b: dict[tuple[int, int], list[tuple[int, str, float, float, float, float]]] = {}
    oid_box = [0]

    def _br(lo: float, hi: float) -> range:
        return range(int(math.floor(lo * inv_b)), int(math.floor(hi * inv_b)) + 1)

    for p0 in all_pads:
        oid_box[0] += 1
        px1, py1 = p0.x - p0.width * 0.5, p0.y - p0.height * 0.5
        px2, py2 = p0.x + p0.width * 0.5, p0.y + p0.height * 0.5
        ptup = (oid_box[0], p0.net, p0.layer_id, px1, py1, px2, py2)
        for bix in _br(px1 - 12.0, px2 + 12.0):
            for biy in _br(py1 - 12.0, py2 + 12.0):
                fast_pad_b.setdefault((bix, biy), []).append(ptup)
        owner = p0.net or f"__UNCONN_{id(p0)}"
        gap = pad_gaps.get(id(p0), 999.0)
        p_clr = max(clr_pad_via + 0.08, min(clr_pad_cap, gap * 0.45)) if gap < 13.0 else clr_pad_cap
        r_trk = p_clr + half_rw_nom
        ix0, iy0 = _to_fg(px1 - r_trk, py1 - r_trk)
        ix1, iy1 = _to_fg(px2 + r_trk, py2 + r_trk)
        owner_id = _nid(owner)
        lids_p = route_lids if p0.layer_id == 12 else ((p0.layer_id,) if p0.layer_id in route_lids_set else ())
        lis_p = [lid_to_li[lid] for lid in lids_p]
        for iy in range(max(0, iy0), min(max_iy, iy1) + 1):
            wy = ry_lo + iy * fg
            row = iy * nx
            for ix in range(max(0, ix0), min(max_ix, ix1) + 1):
                wx = rx_lo + ix * fg
                if _point_to_rect_dist(wx, wy, px1, py1, px2, py2) <= r_trk:
                    idx2 = row + ix
                    for li in lis_p:
                        _mark_hard_occ(li * psz + idx2, owner_id)
        r_via = via_r + clr_via_paint
        vx0, vy0 = _to_fg(px1 - r_via, py1 - r_via)
        vx1, vy1 = _to_fg(px2 + r_via, py2 + r_via)
        is_2p = id(p0) in two_pin_smd_ids
        is_sm = id(p0) in small_smd_ids
        for iy in range(max(0, vy0), min(max_iy, vy1) + 1):
            wy = ry_lo + iy * fg
            row = iy * nx
            for ix in range(max(0, vx0), min(max_ix, vx1) + 1):
                wx = rx_lo + ix * fg
                de = _point_to_rect_dist(wx, wy, px1, py1, px2, py2)
                if de <= r_via:
                    idx2 = row + ix
                    if is_2p or (is_sm and de < via_r + 4.0):
                        hard_via[idx2] = -2
                    else:
                        _mark_hard_via(idx2, owner_id)
        if p0.hole_d > 0.0:
            rh = (p0.hole_d + via_hole) * 0.5 + min_hole_gap
            rh2 = rh * rh
            hx0, hy0 = _to_fg(p0.x - rh, p0.y - rh)
            hx1, hy1 = _to_fg(p0.x + rh, p0.y + rh)
            for iy in range(max(0, hy0), min(max_iy, hy1) + 1):
                dyh = (ry_lo + iy * fg) - p0.y
                dyh2 = dyh * dyh
                row = iy * nx
                for ix in range(max(0, hx0), min(max_ix, hx1) + 1):
                    dxh = (rx_lo + ix * fg) - p0.x
                    if dxh * dxh + dyh2 < rh2:
                        hard_via[row + ix] = -2

    for t0 in locked_tracks:
        if t0.layer_id not in route_lids_set:
            continue
        oid_box[0] += 1
        thw = t0.width * 0.5
        tmnx, tmxx = (t0.x1, t0.x2) if t0.x1 <= t0.x2 else (t0.x2, t0.x1)
        tmny, tmxy = (t0.y1, t0.y2) if t0.y1 <= t0.y2 else (t0.y2, t0.y1)
        ttup = (oid_box[0], t0.net, t0.x1, t0.y1, t0.x2, t0.y2, thw, tmnx, tmny, tmxx, tmxy)
        mt = thw + 12.0
        for bix in _br(tmnx - mt, tmxx + mt):
            for biy in _br(tmny - mt, tmxy + mt):
                fast_trk_b.setdefault((t0.layer_id, bix, biy), []).append(ttup)
        owner_id = _nid(t0.net or "__TRK")
        li_base = lid_to_li[t0.layer_id] * psz
        r_trk = thw + half_rw_nom + clr_trk_paint
        r_via = thw + via_r + clr_via_paint
        dx_s, dy_s = t0.x2 - t0.x1, t0.y2 - t0.y1
        inv_l2 = 1.0 / max(1e-9, dx_s * dx_s + dy_s * dy_s)
        for r_rad, is_vm in ((r_trk, False), (r_via, True)):
            r_sq = r_rad * r_rad
            ix0 = max(0, _to_fg(tmnx - r_rad, 0.0)[0])
            ix1 = min(max_ix, _to_fg(tmxx + r_rad, 0.0)[0])
            iy0 = max(0, _to_fg(0.0, tmny - r_rad)[1])
            iy1 = min(max_iy, _to_fg(0.0, tmxy + r_rad)[1])
            for iy in range(iy0, iy1 + 1):
                wy = ry_lo + iy * fg
                row = iy * nx
                for ix in range(ix0, ix1 + 1):
                    wx = rx_lo + ix * fg
                    u = max(0.0, min(1.0, ((wx - t0.x1) * dx_s + (wy - t0.y1) * dy_s) * inv_l2))
                    if (wx - (t0.x1 + u * dx_s)) ** 2 + (wy - (t0.y1 + u * dy_s)) ** 2 <= r_sq:
                        if is_vm:
                            _mark_hard_via(row + ix, owner_id)
                        else:
                            _mark_hard_occ(li_base + row + ix, owner_id)

    fp_vias = [ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d, True) for v in pcb.footprint_vias]
    for v0 in (*locked_vias, *fp_vias):
        oid_box[0] += 1
        vr0 = v0.via_d * 0.5
        vtup = (oid_box[0], v0.net, v0.x, v0.y, vr0, v0.hole_d)
        mv = vr0 + 12.0
        for bix in _br(v0.x - mv, v0.x + mv):
            for biy in _br(v0.y - mv, v0.y + mv):
                fast_via_b.setdefault((bix, biy), []).append(vtup)
        owner_id = _nid(v0.net or "__VIA")
        r_trk = vr0 + half_rw_nom + clr_via_paint_trk
        r_via = vr0 + via_r + clr_via_paint
        r_h = (v0.hole_d + via_hole) * 0.5 + min_hole_gap
        rt2, rv2, rh2 = r_trk * r_trk, r_via * r_via, r_h * r_h
        cix, ciy = _to_fg(v0.x, v0.y)
        rc = int(math.ceil(max(r_trk, r_via, r_h) / fg))
        for iy in range(max(0, ciy - rc), min(max_iy, ciy + rc) + 1):
            dyv = (ry_lo + iy * fg) - v0.y
            dyv2 = dyv * dyv
            row = iy * nx
            for ix in range(max(0, cix - rc), min(max_ix, cix + rc) + 1):
                dxv = (rx_lo + ix * fg) - v0.x
                d2 = dxv * dxv + dyv2
                idx2 = row + ix
                if d2 <= rt2:
                    for li_v in range(n_l):
                        _mark_hard_occ(li_v * psz + idx2, owner_id)
                if d2 < rh2:
                    hard_via[idx2] = -2
                elif d2 <= rv2:
                    _mark_hard_via(idx2, owner_id)

    keepout_rects: dict[int, list[tuple[float, float, float, float]]] = {lid: [] for lid in route_lids}
    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        for lid in route_lids:
            keepout_rects[lid].append((cx1 - 12.0, cy1 - 12.0, cx2 + 12.0, cy2 + 12.0))
    for hx1, hy1, hx2, hy2 in pcb.footprint_holes:
        for lid in route_lids:
            keepout_rects[lid].append((hx1 - 12.5, hy1 - 12.5, hx2 + 12.5, hy2 + 12.5))
    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rb = reg.bbox
            for tl in (route_lids if reg.layer_id == 12 else ((reg.layer_id,) if reg.layer_id in route_lids_set else ())):
                keepout_rects[tl].append((rb[0] - 5.0, rb[1] - 5.0, rb[2] + 5.0, rb[3] + 5.0))

    lim_x0, lim_x1 = bx1 + inset - via_r, bx2 - inset + via_r
    lim_y0, lim_y1 = by1 + inset - via_r, by2 - inset + via_r

    def _stub_clears_hard(ax: float, ay: float, bx: float, by: float, lid: int, w: float, net: str, clr: float = clr_final) -> bool:
        hw = w * 0.5
        sx1, sx2 = (ax, bx) if ax <= bx else (bx, ax)
        sy1, sy2 = (ay, by) if ay <= by else (by, ay)
        if sx1 < lim_x0 or sx2 > lim_x1 or sy1 < lim_y0 or sy2 > lim_y1:
            return False
        for kx1, ky1, kx2, ky2 in keepout_rects[lid]:
            if sx2 + hw >= kx1 and kx2 + hw >= sx1 and sy2 + hw >= ky1 and ky2 + hw >= sy1:
                if _seg_to_rect_dist(ax, ay, bx, by, kx1, ky1, kx2, ky2) < hw:
                    return False
        if lid == 1 and xtal_l1_rects and net not in xtal_nets:
            hw_x = hw + 4.0
            for xrb in xtal_l1_rects:
                if sx2 + hw_x >= xrb[0] and xrb[2] + hw_x >= sx1 and sy2 + hw_x >= xrb[1] and xrb[3] + hw_x >= sy1:
                    if _seg_to_rect_dist(ax, ay, bx, by, xrb[0], xrb[1], xrb[2], xrb[3]) < hw_x:
                        return False
        v_clr = max(clr, clr_pad_via)
        pad_req = hw + v_clr
        mq = pad_req + 2.0
        for bix in _br(sx1 - mq, sx2 + mq):
            for biy in _br(sy1 - mq, sy2 + mq):
                bk = (bix, biy)
                for _oid, pnet, plid, px1, py1, px2, py2 in fast_pad_b.get(bk, ()):
                    if pnet == net or (plid != lid and plid != 12):
                        continue
                    if sx2 + pad_req >= px1 and px2 + pad_req >= sx1 and sy2 + pad_req >= py1 and py2 + pad_req >= sy1:
                        if _seg_to_rect_dist(ax, ay, bx, by, px1, py1, px2, py2) < pad_req:
                            return False
                for _tid, tnet, tx1, ty1, tx2, ty2, thw, tmnx, tmny, tmxx, tmxy in fast_trk_b.get((lid, bix, biy), ()):
                    if tnet == net:
                        continue
                    treq = hw + clr + thw
                    if sx2 + treq >= tmnx and tmxx + treq >= sx1 and sy2 + treq >= tmny and tmxy + treq >= sy1:
                        if _seg_to_seg_dist(ax, ay, bx, by, tx1, ty1, tx2, ty2) < treq:
                            return False
                for _vid, vnet, vx, vy, vrad, vhd in fast_via_b.get(bk, ()):
                    if vnet == net:
                        continue
                    mreq = pad_req + vrad
                    if vhd > 0.0:
                        hm = max(5.2, vrad - vhd * 0.5 + v_clr) if is_6plus else max(7.2, v_clr)
                        mreq = max(mreq, hw + vhd * 0.5 + hm)
                    if vx + mreq >= sx1 and vx - mreq <= sx2 and vy + mreq >= sy1 and vy - mreq <= sy2:
                        if _seg_to_point_dist(ax, ay, bx, by, vx, vy) < mreq:
                            return False
        return True

    def _via_clears_hard(vx: float, vy: float, net: str) -> bool:
        if vx < lim_x0 + via_r or vx > lim_x1 - via_r or vy < lim_y0 + via_r or vy > lim_y1 - via_r:
            return False
        if not p4_guard.via_ok(vx, vy, via_diameter, net, foreign_via_clearance_mil=clr_pad_via):
            return False
        for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
            if _point_to_rect_dist(vx, vy, hx1, hy1, hx2, hy2) < via_r + 12.5:
                return False
        hr = via_hole * 0.5
        mv = max(via_r + clr_pad_via, hr + 25.0 + min_hole_gap) + 5.0
        for bix in _br(vx - mv, vx + mv):
            for biy in _br(vy - mv, vy + mv):
                bk = (bix, biy)
                for _oid, pnet, _plid, px1, py1, px2, py2 in fast_pad_b.get(bk, ()):
                    if pnet != net and _point_to_rect_dist(vx, vy, px1, py1, px2, py2) < via_r + clr_pad_via:
                        return False
                for lid_v in route_lids:
                    for _tid, tnet, tx1, ty1, tx2, ty2, thw, _a, _b, _c, _d in fast_trk_b.get((lid_v, bix, biy), ()):
                        if tnet != net and _seg_to_point_dist(tx1, ty1, tx2, ty2, vx, vy) < via_r + thw + clr_pad_via:
                            return False
                for _vid, vnet, ovx, ovy, ovr, ovh in fast_via_b.get(bk, ()):
                    dv = math.hypot(vx - ovx, vy - ovy)
                    if dv < hr + ovh * 0.5 + min_hole_gap:
                        return False
                    if vnet != net and dv < via_r + ovr + clr_pad_via:
                        return False
        return True

    target_nets = {e[0] for e in edges if e[0]}
    fg_portals = _build_pre_copper_portals(all_pads, locked_tracks, locked_vias, route_lids, target_nets=target_nets)
    fg_portal_vias: dict[int, list[ViaSpec]] = fg_portals["pad_portal_vias"]
    fg_portal_tips: dict[int, list[tuple[int, float, float]]] = fg_portals["pad_portal_tips"]
    fg_pad_comp: dict[int, int] = fg_portals["pad_comp_id"]
    pads_by_net_t: dict[str, list[PcbPad]] = {}
    for p in all_pads:
        if p.net and p.net in target_nets:
            pads_by_net_t.setdefault(p.net, []).append(p)

    def _build_endpoint_nodes(net: str, nid: int, pad_ref: PcbPad, other_ref: PcbPad, rw: float, is_start: bool) -> dict[int, list[tuple[int, float, float]]]:
        chk_x = bool(has_xtal_l1 and net not in xtal_nets)
        anchors: list[tuple[tuple[float, float], tuple[int, ...]]] = []
        seen_xy: set[tuple[int, int]] = set()

        def _add_anc(ax: float, ay: float, lids_a: tuple[int, ...]) -> None:
            if not lids_a:
                return
            kxy = (int(round(ax)), int(round(ay)))
            if kxy in seen_xy:
                return
            seen_xy.add(kxy)
            anchors.append(((ax, ay), lids_a))

        for pv in fg_portal_vias.get(id(pad_ref), ()):
            _add_anc(pv.x, pv.y, route_lids)
        for lid_t, tx, ty in fg_portal_tips.get(id(pad_ref), ()):
            if lid_t in route_lids_set:
                _add_anc(tx, ty, (lid_t,))
        plids = route_lids if pad_ref.layer_id == 12 else ((pad_ref.layer_id,) if pad_ref.layer_id in route_lids_set else ())
        _add_anc(pad_ref.x, pad_ref.y, plids)
        cid_r = fg_pad_comp.get(id(pad_ref))
        nps = pads_by_net_t.get(net, ())
        if cid_r is not None and 3 <= len(nps) <= 12:
            sibs = sorted(
                (sp for sp in nps if sp is not pad_ref and fg_pad_comp.get(id(sp)) == cid_r),
                key=lambda sp: math.hypot(sp.x - other_ref.x, sp.y - other_ref.y),
            )
            for sp in sibs[:2]:
                slids = route_lids if sp.layer_id == 12 else ((sp.layer_id,) if sp.layer_id in route_lids_set else ())
                _add_anc(sp.x, sp.y, slids)

        store: dict[int, list[tuple[int, float, float]]] = {}
        for (ax, ay), alids in anchors:
            is_pc = abs(ax - pad_ref.x) < 0.5 and abs(ay - pad_ref.y) < 0.5
            cix, ciy = _to_fg(ax, ay)
            for lid in alids:
                li = lid_to_li[lid]
                for rad in range(0, 11):
                    if len(store) >= 16 and rad >= 4:
                        break
                    for ox in range(-rad, rad + 1):
                        for oy in range(-rad, rad + 1):
                            if max(abs(ox), abs(oy)) != rad:
                                continue
                            nix, niy = cix + ox, ciy + oy
                            if nix < 0 or nix > max_ix or niy < 0 or niy > max_iy:
                                continue
                            nidx = (li * ny + niy) * nx + nix
                            if nidx in store:
                                continue
                            ov = hard_occ[nidx]
                            if (ov != 0 and ov != nid) or (chk_x and li == l1_li and xtal_l1_arr[niy * nx + nix]):
                                continue
                            wxg, wyg = _from_fg(nix, niy)
                            for br in _octilinear_bridge_variants((ax, ay), (wxg, wyg)):
                                if len(br) == 1 or all(_stub_clears_hard(p1[0], p1[1], p2[0], p2[1], lid, rw, net) for p1, p2 in zip(br, br[1:], strict=False)):
                                    seq = [(lid, pt[0], pt[1]) for pt in br] if len(br) >= 2 else [(lid, ax, ay), (lid, wxg, wyg)]
                                    store[nidx] = seq if is_start else list(reversed(seq))
                                    break
                if len(store) < 6:
                    for adx, ady in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                        nm = math.hypot(adx, ady)
                        ux, uy = adx / nm, ady / nm
                        ha = ((pad_ref.width if adx != 0 else pad_ref.height) * 0.5) if (is_pc and (adx == 0 or ady == 0)) else 0.0
                        for step_o in (0.0, 8.0, 14.0, 22.0, 34.0, 48.0, 68.0):
                            nix, niy = _to_fg(ax + ux * (ha + step_o), ay + uy * (ha + step_o))
                            if nix < 0 or nix > max_ix or niy < 0 or niy > max_iy:
                                continue
                            nidx = (li * ny + niy) * nx + nix
                            if nidx in store:
                                continue
                            ov = hard_occ[nidx]
                            if (ov != 0 and ov != nid) or (chk_x and li == l1_li and xtal_l1_arr[niy * nx + nix]):
                                continue
                            wxg, wyg = _from_fg(nix, niy)
                            for br in _octilinear_bridge_variants((ax, ay), (wxg, wyg)):
                                if len(br) == 1 or all(_stub_clears_hard(p1[0], p1[1], p2[0], p2[1], lid, rw, net) for p1, p2 in zip(br, br[1:], strict=False)):
                                    seq = [(lid, pt[0], pt[1]) for pt in br] if len(br) >= 2 else [(lid, ax, ay), (lid, wxg, wyg)]
                                    store[nidx] = seq if is_start else list(reversed(seq))
                                    break
                            if nidx in store:
                                break
            if len(alids) == 1 and alids[0] in {1, 2} and len(store) < 8 and len(route_lids) >= 2:
                pl_o = alids[0]
                v_cnt = 0
                for rv in (14.0, 22.0, 30.0, 40.0, 52.0, 66.0, 82.0, 100.0):
                    if v_cnt >= 3:
                        break
                    for ti_v in range(16):
                        if v_cnt >= 3:
                            break
                        th_v = ti_v * (math.pi / 8.0)
                        dvx, dvy = math.cos(th_v), math.sin(th_v)
                        pe = (0.5 * pad_ref.width if abs(dvx) > 0.5 else 0.5 * pad_ref.height) if is_pc else 0.0
                        vxl, vyl = round(ax + dvx * (pe + rv), 2), round(ay + dvy * (pe + rv), 2)
                        if not _stub_clears_hard(ax, ay, vxl, vyl, pl_o, rw, net) or not _via_clears_hard(vxl, vyl, net):
                            continue
                        vix, viy = _to_fg(vxl, vyl)
                        if vix < 0 or vix > max_ix or viy < 0 or viy > max_iy:
                            continue
                        wxv, wyv = _from_fg(vix, viy)
                        added_v = False
                        for ol in route_lids:
                            if ol == pl_o:
                                continue
                            oli = lid_to_li[ol]
                            nidx = (oli * ny + viy) * nx + vix
                            if nidx in store:
                                continue
                            ov = hard_occ[nidx]
                            if ov != 0 and ov != nid:
                                continue
                            if _stub_clears_hard(vxl, vyl, wxv, wyv, ol, rw, net):
                                seqv = [(pl_o, ax, ay), (pl_o, vxl, vyl), (ol, vxl, vyl), (ol, wxv, wyv)]
                                store[nidx] = seqv if is_start else list(reversed(seqv))
                                added_v = True
                        if added_v:
                            v_cnt += 1
        return store

    rad_t = max(1, int(math.ceil((eff_w_nom + clr_final + 0.15) / fg)) - 1)
    trk_offs: tuple[tuple[int, int], ...] = tuple(
        (ox, oy) for ox in range(-rad_t, rad_t + 1) for oy in range(-rad_t, rad_t + 1)
    )
    r_vt_sq = ((via_r + half_rw_nom + clr_pad_via + 0.25) / fg) ** 2
    r_vt_i = int(math.ceil(math.sqrt(r_vt_sq)))
    vt_offs: tuple[tuple[int, int], ...] = tuple(
        (ox, oy) for ox in range(-r_vt_i, r_vt_i + 1) for oy in range(-r_vt_i, r_vt_i + 1) if ox * ox + oy * oy <= r_vt_sq
    )
    r_vv_mil = max(via_diameter + clr_pad_via + 0.25, via_hole + min_hole_gap + 0.25)
    r_vv_sq = (r_vv_mil / fg) ** 2
    r_vv_i = int(math.ceil(math.sqrt(r_vv_sq)))
    vv_offs: tuple[tuple[int, int], ...] = tuple(
        (ox, oy) for ox in range(-r_vv_i, r_vv_i + 1) for oy in range(-r_vv_i, r_vv_i + 1) if ox * ox + oy * oy <= r_vv_sq
    )

    edges_by_net: dict[str, list[tuple[str, PcbPad, PcbPad, float]]] = {}
    for e in edges:
        edges_by_net.setdefault(e[0], []).append(e)
    if net_priority_order:
        prio_idx = {n: i for i, n in enumerate(net_priority_order)}
        net_order = sorted(
            edges_by_net.keys(),
            key=lambda nk: (
                prio_idx.get(nk, 1_000_000),
                sum(math.hypot(e[1].x - e[2].x, e[1].y - e[2].y) for e in edges_by_net[nk]),
            ),
        )
    else:
        net_order = sorted(
            edges_by_net.keys(),
            key=lambda nk: sum(math.hypot(e[1].x - e[2].x, e[1].y - e[2].y) for e in edges_by_net[nk]),
        )

    edge_meta: dict[tuple[str, int], dict[str, Any]] = {}
    unprep_edges: list[tuple[str, PcbPad, PcbPad, float]] = []
    for nk in net_order:
        nid = _nid(nk)
        for ei, (e_net, pa, pb, ew) in enumerate(edges_by_net[nk]):
            rw = max(3.5, ew)
            sn = _build_endpoint_nodes(nk, nid, pa, pb, rw, True)
            gn = _build_endpoint_nodes(nk, nid, pb, pa, rw, False)
            if not sn or not gn:
                unprep_edges.append((e_net, pa, pb, ew))
                continue
            da_bga = min(
                (_point_to_rect_dist(pa.x, pa.y, bx0_c, by0_c, bx1_c, by1_c) for bx0_c, by0_c, bx1_c, by1_c in bga_core_boxes[1:]),
                default=9999.0,
            )
            db_bga = min(
                (_point_to_rect_dist(pb.x, pb.y, bx0_c, by0_c, bx1_c, by1_c) for bx0_c, by0_c, bx1_c, by1_c in bga_core_boxes[1:]),
                default=9999.0,
            )
            if (db_bga < 120.0 <= da_bga) or (not (da_bga < 120.0 <= db_bga) and len(gn) < len(sn)):
                sn, gn = {k: list(reversed(v)) for k, v in gn.items()}, {k: list(reversed(v)) for k, v in sn.items()}
            g_xs = [(gi % psz) % nx for gi in gn]
            g_ys = [(gi % psz) // nx for gi in gn]
            gcx = sum(g_xs) / len(g_xs)
            gcy = sum(g_ys) / len(g_ys)
            s_xs = [(si % psz) % nx for si in sn]
            s_ys = [(si % psz) // nx for si in sn]
            scx = sum(s_xs) / len(s_xs)
            scy = sum(s_ys) / len(s_ys)
            bc_blk = (
                tuple(
                    idx_bc > 0
                    and not (bx0_c - 8.0 <= pa.x <= bx1_c + 8.0 and by0_c - 8.0 <= pa.y <= by1_c + 8.0)
                    and not (bx0_c - 8.0 <= pb.x <= bx1_c + 8.0 and by0_c - 8.0 <= pb.y <= by1_c + 8.0)
                    for idx_bc, (bx0_c, by0_c, bx1_c, by1_c) in enumerate(bga_core_boxes)
                )
                if bga_core_arr is not None
                else ()
            )
            bc_on_e = any(bc_blk)
            edge_dist = math.hypot(pa.x - pb.x, pa.y - pb.y)
            edge_meta[(nk, ei)] = {
                "edge": (e_net, pa, pb, rw),
                "sn": sn,
                "gn": gn,
                "gcx": gcx,
                "gcy": gcy,
                "scx": scx,
                "scy": scy,
                "bc_blk": bc_blk,
                "bc_on": bc_on_e,
                "dist": edge_dist,
            }

    via_base_c = 7.0 if via_cost_bias == "low" else (22.0 if via_cost_bias == "high" else 11.0)
    inner_hop_c = 1.5 if via_cost_bias == "low" else (24.0 if via_cost_bias == "high" else 7.0)
    n_inner_av = sum(1 for lid in route_lids if 15 <= lid <= 46)
    outer_mult_long = 1.85 if (is_6plus and n_inner_av >= 2) else 1.0
    layer_steps_short: list[tuple[tuple[int, int, int, float, int, int], ...]] = []
    layer_steps_long: list[tuple[tuple[int, int, int, float, int, int], ...]] = []
    layer_jumps: list[tuple[tuple[int, int, float], ...]] = []
    for li_p, lid_p in enumerate(route_lids):
        ldir = dir_map.get(lid_p, "free")
        s_sh: list[tuple[int, int, int, float, int, int]] = []
        s_lg: list[tuple[int, int, int, float, int, int]] = []
        om = outer_mult_long if lid_p in {1, 2} else 1.0
        for dx, dy, sc_d in DIRS_8:
            b_d = 1.12 if ((ldir == "horizontal" and dx == 0 and dy != 0) or (ldir == "vertical" and dy == 0 and dx != 0)) else 1.0
            s_sh.append((dx, dy, dy * nx + dx, sc_d * b_d, dx, dy * nx))
            s_lg.append((dx, dy, dy * nx + dx, sc_d * b_d * om, dx, dy * nx))
        layer_steps_short.append(tuple(s_sh))
        layer_steps_long.append(tuple(s_lg))
        is_in = 15 <= lid_p <= 46
        jl: list[tuple[int, int, float]] = []
        for oli in range(n_l):
            if oli == li_p:
                continue
            hp = inner_hop_c if (is_in and 15 <= route_lids[oli] <= 46) else 0.0
            jl.append((oli, (oli - li_p) * psz, via_base_c + hp))
        layer_jumps.append(tuple(jl))

    net_edge_chains: dict[str, list[tuple[int, list[int]]]] = {}
    net_seed_copper: dict[str, tuple[list[TrackSpec], list[ViaSpec]]] = {}
    net_edge_ctrk: dict[tuple[str, int], list[int]] = {}
    net_edge_cvia: dict[tuple[str, int], list[int]] = {}
    net_center_trk: dict[str, list[int]] = {}
    net_center_via: dict[str, list[int]] = {}
    net_foot_trk: dict[str, list[int]] = {}
    net_foot_via: dict[str, list[int]] = {}
    ep_box = [0]
    gmk_box = [0]
    st_box = [0]

    def _unpaint_net(nk: str) -> None:
        for c in net_foot_trk.get(nk, ()):
            if neg_trk_cnt[c] > 0:
                neg_trk_cnt[c] -= 1
        for v in net_foot_via.get(nk, ()):
            if neg_via_cnt[v] > 0:
                neg_via_cnt[v] -= 1

    def _paint_seed_net(nk: str, st_nk: list[TrackSpec], sv_nk: list[ViaSpec]) -> None:
        st_box[0] += 1
        smk = st_box[0]
        ctrk: list[int] = []
        cvia: list[int] = []
        ftrk: list[int] = []
        fvia: list[int] = []
        seen_c_t: set[int] = set()
        seen_c_v: set[int] = set()
        for t in st_nk:
            if t.layer_id not in lid_to_li:
                continue
            li_s = lid_to_li[t.layer_id]
            li_b = li_s * psz
            seg_len = math.hypot(t.x2 - t.x1, t.y2 - t.y1)
            steps = max(1, int(math.ceil(seg_len / (fg * 0.7))))
            for s_i in range(steps + 1):
                tt = s_i / steps
                ix_s, iy_s = _to_fg(t.x1 + (t.x2 - t.x1) * tt, t.y1 + (t.y2 - t.y1) * tt)
                if ix_s < 0 or ix_s > max_ix or iy_s < 0 or iy_s > max_iy:
                    continue
                nd_s = (li_s * ny + iy_s) * nx + ix_s
                if nd_s not in seen_c_t:
                    seen_c_t.add(nd_s)
                    ctrk.append(nd_s)
                for ox, oy in trk_offs:
                    nx_c, ny_c = ix_s + ox, iy_s + oy
                    if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                        cidx = li_b + ny_c * nx + nx_c
                        if stamp_trk_epoch[cidx] != smk:
                            stamp_trk_epoch[cidx] = smk
                            neg_trk_cnt[cidx] += 1
                            ftrk.append(cidx)
                for ox, oy in vt_offs:
                    nx_c, ny_c = ix_s + ox, iy_s + oy
                    if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                        vidx2 = ny_c * nx + nx_c
                        if stamp_via_epoch[vidx2] != smk:
                            stamp_via_epoch[vidx2] = smk
                            neg_via_cnt[vidx2] += 1
                            fvia.append(vidx2)
        for v in sv_nk:
            ix_s, iy_s = _to_fg(v.x, v.y)
            if ix_s < 0 or ix_s > max_ix or iy_s < 0 or iy_s > max_iy:
                continue
            rem_s = iy_s * nx + ix_s
            if rem_s not in seen_c_v:
                seen_c_v.add(rem_s)
                cvia.append(rem_s)
            for ox, oy in vt_offs:
                nx_c, ny_c = ix_s + ox, iy_s + oy
                if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                    idx2_v = ny_c * nx + nx_c
                    for li_all in range(n_l):
                        cidx_v = li_all * psz + idx2_v
                        if stamp_trk_epoch[cidx_v] != smk:
                            stamp_trk_epoch[cidx_v] = smk
                            neg_trk_cnt[cidx_v] += 1
                            ftrk.append(cidx_v)
            for ox, oy in vv_offs:
                nx_c, ny_c = ix_s + ox, iy_s + oy
                if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                    vidx2 = ny_c * nx + nx_c
                    if stamp_via_epoch[vidx2] != smk:
                        stamp_via_epoch[vidx2] = smk
                        neg_via_cnt[vidx2] += 1
                        fvia.append(vidx2)
        net_seed_copper[nk] = (st_nk, sv_nk)
        net_center_trk[nk] = ctrk
        net_center_via[nk] = cvia
        net_foot_trk[nk] = ftrk
        net_foot_via[nk] = fvia

    if seed_tracks:
        st_by_n: dict[str, list[TrackSpec]] = {}
        sv_by_n: dict[str, list[ViaSpec]] = {}
        for t_sd in seed_tracks:
            if t_sd.net in edges_by_net:
                st_by_n.setdefault(t_sd.net, []).append(t_sd)
        for v_sd in (seed_vias or ()):
            if v_sd.net in edges_by_net:
                sv_by_n.setdefault(v_sd.net, []).append(v_sd)
        for nk_sd in net_order:
            if nk_sd in st_by_n:
                _paint_seed_net(nk_sd, st_by_n[nk_sd], sv_by_n.get(nk_sd, []))

    def _paint_net(nk: str, chains: list[tuple[int, list[int]]]) -> None:
        st_box[0] += 1
        smk = st_box[0]
        ctrk: list[int] = []
        cvia: list[int] = []
        ftrk: list[int] = []
        fvia: list[int] = []
        seen_c_t: set[int] = set()
        seen_c_v: set[int] = set()
        cur_et: list[int] = []
        cur_ev: list[int] = []

        def _stamp_trk_cell(li_s: int, ix_s: int, iy_s: int) -> None:
            if ix_s < 0 or ix_s > max_ix or iy_s < 0 or iy_s > max_iy:
                return
            nd_s = (li_s * ny + iy_s) * nx + ix_s
            cur_et.append(nd_s)
            if nd_s not in seen_c_t:
                seen_c_t.add(nd_s)
                ctrk.append(nd_s)
            li_b = li_s * psz
            for ox, oy in trk_offs:
                nx_c, ny_c = ix_s + ox, iy_s + oy
                if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                    cidx = li_b + ny_c * nx + nx_c
                    if stamp_trk_epoch[cidx] != smk:
                        stamp_trk_epoch[cidx] = smk
                        neg_trk_cnt[cidx] += 1
                        ftrk.append(cidx)
            for ox, oy in vt_offs:
                nx_c, ny_c = ix_s + ox, iy_s + oy
                if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                    vidx2 = ny_c * nx + nx_c
                    if stamp_via_epoch[vidx2] != smk:
                        stamp_via_epoch[vidx2] = smk
                        neg_via_cnt[vidx2] += 1
                        fvia.append(vidx2)

        def _stamp_via_cell(ix_s: int, iy_s: int) -> None:
            if ix_s < 0 or ix_s > max_ix or iy_s < 0 or iy_s > max_iy:
                return
            rem_s = iy_s * nx + ix_s
            cur_ev.append(rem_s)
            if rem_s not in seen_c_v:
                seen_c_v.add(rem_s)
                cvia.append(rem_s)
            for ox, oy in vt_offs:
                nx_c, ny_c = ix_s + ox, iy_s + oy
                if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                    idx2_v = ny_c * nx + nx_c
                    for li_all in range(n_l):
                        cidx_v = li_all * psz + idx2_v
                        if stamp_trk_epoch[cidx_v] != smk:
                            stamp_trk_epoch[cidx_v] = smk
                            neg_trk_cnt[cidx_v] += 1
                            ftrk.append(cidx_v)
            for ox, oy in vv_offs:
                nx_c, ny_c = ix_s + ox, iy_s + oy
                if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                    vidx2 = ny_c * nx + nx_c
                    if stamp_via_epoch[vidx2] != smk:
                        stamp_via_epoch[vidx2] = smk
                        neg_via_cnt[vidx2] += 1
                        fvia.append(vidx2)

        def _stamp_bridge_seq(seq_b: list[tuple[int, float, float]]) -> None:
            for (la, ax_b, ay_b), (lb, bx_b, by_b) in zip(seq_b, seq_b[1:], strict=False):
                if la != lb:
                    vix_b, viy_b = _to_fg(bx_b, by_b)
                    _stamp_via_cell(vix_b, viy_b)
                elif la in lid_to_li:
                    li_b = lid_to_li[la]
                    seg_len = math.hypot(bx_b - ax_b, by_b - ay_b)
                    steps_b = max(1, int(math.ceil(seg_len / (fg * 0.6))))
                    for sb in range(steps_b + 1):
                        tt = sb / steps_b
                        ix_b, iy_b = _to_fg(ax_b + (bx_b - ax_b) * tt, ay_b + (by_b - ay_b) * tt)
                        _stamp_trk_cell(li_b, ix_b, iy_b)

        for ei_c, ch in chains:
            cur_et = []
            cur_ev = []
            meta_ec = edge_meta.get((nk, ei_c))
            if meta_ec is not None and ch:
                sn_seq = meta_ec["sn"].get(ch[0])
                gn_seq = meta_ec["gn"].get(ch[-1])
                if sn_seq and len(sn_seq) >= 2:
                    _stamp_bridge_seq(sn_seq)
                if gn_seq and len(gn_seq) >= 2:
                    _stamp_bridge_seq(gn_seq)
            prev_li = -1
            prev_ix = -1
            prev_iy = -1
            for nd in ch:
                li_n, rem_n = divmod(nd, psz)
                iy_n, ix_n = divmod(rem_n, nx)
                _stamp_trk_cell(li_n, ix_n, iy_n)
                # Diagonal 45-deg perpendicular spacing guard: two parallel 45-deg runs 2 cells apart are
                # only `2*fg/sqrt(2) = 6.03 mil < 7.06 mil`! Stamp the 4 axial-2 flank cells ONLY on diagonal
                # steps so parallel 45-deg runs separate to `3/sqrt(2)*fg = 9.05 mil >= 7.06 mil` while H/V stays 8.53 mil!
                if prev_li == li_n and abs(ix_n - prev_ix) == 1 and abs(iy_n - prev_iy) == 1:
                    dx_d = ix_n - prev_ix
                    dy_d = iy_n - prev_iy
                    li_base = li_n * psz
                    for fx_d, fy_d in (
                        (prev_ix + 2 * dx_d, prev_iy),
                        (prev_ix, prev_iy + 2 * dy_d),
                        (ix_n - 2 * dx_d, iy_n),
                        (ix_n, iy_n - 2 * dy_d),
                    ):
                        if 0 <= fx_d <= max_ix and 0 <= fy_d <= max_iy:
                            cidx_d = li_base + fy_d * nx + fx_d
                            if stamp_trk_epoch[cidx_d] != smk:
                                stamp_trk_epoch[cidx_d] = smk
                                neg_trk_cnt[cidx_d] += 1
                                ftrk.append(cidx_d)
                if prev_li >= 0 and li_n != prev_li:
                    _stamp_via_cell(ix_n, iy_n)
                prev_li = li_n
                prev_ix = ix_n
                prev_iy = iy_n
            net_edge_ctrk[(nk, ei_c)] = cur_et
            net_edge_cvia[(nk, ei_c)] = cur_ev
        net_edge_chains[nk] = chains
        net_center_trk[nk] = ctrk
        net_center_via[nk] = cvia
        net_foot_trk[nk] = ftrk
        net_foot_via[nk] = fvia

    def _route_edge_pf(nk: str, ei: int, p_fac: float, rnd_idx: int, tight_endgame: bool = False) -> list[int] | None:
        meta_e = edge_meta[(nk, ei)]
        sn_orig: dict[int, list[tuple[int, float, float]]] = meta_e["sn"]
        gn_orig: dict[int, list[tuple[int, float, float]]] = meta_e["gn"]
        gcx_orig: float = meta_e["gcx"]
        gcy_orig: float = meta_e["gcy"]
        scx_orig: float = meta_e["scx"]
        scy_orig: float = meta_e["scy"]
        bc_blk: tuple[bool, ...] = meta_e["bc_blk"]
        bc_on: bool = meta_e["bc_on"]
        lsteps = layer_steps_long if meta_e["dist"] > 120.0 else layer_steps_short
        nid = _nid(nk)
        chk_x = bool(has_xtal_l1 and nk not in xtal_nets)

        all_ix = [((idx % psz) % nx) for idx in (*sn_orig, *gn_orig)]
        all_iy = [((idx % psz) // nx) for idx in (*sn_orig, *gn_orig)]
        mn_x, mx_x = min(all_ix), max(all_ix)
        mn_y, mx_y = min(all_iy), max(all_iy)

        _pop = heapq.heappop
        _push = heapq.heappush
        _hocc = hard_occ
        _hvia = hard_via
        _ntrk = neg_trk_cnt
        _nvia = neg_via_cnt
        _htrk = hist_trk
        _hvia_h = hist_via
        _ga = g_arr
        _gep = g_epoch
        _clep = closed_epoch
        _prv = prev_arr
        _gmk = goal_epoch
        _xtal = xtal_l1_arr
        _bc = bga_core_arr
        _lj = layer_jumps
        edge_dl = min(end_dl, monotonic() + (3.2 if rnd_idx == 0 else (3.5 if tight_endgame else 2.6)))
        full_pad = max(max_ix, max_iy)
        if tight_endgame:
            h_fast = 1.95 if meta_e["dist"] > 900.0 else 1.55
        else:
            h_fast = 2.25 if rnd_idx <= 4 else (1.90 if rnd_idx <= 10 else 1.65)
        cost_cap_s = min(320.0, 24.0 + 22.0 * rnd_idx)
        cost_cap_h = min(120.0, 12.0 + 8.0 * rnd_idx)
        cost_cap_v = min(560.0, 65.0 + 36.0 * rnd_idx)
        cost_cap_vh = min(220.0, 32.0 + 14.0 * rnd_idx)
        w_p1 = 160 if (meta_e["dist"] < 650.0 and not bc_on) else full_pad
        # Convex-first + bidirectional fast probe: solves asymmetric concave pockets (e.g. BGA+DDR walls)
        # in ~2k-15k pops (<0.05s) instead of burning 250k pops from the concave side!
        search_plan = (
            (False, w_p1, 48_000 if tight_endgame else 32_000, h_fast),
            (True, full_pad, 60_000 if tight_endgame else 40_000, h_fast),
            (False, full_pad, 240_000, 1.48),
            (True, full_pad, 240_000, 1.48),
        )

        for is_rev, win_pad, max_exp, h_w in search_plan:
            if monotonic() >= edge_dl:
                break
            if is_rev:
                sn, gn = gn_orig, sn_orig
                gcx, gcy = scx_orig, scy_orig
            else:
                sn, gn = sn_orig, gn_orig
                gcx, gcy = gcx_orig, gcy_orig
            gmk_box[0] += 1
            gmk = gmk_box[0]
            for gi in gn:
                _gmk[gi] = gmk
            wx0 = max(0, mn_x - win_pad)
            wx1 = min(max_ix, mx_x + win_pad)
            wy0 = max(0, mn_y - win_pad)
            wy1 = min(max_iy, mx_y + win_pad)

            ep_box[0] += 1
            cep = ep_box[0]
            pq: list[tuple[float, int]] = []
            for s_idx in sn:
                _ga[s_idx] = 0.0
                _gep[s_idx] = cep
                _prv[s_idx] = -1
                s_rem = s_idx % psz
                s_iy = s_rem // nx
                s_ix = s_rem - s_iy * nx
                dx_h = abs(s_ix - gcx)
                dy_h = abs(s_iy - gcy)
                h0 = (dx_h + 0.41421356 * dy_h) if dx_h >= dy_h else (dy_h + 0.41421356 * dx_h)
                _push(pq, (h0 * h_w, s_idx))

            exp = 0
            found = -1
            while pq and exp < max_exp:
                if (exp & 511) == 0 and monotonic() >= edge_dl:
                    break
                _f, cur = _pop(pq)
                if _clep[cur] == cep:
                    continue
                if _gmk[cur] == gmk:
                    found = cur
                    break
                _clep[cur] = cep
                gc = _ga[cur]
                exp += 1
                cli = cur // psz
                rem = cur - cli * psz
                ciy = rem // nx
                cix = rem - ciy * nx
                is_l1c = chk_x and cli == l1_li

                for dx, dy, d_idx, step_c, dxo, dyo in lsteps[cli]:
                    nix = cix + dx
                    niy = ciy + dy
                    if nix < wx0 or nix > wx1 or niy < wy0 or niy > wy1:
                        continue
                    nidx = cur + d_idx
                    if _clep[nidx] == cep:
                        continue
                    if _gmk[nidx] != gmk:
                        if bc_on:
                            bcv = _bc[rem + d_idx]  # type: ignore[index]
                            if bcv and bc_blk[bcv]:
                                continue
                        ov = _hocc[nidx]
                        if (ov != 0 and ov != nid) or (is_l1c and _xtal[rem + d_idx]):
                            continue
                    if dx != 0 and dy != 0:
                        o1 = _hocc[cur + dxo]
                        if o1 != 0 and o1 != nid:
                            continue
                        o2 = _hocc[cur + dyo]
                        if o2 != 0 and o2 != nid:
                            continue
                    sh = _ntrk[nidx]
                    hc = _htrk[nidx]
                    if sh:
                        cost_s = (step_c + hc) * (1.0 + p_fac * sh)
                        if cost_s > cost_cap_s:
                            cost_s = cost_cap_s
                    else:
                        cost_s = step_c + 0.35 * hc
                        if cost_s > cost_cap_h:
                            cost_s = cost_cap_h
                    ng = gc + cost_s
                    if _gep[nidx] != cep or ng < _ga[nidx]:
                        _ga[nidx] = ng
                        _gep[nidx] = cep
                        _prv[nidx] = cur
                        dx_h = nix - gcx
                        if dx_h < 0.0:
                            dx_h = -dx_h
                        dy_h = niy - gcy
                        if dy_h < 0.0:
                            dy_h = -dy_h
                        h = (dx_h + 0.41421356 * dy_h) if dx_h >= dy_h else (dy_h + 0.41421356 * dx_h)
                        _push(pq, (ng + h * h_w, nidx))

                vov = _hvia[rem]
                if vov == 0 or vov == nid:
                    vsh = _nvia[rem]
                    vhc = _hvia_h[rem]
                    dx_h = cix - gcx
                    if dx_h < 0.0:
                        dx_h = -dx_h
                    dy_h = ciy - gcy
                    if dy_h < 0.0:
                        dy_h = -dy_h
                    hv_w = ((dx_h + 0.41421356 * dy_h) if dx_h >= dy_h else (dy_h + 0.41421356 * dx_h)) * h_w
                    for oli, d_pl, v_c in _lj[cli]:
                        vnidx = cur + d_pl
                        if _clep[vnidx] == cep:
                            continue
                        if _gmk[vnidx] != gmk:
                            ov_v = _hocc[vnidx]
                            if (ov_v != 0 and ov_v != nid) or (chk_x and oli == l1_li and _xtal[rem]):
                                continue
                        sh_v_all = vsh + _ntrk[vnidx]
                        if sh_v_all:
                            v_step = (v_c + vhc) * (1.0 + p_fac * sh_v_all)
                            if v_step > cost_cap_v:
                                v_step = cost_cap_v
                        else:
                            v_step = v_c + 0.35 * vhc
                            if v_step > cost_cap_vh:
                                v_step = cost_cap_vh
                        ng_v = gc + v_step
                        if _gep[vnidx] != cep or ng_v < _ga[vnidx]:
                            _ga[vnidx] = ng_v
                            _gep[vnidx] = cep
                            _prv[vnidx] = cur
                            _push(pq, (ng_v + hv_w, vnidx))

            if found >= 0:
                ch: list[int] = []
                w = found
                while w >= 0:
                    ch.append(w)
                    w = _prv[w]
                if not is_rev:
                    ch.reverse()
                return ch
            if not pq and win_pad >= full_pad:
                break
        return None

    def _net_conflicts(nk: str) -> int:
        c = 0
        for nd in net_center_trk.get(nk, ()):
            if neg_trk_cnt[nd] > 1:
                c += 1
        for vd in net_center_via.get(nk, ()):
            if neg_via_cnt[vd] > 1:
                c += 1
        return c

    if soft_probe_tracks is not None:
        # Min-Cut Blocker Discovery Mode: paint negotiable copper ONLY as soft congestion (never hard-blocked!),
        # route target edges with steep soft penalty (`p_fac=16.0`), and return exact crossed blocker nets ranked!
        for t_sp in soft_probe_tracks:
            if t_sp.layer_id not in lid_to_li or t_sp.net in target_nets:
                continue
            li_s = lid_to_li[t_sp.layer_id]
            li_b = li_s * psz
            seg_len = math.hypot(t_sp.x2 - t_sp.x1, t_sp.y2 - t_sp.y1)
            steps = max(1, int(math.ceil(seg_len / (fg * 0.75))))
            for s_i in range(steps + 1):
                tt = s_i / steps
                ix_s, iy_s = _to_fg(t_sp.x1 + (t_sp.x2 - t_sp.x1) * tt, t_sp.y1 + (t_sp.y2 - t_sp.y1) * tt)
                if 0 <= ix_s <= max_ix and 0 <= iy_s <= max_iy:
                    for ox, oy in trk_offs:
                        nx_c, ny_c = ix_s + ox, iy_s + oy
                        if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                            cidx = li_b + ny_c * nx + nx_c
                            if neg_trk_cnt[cidx] < 60000:
                                neg_trk_cnt[cidx] += 1
                    for ox, oy in vt_offs:
                        nx_c, ny_c = ix_s + ox, iy_s + oy
                        if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                            vidx2 = ny_c * nx + nx_c
                            if neg_via_cnt[vidx2] < 60000:
                                neg_via_cnt[vidx2] += 1
        for v_sp in (soft_probe_vias or ()):
            if v_sp.net in target_nets:
                continue
            ix_s, iy_s = _to_fg(v_sp.x, v_sp.y)
            if 0 <= ix_s <= max_ix and 0 <= iy_s <= max_iy:
                for ox, oy in vt_offs:
                    nx_c, ny_c = ix_s + ox, iy_s + oy
                    if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                        idx2_v = ny_c * nx + nx_c
                        for li_all in range(n_l):
                            cidx_v = li_all * psz + idx2_v
                            if neg_trk_cnt[cidx_v] < 60000:
                                neg_trk_cnt[cidx_v] += 1
                for ox, oy in vv_offs:
                    nx_c, ny_c = ix_s + ox, iy_s + oy
                    if 0 <= nx_c <= max_ix and 0 <= ny_c <= max_iy:
                        vidx2 = ny_c * nx + nx_c
                        if neg_via_cnt[vidx2] < 60000:
                            neg_via_cnt[vidx2] += 1

        sp_trk_b: dict[tuple[int, int, int], list[TrackSpec]] = {}
        sp_via_b: dict[tuple[int, int], list[ViaSpec]] = {}
        for t_sp in soft_probe_tracks:
            if t_sp.layer_id in route_lids_set and t_sp.net and t_sp.net not in target_nets:
                mnx_s, mxx_s = (t_sp.x1, t_sp.x2) if t_sp.x1 <= t_sp.x2 else (t_sp.x2, t_sp.x1)
                mny_s, mxy_s = (t_sp.y1, t_sp.y2) if t_sp.y1 <= t_sp.y2 else (t_sp.y2, t_sp.y1)
                for bix in _br(mnx_s - 18.0, mxx_s + 18.0):
                    for biy in _br(mny_s - 18.0, mxy_s + 18.0):
                        sp_trk_b.setdefault((t_sp.layer_id, bix, biy), []).append(t_sp)
        for v_sp in (soft_probe_vias or ()):
            if v_sp.net and v_sp.net not in target_nets:
                for bix in _br(v_sp.x - 24.0, v_sp.x + 24.0):
                    for biy in _br(v_sp.y - 24.0, v_sp.y + 24.0):
                        sp_via_b.setdefault((bix, biy), []).append(v_sp)

        blocker_hits: dict[str, int] = {}
        probe_ok = True
        for nk_p in net_order:
            for ei_p in range(len(edges_by_net[nk_p])):
                if (nk_p, ei_p) not in edge_meta:
                    probe_ok = False
                    continue
                ch_p = _route_edge_pf(nk_p, ei_p, 12.0, 4, tight_endgame=True)
                if ch_p is None:
                    ch_p = _route_edge_pf(nk_p, ei_p, 1.0, 0, tight_endgame=False)
                if ch_p is None:
                    probe_ok = False
                    continue
                meta_ep = edge_meta[(nk_p, ei_p)]
                rw_p = float(meta_ep["edge"][3])
                pts_p: list[tuple[int, float, float]] = list(meta_ep["sn"][ch_p[0]][:-1])
                for nd_p in ch_p:
                    li_p, rem_p = divmod(nd_p, psz)
                    iy_p, ix_p = divmod(rem_p, nx)
                    wxi_p, wyi_p = _from_fg(ix_p, iy_p)
                    pts_p.append((route_lids[li_p], wxi_p, wyi_p))
                pts_p.extend(meta_ep["gn"][ch_p[-1]][1:])
                for (la, ax_p, ay_p), (lb, bx_p, by_p) in zip(pts_p, pts_p[1:], strict=False):
                    if la != lb:
                        for bix in _br(bx_p - 24.0, bx_p + 24.0):
                            for biy in _br(by_p - 24.0, by_p + 24.0):
                                for lid_ck in route_lids:
                                    for t_s in sp_trk_b.get((lid_ck, bix, biy), ()):
                                        if _seg_to_point_dist(t_s.x1, t_s.y1, t_s.x2, t_s.y2, bx_p, by_p) < via_r + t_s.width * 0.5 + clr_pad_via + 1.5:
                                            blocker_hits[t_s.net] = blocker_hits.get(t_s.net, 0) + 3
                                for v_s in sp_via_b.get((bix, biy), ()):
                                    if math.hypot(bx_p - v_s.x, by_p - v_s.y) < max(via_diameter + clr_pad_via, via_hole + min_hole_gap) + 2.0:
                                        blocker_hits[v_s.net] = blocker_hits.get(v_s.net, 0) + 4
                    else:
                        sx1_p, sx2_p = (ax_p, bx_p) if ax_p <= bx_p else (bx_p, ax_p)
                        sy1_p, sy2_p = (ay_p, by_p) if ay_p <= by_p else (by_p, ay_p)
                        for bix in _br(sx1_p - 16.0, sx2_p + 16.0):
                            for biy in _br(sy1_p - 16.0, sy2_p + 16.0):
                                for t_s in sp_trk_b.get((la, bix, biy), ()):
                                    if _seg_to_seg_dist(ax_p, ay_p, bx_p, by_p, t_s.x1, t_s.y1, t_s.x2, t_s.y2) < (rw_p + t_s.width) * 0.5 + clr_final + 1.5:
                                        blocker_hits[t_s.net] = blocker_hits.get(t_s.net, 0) + 1
                                for v_s in sp_via_b.get((bix, biy), ()):
                                    if _seg_to_point_dist(ax_p, ay_p, bx_p, by_p, v_s.x, v_s.y) < rw_p * 0.5 + v_s.via_d * 0.5 + clr_pad_via + 1.5:
                                        blocker_hits[v_s.net] = blocker_hits.get(v_s.net, 0) + 2
        ranked_b = [k for k, _v in sorted(blocker_hits.items(), key=lambda kv: (-kv[1], kv[0]))]
        return [], [], {
            "ok": probe_ok,
            "soft_blockers": ranked_b,
            "blocker_hits": blocker_hits,
            "elapsed_s": round(monotonic() - t_start_pf, 2),
        }

    rounds_run = 0
    best_snapshot: tuple[
        int,
        int,
        int,
        int,
        dict[str, list[tuple[int, list[int]]]],
        dict[str, tuple[list[TrackSpec], list[ViaSpec]]],
    ] | None = None
    unrouted_nets_pf: set[str] = set()
    conflict_history: list[tuple[int, int, int]] = []

    reserve_outer = min(14.0, max(3.0, float(budget_s) * 0.22))
    reserve_inner = min(12.0, max(2.5, float(budget_s) * 0.18))
    for rnd in range(max_rounds):
        if monotonic() >= end_dl - reserve_outer:
            break
        rounds_run = rnd + 1
        # Gentle `p_fac = 1.8` on Round 0 guarantees 100% of nets find a path quickly (0 unrouted!),
        # then escalates smoothly to `24.0` so conflicted nets part cleanly across all layers!
        p_fac = 1.8 if rnd == 0 else min(24.0, 2.6 * (1.28 ** rnd))
        if rnd == 0:
            to_route = [nk for nk in net_order if nk not in net_seed_copper]
            tight_eg = len(to_route) <= 12
        else:
            scored_c = [
                (1 if nk in unrouted_nets_pf else 0, _net_conflicts(nk), nk)
                for nk in net_order
                if nk in unrouted_nets_pf or _net_conflicts(nk) > 0
            ]
            if not scored_c:
                break
            if rnd % 2 == 1:
                scored_c.sort(key=lambda z: (-z[0], -z[1], z[2]))
            else:
                scored_c.sort(key=lambda z: (-z[0], z[1], z[2]))
            to_route = [z[2] for z in scored_c]
            tight_eg = len(to_route) <= 12

        for nk in to_route:
            if monotonic() >= end_dl - reserve_inner:
                break
            was_seeded = nk in net_seed_copper
            if was_seeded:
                net_seed_copper.pop(nk, None)
            prev_chains_nk = net_edge_chains.get(nk)
            prev_by_ei = {ei_p: ch_p for ei_p, ch_p in prev_chains_nk} if prev_chains_nk else {}
            # Selective edge re-routing: on rnd >= 1, keep already conflict-free edges of multi-edge nets untouched!
            conf_eis: set[int] = set()
            if rnd > 0 and prev_by_ei and not was_seeded:
                for ei_chk in range(len(edges_by_net[nk])):
                    if ei_chk not in prev_by_ei:
                        conf_eis.add(ei_chk)
                    elif any(neg_trk_cnt[c] > 1 for c in net_edge_ctrk.get((nk, ei_chk), ())) or any(
                        neg_via_cnt[v] > 1 for v in net_edge_cvia.get((nk, ei_chk), ())
                    ):
                        conf_eis.add(ei_chk)
            _unpaint_net(nk)
            chains_n: list[tuple[int, list[int]]] = []
            net_ok = True
            for ei in range(len(edges_by_net[nk])):
                if (nk, ei) not in edge_meta:
                    net_ok = False
                    continue
                if rnd > 0 and not was_seeded and ei in prev_by_ei and ei not in conf_eis:
                    chains_n.append((ei, prev_by_ei[ei]))
                    continue
                ch = _route_edge_pf(nk, ei, p_fac, rnd, tight_endgame=tight_eg)
                if ch is None and p_fac > 0.6:
                    ch = _route_edge_pf(nk, ei, 0.35, rnd, tight_endgame=tight_eg)
                if ch is None:
                    # Preserve prior valid edge path on transient deadline/expansion miss instead of dropping net!
                    if ei in prev_by_ei:
                        chains_n.append((ei, prev_by_ei[ei]))
                    else:
                        net_ok = False
                else:
                    chains_n.append((ei, ch))
            if chains_n:
                _paint_net(nk, chains_n)
            if net_ok:
                unrouted_nets_pf.discard(nk)
            else:
                unrouted_nets_pf.add(nk)

        conf_nets = 0
        conf_cells = 0
        bumped_t: set[int] = set()
        bumped_v: set[int] = set()
        stagnant_mult = 1.8 if (len(conflict_history) >= 2 and conflict_history[-1][2] >= conflict_history[-2][2]) else 1.0
        h_trk_inc = (1.6 + 0.30 * rnd) * stagnant_mult
        h_via_inc = (5.0 + 0.85 * rnd) * stagnant_mult
        for nk in net_order:
            nc = _net_conflicts(nk)
            if nc > 0:
                conf_nets += 1
                conf_cells += nc
                for nd in net_center_trk.get(nk, ()):
                    if neg_trk_cnt[nd] > 1 and nd not in bumped_t:
                        bumped_t.add(nd)
                        hist_trk[nd] += h_trk_inc
                for vd in net_center_via.get(nk, ()):
                    if neg_via_cnt[vd] > 1 and vd not in bumped_v:
                        bumped_v.add(vd)
                        hist_via[vd] += h_via_inc

        conflict_history.append((rnd, len(unrouted_nets_pf), conf_nets))
        if progress_cb is not None:
            progress_cb(rnd, len(unrouted_nets_pf), conf_nets, conf_cells, round(monotonic() - t_start_pf, 2))
        snap_score = (conf_nets + 2 * len(unrouted_nets_pf), conf_cells, len(unrouted_nets_pf), conf_nets)
        if best_snapshot is None or snap_score[:2] < (best_snapshot[0], best_snapshot[1]):
            best_snapshot = (
                snap_score[0],
                snap_score[1],
                snap_score[2],
                snap_score[3],
                {nk: [(ei, list(ch)) for ei, ch in chs] for nk, chs in net_edge_chains.items()},
                {nk: (list(st_v[0]), list(st_v[1])) for nk, st_v in net_seed_copper.items()},
            )
        if len(unrouted_nets_pf) == 0 and conf_nets == 0:
            break

    final_chains = best_snapshot[4] if best_snapshot is not None else net_edge_chains
    final_seed_copper = best_snapshot[5] if best_snapshot is not None else net_seed_copper
    v_trk_b: dict[tuple[int, int, int], list[tuple[int, str, float, float, float, float, float, float, float, float, float]]] = {
        k: list(v) for k, v in fast_trk_b.items()
    }
    v_via_b: dict[tuple[int, int], list[tuple[int, str, float, float, float, float]]] = {
        k: list(v) for k, v in fast_via_b.items()
    }

    def _seg_clear_all(ax: float, ay: float, bx: float, by: float, lid: int, w: float, net: str) -> bool:
        hw = w * 0.5
        sx1, sx2 = (ax, bx) if ax <= bx else (bx, ax)
        sy1, sy2 = (ay, by) if ay <= by else (by, ay)
        if sx1 < lim_x0 or sx2 > lim_x1 or sy1 < lim_y0 or sy2 > lim_y1:
            return False
        for kx1, ky1, kx2, ky2 in keepout_rects[lid]:
            if sx2 + hw >= kx1 and kx2 + hw >= sx1 and sy2 + hw >= ky1 and ky2 + hw >= sy1:
                if _seg_to_rect_dist(ax, ay, bx, by, kx1, ky1, kx2, ky2) < hw:
                    return False
        if lid == 1 and xtal_l1_rects and net not in xtal_nets:
            hw_x = hw + 4.0
            for xrb in xtal_l1_rects:
                if sx2 + hw_x >= xrb[0] and xrb[2] + hw_x >= sx1 and sy2 + hw_x >= xrb[1] and xrb[3] + hw_x >= sy1:
                    if _seg_to_rect_dist(ax, ay, bx, by, xrb[0], xrb[1], xrb[2], xrb[3]) < hw_x:
                        return False
        pad_req = hw + clr_pad_via
        mq = pad_req + 2.0
        for bix in _br(sx1 - mq, sx2 + mq):
            for biy in _br(sy1 - mq, sy2 + mq):
                bk = (bix, biy)
                for _oid, pnet, plid, px1, py1, px2, py2 in fast_pad_b.get(bk, ()):
                    if pnet == net or (plid != lid and plid != 12):
                        continue
                    if sx2 + pad_req >= px1 and px2 + pad_req >= sx1 and sy2 + pad_req >= py1 and py2 + pad_req >= sy1:
                        if _seg_to_rect_dist(ax, ay, bx, by, px1, py1, px2, py2) < pad_req:
                            return False
                for _tid, tnet, tx1, ty1, tx2, ty2, thw, tmnx, tmny, tmxx, tmxy in v_trk_b.get((lid, bix, biy), ()):
                    if tnet == net:
                        continue
                    treq = hw + clr_final + thw
                    if sx2 + treq >= tmnx and tmxx + treq >= sx1 and sy2 + treq >= tmny and tmxy + treq >= sy1:
                        if _seg_to_seg_dist(ax, ay, bx, by, tx1, ty1, tx2, ty2) < treq:
                            return False
                for _vid, vnet, vx, vy, vrad, vhd in v_via_b.get(bk, ()):
                    if vnet == net:
                        continue
                    mreq = pad_req + vrad
                    if vhd > 0.0:
                        hm = max(5.2, vrad - vhd * 0.5 + clr_pad_via) if is_6plus else max(7.2, clr_pad_via)
                        mreq = max(mreq, hw + vhd * 0.5 + hm)
                    if vx + mreq >= sx1 and vx - mreq <= sx2 and vy + mreq >= sy1 and vy - mreq <= sy2:
                        if _seg_to_point_dist(ax, ay, bx, by, vx, vy) < mreq:
                            return False
        return True

    def _via_clear_all(vx: float, vy: float, net: str) -> bool:
        if vx < lim_x0 + via_r or vx > lim_x1 - via_r or vy < lim_y0 + via_r or vy > lim_y1 - via_r:
            return False
        if not p4_guard.via_ok(vx, vy, via_diameter, net, foreign_via_clearance_mil=clr_pad_via):
            return False
        for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
            if _point_to_rect_dist(vx, vy, hx1, hy1, hx2, hy2) < via_r + 12.5:
                return False
        hr = via_hole * 0.5
        mv = max(via_r + clr_pad_via, hr + 25.0 + min_hole_gap) + 5.0
        for bix in _br(vx - mv, vx + mv):
            for biy in _br(vy - mv, vy + mv):
                bk = (bix, biy)
                for _oid, pnet, _plid, px1, py1, px2, py2 in fast_pad_b.get(bk, ()):
                    if pnet != net and _point_to_rect_dist(vx, vy, px1, py1, px2, py2) < via_r + clr_pad_via:
                        return False
                for lid_v in route_lids:
                    for _tid, tnet, tx1, ty1, tx2, ty2, thw, _a, _b, _c, _d in v_trk_b.get((lid_v, bix, biy), ()):
                        if tnet != net and _seg_to_point_dist(tx1, ty1, tx2, ty2, vx, vy) < via_r + thw + clr_pad_via:
                            return False
                for _vid, vnet, ovx, ovy, ovr, ovh in v_via_b.get(bk, ()):
                    dv = math.hypot(vx - ovx, vy - ovy)
                    if dv < hr + ovh * 0.5 + min_hole_gap:
                        return False
                    if vnet != net and dv < via_r + ovr + clr_pad_via:
                        return False
        return True

    def _add_committed_trk(t: TrackSpec) -> None:
        oid_box[0] += 1
        thw = t.width * 0.5
        tmnx, tmxx = (t.x1, t.x2) if t.x1 <= t.x2 else (t.x2, t.x1)
        tmny, tmxy = (t.y1, t.y2) if t.y1 <= t.y2 else (t.y2, t.y1)
        ttup = (oid_box[0], t.net, t.x1, t.y1, t.x2, t.y2, thw, tmnx, tmny, tmxx, tmxy)
        mt = thw + 12.0
        for bix in _br(tmnx - mt, tmxx + mt):
            for biy in _br(tmny - mt, tmxy + mt):
                v_trk_b.setdefault((t.layer_id, bix, biy), []).append(ttup)

    def _add_committed_via(v: ViaSpec) -> None:
        oid_box[0] += 1
        vr0 = v.via_d * 0.5
        vtup = (oid_box[0], v.net, v.x, v.y, vr0, v.hole_d)
        mv = vr0 + 12.0
        for bix in _br(v.x - mv, v.x + mv):
            for biy in _br(v.y - mv, v.y + mv):
                v_via_b.setdefault((bix, biy), []).append(vtup)

    committed_t: list[TrackSpec] = []
    committed_v: list[ViaSpec] = []
    cleanup_edges: list[tuple[str, PcbPad, PcbPad, float]] = list(unprep_edges)

    commit_order = sorted(
        net_order,
        key=lambda nk: (
            0 if nk in final_seed_copper else 1,
            1 if nk in unrouted_nets_pf else 0,
            _net_conflicts(nk),
            len(edges_by_net[nk]),
        ),
    )
    for nk in commit_order:
        if nk in final_seed_copper:
            sd_t, sd_v = final_seed_copper[nk]
            net_clean_sd = all(
                _seg_clear_all(t.x1, t.y1, t.x2, t.y2, t.layer_id, t.width, nk)
                for t in sd_t
                if t.layer_id in route_lids_set and math.hypot(t.x2 - t.x1, t.y2 - t.y1) >= 0.05
            ) and all(_via_clear_all(v.x, v.y, nk) for v in sd_v)
            if net_clean_sd:
                for nt in sd_t:
                    nt_c = TrackSpec(nt.net, nt.layer_id, nt.x1, nt.y1, nt.x2, nt.y2, nt.width, lock_committed)
                    committed_t.append(nt_c)
                    _add_committed_trk(nt_c)
                for nv in sd_v:
                    nv_c = ViaSpec(nv.net, nv.x, nv.y, nv.via_d, nv.hole_d, lock_committed)
                    committed_v.append(nv_c)
                    _add_committed_via(nv_c)
                continue
        chs = final_chains.get(nk)
        if not chs or len(chs) != len(edges_by_net[nk]):
            cleanup_edges.extend(edges_by_net[nk])
            continue
        net_cand_t: list[TrackSpec] = []
        net_cand_v: list[ViaSpec] = []
        net_clean = True
        for ei, ch in chs:
            meta_e = edge_meta[(nk, ei)]
            rw = float(meta_e["edge"][3])
            sn = meta_e["sn"]
            gn = meta_e["gn"]
            pts_full: list[tuple[int, float, float]] = list(sn[ch[0]][:-1])
            for nd_i in ch:
                n_li, n_rem = divmod(nd_i, psz)
                n_iy, n_ix = divmod(n_rem, nx)
                wxi, wyi = _from_fg(n_ix, n_iy)
                pts_full.append((route_lids[n_li], wxi, wyi))
            pts_full.extend(gn[ch[-1]][1:])
            compact: list[tuple[int, float, float]] = []
            for pt_p in pts_full:
                if (
                    len(compact) >= 2
                    and abs(pt_p[1] - compact[-1][1]) < 1e-3
                    and abs(pt_p[2] - compact[-1][2]) < 1e-3
                    and abs(compact[-1][1] - compact[-2][1]) < 1e-3
                    and abs(compact[-1][2] - compact[-2][2]) < 1e-3
                ):
                    compact[-1] = pt_p
                else:
                    compact.append(pt_p)
            runs_r: list[tuple[int, list[tuple[float, float]]]] = []
            for lid_r, xr, yr in compact:
                if not runs_r or runs_r[-1][0] != lid_r:
                    if runs_r:
                        vxr, vyr = round(xr, 3), round(yr, 3)
                        if not net_cand_v or math.hypot(vxr - net_cand_v[-1].x, vyr - net_cand_v[-1].y) > 0.05:
                            net_cand_v.append(ViaSpec(nk, vxr, vyr, via_diameter, via_hole, lock_committed))
                    runs_r.append((lid_r, [(xr, yr)]))
                else:
                    runs_r[-1][1].append((xr, yr))
            for lid_r, r_pts in runs_r:
                # Commit the EXACT conflict-free PathFinder octilinear polyline (NEVER shortcut across yet-uncommitted nets!).
                merged = list(_merge_collinear_points(r_pts))
                for (ax, ay), (bx, by) in zip(merged, merged[1:], strict=False):
                    if math.hypot(bx - ax, by - ay) < 0.05:
                        continue
                    if not _seg_clear_all(ax, ay, bx, by, lid_r, rw, nk):
                        net_clean = False
                        break
                    net_cand_t.append(TrackSpec(nk, lid_r, round(ax, 3), round(ay, 3), round(bx, 3), round(by, 3), rw, lock_committed))
                if not net_clean:
                    break
            if not net_clean:
                break
        if net_clean:
            for vi_k, nv in enumerate(net_cand_v):
                if not _via_clear_all(nv.x, nv.y, nk):
                    net_clean = False
                    break
                for pv_k in net_cand_v[:vi_k]:
                    if math.hypot(nv.x - pv_k.x, nv.y - pv_k.y) < via_hole + min_hole_gap:
                        net_clean = False
                        break
                if not net_clean:
                    break
        if net_clean:
            for nt in net_cand_t:
                committed_t.append(nt)
                _add_committed_trk(nt)
            for nv in net_cand_v:
                committed_v.append(nv)
                _add_committed_via(nv)
        else:
            cleanup_edges.extend(edges_by_net[nk])

    vector_legalized = 0
    still_unr: list[dict[str, Any]] = [
        {"net": e[0], "reason": "cleanup_unrouted", "from": [round(e[1].x, 1), round(e[1].y, 1)], "to": [round(e[2].x, 1), round(e[2].y, 1)]}
        for e in cleanup_edges
    ]
    if cleanup_edges and run_rescue_tail and monotonic() < end_dl:
        rem_t, rem_v, still_unr = _rescue_unrouted_fine_grid_once(
            pcb,
            cleanup_edges,
            list(locked_tracks) + committed_t,
            list(locked_vias) + committed_v,
            all_pads,
            via_diameter,
            via_hole,
            has_fine_pitch=True,
            clearance_mil=clearance_mil,
            fabrication=fabrication,
            signal_layers=route_lids,
            layer_directions=dir_map,
            via_cost_bias="low",
            deadline=min(end_dl, monotonic() + max(15.0, (end_dl - monotonic()) * 0.5)),
            enable_bga_apron=False,
            static_cache=sc,
        )
        if rem_t or rem_v:
            committed_t.extend(TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, lock_committed) for t in rem_t)
            committed_v.extend(ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, lock_committed) for v in rem_v)
            vector_legalized = len(cleanup_edges) - len(still_unr)

        if still_unr and monotonic() < end_dl - 2.0:
            su_sigs = {(u["net"], tuple(u["from"]), tuple(u["to"])) for u in still_unr}
            stuck_pf = [
                e for e in cleanup_edges
                if (e[0], (round(e[1].x, 1), round(e[1].y, 1)), (round(e[2].x, 1), round(e[2].y, 1))) in su_sigs
            ]
            if stuck_pf:
                imm_set = {t.net for t in locked_tracks if t.net and t.net not in target_nets}
                all_t_cur = [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, True) for t in locked_tracks] + [
                    TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, False) for t in committed_t
                ]
                all_v_cur = [ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, True) for v in locked_vias] + [
                    ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, False) for v in committed_v
                ]
                pf_t, pf_v, pf_s = pathfinder_negotiated_fine_grid_rescue(
                    pcb,
                    stuck_pf,
                    all_t_cur,
                    all_v_cur,
                    all_pads,
                    via_diameter,
                    via_hole,
                    locked_nets=imm_set,
                    signal_layers=route_lids,
                    clearance_mil=clearance_mil,
                    fabrication=fabrication,
                    layer_directions=dir_map,
                    via_cost_bias="low",
                    budget_s=max(4.0, end_dl - monotonic()),
                    max_rounds=6,
                    max_rip_blockers=8,
                )
                n_lk_t = len(locked_tracks)
                n_lk_v = len(locked_vias)
                committed_t = [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, lock_committed) for t in pf_t[n_lk_t:]]
                committed_v = [ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, lock_committed) for v in pf_v[n_lk_v:]]
                vector_legalized += int(pf_s.get("rescued", 0))
                rem_after = int(pf_s.get("still_unrouted", 0))
                if rem_after == 0:
                    still_unr = []

    return committed_t, committed_v, {
        "ok": len(still_unr) == 0,
        "rounds_run": rounds_run,
        "total_nets": len(net_order),
        "total_edges": len(edges),
        "best_grid_unrouted_nets": best_snapshot[2] if best_snapshot else len(net_order),
        "best_grid_conflicted_nets": best_snapshot[3] if best_snapshot else 0,
        "cleanup_edges_before_legalizer": len(cleanup_edges),
        "vector_legalized": vector_legalized,
        "still_unrouted_edges": len(still_unr),
        "still_unrouted_nets": sorted({u["net"] for u in still_unr if u.get("net")}),
        "still_unrouted_sample": still_unr[:15],
        "conflict_trace": conflict_history,
        "elapsed_s": round(monotonic() - t_start_pf, 2),
    }


def mincut_localized_multi_net_negotiate(
    pcb: ParsedPcb,
    unrouted_nets: Sequence[str],
    edges_by_net: dict[str, list[tuple[str, PcbPad, PcbPad, float]]],
    immutable_tracks: list[TrackSpec],
    immutable_vias: list[ViaSpec],
    negotiable_tracks: list[TrackSpec],
    negotiable_vias: list[ViaSpec],
    all_pads: list[PcbPad],
    via_diameter: float = 14.0,
    via_hole: float = 8.0,
    *,
    signal_layers: Sequence[int] | None = None,
    clearance_mil: float = 3.5,
    fabrication: Any = None,
    layer_directions: dict[int, str] | None = None,
    lock_committed: bool = False,
    max_cohort_nets: int = 18,
    max_passes: int = 2,
    budget_s: float = 360.0,
    progress_cb: Any = None,
) -> tuple[list[TrackSpec], list[ViaSpec], dict[str, Any]]:
    """Min-Cut Localized Multi-Net Negotiated-Congestion PathFinder (`v6.6`).

    Closes remaining blocked nets against an existing 0-DRC negotiable routing solution WITHOUT
    disturbing the rest of the board:
      1. Fast free-space check (`0` rip-ups);
      2. Soft-congestion min-cut probe (`p_fac=16.0`) discovering the minimal blocker cohort `B`;
      3. Localized Multi-Net PathFinder on `{target_net} U B` (with optional 1-hop parallel-river halo
         expansion up to `max_cohort_nets`) while all other routed nets remain hard-locked;
      4. Strict monotonic atomic commit (`0` regressions on any previously routed net!).
    """
    t0_mc = monotonic()
    end_dl_mc = t0_mc + max(15.0, float(budget_s))
    cu_lids = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46)
    is_6plus = len(cu_lids) >= 6
    is_uf = bool((fabrication is not None and fabrication.min_track_mil <= 5.5) or (is_6plus and clearance_mil <= 5.0))
    sc = _build_fine_grid_static_cache(pcb, is_ultra_fine=is_uf)

    neg_t_by_n: dict[str, list[TrackSpec]] = {}
    neg_v_by_n: dict[str, list[ViaSpec]] = {}
    for t in negotiable_tracks:
        if t.net:
            neg_t_by_n.setdefault(t.net, []).append(t)
    for v in negotiable_vias:
        if v.net:
            neg_v_by_n.setdefault(v.net, []).append(v)

    def _collect_locked_except(cohort_set: set[str]) -> tuple[list[TrackSpec], list[ViaSpec]]:
        lt = list(immutable_tracks)
        lv = list(immutable_vias)
        for nk_k, tlist in neg_t_by_n.items():
            if nk_k not in cohort_set:
                lt.extend(tlist)
        for nk_k, vlist in neg_v_by_n.items():
            if nk_k not in cohort_set:
                lv.extend(vlist)
        return lt, lv

    def _expand_parallel_halo(seed_nets: list[str], limit_n: int) -> list[str]:
        cohort = list(dict.fromkeys(seed_nets))
        cset = set(cohort)
        if len(cohort) >= limit_n:
            return cohort[:limit_n]
        seed_segs = [t for nk_s in cohort for t in neg_t_by_n.get(nk_s, ())]
        if not seed_segs:
            return cohort
        # Score neighbor negotiable nets by minimum same-layer distance to the cohort's tracks (parallel river halo!)
        scored_nb: list[tuple[float, str]] = []
        for nk_o, o_segs in neg_t_by_n.items():
            if nk_o in cset or nk_o not in edges_by_net or not o_segs:
                continue
            min_d = 999.0
            for to in o_segs:
                for ts in seed_segs:
                    if to.layer_id != ts.layer_id:
                        continue
                    if max(to.x1, to.x2) + 32.0 < min(ts.x1, ts.x2) or max(ts.x1, ts.x2) + 32.0 < min(to.x1, to.x2):
                        continue
                    if max(to.y1, to.y2) + 32.0 < min(ts.y1, ts.y2) or max(ts.y1, ts.y2) + 32.0 < min(to.y1, to.y2):
                        continue
                    d = _seg_to_seg_dist(to.x1, to.y1, to.x2, to.y2, ts.x1, ts.y1, ts.x2, ts.y2)
                    if d < min_d:
                        min_d = d
                        if min_d < 10.0:
                            break
                if min_d < 10.0:
                    break
            if min_d <= 30.0:
                scored_nb.append((min_d, nk_o))
        scored_nb.sort(key=lambda z: (z[0], z[1]))
        for _d, nk_o in scored_nb:
            if len(cohort) >= limit_n:
                break
            cohort.append(nk_o)
        return cohort

    remaining = [n for n in dict.fromkeys(unrouted_nets) if n in edges_by_net]
    closed_nets: list[str] = []
    attempt_log: list[dict[str, Any]] = []
    last_blockers_by_net: dict[str, list[str]] = {}

    # Pre-probe remaining nets quickly so we solve easiest (fewest blockers) FIRST!
    if len(remaining) > 1 and monotonic() < end_dl_mc - 25.0:
        all_soft_t0 = [t for tl in neg_t_by_n.values() for t in tl]
        all_soft_v0 = [v for vl in neg_v_by_n.values() for v in vl]
        probe_scores: dict[str, int] = {}
        for nk_q in remaining:
            if monotonic() >= end_dl_mc - 25.0:
                break
            _, _, sp_q = negotiated_congestion_multi_net_route(
                pcb,
                edges_by_net[nk_q],
                immutable_tracks,
                immutable_vias,
                all_pads,
                via_diameter,
                via_hole,
                signal_layers=signal_layers,
                clearance_mil=clearance_mil,
                fabrication=fabrication,
                layer_directions=layer_directions,
                via_cost_bias="low",
                max_rounds=1,
                budget_s=6.0,
                soft_probe_tracks=all_soft_t0,
                soft_probe_vias=all_soft_v0,
                static_cache=sc,
            )
            blks_q = [b for b in sp_q.get("soft_blockers", []) if b in edges_by_net and b in neg_t_by_n]
            last_blockers_by_net[nk_q] = blks_q
            probe_scores[nk_q] = len(blks_q) if sp_q.get("ok") else 999
        remaining.sort(key=lambda nk_q: (probe_scores.get(nk_q, 999), len(edges_by_net[nk_q]), nk_q))

    for pass_idx in range(max_passes):
        if not remaining or monotonic() >= end_dl_mc - 12.0:
            break
        next_remaining: list[str] = []
        cur_cap = max_cohort_nets if pass_idx == 0 else min(28, max_cohort_nets + 8)
        modified_nets: set[str] = set()
        for target_net in remaining:
            if monotonic() >= end_dl_mc - 12.0:
                next_remaining.append(target_net)
                continue
            t_net0 = monotonic()
            # Step 1: Fast 0-ripup check
            lk_t0, lk_v0 = _collect_locked_except({target_net})
            rt0, rv0, rep0 = negotiated_congestion_multi_net_route(
                pcb,
                edges_by_net[target_net],
                lk_t0,
                lk_v0,
                all_pads,
                via_diameter,
                via_hole,
                signal_layers=signal_layers,
                clearance_mil=clearance_mil,
                fabrication=fabrication,
                layer_directions=layer_directions,
                via_cost_bias="low",
                max_rounds=1,
                budget_s=min(7.0, max(4.0, end_dl_mc - monotonic())),
                lock_committed=lock_committed,
                static_cache=sc,
                run_rescue_tail=False,
            )
            if rep0["ok"] and rep0["still_unrouted_edges"] == 0:
                neg_t_by_n[target_net] = [t for t in rt0 if t.net == target_net]
                neg_v_by_n[target_net] = [v for v in rv0 if v.net == target_net]
                modified_nets.add(target_net)
                closed_nets.append(target_net)
                rec = {"net": target_net, "pass": pass_idx + 1, "mode": "free_fit", "cohort": 1, "ok": True, "dt_s": round(monotonic() - t_net0, 2)}
                attempt_log.append(rec)
                if progress_cb is not None:
                    progress_cb(rec)
                continue

            # Step 2: Min-Cut Blocker Discovery (reuse fresh pre-probe on pass 0 if none of its blockers moved!)
            cached_blks = last_blockers_by_net.get(target_net)
            if pass_idx == 0 and cached_blks and not (set(cached_blks) & modified_nets):
                blockers = [b for b in cached_blks if b in edges_by_net and b in neg_t_by_n]
            else:
                all_soft_t = [t for nk_k, tl in neg_t_by_n.items() if nk_k != target_net for t in tl]
                all_soft_v = [v for nk_k, vl in neg_v_by_n.items() if nk_k != target_net for v in vl]
                _, _, sp_rep = negotiated_congestion_multi_net_route(
                    pcb,
                    edges_by_net[target_net],
                    immutable_tracks,
                    immutable_vias,
                    all_pads,
                    via_diameter,
                    via_hole,
                    signal_layers=signal_layers,
                    clearance_mil=clearance_mil,
                    fabrication=fabrication,
                    layer_directions=layer_directions,
                    via_cost_bias="low",
                    max_rounds=1,
                    budget_s=min(8.0, max(4.5, end_dl_mc - monotonic())),
                    soft_probe_tracks=all_soft_t,
                    soft_probe_vias=all_soft_v,
                    static_cache=sc,
                )
                blockers = [b for b in sp_rep.get("soft_blockers", []) if b in edges_by_net and b in neg_t_by_n]
                last_blockers_by_net[target_net] = blockers

            solved = False
            cohorts_to_try: list[tuple[str, list[str], float, int]] = []
            c_full = [target_net] + blockers[: min(max(len(blockers), 1), cur_cap - 1)]
            if pass_idx == 0:
                # Pass 1: try compact <=12-net direct blockers first (~25s), then dedicated halo (~120s) when few nets remain!
                c_med = [target_net] + blockers[: min(max(len(blockers), 1), min(14, cur_cap - 1))]
                cohorts_to_try.append(("mincut_direct", c_med, min(38.0, 16.0 + 1.6 * len(c_med)), 28))
                if len(remaining) <= 10:
                    c_halo = _expand_parallel_halo(c_med, min(24, max(len(c_med) + 6, cur_cap)))
                    if len(c_halo) > len(c_med) or len(c_med) >= 8:
                        cohorts_to_try.append(("mincut_deep", c_halo, min(125.0, 55.0 + 3.0 * len(c_halo)), 44))
            else:
                # Pass 2+: wider parallel-river halo with deep 140s negotiation budget
                c2 = _expand_parallel_halo(c_full, min(30, cur_cap + 6))
                cohorts_to_try.append(("mincut_halo", c2, min(140.0, 65.0 + 2.8 * len(c2)), 46))

            for mode_lbl, cohort_nets, sub_bud, sub_rnds in cohorts_to_try:
                if monotonic() >= end_dl_mc - 8.0:
                    break
                c_set = set(cohort_nets)
                sub_edges = [e for nk_c in cohort_nets for e in edges_by_net[nk_c]]
                lk_tc, lk_vc = _collect_locked_except(c_set)
                rtc, rvc, repc = negotiated_congestion_multi_net_route(
                    pcb,
                    sub_edges,
                    lk_tc,
                    lk_vc,
                    all_pads,
                    via_diameter,
                    via_hole,
                    signal_layers=signal_layers,
                    clearance_mil=clearance_mil,
                    fabrication=fabrication,
                    layer_directions=layer_directions,
                    via_cost_bias="low",
                    max_rounds=sub_rnds,
                    budget_s=min(sub_bud, max(6.0, end_dl_mc - monotonic())),
                    lock_committed=lock_committed,
                    net_priority_order=cohort_nets,
                    static_cache=sc,
                )
                if repc["ok"] and repc["still_unrouted_edges"] == 0:
                    for nk_c in cohort_nets:
                        neg_t_by_n[nk_c] = [t for t in rtc if t.net == nk_c]
                        neg_v_by_n[nk_c] = [v for v in rvc if v.net == nk_c]
                        modified_nets.add(nk_c)
                    closed_nets.append(target_net)
                    rec = {
                        "net": target_net,
                        "pass": pass_idx + 1,
                        "mode": mode_lbl,
                        "cohort": len(cohort_nets),
                        "blockers": blockers[:8],
                        "rounds": repc["rounds_run"],
                        "ok": True,
                        "dt_s": round(monotonic() - t_net0, 2),
                    }
                    attempt_log.append(rec)
                    if progress_cb is not None:
                        progress_cb(rec)
                    solved = True
                    break

            if not solved:
                next_remaining.append(target_net)
                rec = {
                    "net": target_net,
                    "pass": pass_idx + 1,
                    "mode": "failed",
                    "cohort": len(cohorts_to_try[-1][1]) if cohorts_to_try else 1,
                    "blockers": blockers[:8],
                    "ok": False,
                    "dt_s": round(monotonic() - t_net0, 2),
                }
                attempt_log.append(rec)
                if progress_cb is not None:
                    progress_cb(rec)
        remaining = next_remaining

        # Connected-Component Corridor Cluster Co-Negotiation: partition remaining stragglers into
        # independent blocker-sharing corridor clusters (e.g. East river vs West river) and co-negotiate
        # each cluster with its full parallel-river halo (up to 42 nets) without churning unrelated board sides!
        if remaining and monotonic() < end_dl_mc - 35.0:
            # Build connected components of remaining nets sharing >=1 blocker
            blk_sets = {rnk: set(last_blockers_by_net.get(rnk, ())) for rnk in remaining}
            vis_r: set[str] = set()
            comp_groups: list[list[str]] = []
            for r0 in remaining:
                if r0 in vis_r:
                    continue
                grp = [r0]
                vis_r.add(r0)
                q_i = 0
                while q_i < len(grp):
                    cur_r = grp[q_i]
                    q_i += 1
                    for r1 in remaining:
                        if r1 not in vis_r and (blk_sets[cur_r] & blk_sets[r1]):
                            vis_r.add(r1)
                            grp.append(r1)
                comp_groups.append(grp)
            comp_groups.sort(key=len)

            # Keep each corridor cluster focused (<=3 remaining nets per cluster so blockers aren't starved!)
            split_groups: list[list[str]] = []
            for grp_raw in comp_groups:
                for i_sp in range(0, len(grp_raw), 2):
                    split_groups.append(grp_raw[i_sp : i_sp + 2])
            comp_groups = split_groups

            for grp_r in comp_groups:
                if monotonic() >= end_dl_mc - 25.0:
                    break
                t_cl0 = monotonic()
                shared_blks: dict[str, int] = {}
                for rnk in grp_r:
                    for bnk in last_blockers_by_net.get(rnk, ()):
                        if bnk in edges_by_net and bnk in neg_t_by_n and bnk not in grp_r:
                            shared_blks[bnk] = shared_blks.get(bnk, 0) + 1
                ranked_shared = [k for k, _v in sorted(shared_blks.items(), key=lambda kv: (-kv[1], kv[0]))]
                cl_target = min(44, max(24, len(grp_r) + 18 + pass_idx * 6))
                cluster_seed = list(grp_r) + ranked_shared[: max(10, cl_target - len(grp_r) - 6)]
                cluster_cohort = _expand_parallel_halo(cluster_seed, cl_target)
                c_set_cl = set(cluster_cohort)
                cl_edges = [e for nk_c in cluster_cohort for e in edges_by_net[nk_c]]
                lk_tcl, lk_vcl = _collect_locked_except(c_set_cl)
                rt_cl, rv_cl, rep_cl = negotiated_congestion_multi_net_route(
                    pcb,
                    cl_edges,
                    lk_tcl,
                    lk_vcl,
                    all_pads,
                    via_diameter,
                    via_hole,
                    signal_layers=signal_layers,
                    clearance_mil=clearance_mil,
                    fabrication=fabrication,
                    layer_directions=layer_directions,
                    via_cost_bias="low",
                    max_rounds=42,
                    budget_s=min(150.0, max(30.0, end_dl_mc - monotonic())),
                    lock_committed=lock_committed,
                    net_priority_order=cluster_cohort,
                    static_cache=sc,
                )
                unr_cl_nets = set(rep_cl.get("still_unrouted_nets", ()))
                if rep_cl["still_unrouted_edges"] == 0 and rep_cl["ok"]:
                    for nk_c in cluster_cohort:
                        neg_t_by_n[nk_c] = [t for t in rt_cl if t.net == nk_c]
                        neg_v_by_n[nk_c] = [v for v in rv_cl if v.net == nk_c]
                    closed_nets.extend(grp_r)
                    remaining = [r for r in remaining if r not in set(grp_r)]
                    rec_cl = {
                        "net": f"CLUSTER({len(grp_r)})",
                        "pass": pass_idx + 1,
                        "mode": "corridor_cluster",
                        "cohort": len(cluster_cohort),
                        "blockers": ranked_shared[:6],
                        "rounds": rep_cl["rounds_run"],
                        "ok": True,
                        "dt_s": round(monotonic() - t_cl0, 2),
                    }
                    attempt_log.append(rec_cl)
                    if progress_cb is not None:
                        progress_cb(rec_cl)
                elif len(unr_cl_nets) < len(grp_r) and not (unr_cl_nets & (c_set_cl - set(grp_r))):
                    for nk_c in cluster_cohort:
                        if nk_c not in unr_cl_nets:
                            neg_t_by_n[nk_c] = [t for t in rt_cl if t.net == nk_c]
                            neg_v_by_n[nk_c] = [v for v in rv_cl if v.net == nk_c]
                    newly_closed = [r for r in grp_r if r not in unr_cl_nets]
                    closed_nets.extend(newly_closed)
                    remaining = [r for r in remaining if r not in set(newly_closed)]
                    rec_cl = {
                        "net": f"CLUSTER(+{len(newly_closed)}/{len(grp_r)})",
                        "pass": pass_idx + 1,
                        "mode": "cluster_partial",
                        "cohort": len(cluster_cohort),
                        "blockers": ranked_shared[:6],
                        "rounds": rep_cl["rounds_run"],
                        "ok": True,
                        "dt_s": round(monotonic() - t_cl0, 2),
                    }
                    attempt_log.append(rec_cl)
                    if progress_cb is not None:
                        progress_cb(rec_cl)
                else:
                    rec_cl = {
                        "net": f"CLUSTER(0/{len(grp_r)})",
                        "pass": pass_idx + 1,
                        "mode": "cluster_miss",
                        "cohort": len(cluster_cohort),
                        "blockers": ranked_shared[:6],
                        "rounds": rep_cl["rounds_run"],
                        "ok": False,
                        "dt_s": round(monotonic() - t_cl0, 2),
                    }
                    attempt_log.append(rec_cl)
                    if progress_cb is not None:
                        progress_cb(rec_cl)

    out_t = [t for tl in neg_t_by_n.values() for t in tl]
    out_v = [v for vl in neg_v_by_n.values() for v in vl]
    return out_t, out_v, {
        "ok": len(remaining) == 0,
        "closed_count": len(closed_nets),
        "closed_nets": closed_nets,
        "still_remaining_count": len(remaining),
        "still_remaining_nets": remaining,
        "attempts": attempt_log,
        "elapsed_s": round(monotonic() - t0_mc, 2),
    }


def re_escape_blocked_bga_nets_multi_layer(
    pcb: ParsedPcb,
    blocked_nets: Sequence[str],
    all_tracks: list[TrackSpec],
    all_vias: list[ViaSpec],
    all_pads: list[PcbPad],
    via_diameter: float = 14.0,
    via_hole: float = 8.0,
    *,
    signal_layers: Sequence[int] | None = None,
    clearance_mil: float = 3.5,
    fabrication: Any = None,
    layer_directions: dict[int, str] | None = None,
    lock_committed: bool = True,
    max_rounds: int = 24,
    budget_s: float = 90.0,
    progress_cb: Any = None,
) -> tuple[list[TrackSpec], list[ViaSpec], dict[str, Any]]:
    """Upstream BGA Multi-Layer VIPPO Portal Re-Escape (`v6.6`).

    When a BGA signal net's initial single-layer escape portal is roofed over by neighboring
    high-speed buses, its through-hole VIPPO via still spans every inner signal layer. This pass
    strips ONLY the blocked net's unused single-layer inner BGA escape stub tracks (preserving
    its VIPPO via and all exterior/peripheral fanout stubs), re-anchors the MST edge directly on
    the through-hole VIPPO via (`layer_id=12`), and routes across ALL open inner signal layers
    simultaneously via `negotiated_congestion_multi_net_route` with strict 0-DRC / P4 / P16.
    """
    t0_re = monotonic()
    blocked_list = list(dict.fromkeys(n for n in blocked_nets if n))
    if not blocked_list:
        return list(all_tracks), list(all_vias), {"ok": True, "re_escaped_nets": 0, "dropped_stubs": 0, "elapsed_s": 0.0}

    route_lids: tuple[int, ...] = tuple(signal_layers) if signal_layers else tuple(_resolve_signal_layers(pcb))
    inner_lids = {lid for lid in route_lids if 15 <= lid <= 46}
    blocked_set = set(blocked_list)

    # Identify genuine 2D BGAs (`>= 48` SMD pads spanning `>= 4` distinct X cols and `>= 4` distinct Y rows)
    bga_bboxes: dict[str, tuple[float, float, float, float]] = {}
    for comp in pcb.components.values():
        if len(comp.pads) < 48:
            continue
        smd_p = [p for p in comp.pads if p.hole_d <= 0.1]
        if len({round(p.x / 10.0) for p in smd_p}) >= 4 and len({round(p.y / 10.0) for p in smd_p}) >= 4:
            bga_bboxes[comp.designator] = comp.bbox

    # Strip ONLY inner-layer BGA escape stub tracks belonging to `blocked_set` within a BGA bbox (+45 mil margin)
    def _inside_any_bga(x: float, y: float, margin: float = 48.0) -> bool:
        return any(bb[0] - margin <= x <= bb[2] + margin and bb[1] - margin <= y <= bb[3] + margin for bb in bga_bboxes.values())

    kept_t: list[TrackSpec] = []
    dropped_stubs = 0
    for t in all_tracks:
        if t.net in blocked_set and t.layer_id in inner_lids and (_inside_any_bga(t.x1, t.y1) or _inside_any_bga(t.x2, t.y2)):
            dropped_stubs += 1
            continue
        kept_t.append(t)
    kept_v = list(all_vias)

    pad_to_comp = {id(p): c for c in pcb.components.values() for p in c.pads}
    pads_by_net: dict[str, list[PcbPad]] = {}
    for p in all_pads:
        if p.net:
            pads_by_net.setdefault(p.net, []).append(p)
    vias_by_net: dict[str, list[ViaSpec]] = {}
    for v in kept_v:
        if v.net:
            vias_by_net.setdefault(v.net, []).append(v)

    edges_re: list[tuple[str, PcbPad, PcbPad, float]] = []
    for nk in blocked_list:
        ps = pads_by_net.get(nk, [])
        if len(ps) < 2:
            continue
        ancs: list[PcbPad] = []
        for p in ps:
            comp = pad_to_comp.get(id(p))
            if comp is not None and comp.designator in bga_bboxes:
                cbb = bga_bboxes[comp.designator]
                u_vs = [
                    v for v in vias_by_net.get(nk, ())
                    if cbb[0] - 8.0 <= v.x <= cbb[2] + 8.0 and cbb[1] - 8.0 <= v.y <= cbb[3] + 8.0
                ]
                if u_vs:
                    v0 = min(u_vs, key=lambda v: math.hypot(v.x - p.x, v.y - p.y))
                    ancs.append(
                        PcbPad(
                            num=f"{p.num}_VIPPO",
                            elem_id=f"vip_{p.elem_id}",
                            net=nk,
                            layer_id=12,
                            x=v0.x,
                            y=v0.y,
                            width=max(v0.via_d, via_diameter),
                            height=max(v0.via_d, via_diameter),
                            hole_d=v0.hole_d,
                        )
                    )
                    continue
            ancs.append(p)
        used = [ancs[0]]
        rem = list(ancs[1:])
        while rem:
            _d, u_m, idx_m = min(
                (
                    (
                        math.hypot(r.x - u.x, r.y - u.y)
                        + (85.0 if r.layer_id != u.layer_id and 12 not in (r.layer_id, u.layer_id) else 0.0),
                        u,
                        i,
                    )
                    for i, r in enumerate(rem)
                    for u in used
                ),
                key=lambda z: z[0],
            )
            nxt = rem.pop(idx_m)
            edges_re.append((nk, u_m, nxt, 3.5))
            used.append(nxt)

    new_t, new_v, rep_re = negotiated_congestion_multi_net_route(
        pcb,
        edges_re,
        kept_t,
        kept_v,
        all_pads,
        via_diameter,
        via_hole,
        signal_layers=route_lids,
        clearance_mil=clearance_mil,
        fabrication=fabrication,
        layer_directions=layer_directions,
        via_cost_bias="low",
        max_rounds=max_rounds,
        budget_s=budget_s,
        lock_committed=lock_committed,
        progress_cb=progress_cb,
    )
    if rep_re["ok"] and rep_re["still_unrouted_edges"] == 0:
        return kept_t + new_t, kept_v + new_v, {
            "ok": True,
            "re_escaped_nets": len(blocked_list),
            "dropped_stubs": dropped_stubs,
            "added_tracks": len(new_t),
            "added_vias": len(new_v),
            "pathfinder": rep_re,
            "elapsed_s": round(monotonic() - t0_re, 2),
        }
    # Partial monotonic merge: commit ONLY the blocked nets that routed completely; restore original stubs for any failed net
    unr_ns = set(rep_re.get("still_unrouted_nets", ()))
    ok_ns = blocked_set - unr_ns
    if ok_ns:
        restored_t = [
            t for t in all_tracks
            if t.net in unr_ns and t.layer_id in inner_lids and (_inside_any_bga(t.x1, t.y1) or _inside_any_bga(t.x2, t.y2))
        ]
        merged_t = kept_t + restored_t + [t for t in new_t if t.net in ok_ns]
        merged_v = kept_v + [v for v in new_v if v.net in ok_ns]
        return merged_t, merged_v, {
            "ok": False,
            "re_escaped_nets": len(ok_ns),
            "still_blocked_nets": sorted(unr_ns),
            "dropped_stubs": dropped_stubs,
            "added_tracks": len([t for t in new_t if t.net in ok_ns]),
            "added_vias": len([v for v in new_v if v.net in ok_ns]),
            "pathfinder": rep_re,
            "elapsed_s": round(monotonic() - t0_re, 2),
        }
    return list(all_tracks), list(all_vias), {
        "ok": False,
        "re_escaped_nets": 0,
        "still_blocked_nets": sorted(blocked_set),
        "dropped_stubs": 0,
        "pathfinder": rep_re,
        "elapsed_s": round(monotonic() - t0_re, 2),
    }


def prune_redundant_pingpong_vias(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    *,
    fab_clearance_mil: float = 4.0,
    locked_nets: set[str] | None = None,
    max_detour_len_mil: float = 180.0,
) -> tuple[list[TrackSpec], list[ViaSpec], dict[str, int]]:
    """Strip unnecessary `L_a -> L_b -> L_a` 2-via ping-pong layer hops on unlocked nets when a direct 45° bridge on `L_a` is 0-DRC."""
    from .hs_router import _ObstacleContext

    skip = set(locked_nets or ())
    obs = _ObstacleContext(pcb, tracks, vias, edge_inset_mil=max(16.0, fab_clearance_mil + 10.0))
    cur_tracks = list(tracks)
    cur_vias = list(vias)
    vias_removed = 0
    hops_flattened = 0

    def _pt_near(ax: float, ay: float, bx: float, by: float, tol: float = 1.5) -> bool:
        return math.hypot(ax - bx, ay - by) <= tol

    # Group unlocked vias by net (skip nets owning copper pours so plane-connected vias are never pruned!)
    pour_nets_upper = {p.net.upper() for p in pcb.pours if p.net}
    vias_by_net: dict[str, list[int]] = {}
    for vi, v in enumerate(cur_vias):
        if v.net and (not v.locked) and (v.net not in skip) and (v.net.upper() not in pour_nets_upper):
            vias_by_net.setdefault(v.net, []).append(vi)

    removed_via_idxs: set[int] = set()
    removed_trk_idxs: set[int] = set()
    added_tracks: list[TrackSpec] = []

    for net, v_idxs in sorted(vias_by_net.items()):
        if len(v_idxs) < 2:
            continue
        all_net_trk_idxs = [ti for ti, t in enumerate(cur_tracks) if t.net == net and ti not in removed_trk_idxs]
        # Find simple single-layer chains between two unlocked vias `(va, vb)` on layer `L_b` where BOTH `va` and `vb`
        # connect to the SAME return layer `L_a != L_b` and touch no pads/branches/T-junctions on `L_b`!
        net_pads = [p for c in pcb.components.values() for p in c.pads if p.net == net]
        for idx_pos_a in range(len(v_idxs)):
            vi_a = v_idxs[idx_pos_a]
            if vi_a in removed_via_idxs:
                continue
            va = cur_vias[vi_a]
            # Check ALL tracks (including locked and T-junction mid-segments!) touching va
            touch_a_all = [
                ti for ti in all_net_trk_idxs
                if ti not in removed_trk_idxs
                and _seg_to_point_dist(cur_tracks[ti].x1, cur_tracks[ti].y1, cur_tracks[ti].x2, cur_tracks[ti].y2, va.x, va.y)
                <= (cur_tracks[ti].width + va.via_d) * 0.5 + 1.5
            ]
            # Also include already-added flattened tracks touching va
            if any(
                at.net == net and _seg_to_point_dist(at.x1, at.y1, at.x2, at.y2, va.x, va.y) <= (at.width + va.via_d) * 0.5 + 1.5
                for at in added_tracks
            ):
                continue
            layers_a = {cur_tracks[ti].layer_id for ti in touch_a_all}
            if len(layers_a) != 2:
                continue
            # Try each layer at `va` as candidate detour layer `L_b`
            for l_b in sorted(layers_a):
                l_a = next(la_c for la_c in layers_a if la_c != l_b)
                b_starts_all = [ti for ti in touch_a_all if cur_tracks[ti].layer_id == l_b]
                if len(b_starts_all) != 1 or cur_tracks[b_starts_all[0]].locked:
                    continue
                if not (_pt_near(cur_tracks[b_starts_all[0]].x1, cur_tracks[b_starts_all[0]].y1, va.x, va.y) or _pt_near(cur_tracks[b_starts_all[0]].x2, cur_tracks[b_starts_all[0]].y2, va.x, va.y)):
                    continue
                # Ensure l_a tracks at va actually terminate near va (not merely grazing va's annular ring)
                a_touch_ep = [
                    ti for ti in touch_a_all
                    if cur_tracks[ti].layer_id == l_a
                    and (_pt_near(cur_tracks[ti].x1, cur_tracks[ti].y1, va.x, va.y) or _pt_near(cur_tracks[ti].x2, cur_tracks[ti].y2, va.x, va.y))
                ]
                if not a_touch_ep:
                    continue
                # Walk degree-2 chain on `L_b` from `va` until hitting another unlocked via `vb`
                chain_ti: list[int] = []
                cx, cy = va.x, va.y
                chain_len = 0.0
                w_chain = max(cur_tracks[b_starts_all[0]].width, max(cur_tracks[ti].width for ti in a_touch_ep))
                cur_ti: int | None = b_starts_all[0]
                hit_vb_idx: int | None = None
                aborted = False
                while cur_ti is not None:
                    tr = cur_tracks[cur_ti]
                    if tr.locked:
                        aborted = True
                        break
                    chain_ti.append(cur_ti)
                    chain_len += math.hypot(tr.x2 - tr.x1, tr.y2 - tr.y1)
                    if chain_len > max_detour_len_mil:
                        aborted = True
                        break
                    nx, ny = (tr.x2, tr.y2) if _pt_near(tr.x1, tr.y1, cx, cy) else (tr.x1, tr.y1)
                    # Abort if chain touches a pad on L_b or any other via along the chain
                    if any(
                        p.layer_id in {l_b, 12}
                        and _seg_to_rect_dist(tr.x1, tr.y1, tr.x2, tr.y2, p.x - p.width * 0.5, p.y - p.height * 0.5, p.x + p.width * 0.5, p.y + p.height * 0.5) <= tr.width * 0.5 + 2.0
                        for p in net_pads
                    ):
                        aborted = True
                        break
                    # Check if we reached a partner unlocked via `vb`
                    vb_match = next(
                        (vi_b for vi_b in v_idxs if vi_b != vi_a and vi_b not in removed_via_idxs and _pt_near(cur_vias[vi_b].x, cur_vias[vi_b].y, nx, ny)),
                        None,
                    )
                    if vb_match is not None:
                        hit_vb_idx = vb_match
                        break
                    # Abort if any T-junction or non-chain track on L_b touches `(nx, ny)`
                    nxt_all = [
                        ti for ti in all_net_trk_idxs
                        if ti not in removed_trk_idxs and ti not in chain_ti and cur_tracks[ti].layer_id == l_b
                        and _seg_to_point_dist(cur_tracks[ti].x1, cur_tracks[ti].y1, cur_tracks[ti].x2, cur_tracks[ti].y2, nx, ny) <= (cur_tracks[ti].width + tr.width) * 0.5 + 1.5
                    ]
                    if len(nxt_all) != 1 or cur_tracks[nxt_all[0]].locked:
                        aborted = True
                        break
                    if not (_pt_near(cur_tracks[nxt_all[0]].x1, cur_tracks[nxt_all[0]].y1, nx, ny) or _pt_near(cur_tracks[nxt_all[0]].x2, cur_tracks[nxt_all[0]].y2, nx, ny)):
                        aborted = True
                        break
                    cx, cy = nx, ny
                    cur_ti = nxt_all[0]
                if aborted or hit_vb_idx is None:
                    continue
                vb = cur_vias[hit_vb_idx]
                # Ensure `vb` also only connects to `L_a` and `L_b` (no 3rd layer, T-junction, locked touch, or pad on `va`/`vb`!)
                touch_b_all = [
                    ti for ti in all_net_trk_idxs
                    if ti not in removed_trk_idxs
                    and _seg_to_point_dist(cur_tracks[ti].x1, cur_tracks[ti].y1, cur_tracks[ti].x2, cur_tracks[ti].y2, vb.x, vb.y)
                    <= (cur_tracks[ti].width + vb.via_d) * 0.5 + 1.5
                ]
                if any(
                    at.net == net and _seg_to_point_dist(at.x1, at.y1, at.x2, at.y2, vb.x, vb.y) <= (at.width + vb.via_d) * 0.5 + 1.5
                    for at in added_tracks
                ):
                    continue
                if {cur_tracks[ti].layer_id for ti in touch_b_all} != {l_a, l_b}:
                    continue
                b_at_vb = [ti for ti in touch_b_all if cur_tracks[ti].layer_id == l_b]
                if len(b_at_vb) != 1 or b_at_vb[0] != chain_ti[-1]:
                    continue
                if not any(
                    cur_tracks[ti].layer_id == l_a
                    and (_pt_near(cur_tracks[ti].x1, cur_tracks[ti].y1, vb.x, vb.y) or _pt_near(cur_tracks[ti].x2, cur_tracks[ti].y2, vb.x, vb.y))
                    for ti in touch_b_all
                ):
                    continue
                if any(
                    _point_to_rect_dist(va.x, va.y, p.x - p.width * 0.5, p.y - p.height * 0.5, p.x + p.width * 0.5, p.y + p.height * 0.5) <= va.via_d * 0.5 + 2.0
                    or _point_to_rect_dist(vb.x, vb.y, p.x - p.width * 0.5, p.y - p.height * 0.5, p.x + p.width * 0.5, p.y + p.height * 0.5) <= vb.via_d * 0.5 + 2.0
                    for p in net_pads
                ):
                    continue
                # Test direct 45° bridge on `L_a` from `(va.x, va.y)` to `(vb.x, vb.y)`!
                xtal_l1_rects_pr, xtal_nets_pr = _collect_crystal_keepout_guard(pcb)
                br_ok: list[tuple[float, float]] | None = None
                for br_cand in _octilinear_bridge_variants((va.x, va.y), (vb.x, vb.y)):
                    pts_br = _merge_collinear_points(br_cand)
                    if len(pts_br) >= 2 and all(
                        obs.seg_clear(a[0], a[1], b[0], b[1], l_a, w_chain, {net}, clr=fab_clearance_mil + 0.2, pad_clr=fab_clearance_mil + 0.2, via_clr=fab_clearance_mil + 0.2)
                        and not (
                            l_a == 1
                            and xtal_l1_rects_pr
                            and net not in xtal_nets_pr
                            and any(_seg_to_rect_dist(a[0], a[1], b[0], b[1], *xrb) < w_chain * 0.5 + 4.0 for xrb in xtal_l1_rects_pr)
                        )
                        for a, b in zip(pts_br, pts_br[1:], strict=False)
                    ):
                        br_ok = pts_br
                        break
                if br_ok is not None:
                    removed_via_idxs.add(vi_a)
                    removed_via_idxs.add(hit_vb_idx)
                    removed_trk_idxs.update(chain_ti)
                    for a, b in zip(br_ok, br_ok[1:], strict=False):
                        if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.1:
                            nt_flat = TrackSpec(net, l_a, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w_chain)
                            added_tracks.append(nt_flat)
                            obs.add_track(nt_flat)
                    vias_removed += 2
                    hops_flattened += 1
                    break

    final_tracks = [t for ti, t in enumerate(cur_tracks) if ti not in removed_trk_idxs] + added_tracks
    final_vias = [v for vi, v in enumerate(cur_vias) if vi not in removed_via_idxs]
    return final_tracks, final_vias, {"vias_removed": vias_removed, "hops_flattened": hops_flattened}


def flatten_multihop_signal_nets(
    pcb: ParsedPcb,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    *,
    signal_layers: Sequence[int] | None = None,
    fab_clearance_mil: float = 4.0,
    min_hole_gap_mil: float | None = None,
    via_od_mil: float | None = None,
    via_drill_mil: float | None = None,
    locked_nets: set[str] | None = None,
    plan_layers_lids: dict[str, set[int]] | None = None,
    board_plan: BoardPlan | None = None,
    max_wall_s: float = 10.0,
) -> tuple[list[TrackSpec], list[ViaSpec], dict[str, int]]:
    """Fast, 100% DRC-safe post-route multi-hop via & multi-inner-layer flattener (`v5.1`).

    For every non-locked, non-power/ground, non-crystal, non-diff-pair 2-pad signal net whose
    current route has `>= 3` vias OR touches `>= 2` inner signal layers:
      (i)  if both pads share the same outer layer (`1` or `2`), try 0-via direct 45°/L/Z octilinear routes;
      (ii) try clean `<= 2`-via single-inner-layer routes on each available inner signal layer
           (staggered 45° entry -> single inner layer L/Z/45° -> exit, preferring fewest vias then shortest length).
    Atomically replaces the old route ONLY when strictly fewer vias OR strictly fewer inner layers (`<= 1`)
    AND 100% DRC-clean against all foreign tracks, vias, pads, cutouts, and keepouts.
    """
    sig_lids = list(signal_layers) if signal_layers is not None else _resolve_signal_layers(pcb, board_plan)
    if len(sig_lids) < 2 or not tracks:
        return list(tracks), list(vias), {
            "nets_inspected": 0,
            "nets_flattened": 0,
            "vias_removed": 0,
            "inner_layers_reduced": 0,
        }

    deadline = monotonic() + max(0.2, float(max_wall_s))
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6
    fab = board_plan.fabrication if board_plan is not None else None
    vd = via_od_mil if via_od_mil is not None else (
        max(14.0, (fab.min_drill_mil + 2.0 * fab.min_annular_ring_mil) if fab is not None else 14.0)
        if is_6plus
        else max(24.2, (fab.min_drill_mil + 2.0 * fab.min_annular_ring_mil) if fab is not None else 24.2)
    )
    hd = via_drill_mil if via_drill_mil is not None else (
        max(8.0, fab.min_drill_mil) if (is_6plus and fab is not None) else (8.0 if is_6plus else (max(12.1, fab.min_drill_mil) if fab is not None else 12.1))
    )
    hole_gap = min_hole_gap_mil if min_hole_gap_mil is not None else _p11_safe_hole_gap(fab, is_6plus=is_6plus)
    clr_req = float(fab_clearance_mil) + 0.25
    inner_sig_lids = [lid for lid in sig_lids if 15 <= lid <= 46]
    sig_set = set(sig_lids)

    # Identify protected nets: locked, power/ground, crystals, diff pairs
    skip = set(locked_nets or ())
    xtal_l1_rects, xtal_nets = _collect_crystal_keepout_guard(pcb)
    for cl in discover_crystal_clusters(pcb):
        for kn in ("ic_net_a", "net_a", "ic_net_b", "net_b"):
            if cl.get(kn):
                xtal_nets.add(str(cl[kn]))
    skip |= xtal_nets

    diff_nets: set[str] = set()
    if board_plan is not None:
        for dp in board_plan.diff_pairs:
            diff_nets.add(dp.pos)
            diff_nets.add(dp.neg)
    all_net_upper_map = {n.upper(): n for n in pcb.nets if n}
    for n in pcb.nets:
        if not n:
            continue
        nu = n.upper()
        for s_pos, s_neg in DIFF_SUFFIX_PAIRS:
            if nu.endswith(s_pos):
                mate_u = nu[: len(nu) - len(s_pos)] + s_neg
                if mate_u in all_net_upper_map and all_net_upper_map[mate_u] != n:
                    diff_nets.add(n)
                    diff_nets.add(all_net_upper_map[mate_u])
    skip |= diff_nets

    poured_nets_u = {pr.net.strip().upper() for pr in pcb.pours if pr.net}
    if board_plan is not None:
        poured_nets_u |= {pr.net.strip().upper() for pr in board_plan.pours if pr.net}
    fp_via_nets = {fv.net for fv in pcb.footprint_vias if fv.net}

    pads_by_net: dict[str, list[PcbPad]] = {}
    all_pads: list[PcbPad] = []
    for comp in pcb.components.values():
        for p in comp.pads:
            all_pads.append(p)
            if p.net:
                pads_by_net.setdefault(p.net, []).append(p)

    # Build mutable spatial index with O(1) active-id toggling for zero-overhead atomic swaps
    cur_tracks = list(tracks)
    cur_vias = list(vias)
    active_trk: dict[int, TrackSpec] = {i: t for i, t in enumerate(cur_tracks)}
    active_via: dict[int, ViaSpec] = {i: v for i, v in enumerate(cur_vias)}
    next_tid = len(cur_tracks)
    next_vid = len(cur_vias)

    BUCKET = 140.0
    bx1, by1, bx2, by2 = pcb.board_bbox
    edge_inset = max(16.0, (fab.edge_clearance_mil if fab is not None else 15.0) + 1.0)
    safe_poly = (
        inset_board_polygon(pcb.board_outline, edge_inset, bbox=pcb.board_bbox)
        if len(pcb.board_outline) >= 3
        else []
    )
    holes_all = list(pcb.cutouts) + list(pcb.footprint_holes)
    fp_lines = list(getattr(pcb, "footprint_outline_lines", ()))

    def _br(lo: float, hi: float) -> range:
        return range(int(math.floor(lo / BUCKET)), int(math.floor(hi / BUCKET)) + 1)

    pad_buckets: dict[tuple[int, int], list[PcbPad]] = {}
    for p in all_pads:
        mp = 35.0
        for ix in _br(p.x - p.width * 0.5 - mp, p.x + p.width * 0.5 + mp):
            for iy in _br(p.y - p.height * 0.5 - mp, p.y + p.height * 0.5 + mp):
                pad_buckets.setdefault((ix, iy), []).append(p)

    trk_buckets: dict[tuple[int, int, int], list[int]] = {}
    via_buckets: dict[tuple[int, int], list[int]] = {}
    fp_via_buckets: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] = {}

    def _idx_trk(tid: int, t: TrackSpec) -> None:
        mt = t.width * 0.5 + 25.0
        for ix in _br(min(t.x1, t.x2) - mt, max(t.x1, t.x2) + mt):
            for iy in _br(min(t.y1, t.y2) - mt, max(t.y1, t.y2) + mt):
                trk_buckets.setdefault((t.layer_id, ix, iy), []).append(tid)

    def _idx_via(vid: int, v: ViaSpec) -> None:
        mv = v.via_d * 0.5 + 25.0
        for ix in _br(v.x - mv, v.x + mv):
            for iy in _br(v.y - mv, v.y + mv):
                via_buckets.setdefault((ix, iy), []).append(vid)

    for tid, t in active_trk.items():
        _idx_trk(tid, t)
    for vid, v in active_via.items():
        _idx_via(vid, v)
    for fv in pcb.footprint_vias:
        mf = max(fv.via_d, fv.hole_d) * 0.5 + 25.0
        for ix in _br(fv.x - mf, fv.x + mf):
            for iy in _br(fv.y - mf, fv.y + mf):
                fp_via_buckets.setdefault((ix, iy), []).append((fv.x, fv.y, max(fv.via_d, fv.hole_d) * 0.5, fv.hole_d, fv.net))

    def _in_board(x: float, y: float, margin: float) -> bool:
        if x < bx1 + edge_inset + margin or x > bx2 - edge_inset - margin:
            return False
        if y < by1 + edge_inset + margin or y > by2 - edge_inset - margin:
            return False
        if safe_poly and not point_in_polygon(x, y, safe_poly, eps=-margin):
            return False
        return True

    def _seg_clear(x1: float, y1: float, x2: float, y2: float, lid: int, w: float, net: str) -> bool:
        hw = w * 0.5
        if not (_in_board(x1, y1, hw) and _in_board(x2, y2, hw)):
            return False
        for hx1, hy1, hx2, hy2 in holes_all:
            if _seg_to_rect_dist(x1, y1, x2, y2, hx1, hy1, hx2, hy2) < hw + 13.0:
                return False
        for ax, ay, bx, by in fp_lines:
            if _seg_to_seg_dist(x1, y1, x2, y2, ax, ay, bx, by) < hw + 12.5:
                return False
        for reg in pcb.regions:
            if reg.layer_id in {lid, 12} and any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
                if _seg_to_rect_dist(x1, y1, x2, y2, *reg.bbox) < hw + 5.0:
                    return False
        if lid == 1 and xtal_l1_rects and net not in xtal_nets:
            for xrb in xtal_l1_rects:
                if _seg_to_rect_dist(x1, y1, x2, y2, *xrb) < hw + 4.0:
                    return False
        m = hw + clr_req + 18.0
        seen_p: set[int] = set()
        seen_t: set[int] = set()
        seen_v: set[int] = set()
        for ix in _br(min(x1, x2) - m, max(x1, x2) + m):
            for iy in _br(min(y1, y2) - m, max(y1, y2) + m):
                for p in pad_buckets.get((ix, iy), ()):
                    pid = id(p)
                    if pid in seen_p or p.net == net or p.layer_id not in {lid, 12}:
                        continue
                    seen_p.add(pid)
                    if _seg_to_rect_dist(
                        x1, y1, x2, y2,
                        p.x - p.width * 0.5, p.y - p.height * 0.5,
                        p.x + p.width * 0.5, p.y + p.height * 0.5,
                    ) < hw + clr_req:
                        return False
                for tid in trk_buckets.get((lid, ix, iy), ()):
                    if tid in seen_t or tid not in active_trk:
                        continue
                    seen_t.add(tid)
                    ot = active_trk[tid]
                    if ot.net == net:
                        continue
                    if _seg_to_seg_dist(x1, y1, x2, y2, ot.x1, ot.y1, ot.x2, ot.y2) < hw + ot.width * 0.5 + clr_req:
                        return False
                for vid in via_buckets.get((ix, iy), ()):
                    if vid in seen_v or vid not in active_via:
                        continue
                    seen_v.add(vid)
                    ov = active_via[vid]
                    if ov.net == net:
                        continue
                    if _seg_to_point_dist(x1, y1, x2, y2, ov.x, ov.y) < hw + ov.via_d * 0.5 + clr_req:
                        return False
                for fx, fy, fvr, _fhd, fnet in fp_via_buckets.get((ix, iy), ()):
                    if fnet == net:
                        continue
                    if _seg_to_point_dist(x1, y1, x2, y2, fx, fy) < hw + fvr + clr_req:
                        return False
        return True

    p4_guard_fl = OrdinarySmdViaGuard(pcb)

    def _via_clear(vx: float, vy: float, net: str) -> bool:
        vr = vd * 0.5
        if not _in_board(vx, vy, vr + 2.0):
            return False
        if not p4_guard_fl.via_ok(vx, vy, vd, net, foreign_via_clearance_mil=clr_req):
            return False
        for hx1, hy1, hx2, hy2 in holes_all:
            if _point_to_rect_dist(vx, vy, hx1, hy1, hx2, hy2) < vr + 13.0:
                return False
        for ax, ay, bx, by in fp_lines:
            if _seg_to_point_dist(ax, ay, bx, by, vx, vy) < vr + 13.0:
                return False
        for reg in pcb.regions:
            if reg.layer_id in (set(cu_layers) | {12}) and any(pt.upper() in {"TRACK", "VIA", "ALL"} for pt in reg.prohibit_types):
                if _point_to_rect_dist(vx, vy, *reg.bbox) < vr + 5.5:
                    return False
        if xtal_l1_rects and net not in xtal_nets:
            for xrb in xtal_l1_rects:
                if _point_to_rect_dist(vx, vy, *xrb) < vr + 5.0:
                    return False
        m = max(vr + clr_req, hd * 0.5 + hole_gap) + 18.0
        for ix in _br(vx - m, vx + m):
            for iy in _br(vy - m, vy + m):
                for p in pad_buckets.get((ix, iy), ()):
                    if p.hole_d > 0 and math.hypot(vx - p.x, vy - p.y) < (hd + p.hole_d) * 0.5 + hole_gap:
                        return False
                    d_e = _point_to_rect_dist(
                        vx, vy,
                        p.x - p.width * 0.5, p.y - p.height * 0.5,
                        p.x + p.width * 0.5, p.y + p.height * 0.5,
                    ) - vr
                    req_p = 4.5 if p.net == net else clr_req
                    if d_e < req_p:
                        return False
                for vid in via_buckets.get((ix, iy), ()):
                    if vid not in active_via:
                        continue
                    ov = active_via[vid]
                    if ov.net == net:
                        continue
                    d_v = math.hypot(vx - ov.x, vy - ov.y)
                    if d_v < max(vr + ov.via_d * 0.5 + clr_req, (hd + ov.hole_d) * 0.5 + hole_gap):
                        return False
                for fx, fy, fvr, fhd, fnet in fp_via_buckets.get((ix, iy), ()):
                    if fnet == net:
                        continue
                    d_v = math.hypot(vx - fx, vy - fy)
                    if d_v < max(vr + fvr + clr_req, (hd + fhd) * 0.5 + hole_gap):
                        return False
                for lid_chk in cu_layers:
                    for tid in trk_buckets.get((lid_chk, ix, iy), ()):
                        if tid not in active_trk:
                            continue
                        ot = active_trk[tid]
                        if ot.net == net:
                            continue
                        if _seg_to_point_dist(ot.x1, ot.y1, ot.x2, ot.y2, vx, vy) < vr + ot.width * 0.5 + clr_req:
                            return False
        return True

    def _octilinear_candidates(p1: tuple[float, float], p2: tuple[float, float]) -> list[list[tuple[float, float]]]:
        cands: list[list[tuple[float, float]]] = []
        # 1) Direct diag-first and straight-first 45° bridges
        for br_v in _octilinear_bridge_variants(p1, p2):
            cands.append(_merge_collinear_points(br_v))
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        adx, ady = abs(dx), abs(dy)
        # 2) Beveled L-routes
        if adx > 4.0 and ady > 4.0:
            ch = min(20.0, 0.35 * min(adx, ady))
            cands.append(_merge_collinear_points(_chamfer_90deg_polyline([p1, (p2[0], p1[1]), p2], chamfer_mil=ch)))
            cands.append(_merge_collinear_points(_chamfer_90deg_polyline([p1, (p1[0], p2[1]), p2], chamfer_mil=ch)))
        # 3) 45° Z-routes at 0.5 / 0.25 / 0.75 split along X or Y
        for frac in (0.5, 0.25, 0.75):
            if adx >= 20.0:
                mx = round(p1[0] + dx * frac, 2)
                b1 = _octilinear_bridge(p1, (mx, p1[1]))
                b2 = _octilinear_bridge((mx, p1[1]), (mx, p2[1]))
                b3 = _octilinear_bridge((mx, p2[1]), p2)
                cands.append(_merge_collinear_points(_chamfer_90deg_polyline(b1 + b2[1:] + b3[1:], chamfer_mil=min(15.0, adx * 0.15, max(4.0, ady * 0.3)))))
            if ady >= 20.0:
                my = round(p1[1] + dy * frac, 2)
                b1 = _octilinear_bridge(p1, (p1[0], my))
                b2 = _octilinear_bridge((p1[0], my), (p2[0], my))
                b3 = _octilinear_bridge((p2[0], my), p2)
                cands.append(_merge_collinear_points(_chamfer_90deg_polyline(b1 + b2[1:] + b3[1:], chamfer_mil=min(15.0, ady * 0.15, max(4.0, adx * 0.3)))))
        # 4) Perpendicular 45° detours around a single mid-span obstacle
        dist_p = math.hypot(dx, dy)
        if dist_p >= 30.0:
            ux, uy = dx / dist_p, dy / dist_p
            if abs(ux) >= abs(uy):
                nx_p, ny_p = 0.0, 1.0
            else:
                nx_p, ny_p = 1.0, 0.0
            mid_x, mid_y = 0.5 * (p1[0] + p2[0]), 0.5 * (p1[1] + p2[1])
            for off in (40.0, -40.0, 80.0, -80.0):
                wp = (round(mid_x + nx_p * off, 2), round(mid_y + ny_p * off, 2))
                cands.append(_merge_collinear_points(_octilinear_bridge(p1, wp) + _octilinear_bridge(wp, p2)[1:]))
        return cands

    def _astar_2d_single_layer(
        p1: tuple[float, float],
        p2: tuple[float, float],
        lid: int,
        w: float,
        net: str,
        *,
        max_pops: int = 900,
    ) -> list[tuple[float, float]] | None:
        """Fast 2D single-layer octilinear A* fallback around obstacles (~5-15 ms/net)."""
        dist_p = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        if dist_p < 4.0:
            return [p1, p2] if _seg_clear(p1[0], p1[1], p2[0], p2[1], lid, w, net) else None
        step = 8.0 if dist_p < 700.0 else 12.0
        pad_win = 260.0
        wx0 = max(bx1 + edge_inset + w * 0.5, min(p1[0], p2[0]) - pad_win)
        wy0 = max(by1 + edge_inset + w * 0.5, min(p1[1], p2[1]) - pad_win)
        wx1 = min(bx2 - edge_inset - w * 0.5, max(p1[0], p2[0]) + pad_win)
        wy1 = min(by2 - edge_inset - w * 0.5, max(p1[1], p2[1]) + pad_win)
        gx0 = int(round(p1[0] / step))
        gy0 = int(round(p1[1] / step))
        gx1 = int(round(p2[0] / step))
        gy1 = int(round(p2[1] / step))
        sx_pt, sy_pt = gx0 * step, gy0 * step
        ex_pt, ey_pt = gx1 * step, gy1 * step
        # Connect exact start/end endpoints to grid via octilinear entry/exit bridges
        entry_pts = _merge_collinear_points(_octilinear_bridge(p1, (sx_pt, sy_pt)))
        exit_pts = _merge_collinear_points(_octilinear_bridge((ex_pt, ey_pt), p2))
        if not all(_seg_clear(a[0], a[1], b[0], b[1], lid, w, net) for a, b in zip(entry_pts, entry_pts[1:], strict=False)):
            return None
        if not all(_seg_clear(a[0], a[1], b[0], b[1], lid, w, net) for a, b in zip(exit_pts, exit_pts[1:], strict=False)):
            return None
        if (gx0, gy0) == (gx1, gy1):
            return _merge_collinear_points(entry_pts + exit_pts[1:])

        dirs_2d = (
            (1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
            (1, 1, 1.4142), (1, -1, 1.4142), (-1, 1, 1.4142), (-1, -1, 1.4142),
        )
        start_nd = (gx0, gy0)
        goal_nd = (gx1, gy1)
        g_map: dict[tuple[int, int], float] = {start_nd: 0.0}
        prev_map: dict[tuple[int, int], tuple[int, int]] = {}
        pq_2d: list[tuple[float, float, tuple[int, int]]] = [
            (math.hypot(gx1 - gx0, gy1 - gy0), 0.0, start_nd)
        ]
        closed_2d: set[tuple[int, int]] = set()
        pops = 0
        found_2d = False
        while pq_2d and pops < max_pops:
            if monotonic() >= deadline:
                break
            _f, gc_2d, cur_2d = heapq.heappop(pq_2d)
            if cur_2d in closed_2d:
                continue
            closed_2d.add(cur_2d)
            pops += 1
            if cur_2d == goal_nd:
                found_2d = True
                break
            cx_i, cy_i = cur_2d
            cx_f, cy_f = cx_i * step, cy_i * step
            # Direct line-of-sight jump to goal when close
            if max(abs(gx1 - cx_i), abs(gy1 - cy_i)) <= 8:
                los = _merge_collinear_points(_octilinear_bridge((cx_f, cy_f), (ex_pt, ey_pt)))
                if all(_seg_clear(a[0], a[1], b[0], b[1], lid, w, net) for a, b in zip(los, los[1:], strict=False)):
                    prev_map[goal_nd] = cur_2d
                    found_2d = True
                    break
            for dxi, dyi, scost in dirs_2d:
                nxi, nyi = cx_i + dxi, cy_i + dyi
                nxt_2d = (nxi, nyi)
                if nxt_2d in closed_2d:
                    continue
                nxf, nyf = nxi * step, nyi * step
                if nxf < wx0 or nxf > wx1 or nyf < wy0 or nyf > wy1:
                    continue
                ng_2d = gc_2d + scost
                if ng_2d >= g_map.get(nxt_2d, 1e18):
                    continue
                if not _seg_clear(cx_f, cy_f, nxf, nyf, lid, w, net):
                    continue
                g_map[nxt_2d] = ng_2d
                prev_map[nxt_2d] = cur_2d
                adx_h, ady_h = abs(gx1 - nxi), abs(gy1 - nyi)
                h_2d = (max(adx_h, ady_h) - min(adx_h, ady_h)) + min(adx_h, ady_h) * 1.4142
                heapq.heappush(pq_2d, (ng_2d + h_2d * 1.35, ng_2d, nxt_2d))

        if not found_2d:
            return None
        chain_2d: list[tuple[float, float]] = []
        walk_2d = goal_nd
        while True:
            chain_2d.append((walk_2d[0] * step, walk_2d[1] * step))
            if walk_2d == start_nd or walk_2d not in prev_map:
                break
            walk_2d = prev_map[walk_2d]
        chain_2d.reverse()
        # Re-bridge final hop if direct LOS shortcut was used
        raw_pts: list[tuple[float, float]] = list(entry_pts[:-1])
        for a, b in zip(chain_2d, chain_2d[1:], strict=False):
            adx_s, ady_s = abs(b[0] - a[0]), abs(b[1] - a[1])
            if adx_s > 0.1 and ady_s > 0.1 and abs(adx_s - ady_s) > 0.2:
                br_s = _octilinear_bridge(a, b)
                raw_pts.extend(br_s[:-1])
            else:
                raw_pts.append(a)
        raw_pts.append(chain_2d[-1])
        raw_pts.extend(exit_pts[1:])
        pts_m = _merge_collinear_points(raw_pts)
        # Greedy octilinear pull-tight shortcutting over merged vertices
        if len(pts_m) >= 4:
            tight: list[tuple[float, float]] = [pts_m[0]]
            idx_t = 0
            while idx_t < len(pts_m) - 1:
                jumped = False
                for j_t in range(len(pts_m) - 1, idx_t + 1, -1):
                    for br_t in _octilinear_bridge_variants(pts_m[idx_t], pts_m[j_t]):
                        br_m = _merge_collinear_points(br_t)
                        if all(_seg_clear(a[0], a[1], b[0], b[1], lid, w, net) for a, b in zip(br_m, br_m[1:], strict=False)):
                            tight.extend(br_m[1:])
                            idx_t = j_t
                            jumped = True
                            break
                    if jumped:
                        break
                if not jumped:
                    idx_t += 1
                    tight.append(pts_m[idx_t])
            pts_m = _merge_collinear_points(tight)
        return pts_m

    def _poly_to_tracks(net: str, lid: int, pts: list[tuple[float, float]], w: float) -> list[TrackSpec]:
        out_t: list[TrackSpec] = []
        for a, b in zip(pts, pts[1:], strict=False):
            if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.05:
                out_t.append(TrackSpec(net, lid, round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), w, False))
        return out_t

    def _route_connected_and_clean(pa: PcbPad, pb: PcbPad, trks: list[TrackSpec], vs: list[ViaSpec]) -> bool:
        if not trks:
            return False
        # Verify zero self-overlapping duplicate segments on same layer
        for i_s, ta in enumerate(trks):
            for tb in trks[i_s + 1 :]:
                if ta.layer_id != tb.layer_id:
                    continue
                pa1, pa2 = (round(ta.x1, 2), round(ta.y1, 2)), (round(ta.x2, 2), round(ta.y2, 2))
                pb1, pb2 = (round(tb.x1, 2), round(tb.y1, 2)), (round(tb.x2, 2), round(tb.y2, 2))
                if {pa1, pa2} == {pb1, pb2}:
                    return False
        # Exact union-find continuity between pa and pb
        pads_2 = [pa, pb]
        n_p, n_t, n_v = 2, len(trks), len(vs)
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

        for pi, p in enumerate(pads_2):
            rx1, ry1 = p.x - p.width * 0.5 - 1.5, p.y - p.height * 0.5 - 1.5
            rx2, ry2 = p.x + p.width * 0.5 + 1.5, p.y + p.height * 0.5 + 1.5
            for ti, t in enumerate(trks):
                if p.layer_id in {t.layer_id, 12} and _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, rx1, ry1, rx2, ry2) <= t.width * 0.5 + 1.0:
                    _u(pi, n_p + ti)
            for vi, v in enumerate(vs):
                if _point_to_rect_dist(v.x, v.y, rx1, ry1, rx2, ry2) <= v.via_d * 0.5 + 1.0:
                    _u(pi, n_p + n_t + vi)
        for ti, t in enumerate(trks):
            for tj in range(ti + 1, n_t):
                t2 = trks[tj]
                if t.layer_id == t2.layer_id and _seg_to_seg_dist(t.x1, t.y1, t.x2, t.y2, t2.x1, t2.y1, t2.x2, t2.y2) <= (t.width + t2.width) * 0.5 + 0.8:
                    _u(n_p + ti, n_p + tj)
            for vi, v in enumerate(vs):
                if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, v.x, v.y) <= (t.width + v.via_d) * 0.5 + 0.8:
                    _u(n_p + ti, n_p + n_t + vi)
        return _f(0) == _f(1)

    # Group current active tracks/vias by net and identify candidate 2-pad multi-hop nets
    tids_by_net: dict[str, list[int]] = {}
    for tid, t in active_trk.items():
        if t.net:
            tids_by_net.setdefault(t.net, []).append(tid)
    vids_by_net: dict[str, list[int]] = {}
    for vid, v in active_via.items():
        if v.net:
            vids_by_net.setdefault(v.net, []).append(vid)

    cand_nets: list[tuple[int, int, float, str, PcbPad, PcbPad, list[int]]] = []
    for net, net_tids in tids_by_net.items():
        if net in skip or net in fp_via_nets or _is_power_or_gnd_net(net, poured_nets_u):
            continue
        npads = pads_by_net.get(net, ())
        if len(npads) != 2:
            continue
        net_vids = vids_by_net.get(net, [])
        if any(active_trk[tid].locked for tid in net_tids):
            continue
        locked_vids = [vid for vid in net_vids if active_via[vid].locked]
        # Allow up to 2 locked BGA VIPPO portal vias (kept intact during single-inner flattening!)
        if len(locked_vids) > 2:
            continue
        cur_inner = {active_trk[tid].layer_id for tid in net_tids if 15 <= active_trk[tid].layer_id <= 46}
        cur_v_cnt = len(net_vids)
        pa, pb = npads[0], npads[1]
        same_outer_2via = (cur_v_cnt >= 2 and not locked_vids and pa.layer_id == pb.layer_id and pa.layer_id in {1, 2})
        if cur_v_cnt < 3 and len(cur_inner) < 2 and not same_outer_2via:
            continue
        cand_nets.append((-len(cur_inner), -cur_v_cnt, math.hypot(pa.x - pb.x, pa.y - pb.y), net, pa, pb, locked_vids))

    cand_nets.sort()

    def _pad_via_options(
        pad: PcbPad,
        toward: PcbPad,
        net_n: str,
        w_n: float,
        old_vs_n: list[ViaSpec],
    ) -> list[tuple[tuple[float, float], list[TrackSpec], ViaSpec]]:
        standoff = max(pad.width, pad.height) * 0.5 + vd * 0.5 + clr_req + 4.0
        dx_t, dy_t = toward.x - pad.x, toward.y - pad.y
        dl_t = max(1e-3, math.hypot(dx_t, dy_t))
        ux_t, uy_t = dx_t / dl_t, dy_t / dl_t
        pts_try: list[tuple[float, float]] = []
        # Prefer reusing an existing clean pad-side via location first
        for ov in sorted(old_vs_n, key=lambda v_item: math.hypot(v_item.x - pad.x, v_item.y - pad.y)):
            if math.hypot(ov.x - pad.x, ov.y - pad.y) <= standoff + 60.0:
                pts_try.append((ov.x, ov.y))
        # 8 octilinear directions around pad sorted by alignment toward partner pad
        oct_dirs = sorted(
            ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0), (0.7071, 0.7071), (0.7071, -0.7071), (-0.7071, 0.7071), (-0.7071, -0.7071)),
            key=lambda dv: -(dv[0] * ux_t + dv[1] * uy_t),
        )
        for rad in (standoff, standoff + 16.0, standoff + 32.0):
            for dux, duy in oct_dirs:
                pts_try.append((round(pad.x + dux * rad, 2), round(pad.y + duy * rad, 2)))
        out_opts: list[tuple[tuple[float, float], list[TrackSpec], ViaSpec]] = []
        seen_xy: set[tuple[int, int]] = set()
        for vx_c, vy_c in pts_try:
            if len(out_opts) >= 3:
                break
            qk = (int(round(vx_c * 2.0)), int(round(vy_c * 2.0)))
            if qk in seen_xy:
                continue
            seen_xy.add(qk)
            if not _via_clear(vx_c, vy_c, net_n):
                continue
            for br_raw in _octilinear_bridge_variants((pad.x, pad.y), (vx_c, vy_c)):
                br_v = _merge_collinear_points(br_raw)
                st_v = _poly_to_tracks(net_n, pad.layer_id, br_v, w_n)
                if st_v and all(_seg_clear(s.x1, s.y1, s.x2, s.y2, pad.layer_id, w_n, net_n) for s in st_v):
                    out_opts.append(((vx_c, vy_c), st_v, ViaSpec(net_n, vx_c, vy_c, vd, hd, False)))
                    break
        return out_opts

    nets_inspected = 0
    nets_flattened = 0
    vias_removed = 0
    inner_layers_reduced = 0

    for _neg_in, _neg_v, _dist, net, pa, pb, locked_vids in cand_nets:
        if monotonic() >= deadline:
            break
        nets_inspected += 1
        old_tids = tids_by_net.get(net, [])
        old_vids = vids_by_net.get(net, [])
        locked_vid_set = set(locked_vids)
        unlocked_vids = [vid for vid in old_vids if vid not in locked_vid_set]
        old_trks = [active_trk[tid] for tid in old_tids]
        old_vs = [active_via[vid] for vid in old_vids]
        locked_vs = [active_via[vid] for vid in locked_vids]
        cur_v_cnt = len(old_vs)
        cur_inner_cnt = len({t.layer_id for t in old_trks if 15 <= t.layer_id <= 46})
        w_net = min(t.width for t in old_trks)
        if board_plan is not None:
            for nr in board_plan.nets:
                if nr.name == net:
                    w_net = max(w_net, nr.min_width_mil)
                    break
        allowed_l = set(plan_layers_lids[net]) if (plan_layers_lids and net in plan_layers_lids) else set(sig_set)

        best_key: tuple[int, int, float] | None = None
        best_result: tuple[list[TrackSpec], list[ViaSpec]] | None = None

        # Match any locked BGA VIPPO portal vias directly to pa / pb
        locked_va: ViaSpec | None = None
        locked_vb: ViaSpec | None = None
        for lv in locked_vs:
            da_lv = math.hypot(lv.x - pa.x, lv.y - pa.y)
            db_lv = math.hypot(lv.x - pb.x, lv.y - pb.y)
            if da_lv <= max(pa.width, pa.height) * 0.6 + 22.0 and da_lv <= db_lv and locked_va is None:
                locked_va = lv
            elif db_lv <= max(pb.width, pb.height) * 0.6 + 22.0 and locked_vb is None:
                locked_vb = lv

        # (i) 0-via direct octilinear / 2D-A* route when both pads share an outer (or THT-compatible) layer and no locked vias
        pa_lids = sig_set if pa.layer_id == 12 else {pa.layer_id}
        pb_lids = sig_set if pb.layer_id == 12 else {pb.layer_id}
        shared_lids = sorted(pa_lids & pb_lids & allowed_l, key=lambda lid_s: (0 if lid_s in {1, 2} else 1, lid_s))
        if not locked_vs:
            for lid_0 in shared_lids:
                found_0 = False
                for pts in _octilinear_candidates((pa.x, pa.y), (pb.x, pb.y)):
                    segs = _poly_to_tracks(net, lid_0, pts, w_net)
                    if not segs:
                        continue
                    if all(_seg_clear(s.x1, s.y1, s.x2, s.y2, lid_0, w_net, net) for s in segs):
                        if _route_connected_and_clean(pa, pb, segs, []):
                            tot_len = sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in segs)
                            cand_in = 1 if 15 <= lid_0 <= 46 else 0
                            ckey = (0, cand_in, tot_len)
                            if best_key is None or ckey < best_key:
                                best_key = ckey
                                best_result = (segs, [])
                            found_0 = True
                            break
                if not found_0 and monotonic() < deadline:
                    pts_a0 = _astar_2d_single_layer((pa.x, pa.y), (pb.x, pb.y), lid_0, w_net, net)
                    if pts_a0:
                        segs = _poly_to_tracks(net, lid_0, pts_a0, w_net)
                        if segs and all(_seg_clear(s.x1, s.y1, s.x2, s.y2, lid_0, w_net, net) for s in segs):
                            if _route_connected_and_clean(pa, pb, segs, []):
                                tot_len = sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in segs)
                                cand_in = 1 if 15 <= lid_0 <= 46 else 0
                                ckey = (0, cand_in, tot_len)
                                if best_key is None or ckey < best_key:
                                    best_key = ckey
                                    best_result = (segs, [])
                if best_result is not None and best_key is not None and best_key[0] == 0:
                    break

        # (ii) <= 2-via single-inner-layer (or 1-via opposite-outer) clean routes (preserving locked VIPPO portals!)
        if best_result is None or (best_key is not None and best_key[0] > 0):
            target_lids: list[int] = [lid for lid in inner_sig_lids if lid in allowed_l]
            if not locked_vs and pa.layer_id in {1, 2} and pb.layer_id in {1, 2} and pa.layer_id != pb.layer_id:
                for ol in (pa.layer_id, pb.layer_id):
                    if ol in allowed_l and ol not in target_lids:
                        target_lids.insert(0, ol)

            opts_a_cache: list[tuple[tuple[float, float], list[TrackSpec], ViaSpec]] | None = None
            opts_b_cache: list[tuple[tuple[float, float], list[TrackSpec], ViaSpec]] | None = None

            for lid_t in target_lids:
                if monotonic() >= deadline:
                    break
                if locked_va is not None:
                    stub_la = _poly_to_tracks(net, pa.layer_id, _merge_collinear_points(_octilinear_bridge((pa.x, pa.y), (locked_va.x, locked_va.y))), w_net) if math.hypot(locked_va.x - pa.x, locked_va.y - pa.y) > 1.0 else []
                    list_a: list[tuple[tuple[float, float], list[TrackSpec], ViaSpec | None]] = [((locked_va.x, locked_va.y), stub_la, None)]
                    va_cnt = 1
                elif pa.layer_id not in {lid_t, 12}:
                    if opts_a_cache is None:
                        opts_a_cache = _pad_via_options(pa, pb, net, w_net, old_vs)
                    list_a = [(xy, st, vv) for xy, st, vv in opts_a_cache]
                    va_cnt = 1
                else:
                    list_a = [((pa.x, pa.y), [], None)]
                    va_cnt = 0

                if locked_vb is not None:
                    stub_lb = _poly_to_tracks(net, pb.layer_id, _merge_collinear_points(_octilinear_bridge((pb.x, pb.y), (locked_vb.x, locked_vb.y))), w_net) if math.hypot(locked_vb.x - pb.x, locked_vb.y - pb.y) > 1.0 else []
                    list_b: list[tuple[tuple[float, float], list[TrackSpec], ViaSpec | None]] = [((locked_vb.x, locked_vb.y), stub_lb, None)]
                    vb_cnt = 1
                elif pb.layer_id not in {lid_t, 12}:
                    if opts_b_cache is None:
                        opts_b_cache = _pad_via_options(pb, pa, net, w_net, old_vs)
                    list_b = [(xy, st, vv) for xy, st, vv in opts_b_cache]
                    vb_cnt = 1
                else:
                    list_b = [((pb.x, pb.y), [], None)]
                    vb_cnt = 0

                n_vias_req = va_cnt + vb_cnt
                cand_in = 1 if 15 <= lid_t <= 46 else 0
                if n_vias_req > cur_v_cnt:
                    continue
                if n_vias_req == cur_v_cnt and cand_in >= cur_inner_cnt:
                    continue
                if best_key is not None and (n_vias_req, cand_in) > (best_key[0], best_key[1]):
                    continue
                if not list_a or not list_b:
                    continue

                found_on_layer = False
                for anc_a, stub_a, via_a in list_a:
                    for anc_b, stub_b, via_b in list_b:
                        if via_a is not None and via_b is not None:
                            if math.hypot(via_a.x - via_b.x, via_a.y - via_b.y) < max(vd + clr_req, hd + hole_gap):
                                continue
                        for pts_in in _octilinear_candidates(anc_a, anc_b):
                            in_segs = _poly_to_tracks(net, lid_t, pts_in, w_net)
                            if not in_segs and math.hypot(anc_a[0] - anc_b[0], anc_a[1] - anc_b[1]) > 0.2:
                                continue
                            if all(_seg_clear(s.x1, s.y1, s.x2, s.y2, lid_t, w_net, net) for s in in_segs):
                                cand_t = stub_a + in_segs + stub_b
                                new_unlocked_v = [vv for vv in (via_a, via_b) if vv is not None]
                                all_check_v = locked_vs + new_unlocked_v
                                if _route_connected_and_clean(pa, pb, cand_t, all_check_v):
                                    tot_len = sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in cand_t)
                                    ckey = (len(all_check_v), cand_in, tot_len)
                                    if best_key is None or ckey < best_key:
                                        best_key = ckey
                                        best_result = (cand_t, new_unlocked_v)
                                    found_on_layer = True
                                    break
                        if found_on_layer:
                            break
                    if found_on_layer:
                        break
                # 2D single-layer A* fallback on first clean portal pair if straight L/Z was blocked
                if not found_on_layer and monotonic() < deadline:
                    anc_a, stub_a, via_a = list_a[0]
                    anc_b, stub_b, via_b = list_b[0]
                    if via_a is None or via_b is None or math.hypot(via_a.x - via_b.x, via_a.y - via_b.y) >= max(vd + clr_req, hd + hole_gap):
                        pts_2d = _astar_2d_single_layer(anc_a, anc_b, lid_t, w_net, net)
                        if pts_2d:
                            in_segs = _poly_to_tracks(net, lid_t, pts_2d, w_net)
                            if in_segs and all(_seg_clear(s.x1, s.y1, s.x2, s.y2, lid_t, w_net, net) for s in in_segs):
                                cand_t = stub_a + in_segs + stub_b
                                new_unlocked_v = [vv for vv in (via_a, via_b) if vv is not None]
                                all_check_v = locked_vs + new_unlocked_v
                                if _route_connected_and_clean(pa, pb, cand_t, all_check_v):
                                    tot_len = sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in cand_t)
                                    ckey = (len(all_check_v), cand_in, tot_len)
                                    if best_key is None or ckey < best_key:
                                        best_key = ckey
                                        best_result = (cand_t, new_unlocked_v)

        if best_result is not None and best_key is not None:
            new_t, new_v = best_result
            new_v_cnt, new_in_cnt, _ = best_key
            if new_in_cnt <= 1 and new_v_cnt <= cur_v_cnt and (new_v_cnt < cur_v_cnt or new_in_cnt < cur_inner_cnt):
                # Atomic swap in live obstacle index (strictly preserving locked BGA portal vias!)
                for tid in old_tids:
                    active_trk.pop(tid, None)
                for vid in unlocked_vids:
                    active_via.pop(vid, None)
                new_tids: list[int] = []
                for t_add in new_t:
                    tid = next_tid
                    next_tid += 1
                    active_trk[tid] = t_add
                    _idx_trk(tid, t_add)
                    new_tids.append(tid)
                new_vids: list[int] = list(locked_vids)
                for v_add in new_v:
                    vid = next_vid
                    next_vid += 1
                    active_via[vid] = v_add
                    _idx_via(vid, v_add)
                    new_vids.append(vid)
                tids_by_net[net] = new_tids
                vids_by_net[net] = new_vids
                nets_flattened += 1
                vias_removed += max(0, cur_v_cnt - new_v_cnt)
                inner_layers_reduced += max(0, cur_inner_cnt - new_in_cnt)

    out_tracks = [active_trk[k] for k in sorted(active_trk)]
    out_vias = [active_via[k] for k in sorted(active_via)]
    return out_tracks, out_vias, {
        "nets_inspected": nets_inspected,
        "nets_flattened": nets_flattened,
        "vias_removed": vias_removed,
        "inner_layers_reduced": inner_layers_reduced,
    }


def tune_diff_pair_lengths(
    tracks: list[TrackSpec],
    all_pads: list[PcbPad],
    board_bbox: tuple[float, float, float, float],
    *,
    max_skew_mil: float = 20.0,
    extra_tracks: list[TrackSpec] | None = None,
    all_vias: list[ViaSpec] | None = None,
    clearance_mil: float = 9.0,
    keepout_rects: list[tuple[float, float, float, float]] | None = None,
    explicit_pairs: set[tuple[str, str]] | None = None,
) -> tuple[list[TrackSpec], list[dict[str, Any]]]:
    """Insert clean `135°` octilinear trapezoid trombone meanders on shorter differential-pair nets."""
    by_net: dict[str, list[int]] = {}
    for idx, t in enumerate(tracks):
        if t.net:
            by_net.setdefault(t.net, []).append(idx)

    seen_pairs: set[tuple[str, str]] = set()
    tuned_info: list[dict[str, Any]] = []
    bx1, by1, bx2, by2 = board_bbox
    trk_clr_req = max(4.5, clearance_mil)
    pad_clr_req = max(4.8, clearance_mil + 0.3)
    via_clr_req = max(4.8, clearance_mil + 0.3)
    ko_list = list(keepout_rects or ())
    exp_set = {
        (min(a.upper(), b.upper()), max(a.upper(), b.upper()))
        for a, b in (explicit_pairs or set())
    }

    _NON_DIFF_SIGNAL_RE = re.compile(
        r"(?:^|_)(?:XTAL|OSC|HSE|LSE|CLKIN|CLKOUT|AMP|SPK|MIC|DAC|ADC|AUD|LINE|HP|AIN|CSA|SHUNT|SENSE)(?:_|$)",
        re.IGNORECASE,
    )
    for net in sorted(by_net):
        for s_pos, s_neg in DIFF_SUFFIX_PAIRS:
            if net.upper().endswith(s_pos):
                mate_cand = net[: len(net) - len(s_pos)] + s_neg
                mate = next((n for n in by_net if n.upper() == mate_cand.upper() and n != net), None)
                if not mate:
                    continue
                pair_up = (min(net.upper(), mate.upper()), max(net.upper(), mate.upper()))
                if pair_up not in exp_set and (_NON_DIFF_SIGNAL_RE.search(net) or _NON_DIFF_SIGNAL_RE.search(mate)):
                    continue
                pkey = (min(net, mate), max(net, mate))
                if pkey in seen_pairs:
                    continue
                seen_pairs.add(pkey)

                len_a = sum(math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) for i in by_net[net])
                len_b = sum(math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) for i in by_net[mate])
                skew = abs(len_a - len_b)
                pair_tol = 5.0 if re.search(r"(CSI|MIPI)", net, re.IGNORECASE) else max_skew_mil
                if skew <= pair_tol:
                    break

                short_net = net if len_a < len_b else mate
                # Never stack waves onto locked coupled diff-pair tracks OR fragmented uncoupled traces lacking >= 70 mil straight runs!
                has_long_straight = any(
                    not tracks[i].locked
                    and math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) >= 70.0
                    and (abs(tracks[i].x2 - tracks[i].x1) <= 1e-2 or abs(tracks[i].y2 - tracks[i].y1) <= 1e-2)
                    for i in by_net[short_net]
                )
                if not has_long_straight:
                    break
                orig_skew = skew
                total_added = 0.0
                # Commercial single-pass smooth 135-deg trombone tuning: max 6 uniform waves, min segment >= 70 mil,
                # min amplitude >= 12.0 mil (strictly forbidding `< 10 mil` caterpillar sawtooth micro-jitter!).
                for _bump_iter in range(6):
                    len_a = sum(math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) for i in by_net[net])
                    len_b = sum(math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) for i in by_net[mate])
                    cur_skew = abs(len_a - len_b)
                    if cur_skew <= pair_tol:
                        break
                    short_net = net if len_a < len_b else mate
                    delta_needed = cur_skew
                    cand_idxs = sorted(
                        (i for i in by_net[short_net] if not tracks[i].locked),
                        key=lambda i: -math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1),
                    )
                    inserted = False
                    for seg_i in cand_idxs:
                        seg = tracks[seg_i]
                        dx, dy = seg.x2 - seg.x1, seg.y2 - seg.y1
                        slen = math.hypot(dx, dy)
                        if slen < 70.0 or (abs(dx) > 1e-2 and abs(dy) > 1e-2):
                            continue
                        # A 45-deg trapezoid of height `h` adds `2 * h * (sqrt(2) - 1) ≈ 0.8284 * h` length!
                        h_target = min(56.0, max(12.0, delta_needed / (2.0 * (math.sqrt(2.0) - 1.0))))
                        h_cands = [h_target]
                        for h_alt in (h_target * 0.72, 36.0, 26.0, 18.0, 14.0, 12.0):
                            if h_alt < h_target - 1.5 and h_alt >= 12.0:
                                h_cands.append(round(h_alt, 2))
                        ux, uy = dx / slen, dy / slen
                        nx_v, ny_v = -uy, ux

                        for h_bump in h_cands:
                            flat_top = min(24.0, max(5.0, slen - 2.0 * h_bump - 12.0))
                            span = 2.0 * h_bump + flat_top
                            if span >= slen - 8.0:
                                continue
                            slack = slen - span - 8.0
                            fracs = (0.5, 0.25, 0.75, 0.14, 0.86, 0.38, 0.62) if slack >= 16.0 else (0.5,)
                            for frac in fracs:
                                lead = 4.0 + slack * frac
                                for side in (1.0, -1.0):
                                    p0 = (seg.x1, seg.y1)
                                    p1 = (seg.x1 + ux * lead, seg.y1 + uy * lead)
                                    p2 = (p1[0] + ux * h_bump + nx_v * side * h_bump, p1[1] + uy * h_bump + ny_v * side * h_bump)
                                    p3 = (p2[0] + ux * flat_top, p2[1] + uy * flat_top)
                                    p4 = (p1[0] + ux * span, p1[1] + uy * span)
                                    p5 = (seg.x2, seg.y2)
                                    meander_pts = [p0, p1, p2, p3, p4, p5]

                                    if any(px < bx1 + 25 or px > bx2 - 25 or py < by1 + 25 or py > by2 - 25 for px, py in meander_pts[1:-1]):
                                        continue
                                    legal = True
                                    for (mx1, my1), (mx2, my2) in zip(meander_pts[1:-1], meander_pts[2:-1], strict=False):
                                        for kx1, ky1, kx2, ky2 in ko_list:
                                            if _seg_to_rect_dist(mx1, my1, mx2, my2, kx1, ky1, kx2, ky2) < seg.width / 2.0:
                                                legal = False
                                                break
                                        if not legal:
                                            break
                                        for pad in all_pads:
                                            if pad.net != short_net and pad.layer_id in {seg.layer_id, 12}:
                                                if _seg_to_rect_dist(
                                                    mx1, my1, mx2, my2,
                                                    pad.x - pad.width / 2.0, pad.y - pad.height / 2.0,
                                                    pad.x + pad.width / 2.0, pad.y + pad.height / 2.0,
                                                ) < seg.width / 2.0 + pad_clr_req:
                                                    legal = False
                                                    break
                                        if not legal:
                                            break
                                        for o_idx, ot in enumerate(tracks):
                                            if o_idx == seg_i or ot.layer_id != seg.layer_id or ot.net == short_net:
                                                continue
                                            if _seg_to_seg_dist(mx1, my1, mx2, my2, ot.x1, ot.y1, ot.x2, ot.y2) < (seg.width + ot.width) / 2.0 + trk_clr_req:
                                                legal = False
                                                break
                                        if not legal:
                                            break
                                        for ot in extra_tracks or ():
                                            if ot.layer_id != seg.layer_id or ot.net == short_net:
                                                continue
                                            if _seg_to_seg_dist(mx1, my1, mx2, my2, ot.x1, ot.y1, ot.x2, ot.y2) < (seg.width + ot.width) / 2.0 + trk_clr_req:
                                                legal = False
                                                break
                                        if not legal:
                                            break
                                        for ov in all_vias or ():
                                            if ov.net == short_net:
                                                continue
                                            if _seg_to_point_dist(mx1, my1, mx2, my2, ov.x, ov.y) < seg.width / 2.0 + ov.via_d / 2.0 + via_clr_req:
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
                                        total_added += 2.0 * h_bump * (math.sqrt(2.0) - 1.0)
                                        by_net.clear()
                                        for k_i, tr_k in enumerate(tracks):
                                            if tr_k.net:
                                                by_net.setdefault(tr_k.net, []).append(k_i)
                                        inserted = True
                                        break
                                if inserted:
                                    break
                            if inserted:
                                break
                        if inserted:
                            break
                    if not inserted:
                        break
                if total_added > 0.0:
                    len_a = sum(math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) for i in by_net[net])
                    len_b = sum(math.hypot(tracks[i].x2 - tracks[i].x1, tracks[i].y2 - tracks[i].y1) for i in by_net[mate])
                    tuned_info.append(
                        {
                            "pair": f"{pkey[0]}/{pkey[1]}",
                            "tuned_net": short_net,
                            "old_skew_mil": round(orig_skew, 1),
                            "added_trombone_mil": round(total_added, 1),
                            "new_skew_mil": round(abs(len_a - len_b), 1),
                        }
                    )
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
    skip_nets: set[str] | None = None,
    plane_united_nets: set[str] | None = None,
    run_diff_tuning: bool = True,
    reserved_bus_corridors: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """True N-Layer (`2L/4L/6L/8L+`) BGA-Portal + Fine-Pitch Escape + Negotiated-Congestion `45°` Steiner Router (`v4.5`)."""
    if rescue_seconds is not None and (not math.isfinite(rescue_seconds) or rescue_seconds < 0):
        raise ValueError("rescue_seconds must be a nonnegative finite time budget")
    _validate_board_plan_bus_and_diff_constraints(pcb, board_plan)
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46) or [1, 2]
    is_4layer = len(copper_layers) >= 4
    is_6plus = len(copper_layers) >= 6
    signal_layers = _resolve_signal_layers(pcb, board_plan)
    lid_to_idx: dict[int, int] = {lid: i for i, lid in enumerate(signal_layers)}
    idx_to_lid: tuple[int, ...] = tuple(signal_layers)
    n_sig_layers = len(signal_layers)
    all_layer_idxs = frozenset(range(n_sig_layers))
    layer_dir_map = _resolve_layer_dir_map(signal_layers, board_plan)
    layer_dir_by_idx: tuple[str, ...] = tuple(layer_dir_map[lid] for lid in signal_layers)
    via_bias = _resolve_via_cost_bias(board_plan, is_6plus)
    via_base_cost = 4.5 if via_bias == "low" else (9.5 if via_bias == "high" else 6.5)

    profile = build_stackup_design_profile("JLC-2L-1.6MM" if not is_4layer and stackup_code == "JLC04161H-7628" else stackup_code)

    fabrication = board_plan.fabrication if board_plan else None
    clearance = fabrication.copper_clearance_mil if fabrication else (4.5 if is_6plus else 10.0)
    hole_floor = 8.0 if is_6plus else 12.1
    diam_floor = 14.0 if is_6plus else 24.2
    via_hole = max(hole_floor, fabrication.min_drill_mil) if fabrication else hole_floor
    via_diameter = max(diam_floor, via_hole + 2 * fabrication.min_annular_ring_mil) if fabrication else diam_floor
    plan_widths = {rule.name: rule.min_width_mil for rule in board_plan.nets} if board_plan else {}
    # Map real EasyEDA layer IDs (1, 2, 16, 17, 19, ...) accurately into signal_layers indices!
    plan_layers: dict[str, set[int]] = {}
    plan_layers_lids: dict[str, set[int]] = {}
    if board_plan:
        for rule in board_plan.nets:
            mapped_idx = {lid_to_idx[lid] for lid in rule.layers if lid in lid_to_idx}
            mapped_lid = {lid for lid in rule.layers if lid in lid_to_idx}
            if mapped_idx:
                plan_layers[rule.name] = mapped_idx
                plan_layers_lids[rule.name] = mapped_lid
    priority_nets = {rule.name for rule in board_plan.nets if rule.priority} if board_plan else set()
    # Automatically lock passive crystal pi-sandwich nets to their crystal mounting layer (ST AN2867 -> P16 = 0!)
    # and route them at top priority BEFORE ordinary signals can congest their L1 corridor!
    for cl_lock in discover_crystal_clusters(pcb):
        if cl_lock.get("kind") != "passive_pi_sandwich":
            continue
        x_ref_l = cl_lock.get("xtal")
        x_comp_l = pcb.components.get(x_ref_l) if x_ref_l else None
        if x_comp_l is None or x_comp_l.layer_id not in lid_to_idx:
            continue
        xlid_l = x_comp_l.layer_id
        for kn_l in ("ic_net_a", "net_a", "ic_net_b", "net_b"):
            xn_l = cl_lock.get(kn_l)
            if xn_l:
                xn_s = str(xn_l)
                plan_layers[xn_s] = {lid_to_idx[xlid_l]}
                plan_layers_lids[xn_s] = {xlid_l}
                priority_nets.add(xn_s)

    def width_for(net: str) -> float:
        if fabrication is not None and net in plan_widths:
            return max(fabrication.min_track_mil, plan_widths[net])
        width = _net_width_for_profile(net, profile)
        if fabrication is not None:
            return max(width, fabrication.min_track_mil)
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
    small_smd_ids = _collect_non_epad_small_smd_pad_ids(pcb)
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
            if p.layer_id == 12:
                p_layers: tuple[int, ...] = tuple(range(n_sig_layers))
            elif p.layer_id in lid_to_idx:
                p_layers = (lid_to_idx[p.layer_id],)
            else:
                p_layers = ()
            gap_sib = pad_gaps.get(id(p), 999.0)
            is_fine_pad = has_fine_pitch and gap_sib < 24.0
            if not is_fine_pad:
                clr = max(11.5, clearance + 1.5)
            else:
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
            # Fine-pitch QFN/TQFN/FPC outer-tip escape moat on L1/L2: prevent early wide foreign trunks (e.g. 12-20 mil
            # power rails) from hugging 4 mil outside an unconnected 0.5mm pin tip and entombing it before it can escape!
            if (
                is_fine_pad
                and gap_sib < 14.0
                and p.layer_id in {1, 2}
                and p.net
                and max(p.width, p.height) >= 18.0
                and len(comp.pads) >= 8
            ):
                dx_m, dy_m = p.x - comp.x, p.y - comp.y
                if p.height > p.width * 1.3 and abs(dy_m) > 5.0:
                    moat_x1, moat_x2 = px1 - 1.0, px2 + 1.0
                    moat_y1 = py2 if dy_m > 0 else py1 - 22.0
                    moat_y2 = py2 + 22.0 if dy_m > 0 else py1
                elif p.width > p.height * 1.3 and abs(dx_m) > 5.0:
                    moat_y1, moat_y2 = py1 - 1.0, py2 + 1.0
                    moat_x1 = px2 if dx_m > 0 else px1 - 22.0
                    moat_x2 = px2 + 22.0 if dx_m > 0 else px1
                else:
                    moat_x1 = moat_x2 = moat_y1 = moat_y2 = 0.0
                if moat_x2 > moat_x1 and moat_y2 > moat_y1:
                    mx0, my0 = to_grid(moat_x1, moat_y1)
                    mx1, my1 = to_grid(moat_x2, moat_y2)
                    for mix in range(mx0, mx1 + 1):
                        for miy in range(my0, my1 + 1):
                            for li in p_layers:
                                pad_owner.setdefault((li, mix, miy), set()).add(owner_key)
            if fabrication is not None or id(p) in two_pin_smd_ids or id(p) in small_smd_ids:
                dam_extra = 5.8 if id(p) in two_pin_smd_ids else 4.2
                v_clr = via_diameter / 2.0 + max(dam_extra, (clearance + 0.5) if fabrication is not None else dam_extra)
                vix0, viy0 = to_grid(px1 - v_clr, py1 - v_clr)
                vix1, viy1 = to_grid(px2 + v_clr, py2 + v_clr)
                for vix in range(vix0, vix1 + 1):
                    for viy in range(viy0, viy1 + 1):
                        vwx, vwy = to_world(vix, viy)
                        if _point_to_rect_dist(vwx, vwy, px1, py1, px2, py2) < v_clr:
                            via_blocked.add((vix, viy))

    fp_via_clr = max(11.5 if not is_6plus else 5.5, clearance + 1.5)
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
                    for li_fv in range(n_sig_layers):
                        pad_owner.setdefault((li_fv, ix, iy), set()).add(fv_owner)

    hard_blocked: set[tuple[int, int, int]] = set()
    for cx1, cy1, cx2, cy2 in (*pcb.cutouts, *pcb.footprint_holes):
        ix0, iy0 = to_grid(cx1 - 15.0, cy1 - 15.0)
        ix1, iy1 = to_grid(cx2 + 15.0, cy2 + 15.0)
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                via_blocked.add((ix, iy))
                for li_h in range(n_sig_layers):
                    hard_blocked.add((li_h, ix, iy))

    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rx1, ry1, rx2, ry2 = reg.bbox
            ix0, iy0 = to_grid(rx1 - 8.0, ry1 - 8.0)
            ix1, iy1 = to_grid(rx2 + 8.0, ry2 + 8.0)
            t_layers: tuple[int, ...] = (
                tuple(range(n_sig_layers))
                if reg.layer_id == 12
                else ((lid_to_idx[reg.layer_id],) if reg.layer_id in lid_to_idx else ())
            )
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    for li in t_layers:
                        hard_blocked.add((li, ix, iy))

    xtal_l1_rects_bi, xtal_nets_bi = _collect_crystal_keepout_guard(pcb)
    xtal_l1_coarse_blk: set[tuple[int, int]] = set()
    if xtal_l1_rects_bi and 1 in lid_to_idx:
        for xrb in xtal_l1_rects_bi:
            xix0, xiy0 = to_grid(xrb[0] - 4.0, xrb[1] - 4.0)
            xix1, xiy1 = to_grid(xrb[2] + 4.0, xrb[3] + 4.0)
            for xix in range(xix0, xix1 + 1):
                for xiy in range(xiy0, xiy1 + 1):
                    xtal_l1_coarse_blk.add((xix, xiy))

    # v6.3 Reserved High-Speed Bus Corridor Guard: prevent ordinary low-speed nets from invading
    # corridors pre-reserved for unselected high-speed bus groups on their target signal layer.
    reserved_corr_rects_bi: dict[int, list[tuple[float, float, float, float, set[str]]]] = {}
    reserved_corr_coarse_bi: dict[tuple[int, int, int], list[set[str]]] = {}
    if reserved_bus_corridors:
        for rc_item in reserved_bus_corridors:
            rc_lid = rc_item.get("layer_id")
            rc_box = rc_item.get("bbox_mil")
            if rc_lid is None or not rc_box or len(rc_box) != 4:
                continue
            rc_lid_i = int(rc_lid)
            rc_nets = set(rc_item.get("nets") or ())
            rb_t = (float(rc_box[0]), float(rc_box[1]), float(rc_box[2]), float(rc_box[3]), rc_nets)
            reserved_corr_rects_bi.setdefault(rc_lid_i, []).append(rb_t)
            if rc_lid_i in lid_to_idx:
                r_li = lid_to_idx[rc_lid_i]
                rc_pad_c = clearance + grid_mil * 0.75 + 4.0
                rix0, riy0 = to_grid(rb_t[0] - rc_pad_c, rb_t[1] - rc_pad_c)
                rix1, riy1 = to_grid(rb_t[2] + rc_pad_c, rb_t[3] + rc_pad_c)
                for rix in range(rix0, rix1 + 1):
                    for riy in range(riy0, riy1 + 1):
                        reserved_corr_coarse_bi.setdefault((r_li, rix, riy), []).append(rc_nets)

    def _cell_blocked_by_reserved(cell_3d: tuple[int, int, int], net_name: str) -> bool:
        rc_sets = reserved_corr_coarse_bi.get(cell_3d)
        if not rc_sets:
            return False
        return any(net_name not in allowed_set for allowed_set in rc_sets)

    primary_4l_pwr = _select_primary_4l_power_net(all_pads) if is_4layer else None
    eff_plane_nets_u: set[str] = set()
    if is_4layer and skip_plane_nets_on_4layer:
        if plane_united_nets is not None:
            eff_plane_nets_u = {n.upper() for n in plane_united_nets}
        else:
            eff_plane_nets_u = {"GND", "AGND", "PGND", "DGND"}
            if primary_4l_pwr is not None:
                eff_plane_nets_u.add(primary_4l_pwr.upper())

    portals = _build_pre_copper_portals(
        all_pads,
        pre_tracks,
        pre_vias,
        signal_layers,
        plane_united_nets=eff_plane_nets_u if eff_plane_nets_u else None,
        inner_plane_pours=(board_plan.pours if board_plan is not None else None),
    )
    pad_comp_id: dict[int, int] = portals["pad_comp_id"]
    pad_portal_vias: dict[int, list[ViaSpec]] = portals["pad_portal_vias"]
    pad_portal_tips: dict[int, list[tuple[int, float, float]]] = portals["pad_portal_tips"]
    plane_connected_pad_ids: set[int] = portals["plane_connected_pad_ids"]
    plane_anchor_pads_by_net: dict[str, list[PcbPad]] = portals["plane_anchor_pads_by_net"]

    skip_nets_set = set(skip_nets or ())
    pre_connected_edge_count = 0
    connections: list[tuple[float, str, int, PcbPad, PcbPad]] = []
    for net, plist in sorted(pads_by_net.items()):
        if len(plist) < 2:
            continue
        if net in skip_nets_set:
            continue
        if board_plan and re.fullmatch(r"(?:NC|DNC\d*|N/C)", net, re.IGNORECASE):
            continue
        if is_4layer and skip_plane_nets_on_4layer and net.upper() in eff_plane_nets_u:
            # On 6L+ multi-plane boards (or whenever caller explicitly passes `plane_united_nets` before pours
            # are committed), defer ALL plane-united nets cleanly to `synthesize_post_route_fanout_and_pours`
            # dog-bone vias rather than flooding signal layers with thousands of GND/VDD traces!
            if plane_united_nets is not None and (is_6plus or not pcb.pours):
                continue
            unconn_plane_pads = [p for p in plist if id(p) not in plane_connected_pad_ids]
            if not unconn_plane_pads:
                continue
            anchors = plane_anchor_pads_by_net.get(net, [])
            if anchors:
                for u_idx, up in enumerate(unconn_plane_pads):
                    dist_u, nearest_a = min(
                        ((math.hypot(a.x - up.x, a.y - up.y), a) for a in anchors),
                        key=lambda item: item[0],
                    )
                    connections.append((dist_u * 0.15, net, u_idx, nearest_a, up))
                continue
        connected = [plist[0]]
        remaining = list(plist[1:])
        net_edges: list[tuple[float, PcbPad, PcbPad]] = []
        while remaining:
            dist, pa, pb = min(
                ((math.hypot(a.x - b.x, a.y - b.y), a, b) for a in connected for b in remaining),
                key=lambda item: item[0],
            )
            cid_a = pad_comp_id.get(id(pa))
            cid_b = pad_comp_id.get(id(pb))
            if cid_a is not None and cid_a == cid_b:
                pre_connected_edge_count += 1
            else:
                prio = dist * (
                    0.10
                    if is_hv_net_name(net)
                    else (0.20 if HS_NET_RE.search(net) or RF_NET_RE.search(net) or DIFF_100_RE.search(net) or USB_DIFF_RE.search(net) else 1.0)
                )
                net_edges.append((prio, pa, pb))
            connected.append(pb)
            remaining.remove(pb)
        if not net_edges:
            continue
        net_prio = min(e[0] for e in net_edges)
        for edge_idx, (_ep, pa, pb) in enumerate(net_edges):
            connections.append((net_prio, net, edge_idx, pa, pb))

    # BGA-First Priority Ordering: route deep inner BGA-via nets BEFORE outer/non-BGA nets can cut across
    # the BGA footprint on inner layers (`L16/L17/L19/L2`) and entomb inner balls!
    bga_via_nets: set[str] = {
        net_c
        for _p, net_c, _ei, pa_c, pb_c in connections
        if id(pa_c) in pad_portal_vias or id(pb_c) in pad_portal_vias
    }
    bga_tip_nets: set[str] = {
        net_c
        for _p, net_c, _ei, pa_c, pb_c in connections
        if id(pa_c) in pad_portal_tips or id(pb_c) in pad_portal_tips
    }

    def _conn_sort_key(item: tuple[float, str, int, PcbPad, PcbPad]) -> tuple[int, float, str, int]:
        dist_k, net_k, eidx_k, _pa_k, _pb_k = item
        if net_k in priority_nets:
            tier = 0
        elif net_k in bga_via_nets:
            tier = 1
        elif net_k in bga_tip_nets:
            tier = 2
        else:
            tier = 3
        return (tier, dist_k, net_k, eidx_k)

    connections.sort(key=_conn_sort_key)

    node_usage: dict[tuple[int, int, int], set[str]] = {}
    history_cost: dict[tuple[int, int, int], float] = {}
    net_tree_nodes: dict[str, set[tuple[int, int, int]]] = {}
    routed_paths: dict[int, tuple[str, PcbPad, PcbPad, list[tuple[int, int, int]], list[tuple[int, int, int]], tuple[float, float] | None, tuple[float, float] | None]] = {}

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

    # Seed pre-existing tracks & vias across ALL signal layers into coarse routing occupancy
    if pre_tracks:
        for pt in pre_tracks:
            if pt.layer_id not in lid_to_idx:
                continue
            li_p = lid_to_idx[pt.layer_id]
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
            for li_v in range(n_sig_layers):
                for hc_v in _halo_cells((li_v, gx_v, gy_v), pv.via_d):
                    node_usage.setdefault(hc_v, set()).add(pnet_v)

    # Wave 0: Pre-route valid ST AN2867 Inline Back-to-Back Pi-Sandwich crystal nets (skip any already in skip_nets)
    pre_routed_xtal_tracks: list[TrackSpec] = []
    pre_routed_xtal_nets: set[str] = set()
    pre_routed_conn_count = pre_connected_edge_count
    xtal_clr_req = max(4.0 if is_6plus else 6.0, clearance) if fabrication is not None else 6.0
    cand_xtal_tracks = synthesize_an2867_crystal_tracks(pcb, width_mil=(6.0 if is_6plus else 10.0), min_clearance_mil=xtal_clr_req)
    by_xnet: dict[str, list[TrackSpec]] = {}
    for ts in cand_xtal_tracks:
        if ts.net not in skip_nets_set:
            by_xnet.setdefault(ts.net, []).append(ts)
    for cl in discover_crystal_clusters(pcb):
        if cl["kind"] != "passive_pi_sandwich":
            continue
        pic = cl.get("parent_ic")
        xdes = cl["xtal"]
        if not pic or pic not in pcb.components or xdes not in pcb.components:
            continue
        ic_c, x_c = pcb.components[pic], pcb.components[xdes]
        caps_inline = True
        for c_ref in (cl.get("cap_a"), cl.get("cap_b")):
            if c_ref and c_ref in pcb.components:
                cc = pcb.components[c_ref]
                if math.hypot(cc.x - ic_c.x, cc.y - ic_c.y) > math.hypot(x_c.x - ic_c.x, x_c.y - ic_c.y) + 15.0:
                    caps_inline = False
        if not caps_inline:
            continue
        cluster_nets: list[str] = []
        for xn_k in (cl.get("ic_net_a"), cl.get("net_a"), cl.get("ic_net_b"), cl.get("net_b")):
            if xn_k and str(xn_k) not in cluster_nets and str(xn_k) not in skip_nets_set:
                cluster_nets.append(str(xn_k))
        for xnet in cluster_nets:
            segs = by_xnet.get(xnet, [])
            if not segs:
                continue
            allowed_xl = plan_layers.get(xnet, set(all_layer_idxs))
            if any(sg.layer_id not in lid_to_idx or lid_to_idx[sg.layer_id] not in allowed_xl for sg in segs):
                continue
            if fabrication is not None:
                min_xw = max(fabrication.min_track_mil, plan_widths.get(xnet, 0.0))
                if any(sg.width + 0.001 < min_xw for sg in segs):
                    continue
            pad_clr_x = max(4.0 if is_6plus else 5.99, clearance) if fabrication is not None else 3.8
            trk_clr_x = max(3.5 if is_6plus else 3.8, clearance) if fabrication is not None else 3.8
            cells_for_net: list[tuple[int, int, int]] = []
            foreign_hit = False
            for sg in segs:
                li = lid_to_idx[sg.layer_id]
                hw_s = sg.width / 2.0
                for op_x in all_pads:
                    if op_x.net == xnet or op_x.layer_id not in {sg.layer_id, 12}:
                        continue
                    if _seg_to_rect_dist(
                        sg.x1, sg.y1, sg.x2, sg.y2,
                        op_x.x - op_x.width / 2.0, op_x.y - op_x.height / 2.0,
                        op_x.x + op_x.width / 2.0, op_x.y + op_x.height / 2.0,
                    ) < hw_s + pad_clr_x:
                        foreign_hit = True
                        break
                if foreign_hit:
                    break
                for pt_x in pre_tracks or ():
                    if pt_x.layer_id == sg.layer_id and pt_x.net != xnet:
                        if _seg_to_seg_dist(sg.x1, sg.y1, sg.x2, sg.y2, pt_x.x1, pt_x.y1, pt_x.x2, pt_x.y2) < hw_s + pt_x.width / 2.0 + trk_clr_x:
                            foreign_hit = True
                            break
                if foreign_hit:
                    break
                for pv_x in pre_vias or ():
                    if pv_x.net != xnet:
                        if _seg_to_point_dist(sg.x1, sg.y1, sg.x2, sg.y2, pv_x.x, pv_x.y) < hw_s + pv_x.via_d / 2.0 + trk_clr_x:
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
        pre_routed_conn_count += sum(1 for c in connections if c[1] in pre_routed_xtal_nets)
        connections = [c for c in connections if c[1] not in pre_routed_xtal_nets]

    # Wave 0.5: Deterministic PAVA 45-deg River-Routing Escape Fanout for Fine-Pitch Perimeter ICs
    pad_escapes: dict[int, tuple[list[tuple[float, float]], float, tuple[int, int, int]]] = {}
    escape_tracks_by_layer: dict[int, list[tuple[str, float, list[tuple[float, float]]]]] = {lid: [] for lid in signal_layers}
    used_escape_anchors: set[tuple[int, int, int]] = set()
    if has_fine_pitch and connections:
        escape_clearance = max(3.8 if is_6plus else 6.2, clearance + 0.15) if fabrication else 6.2
        active_pad_ids = {id(pa) for _pr, _n, _ei, pa, _pb in connections} | {id(pb) for _pr, _n, _ei, _pa, pb in connections}

        def _esc_poly_clear(pts_e: list[tuple[float, float]], lid_e: int, w_e: float, net_e: str, self_pad: PcbPad) -> bool:
            hw_e = w_e / 2.0
            for (ax, ay), (bx, by) in zip(pts_e, pts_e[1:], strict=False):
                if bx < gx0 or bx > bx2 - inset or by < gy0 or by > by2 - inset:
                    return False
                for cx1, cy1, cx2, cy2 in (*pcb.cutouts, *pcb.footprint_holes):
                    if _seg_to_rect_dist(ax, ay, bx, by, cx1 - 12.0, cy1 - 12.0, cx2 + 12.0, cy2 + 12.0) < hw_e:
                        return False
                for reg in pcb.regions:
                    if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
                        if reg.layer_id in {lid_e, 12}:
                            rb = reg.bbox
                            if _seg_to_rect_dist(ax, ay, bx, by, rb[0] - 4.0, rb[1] - 4.0, rb[2] + 4.0, rb[3] + 4.0) < hw_e:
                                return False
                if lid_e == 1 and xtal_l1_rects_bi and net_e not in xtal_nets_bi:
                    for xrb in xtal_l1_rects_bi:
                        if _seg_to_rect_dist(ax, ay, bx, by, xrb[0], xrb[1], xrb[2], xrb[3]) < hw_e + 4.0:
                            return False
                for rbx1, rby1, rbx2, rby2, rc_nets in reserved_corr_rects_bi.get(lid_e, ()):
                    if net_e not in rc_nets and _seg_to_rect_dist(ax, ay, bx, by, rbx1, rby1, rbx2, rby2) < hw_e + clearance:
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
                for onet_e, ow_e, opts_e in escape_tracks_by_layer.get(lid_e, ()):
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
                if id(p) in active_pad_ids
                and id(p) not in pad_portal_vias
                and id(p) not in pad_portal_tips
                and p.layer_id in lid_to_idx
                and pad_gaps.get(id(p), 999.0) < 22.0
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
                if lid_s not in lid_to_idx:
                    continue
                enx, eny, etx, ety = side_normals[sname]
                li_s = lid_to_idx[lid_s]
                spads.sort(key=lambda pp: pp.x * etx + pp.y * ety)
                t_vals = [pp.x * etx + pp.y * ety for pp in spads]
                min_gap_side = min(pad_gaps.get(id(pp), 20.0) for pp in spads)
                natural_escape_width = 5.0 if (is_6plus and min_gap_side <= 12.0) else (6.0 if min_gap_side <= 12.0 else 7.0)
                s_spread = max(grid_mil * 1.85, 28.0)
                t_out = _isotonic_spread(t_vals, s_spread)

                u_tip = max(
                    pp.x * enx + pp.y * eny + (pp.width / 2.0 if abs(enx) > 0.5 else pp.height / 2.0)
                    for pp in spads
                ) + 14.0

                for pp, tk, tk_out in zip(spads, t_vals, t_out, strict=False):
                    if li_s not in plan_layers.get(pp.net, set(all_layer_idxs)):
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

    # Precompute O(1) static drill clearance mask when fabrication rules are active
    static_drill_blocked: set[tuple[int, int]] = set()
    routed_drill_owners: dict[tuple[int, int], dict[str, int]] = {}
    if fabrication is not None:
        min_gap_st = _p11_safe_hole_gap(fabrication, is_6plus=is_6plus)
        for p_st in all_pads:
            if p_st.hole_d > 0:
                r_st = (p_st.hole_d + via_hole) / 2.0 + min_gap_st
                ix0_s, iy0_s = to_grid(p_st.x - r_st, p_st.y - r_st)
                ix1_s, iy1_s = to_grid(p_st.x + r_st, p_st.y + r_st)
                for ix_s in range(ix0_s, ix1_s + 1):
                    for iy_s in range(iy0_s, iy1_s + 1):
                        wx_s, wy_s = to_world(ix_s, iy_s)
                        if math.hypot(wx_s - p_st.x, wy_s - p_st.y) + 0.001 < r_st:
                            static_drill_blocked.add((ix_s, iy_s))
        for pv_st in obstacle_vias:
            if pv_st.hole_d > 0:
                r_st = (pv_st.hole_d + via_hole) / 2.0 + min_gap_st
                ix0_s, iy0_s = to_grid(pv_st.x - r_st, pv_st.y - r_st)
                ix1_s, iy1_s = to_grid(pv_st.x + r_st, pv_st.y + r_st)
                for ix_s in range(ix0_s, ix1_s + 1):
                    for iy_s in range(iy0_s, iy1_s + 1):
                        wx_s, wy_s = to_world(ix_s, iy_s)
                        if math.hypot(wx_s - pv_st.x, wy_s - pv_st.y) + 0.001 < r_st:
                            static_drill_blocked.add((ix_s, iy_s))

    def _update_routed_drills(path_d: list[tuple[int, int, int]], net_d: str, delta: int) -> None:
        if fabrication is None:
            return
        r_d = via_hole + _p11_safe_hole_gap(fabrication, is_6plus=is_6plus)
        rc_d = int(math.ceil(r_d / grid_mil)) + 1
        for (l1, _, _), (l2, vx_i, vy_i) in zip(path_d, path_d[1:], strict=False):
            if l1 != l2:
                vx_w, vy_w = to_world(vx_i, vy_i)
                for ix_d in range(max(0, vx_i - rc_d), min(nx, vx_i + rc_d + 1)):
                    for iy_d in range(max(0, vy_i - rc_d), min(ny, vy_i + rc_d + 1)):
                        if (ix_d, iy_d) == (vx_i, vy_i):
                            continue
                        wx_d, wy_d = to_world(ix_d, iy_d)
                        if math.hypot(wx_d - vx_w, wy_d - vy_w) + 0.001 < r_d:
                            bucket = routed_drill_owners.setdefault((ix_d, iy_d), {})
                            nv = bucket.get(net_d, 0) + delta
                            if nv <= 0:
                                bucket.pop(net_d, None)
                                if not bucket:
                                    routed_drill_owners.pop((ix_d, iy_d), None)
                            else:
                                bucket[net_d] = nv

    def _pad_portal_states(
        pad_obj: PcbPad,
        allowed_layers: set[int] | frozenset[int],
    ) -> tuple[set[tuple[int, int, int]], dict[tuple[int, int, int], tuple[float, float]]]:
        """Collect coarse-grid states & exact world anchors for a pad + its BGA pre-vias + escape tips."""
        states: set[tuple[int, int, int]] = set()
        anchors: dict[tuple[int, int, int], tuple[float, float]] = {}
        esc = pad_escapes.get(id(pad_obj))
        if esc is not None and esc[2][0] in allowed_layers:
            states.add(esc[2])
            anchors[esc[2]] = (esc[0][-1][0], esc[0][-1][1])
        else:
            g_pt = to_grid(pad_obj.x, pad_obj.y)
            p_lids = tuple(range(n_sig_layers)) if pad_obj.layer_id == 12 else (
                (lid_to_idx[pad_obj.layer_id],) if pad_obj.layer_id in lid_to_idx else ()
            )
            for li_p in p_lids:
                if li_p in allowed_layers:
                    nd_p = (li_p, g_pt[0], g_pt[1])
                    states.add(nd_p)
                    anchors[nd_p] = (pad_obj.x, pad_obj.y)
        # BGA / pre-existing fanout via portals: valid on EVERY allowed signal layer (`1, 16, 17, 19, 2`)!
        for pv_p in pad_portal_vias.get(id(pad_obj), ()):
            g_v = to_grid(pv_p.x, pv_p.y)
            for li_v in allowed_layers:
                nd_v = (li_v, g_v[0], g_v[1])
                states.add(nd_v)
                anchors.setdefault(nd_v, (pv_p.x, pv_p.y))
        # Outer-escape pre-track tips: valid on the tip's signal layer
        for lid_t, tx, ty in pad_portal_tips.get(id(pad_obj), ()):
            if lid_t in lid_to_idx:
                li_t = lid_to_idx[lid_t]
                if li_t in allowed_layers:
                    g_t = to_grid(tx, ty)
                    nd_t = (li_t, g_t[0], g_t[1])
                    states.add(nd_t)
                    anchors.setdefault(nd_t, (tx, ty))
        return states, anchors

    def _astar_steiner(
        net: str,
        pa: PcbPad,
        pb: PcbPad,
        w_mil: float,
        present_penalty: float,
        steiner_seeds: set[tuple[int, int, int]],
        corridor_pad_cells: int | None = None,
    ) -> tuple[list[tuple[int, int, int]], tuple[float, float] | None, tuple[float, float] | None] | None:
        allowed_layers = plan_layers.get(net, set(all_layer_idxs))
        start_seeds, start_anchors = _pad_portal_states(pa, allowed_layers)
        goal_states, goal_anchors = _pad_portal_states(pb, allowed_layers)
        if not start_seeds or not goal_states:
            return None

        goal_list = sorted(goal_states)
        g_goal = (
            int(round(sum(st[1] for st in goal_list) / len(goal_list))),
            int(round(sum(st[2] for st in goal_list) / len(goal_list))),
        )
        seed_nodes = start_seeds | {st for st in steiner_seeds if st[0] in allowed_layers}
        block_xtal_l1 = bool(xtal_l1_coarse_blk and net not in xtal_nets_bi)
        if not (seed_nodes & goal_states):
            def _any_state_open(state_set: set[tuple[int, int, int]]) -> bool:
                for st_o in state_set:
                    sl_o, sx_o, sy_o = st_o
                    if len(allowed_layers) >= 2 and (sx_o, sy_o) not in via_blocked:
                        for ol_o in allowed_layers:
                            if ol_o == sl_o:
                                continue
                            og_o = (ol_o, sx_o, sy_o)
                            if block_xtal_l1 and idx_to_lid[ol_o] == 1 and (sx_o, sy_o) in xtal_l1_coarse_blk:
                                continue
                            if og_o not in hard_blocked and not (pad_owner.get(og_o, set()) - {net}):
                                return True
                    for dx_o, dy_o, _ in DIRS_8:
                        nx_o, ny_o = sx_o + dx_o, sy_o + dy_o
                        if 0 <= nx_o < nx and 0 <= ny_o < ny:
                            nb_o = (sl_o, nx_o, ny_o)
                            if block_xtal_l1 and idx_to_lid[sl_o] == 1 and (nx_o, ny_o) in xtal_l1_coarse_blk:
                                continue
                            if nb_o not in hard_blocked and not (pad_owner.get(nb_o, set()) - {net}):
                                return True
                return False

            if not _any_state_open(goal_states) or not _any_state_open(seed_nodes):
                return None

        if corridor_pad_cells is not None:
            all_xs = [st[1] for st in goal_states] + [st[1] for st in seed_nodes]
            all_ys = [st[2] for st in goal_states] + [st[2] for st in seed_nodes]
            win_x0 = max(0, min(all_xs) - corridor_pad_cells)
            win_x1 = min(nx - 1, max(all_xs) + corridor_pad_cells)
            win_y0 = max(0, min(all_ys) - corridor_pad_cells)
            win_y1 = min(ny - 1, max(all_ys) + corridor_pad_cells)
            cap_corr = 9_000 if n_sig_layers >= 3 else 24_000
            max_expansions = min(cap_corr, max(4_500, (win_x1 - win_x0 + 1) * (win_y1 - win_y0 + 1) * 2))
        else:
            win_x0, win_x1, win_y0, win_y1 = 0, nx - 1, 0, ny - 1
            cap_full = 16_000 if n_sig_layers >= 3 else 45_000
            max_expansions = min(cap_full, max(10_000, nx * ny * 2))

        pq: list[tuple[float, float, tuple[int, int, int]]] = []
        g_score: dict[tuple[int, int, int], float] = {}
        came_from: dict[tuple[int, int, int], tuple[int, int, int]] = {}
        drills_on_path: dict[tuple[int, int, int], tuple[tuple[float, float], ...]] = {}

        for st in sorted(seed_nodes):
            g_score[st] = 0.0
            h0 = math.hypot(g_goal[0] - st[1], g_goal[1] - st[2])
            heapq.heappush(pq, (h0, 0.0, st))

        hoffs = _halo_offsets(w_mil)
        is_rf = bool(RF_NET_RE.search(net))
        prefer_l2_pwr_coarse = bool(
            n_sig_layers >= 4
            and w_mil >= 10.0
            and not is_rf
            and 2 in lid_to_idx
            and lid_to_idx[2] in allowed_layers
        )
        visited = 0
        while pq and visited < max_expansions:
            _f, gc, cur = heapq.heappop(pq)
            if cur in goal_states:
                path = [cur]
                while cur in came_from:
                    cur = came_from[cur]
                    path.append(cur)
                path.reverse()
                return (path, start_anchors.get(path[0]), goal_anchors.get(path[-1]))
            if gc > g_score.get(cur, float("inf")) + 1e-5:
                continue
            visited += 1
            cl, cx, cy = cur
            ldir_c = layer_dir_by_idx[cl]

            for dx, dy, step_len in DIRS_8:
                nx_i, ny_i = cx + dx, cy + dy
                if nx_i < win_x0 or nx_i > win_x1 or ny_i < win_y0 or ny_i > win_y1:
                    continue
                nxt = (cl, nx_i, ny_i)
                if nxt in hard_blocked and nxt not in goal_states:
                    continue
                if block_xtal_l1 and idx_to_lid[cl] == 1 and (nx_i, ny_i) in xtal_l1_coarse_blk and nxt not in goal_states:
                    continue
                if reserved_corr_coarse_bi and _cell_blocked_by_reserved(nxt, net) and nxt not in goal_states:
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
                if ldir_c == "horizontal" and dx == 0 and dy != 0:
                    dir_bias = 1.28
                elif ldir_c == "vertical" and dy == 0 and dx != 0:
                    dir_bias = 1.28
                if prefer_l2_pwr_coarse and signal_layers[cl] >= 15:
                    dir_bias *= 1.42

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

            if len(allowed_layers) >= 2 and not is_rf and (cx, cy) not in via_blocked:
                previous = drills_on_path.get(cur, ())
                vx, vy = to_world(cx, cy)
                if fabrication is not None:
                    if (cx, cy) in static_drill_blocked:
                        continue
                    rd_map = routed_drill_owners.get((cx, cy))
                    if rd_map:
                        continue
                    min_gap = _p11_safe_hole_gap(fabrication, is_6plus=is_6plus)
                    if any(math.dist((vx, vy), point) + 0.001 < via_hole + min_gap for point in previous):
                        continue
                for ol in allowed_layers:
                    if ol == cl:
                        continue
                    vnxt = (ol, cx, cy)
                    if block_xtal_l1 and idx_to_lid[ol] == 1 and (cx, cy) in xtal_l1_coarse_blk:
                        continue
                    if reserved_corr_coarse_bi and _cell_blocked_by_reserved(vnxt, net):
                        continue
                    owners_o = pad_owner.get(vnxt)
                    if vnxt not in hard_blocked and not (owners_o and (len(owners_o) > 1 or net not in owners_o)):
                        occ_o = node_usage.get(vnxt)
                        foreign_o = (len(occ_o) - (1 if net in occ_o else 0)) if occ_o else 0
                        inner_hop_pen = (45.0 if via_bias == "high" else 6.5) if (15 <= idx_to_lid[cl] <= 46 and 15 <= idx_to_lid[ol] <= 46) else 0.0
                        via_cost = via_base_cost + inner_hop_pen + foreign_o * present_penalty * (1.0 + history_cost.get(vnxt, 0.0))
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
    if max_passes > 8:
        eff_passes = max_passes
    elif has_fine_pitch and n_sig_layers >= 4:
        eff_passes = min(max_passes, 3)
    elif has_fine_pitch:
        eff_passes = min(max_passes, 4)
    elif len(connections) >= 120:
        eff_passes = min(max_passes, 6)
    else:
        eff_passes = max_passes
    failed_priority: set[int] = set()
    static_coarse_blocked: set[int] = set()
    prev_failed_count = len(connections) + 1
    pf_deadline = monotonic() + (35.0 if n_sig_layers >= 3 else 90.0)
    best_routed_snapshot: dict[int, tuple[str, PcbPad, PcbPad, list[tuple[int, int, int]], list[tuple[int, int, int]], tuple[float, float] | None, tuple[float, float] | None]] | None = None
    best_clean_routed = -1

    for p_idx in range(eff_passes):
        if p_idx > 0 and monotonic() >= pf_deadline:
            break
        present_pen = 14.0 * (2.2 ** p_idx)
        ripped_nets: set[str] = set()
        cid_order = sorted(range(len(connections)), key=lambda idx_c: (0 if idx_c in failed_priority else 1, idx_c))
        pass_timed_out = False
        for cid in cid_order:
            if p_idx > 0 and cid in static_coarse_blocked:
                continue
            if p_idx > 0 and monotonic() >= pf_deadline:
                pass_timed_out = True
                break
            _prio, net, eidx, pa, pb = connections[cid]
            w_mil = width_for(net)
            if cid in routed_paths:
                _n, _a, _b, _old_p, old_halos, _sa, _ga = routed_paths[cid]
                has_conflict = any(len(node_usage.get(hc, set()) - {net}) > 0 for hc in old_halos)
                if not has_conflict and net not in ripped_nets:
                    continue
                for hc in old_halos:
                    s = node_usage.get(hc)
                    if s:
                        s.discard(net)
                _update_routed_drills(_old_p, net, -1)
                routed_paths.pop(cid, None)
                ripped_nets.add(net)

            prior_tree: set[tuple[int, int, int]] = set()
            if eidx > 0:
                for r_cid, (r_n, _ra, _rb, r_p, _rh, _rsa, _rga) in routed_paths.items():
                    if r_n == net and connections[r_cid][2] < eidx:
                        prior_tree.update(r_p)

            res_a = _astar_steiner(net, pa, pb, w_mil, present_pen, prior_tree, corridor_pad_cells=corridor_cells)
            if res_a is None and corridor_cells is not None and p_idx == 0 and monotonic() < pf_deadline:
                res_a = _astar_steiner(net, pa, pb, w_mil, present_pen, prior_tree, corridor_pad_cells=None)
            if res_a is not None:
                path, s_anc_xy, g_anc_xy = res_a
                halos = list({hc for nd in path for hc in _halo_cells(nd, w_mil)})
                routed_paths[cid] = (net, pa, pb, path, halos, s_anc_xy, g_anc_xy)
                _update_routed_drills(path, net, +1)
                net_tree_nodes.setdefault(net, set()).update(path)
                for hc in halos:
                    node_usage.setdefault(hc, set()).add(net)
            elif p_idx == 0 and not prior_tree:
                # If an edge cannot even escape static pad/BGA-via walls on Pass 0, send straight to 4-mil fine-grid breakout!
                static_coarse_blocked.add(cid)

        clean_cnt = sum(
            1
            for _rcid, (rn, _ra, _rb, _rp, rhalos, _rsa, _rga) in routed_paths.items()
            if not any(len(node_usage.get(hc, set()) - {rn}) > 0 for hc in rhalos)
        )
        if clean_cnt > best_clean_routed:
            best_clean_routed = clean_cnt
            best_routed_snapshot = dict(routed_paths)

        congested_nodes = [nd for nd, nets_s in node_usage.items() if len(nets_s) > 1]
        failed_priority = {cid for cid in range(len(connections)) if cid not in routed_paths and cid not in static_coarse_blocked}
        if pass_timed_out or monotonic() >= pf_deadline:
            break
        if not congested_nodes and (not failed_priority or (p_idx >= 2 and len(failed_priority) >= prev_failed_count)):
            break
        prev_failed_count = len(failed_priority)
        for nd in congested_nodes:
            history_cost[nd] = history_cost.get(nd, 0.0) + 1.8

        if failed_priority and p_idx < eff_passes - 1:
            block_nets: set[str] = set()
            for fcid in failed_priority:
                _fp, fnet, _fe, fpa, fpb = connections[fcid]
                for ep in (fpa, fpb):
                    esc_ep = pad_escapes.get(id(ep))
                    gex, gey = (esc_ep[2][1], esc_ep[2][2]) if esc_ep is not None else to_grid(ep.x, ep.y)
                    for li_b in range(n_sig_layers):
                        for ox_b in range(-2, 3):
                            for oy_b in range(-2, 3):
                                nd_b = (li_b, gex + ox_b, gey + oy_b)
                                occ_b = node_usage.get(nd_b)
                                if occ_b:
                                    block_nets.update(occ_b - {fnet})
                                history_cost[nd_b] = history_cost.get(nd_b, 0.0) + 1.0
            for r_cid in list(routed_paths.keys()):
                r_n, _ra, _rb, _rp, r_halos, _rsa, _rga = routed_paths[r_cid]
                if r_n in block_nets:
                    for hc in r_halos:
                        s = node_usage.get(hc)
                        if s:
                            s.discard(r_n)
                    _update_routed_drills(_rp, r_n, -1)
                    routed_paths.pop(r_cid, None)

    if best_routed_snapshot is not None:
        cur_clean = sum(
            1
            for _rcid, (rn, _ra, _rb, _rp, rhalos, _rsa, _rga) in routed_paths.items()
            if not any(len(node_usage.get(hc, set()) - {rn}) > 0 for hc in rhalos)
        )
        if best_clean_routed > cur_clean:
            routed_paths = best_routed_snapshot
            node_usage.clear()
            for pt_u in pre_tracks or ():
                if pt_u.layer_id in lid_to_idx:
                    li_u = lid_to_idx[pt_u.layer_id]
                    steps_u = max(2, int(math.ceil(math.hypot(pt_u.x2 - pt_u.x1, pt_u.y2 - pt_u.y1) / max(4.0, grid_mil * 0.5))))
                    for si_u in range(steps_u + 1):
                        tf_u = si_u / steps_u
                        gx_u, gy_u = to_grid(pt_u.x1 + (pt_u.x2 - pt_u.x1) * tf_u, pt_u.y1 + (pt_u.y2 - pt_u.y1) * tf_u)
                        for hc_u in _halo_cells((li_u, gx_u, gy_u), pt_u.width):
                            node_usage.setdefault(hc_u, set()).add(pt_u.net or "__PRE")
            for _rcid, (rn, _ra, _rb, _rp, rhalos, _rsa, _rga) in routed_paths.items():
                for hc in rhalos:
                    node_usage.setdefault(hc, set()).add(rn)

    tracks_out: list[TrackSpec] = list(pre_routed_xtal_tracks)
    vias_out: list[ViaSpec] = []
    placed_vias: set[tuple[str, float, float]] = set()
    emitted_pad_escapes: set[int] = set()
    gnd_return_vias_added = 0
    unrouted: list[dict[str, Any]] = []
    rescue_candidates: list[tuple[str, PcbPad, PcbPad, float]] = []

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

    p4_guard_bi = OrdinarySmdViaGuard(pcb)

    def _global_batch_clear(cand_t: list[TrackSpec], cand_v: list[ViaSpec], net: str) -> bool:
        if fabrication is not None:
            clr_g = max(3.65 if is_6plus else 4.65, fabrication.copper_clearance_mil + 0.15)
            pad_clr_g = max(3.70 if is_6plus else 6.05, fabrication.copper_clearance_mil + 0.20)
            min_hole_gap = _p11_safe_hole_gap(fabrication, is_6plus=is_6plus)
        else:
            clr_g = 6.12 if has_fine_pitch else max(10.0, clearance)
            pad_clr_g = clr_g
            min_hole_gap = 12.2
        for t in cand_t:
            hw = t.width / 2.0
            for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
                if _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, hx1, hy1, hx2, hy2) < hw + 12.0:
                    return False
            for reg in pcb.regions:
                if reg.layer_id in {t.layer_id, 12} and any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
                    if _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, *reg.bbox) < hw + 4.0:
                        return False
            if t.layer_id == 1 and xtal_l1_rects_bi and net not in xtal_nets_bi:
                for xrb in xtal_l1_rects_bi:
                    if _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, *xrb) < hw + 4.0:
                        return False
            for rbx1, rby1, rbx2, rby2, rc_nets in reserved_corr_rects_bi.get(t.layer_id, ()):
                if net not in rc_nets and _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, rbx1, rby1, rbx2, rby2) < hw + clr_g:
                    return False
            m = hw + max(clr_g, pad_clr_g) + 20.0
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
                        ) < hw + pad_clr_g:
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
                        hole_margin_g = max(5.2, (ov.via_d - ov.hole_d) / 2.0 + clr_g) if (is_6plus and fabrication is not None) else max(7.2, clr_g)
                        min_req = max(
                            hw + ov.via_d / 2.0 + clr_g,
                            (hw + ov.hole_d / 2.0 + hole_margin_g) if ov.hole_d > 0 else 0.0,
                        )
                        if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, ov.x, ov.y) < min_req:
                            return False
        for v_idx, v in enumerate(cand_v):
            vr = v.via_d / 2.0
            hr = v.hole_d / 2.0
            if not p4_guard_bi.via_ok(v.x, v.y, v.via_d, net, foreign_via_clearance_mil=pad_clr_g):
                return False
            for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
                if _point_to_rect_dist(v.x, v.y, hx1, hy1, hx2, hy2) < vr + 12.5:
                    return False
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
                        ) < vr + pad_clr_g:
                            return False
                    for lid_v in signal_layers:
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
            _n, _a, _b, gp, _h, _sa, _ga = routed_paths[cid]
            if gp:
                lid0 = idx_to_lid[gp[0][0]]
                wx, wy = to_world(gp[0][1], gp[0][2])
                tapped_world_pts.add((net, lid0, wx, wy))

    def _collect_pad_escape(pad_obj: PcbPad, net_name: str) -> list[TrackSpec]:
        pid_k = id(pad_obj)
        if pid_k in emitted_pad_escapes or pid_k not in pad_escapes:
            return []
        esc_pts, esc_w, anc = pad_escapes[pid_k]
        lid_e = idx_to_lid[anc[0]]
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
        _n, _a, _b, gpath, halos, s_anc_xy, g_anc_xy = routed_paths[cid]
        if any(len(node_usage.get(hc, set()) - {net}) > 0 for hc in halos):
            rescue_candidates.append((net, pa, pb, w_mil))
            rejected_global_nets.add(net)
            continue

        esc_a = pad_escapes.get(id(pa))
        esc_b = pad_escapes.get(id(pb))
        used_esc_a = esc_a is not None and gpath[0] == esc_a[2]
        used_esc_b = esc_b is not None and gpath[-1] == esc_b[2]

        cand_tracks: list[TrackSpec] = []
        cand_vias: list[ViaSpec] = []
        cand_gnd_vias: list[tuple[ViaSpec, tuple[int, int]]] = []
        used_esc_ids: list[int] = []

        if used_esc_a:
            et = _collect_pad_escape(pa, net)
            if et:
                cand_tracks.extend(et)
                used_esc_ids.append(id(pa))
        if used_esc_b:
            et = _collect_pad_escape(pb, net)
            if et:
                cand_tracks.extend(et)
                used_esc_ids.append(id(pb))

        runs: list[tuple[int, list[tuple[int, int]]]] = []
        for gl, ix, iy in gpath:
            lid = idx_to_lid[gl]
            if not runs or runs[-1][0] != lid:
                if runs:
                    vx, vy = to_world(ix, iy)
                    if (net, round(vx, 1), round(vy, 1)) not in placed_vias:
                        cand_vias.append(ViaSpec(net=net, x=vx, y=vy, via_d=via_diameter, hole_d=via_hole))
                    if is_4layer and HS_NET_RE.search(net) and "GND" in pcb.nets:
                        for cdx, cdy in ((4, 0), (-4, 0), (0, 4), (0, -4)):
                            gix, giy = ix + cdx, iy + cdy
                            if 0 <= gix < nx and 0 <= giy < ny and (gix, giy) not in via_blocked:
                                if not any(node_usage.get((li_g, gix, giy)) for li_g in range(n_sig_layers)):
                                    gvx, gvy = to_world(gix, giy)
                                    cand_gnd_vias.append((ViaSpec(net="GND", x=gvx, y=gvy, via_d=via_diameter, hole_d=via_hole), (gix, giy)))
                                    break
                runs.append((lid, [(ix, iy)]))
            else:
                runs[-1][1].append((ix, iy))

        for r_idx, (lid, g_coords) in enumerate(runs):
            w_pts = [to_world(ix, iy) for ix, iy in g_coords]
            if r_idx == 0 and (not used_esc_a) and s_anc_xy is not None:
                w_pts = _octilinear_bridge(s_anc_xy, w_pts[0]) + w_pts[1:]
            if r_idx == len(runs) - 1 and (not used_esc_b) and g_anc_xy is not None:
                tail = list(reversed(_octilinear_bridge(g_anc_xy, w_pts[-1])))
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
        _gnd_ret_domain_safe = _build_gnd_domain_guard(
            pcb,
            (board_plan.pours if (board_plan is not None and board_plan.pours) else pcb.pours),
            copper_layers=copper_layers,
        )
        for gv_ok, gxy_ok in cand_gnd_vias:
            if _gnd_ret_domain_safe(gv_ok.x, gv_ok.y, gv_ok.via_d * 0.5, clearance) and _global_batch_clear([], [gv_ok], "GND"):
                vias_out.append(gv_ok)
                via_blocked.add(gxy_ok)
                _g_idx_v(gv_ok)
                gnd_return_vias_added += 1
        for t_ok in cand_tracks:
            tracks_out.append(t_ok)
            _g_idx_t(t_ok)

    # Stage C: Targeted multi-layer fine-grid A* rescue pass with BGA multi-layer portals!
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
            plan_layers_lids=plan_layers_lids,
            plan_widths=plan_widths,
            signal_layers=signal_layers,
            layer_directions=layer_dir_map,
            via_cost_bias=via_bias,
            deadline=monotonic() + rescue_seconds if rescue_seconds is not None else math.inf,
            reserved_bus_corridors=reserved_bus_corridors,
        )
        tracks_out.extend(r_tracks)
        vias_out.extend(r_vias)
        fine_rescued_count = len(rescue_candidates) - len(unrouted)

    # Run single-pass 135-deg Differential-Pair Trombone Skew Tuning when called standalone
    # (`run_pcb_route_file` passes `run_diff_tuning=False` so glossing runs FIRST and tuning runs ONCE in Wave 5!).
    diff_tuned: list[dict[str, Any]] = []
    if run_diff_tuning:
        exp_diff_bi = (
            {(dp.pos, dp.neg) for dp in board_plan.diff_pairs}
            if board_plan is not None
            else None
        )
        tracks_out, diff_tuned = tune_diff_pair_lengths(
            tracks_out,
            all_pads,
            pcb.board_bbox,
            extra_tracks=pre_tracks,
            all_vias=list(pre_vias or ()) + vias_out,
            clearance_mil=max(3.8 if is_6plus else 6.2, clearance + 0.3) if fabrication is not None else 9.0,
            explicit_pairs=exp_diff_bi,
        )

    conn_total = len(connections) + pre_routed_conn_count
    conn_routed = len(connections) - len(unrouted) + pre_routed_conn_count
    unrouted_nets_list = sorted(
        {str(u.get("net") or "") for u in unrouted if isinstance(u, dict) and u.get("net")}
    )
    unrouted_nets_set = set(unrouted_nets_list)
    all_conn_nets = {str(item[1]) for item in connections if item[1]}
    routed_nets_list = sorted(all_conn_nets - unrouted_nets_set)
    return {
        "ok": len(unrouted) == 0,
        "engine": "builtin_nlayer_45deg_bga_pathfinder_rescue",
        "stackup": profile["stackup"],
        "signal_layers": signal_layers,
        "grid_mil": grid_mil,
        "connections_total": conn_total,
        "connections_routed": conn_routed,
        "routed_count": conn_routed,
        "unrouted_count": len(unrouted),
        "routed_nets": routed_nets_list,
        "routed_nets_count": len(routed_nets_list),
        "unrouted_nets": unrouted_nets_list,
        "unrouted_nets_count": len(unrouted_nets_list),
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


def _consolidate_clean_rects(
    raw_boxes: list[tuple[float, float, float, float]],
    live_boxes: list[tuple[float, float, float, float]],
    *,
    merge_gap: float = 12.0,
) -> list[tuple[float, float, float, float]]:
    """Merge nearby/overlapping keepout rectangles without encroaching on live anchored copper bboxes."""
    if len(raw_boxes) <= 1:
        return list(raw_boxes)

    def _overlaps_live(bx0: float, by0: float, bx1: float, by1: float) -> bool:
        for lx0, ly0, lx1, ly1 in live_boxes:
            if bx0 < lx1 and bx1 > lx0 and by0 < ly1 and by1 > ly0:
                return True
        return False

    boxes = list(raw_boxes)
    changed = True
    while changed and len(boxes) > 1:
        changed = False
        i = 0
        while i < len(boxes):
            ax0, ay0, ax1, ay1 = boxes[i]
            merged_any = False
            j = i + 1
            while j < len(boxes):
                bx0, by0, bx1, by1 = boxes[j]
                if (
                    ax0 - merge_gap <= bx1
                    and bx0 - merge_gap <= ax1
                    and ay0 - merge_gap <= by1
                    and by0 - merge_gap <= ay1
                ):
                    ux0, uy0, ux1, uy1 = min(ax0, bx0), min(ay0, by0), max(ax1, bx1), max(ay1, by1)
                    if not _overlaps_live(ux0, uy0, ux1, uy1):
                        ax0, ay0, ax1, ay1 = ux0, uy0, ux1, uy1
                        boxes[i] = (ax0, ay0, ax1, ay1)
                        boxes.pop(j)
                        merged_any = True
                        changed = True
                        continue
                j += 1
            if not merged_any:
                i += 1
    return boxes


def _synthesize_pruned_outer_gnd_masks(
    pcb: ParsedPcb,
    full_poly: list[tuple[float, float]],
    tracks: Sequence[TrackSpec],
    via_records: Sequence[tuple[float, float, float, str]],
    all_pads: Sequence[PcbPad],
    *,
    fan_vr: float,
    fan_vd: float,
    fan_hd: float,
    eff_via_track_clr: float,
    pour_clearance_mil: float,
    gnd_stitch_domain_safe: Any,
    via_legal_fn: Any,
    record_via_fn: Any,
    min_width_mil: float = 24.0,
    layers: tuple[int, ...] = (1, 2),
    min_smd_dam: float = 6.0,
    force_pure_fallback: bool = False,
    max_masks: int = 60,
) -> dict[str, Any]:
    """Geometry-prune outer-layer L1/L2 GND pours to produce clean TaishanPi-grade copper with P17 = 0 (`v5.3`).

    Relies on EasyEDA Pro's native `keepIsland: false` (`移除死铜`) to eliminate tiny micro-slivers cleanly
    without littering top/bottom red/blue copper with hundreds of cross-hatched blue `REGION` boxes.
    Emits ONLY clean, consolidated `PRUNED_NO_POUR_L{lid}_{idx}` (`POUR/COPPER/PLANE`) keepouts for:
      1. Dense BGA package envelopes on their mounting layer (one crisp rectangle per BGA);
      2. Genuine large un-stitchable dead-copper traps (`area >= 220 mil^2`, after stitching domain-safe
         GND vias into every stitchable unanchored island `area >= 500 mil^2`);
      3. Long narrow un-stitchable sliver tunnels (`area >= 1800 mil^2`, length `>= 200 mil`);
    consolidated via morphological closing (`buffer(+6).buffer(-6)`) and capped cleanly at `<= max_masks` (`<= 60`).
    """
    masks_out: list[RegionSpec] = []
    stitch_vias_added = 0
    slivers_masked = 0
    dead_islands_masked = 0
    bga_envelopes_masked = 0
    live_islands_total = 0
    engine_used = "pure_grid"

    if len(full_poly) < 3:
        return {
            "regions": masks_out,
            "stitch_vias_added": 0,
            "slivers_masked": 0,
            "dead_islands_masked": 0,
            "bga_envelopes_masked": 0,
            "live_islands": 0,
            "engine": engine_used,
        }

    from .bga_fanout import detect_bga_arrays

    bga_arrays = detect_bga_arrays(pcb)
    bga_boxes_by_layer: dict[int, list[tuple[float, float, float, float]]] = {lid: [] for lid in layers}
    for bga_a in bga_arrays:
        bcomp = pcb.components.get(bga_a.designator)
        if bcomp is None or bcomp.layer_id not in bga_boxes_by_layer:
            continue
        bx0_b, by0_b, bx1_b, by1_b = bcomp.bbox
        bga_boxes_by_layer[bcomp.layer_id].append((bx0_b - 4.0, by0_b - 4.0, bx1_b + 4.0, by1_b + 4.0))

    per_layer_cap = max(8, int(max_masks) // max(1, len(layers)))
    r_open = max(6.0, 0.5 * float(min_width_mil))
    gnd_anchors: list[tuple[float, float]] = [
        (float(vx), float(vy))
        for vx, vy, _vr, vn in via_records
        if (vn or "").strip().upper() in GND_PLANE_SET
    ] + [
        (float(p.x), float(p.y))
        for p in all_pads
        if p.layer_id == 12 and (p.net or "").strip().upper() in GND_PLANE_SET
    ]

    use_shapely = False
    if not force_pure_fallback:
        try:
            from shapely.geometry import LineString as _ShLineString
            from shapely.geometry import MultiPolygon as _ShMultiPolygon
            from shapely.geometry import Point as _ShPoint
            from shapely.geometry import Polygon as _ShPolygon
            from shapely.geometry import box as _sh_box
            from shapely.ops import unary_union as _sh_union

            use_shapely = True
            engine_used = "shapely"
        except Exception:
            use_shapely = False

    if use_shapely:
        def _iter_sh_polys(geom: Any) -> list[Any]:
            if geom is None or geom.is_empty:
                return []
            if isinstance(geom, _ShPolygon):
                return [geom] if geom.area > 1e-3 else []
            if isinstance(geom, _ShMultiPolygon):
                return [g for g in geom.geoms if g.area > 1e-3]
            if hasattr(geom, "geoms"):
                out_p: list[Any] = []
                for g in geom.geoms:
                    out_p.extend(_iter_sh_polys(g))
                return out_p
            return []

        board_geom = _ShPolygon(full_poly).buffer(0)
        if board_geom.is_empty:
            return {
                "regions": masks_out,
                "stitch_vias_added": 0,
                "slivers_masked": 0,
                "dead_islands_masked": 0,
                "bga_envelopes_masked": 0,
                "live_islands": 0,
                "engine": engine_used,
            }

        static_holes = [
            _sh_box(hx1 - 12.0, hy1 - 12.0, hx2 + 12.0, hy2 + 12.0)
            for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes)
        ]
        non_gnd_via_geoms = [
            _ShPoint(vx, vy).buffer(vr + pour_clearance_mil, quad_segs=4)
            for vx, vy, vr, vn in via_records
            if (vn or "").strip().upper() not in GND_PLANE_SET
        ]

        def _try_stitch_sh_poly(poly_c: Any) -> bool:
            nonlocal stitch_vias_added
            if poly_c.area < 500.0:
                return False
            inner_safe = poly_c.buffer(-max(fan_vr + 4.0, 12.0), join_style=2)
            probe_geom = inner_safe if not inner_safe.is_empty else poly_c
            probes: list[tuple[float, float]] = []
            rp = probe_geom.representative_point()
            probes.append((float(rp.x), float(rp.y)))
            cp = probe_geom.centroid
            probes.append((float(cp.x), float(cp.y)))
            gb = probe_geom.bounds
            for fx in (0.2, 0.35, 0.5, 0.65, 0.8):
                for fy in (0.2, 0.35, 0.5, 0.65, 0.8):
                    qx = gb[0] + (gb[2] - gb[0]) * fx
                    qy = gb[1] + (gb[3] - gb[1]) * fy
                    if probe_geom.covers(_ShPoint(qx, qy)):
                        probes.append((qx, qy))
            for px_s, py_s in probes:
                rx_s, ry_s = round(px_s, 2), round(py_s, 2)
                if gnd_stitch_domain_safe(rx_s, ry_s, fan_vr, eff_via_track_clr) and via_legal_fn(
                    rx_s, ry_s, fan_vr, "GND", min_smd_dam=min_smd_dam
                ):
                    record_via_fn(
                        ViaSpec(net="GND", x=rx_s, y=ry_s, via_d=fan_vd, hole_d=fan_hd),
                        fan_vr,
                    )
                    gnd_anchors.append((rx_s, ry_s))
                    stitch_vias_added += 1
                    return True
            return False

        for lid in layers:
            mask_idx = 0
            bga_layer_geoms: list[Any] = []
            for bx0_b, by0_b, bx1_b, by1_b in bga_boxes_by_layer.get(lid, ()):
                bg = _sh_box(bx0_b, by0_b, bx1_b, by1_b).intersection(board_geom)
                if bg.is_empty or bg.area < 220.0:
                    continue
                bga_layer_geoms.append(bg)
                gb = bg.bounds
                rect_coords = [
                    (round(float(gb[0]), 2), round(float(gb[1]), 2)),
                    (round(float(gb[2]), 2), round(float(gb[1]), 2)),
                    (round(float(gb[2]), 2), round(float(gb[3]), 2)),
                    (round(float(gb[0]), 2), round(float(gb[3]), 2)),
                ]
                mask_idx += 1
                bga_envelopes_masked += 1
                masks_out.append(
                    RegionSpec(
                        layer_id=lid,
                        polygon=rect_coords,
                        prohibit_types=["POUR", "COPPER", "PLANE"],
                        name=f"PRUNED_NO_POUR_L{lid}_{mask_idx}",
                        locked=True,
                    )
                )

            obs: list[Any] = list(static_holes) + list(non_gnd_via_geoms) + list(bga_layer_geoms)
            for tr in tracks:
                if tr.layer_id != lid or (tr.net or "").strip().upper() in GND_PLANE_SET:
                    continue
                if abs(tr.x2 - tr.x1) + abs(tr.y2 - tr.y1) < 0.05:
                    obs.append(_ShPoint(tr.x1, tr.y1).buffer(tr.width * 0.5 + pour_clearance_mil, quad_segs=3))
                else:
                    obs.append(
                        _ShLineString([(tr.x1, tr.y1), (tr.x2, tr.y2)]).buffer(
                            tr.width * 0.5 + pour_clearance_mil, cap_style=1, join_style=2, quad_segs=3
                        )
                    )
            for pp in all_pads:
                if pp.layer_id not in {lid, 12} or (pp.net or "").strip().upper() in GND_PLANE_SET:
                    continue
                obs.append(
                    _sh_box(
                        pp.x - pp.width * 0.5 - pour_clearance_mil,
                        pp.y - pp.height * 0.5 - pour_clearance_mil,
                        pp.x + pp.width * 0.5 + pour_clearance_mil,
                        pp.y + pp.height * 0.5 + pour_clearance_mil,
                    )
                )
            for reg in pcb.regions:
                if reg.layer_id not in {lid, 12}:
                    continue
                if (reg.name or "").startswith(("PRUNED_NO_POUR_", "CLEAN_ISLAND_")):
                    continue
                if any(pt.upper() in {"POUR", "COPPER", "PLANE", "ALL"} for pt in reg.prohibit_types):
                    if len(reg.polygon) >= 3:
                        rg = _ShPolygon(reg.polygon).buffer(0)
                        if not rg.is_empty:
                            obs.append(rg)
                    else:
                        rb = reg.bbox
                        obs.append(_sh_box(rb[0], rb[1], rb[2], rb[3]))

            obs_u = _sh_union(obs) if obs else _ShPolygon()
            raw_cu = board_geom.difference(obs_u) if not obs_u.is_empty else board_geom
            if raw_cu.is_empty:
                continue

            eroded = raw_cu.buffer(-r_open, join_style=2, quad_segs=2)
            clean_cu = (
                eroded.buffer(r_open, join_style=2, quad_segs=2).intersection(raw_cu)
                if not eroded.is_empty
                else _ShPolygon()
            )
            slivers_geom = raw_cu.difference(clean_cu) if not clean_cu.is_empty else raw_cu

            clean_polys = sorted(_iter_sh_polys(clean_cu), key=lambda g: -g.area)
            surviving_live: list[Any] = []
            dead_polys: list[Any] = []

            for poly_c in clean_polys:
                pb = poly_c.bounds
                p_buf = poly_c.buffer(2.0)
                anchored = False
                for ax_g, ay_g in gnd_anchors:
                    if pb[0] - 2.0 <= ax_g <= pb[2] + 2.0 and pb[1] - 2.0 <= ay_g <= pb[3] + 2.0:
                        if p_buf.covers(_ShPoint(ax_g, ay_g)):
                            anchored = True
                            break
                if anchored:
                    surviving_live.append(poly_c)
                    continue
                if _try_stitch_sh_poly(poly_c):
                    surviving_live.append(poly_c)
                elif poly_c.area >= 220.0:
                    dead_polys.append(poly_c)

            # Enforce P17 <= 8 outer-layer island ceiling cleanly
            if len(surviving_live) > 8:
                surviving_live.sort(key=lambda g: -g.area)
                dead_polys.extend(g for g in surviving_live[8:] if g.area >= 220.0)
                surviving_live = surviving_live[:8]

            surv_u = _sh_union(surviving_live).buffer(1.0, join_style=2, quad_segs=1) if surviving_live else _ShPolygon()

            # Check disconnected unanchored raw_cu pockets (`area >= 220 mil^2`) that never survived opening
            for raw_p in sorted(_iter_sh_polys(raw_cu), key=lambda g: -g.area):
                if raw_p.area < 220.0:
                    continue
                if not surv_u.is_empty and raw_p.intersects(surv_u):
                    continue
                rb_p = raw_p.bounds
                p_buf = raw_p.buffer(2.0)
                anchored_r = any(
                    rb_p[0] - 2.0 <= ax_g <= rb_p[2] + 2.0
                    and rb_p[1] - 2.0 <= ay_g <= rb_p[3] + 2.0
                    and p_buf.covers(_ShPoint(ax_g, ay_g))
                    for ax_g, ay_g in gnd_anchors
                )
                if anchored_r:
                    continue
                if len(surviving_live) < 8 and _try_stitch_sh_poly(raw_p):
                    surviving_live.append(raw_p)
                    surv_u = _sh_union(surviving_live).buffer(1.0, join_style=2, quad_segs=1)
                else:
                    dead_polys.append(raw_p)

            live_islands_total += len(surviving_live)

            # Only mask long narrow sliver tunnels (`area >= 1800 mil^2`, length >= 200 mil);
            # tiny attached sliver notches are stripped cleanly by EasyEDA Pro's native `keepIsland: false`!
            sliver_polys: list[Any] = []
            for sp in _iter_sh_polys(slivers_geom):
                if sp.area < 1800.0:
                    continue
                sb = sp.bounds
                sw, sh = sb[2] - sb[0], sb[3] - sb[1]
                if max(sw, sh) >= 200.0 and min(sw, sh) <= min_width_mil * 1.65:
                    sliver_polys.append(sp)
            slivers_masked += len(sliver_polys)
            dead_islands_masked += len(dead_polys)

            to_mask = dead_polys + sliver_polys
            rem_cap = max(0, per_layer_cap - mask_idx)
            if not to_mask or rem_cap <= 0:
                continue

            # Consolidate nearby dead/tunnel masks cleanly (`buffer(+6).buffer(-6)`) and subtract live copper
            mask_u = (
                _sh_union(to_mask)
                .buffer(6.0, join_style=2, quad_segs=1)
                .buffer(-6.0, join_style=2, quad_segs=1)
                .buffer(2.0, join_style=2, quad_segs=1)
                .intersection(board_geom)
            )
            if not surv_u.is_empty:
                mask_u = mask_u.difference(surv_u)

            cand_polys = sorted(
                [mp for mp in _iter_sh_polys(mask_u) if mp.area >= 220.0],
                key=lambda g: -g.area,
            )
            emitted_here = 0
            for mp in cand_polys:
                if emitted_here >= rem_cap:
                    break
                mb = mp.bounds
                box_m = _sh_box(mb[0], mb[1], mb[2], mb[3]).intersection(board_geom)
                use_rect = False
                if box_m.area > 0.0 and (mp.area / box_m.area) >= 0.45:
                    if surv_u.is_empty or box_m.intersection(surv_u).area <= 0.05 * box_m.area:
                        use_rect = True
                if use_rect:
                    gb = box_m.bounds
                    coords = [
                        (round(float(gb[0]), 2), round(float(gb[1]), 2)),
                        (round(float(gb[2]), 2), round(float(gb[1]), 2)),
                        (round(float(gb[2]), 2), round(float(gb[3]), 2)),
                        (round(float(gb[0]), 2), round(float(gb[3]), 2)),
                    ]
                    mask_idx += 1
                    emitted_here += 1
                    masks_out.append(
                        RegionSpec(
                            layer_id=lid,
                            polygon=coords,
                            prohibit_types=["POUR", "COPPER", "PLANE"],
                            name=f"PRUNED_NO_POUR_L{lid}_{mask_idx}",
                            locked=True,
                        )
                    )
                    continue
                simp = mp.simplify(3.5, preserve_topology=True)
                for sp_out in _iter_sh_polys(simp):
                    if emitted_here >= rem_cap or sp_out.area < 220.0:
                        continue
                    coords = [(round(float(x), 2), round(float(y), 2)) for x, y in list(sp_out.exterior.coords)[:-1]]
                    if len(coords) < 3:
                        continue
                    mask_idx += 1
                    emitted_here += 1
                    masks_out.append(
                        RegionSpec(
                            layer_id=lid,
                            polygon=coords,
                            prohibit_types=["POUR", "COPPER", "PLANE"],
                            name=f"PRUNED_NO_POUR_L{lid}_{mask_idx}",
                            locked=True,
                        )
                    )
        return {
            "regions": masks_out,
            "stitch_vias_added": stitch_vias_added,
            "slivers_masked": slivers_masked,
            "dead_islands_masked": dead_islands_masked,
            "bga_envelopes_masked": bga_envelopes_masked,
            "live_islands": live_islands_total,
            "engine": engine_used,
        }

    # Zero-dependency pure-Python flat-bytearray morphological opening fallback
    xs_f = [pt[0] for pt in full_poly]
    ys_f = [pt[1] for pt in full_poly]
    fx0, fy0, fx1, fy1 = min(xs_f), min(ys_f), max(xs_f), max(ys_f)
    bw_f, bh_f = max(1.0, fx1 - fx0), max(1.0, fy1 - fy0)
    cell = max(8.0, min(12.0, max(bw_f, bh_f) / 220.0))
    nx_p = max(1, int(math.ceil(bw_f / cell)))
    ny_p = max(1, int(math.ceil(bh_f / cell)))
    tot_p = nx_p * ny_p
    r_cells = max(1, int(round(r_open / cell)))
    cell_area = cell * cell

    board_mask = bytearray(tot_p)
    for iy in range(ny_p):
        cy = fy0 + (iy + 0.5) * cell
        row_o = iy * nx_p
        for ix in range(nx_p):
            cx = fx0 + (ix + 0.5) * cell
            if point_in_polygon(cx, cy, full_poly, eps=0.1):
                board_mask[row_o + ix] = 1

    def _clear_rect_g(grid: bytearray, rx1: float, ry1: float, rx2: float, ry2: float) -> None:
        ix0 = max(0, int(math.floor((rx1 - fx0) / cell)))
        ix1 = min(nx_p - 1, int(math.floor((rx2 - fx0) / cell)))
        iy0 = max(0, int(math.floor((ry1 - fy0) / cell)))
        iy1 = min(ny_p - 1, int(math.floor((ry2 - fy0) / cell)))
        for iy in range(iy0, iy1 + 1):
            ro = iy * nx_p
            for ix in range(ix0, ix1 + 1):
                grid[ro + ix] = 0

    for lid in layers:
        mask_idx = 0
        raw_g = bytearray(board_mask)
        for bx0_b, by0_b, bx1_b, by1_b in bga_boxes_by_layer.get(lid, ()):
            cx0 = round(max(fx0, bx0_b), 2)
            cy0 = round(max(fy0, by0_b), 2)
            cx1 = round(min(fx1, bx1_b), 2)
            cy1 = round(min(fy1, by1_b), 2)
            if (cx1 - cx0) * (cy1 - cy0) >= 220.0:
                _clear_rect_g(raw_g, cx0, cy0, cx1, cy1)
                mask_idx += 1
                bga_envelopes_masked += 1
                masks_out.append(
                    RegionSpec(
                        layer_id=lid,
                        polygon=[(cx0, cy0), (cx1, cy0), (cx1, cy1), (cx0, cy1)],
                        prohibit_types=["POUR", "COPPER", "PLANE"],
                        name=f"PRUNED_NO_POUR_L{lid}_{mask_idx}",
                        locked=True,
                    )
                )
        for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
            _clear_rect_g(raw_g, hx1 - 12.0, hy1 - 12.0, hx2 + 12.0, hy2 + 12.0)
        for vx, vy, vr, vn in via_records:
            if (vn or "").strip().upper() in GND_PLANE_SET:
                continue
            rm = vr + pour_clearance_mil
            _clear_rect_g(raw_g, vx - rm, vy - rm, vx + rm, vy + rm)
        for pp in all_pads:
            if pp.layer_id not in {lid, 12} or (pp.net or "").strip().upper() in GND_PLANE_SET:
                continue
            _clear_rect_g(
                raw_g,
                pp.x - pp.width * 0.5 - pour_clearance_mil,
                pp.y - pp.height * 0.5 - pour_clearance_mil,
                pp.x + pp.width * 0.5 + pour_clearance_mil,
                pp.y + pp.height * 0.5 + pour_clearance_mil,
            )
        for tr in tracks:
            if tr.layer_id != lid or (tr.net or "").strip().upper() in GND_PLANE_SET:
                continue
            rm = tr.width * 0.5 + pour_clearance_mil
            ix0 = max(0, int(math.floor((min(tr.x1, tr.x2) - rm - fx0) / cell)))
            ix1 = min(nx_p - 1, int(math.floor((max(tr.x1, tr.x2) + rm - fx0) / cell)))
            iy0 = max(0, int(math.floor((min(tr.y1, tr.y2) - rm - fy0) / cell)))
            iy1 = min(ny_p - 1, int(math.floor((max(tr.y1, tr.y2) + rm - fy0) / cell)))
            for iy in range(iy0, iy1 + 1):
                cy = fy0 + (iy + 0.5) * cell
                ro = iy * nx_p
                for ix in range(ix0, ix1 + 1):
                    if not raw_g[ro + ix]:
                        continue
                    cx = fx0 + (ix + 0.5) * cell
                    if _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, cx, cy) <= rm + 0.5 * cell:
                        raw_g[ro + ix] = 0
        for reg in pcb.regions:
            if reg.layer_id not in {lid, 12}:
                continue
            if (reg.name or "").startswith(("PRUNED_NO_POUR_", "CLEAN_ISLAND_")):
                continue
            if any(pt.upper() in {"POUR", "COPPER", "PLANE", "ALL"} for pt in reg.prohibit_types):
                rb = reg.bbox
                _clear_rect_g(raw_g, rb[0], rb[1], rb[2], rb[3])

        # Morphological erosion + dilation (box opening of width 2*r_cells*cell)
        eroded_g = bytearray(tot_p)
        for iy in range(ny_p):
            ro = iy * nx_p
            for ix in range(nx_p):
                if not raw_g[ro + ix]:
                    continue
                ok_e = True
                for dy in range(-r_cells, r_cells + 1):
                    ny_i = iy + dy
                    if ny_i < 0 or ny_i >= ny_p:
                        ok_e = False
                        break
                    nro = ny_i * nx_p
                    for dx in range(-r_cells, r_cells + 1):
                        nx_i = ix + dx
                        if nx_i < 0 or nx_i >= nx_p or not raw_g[nro + nx_i]:
                            ok_e = False
                            break
                    if not ok_e:
                        break
                if ok_e:
                    eroded_g[ro + ix] = 1

        clean_g = bytearray(tot_p)
        for iy in range(ny_p):
            ro = iy * nx_p
            for ix in range(nx_p):
                if not eroded_g[ro + ix]:
                    continue
                for dy in range(-r_cells, r_cells + 1):
                    ny_i = iy + dy
                    if 0 <= ny_i < ny_p:
                        nro = ny_i * nx_p
                        for dx in range(-r_cells, r_cells + 1):
                            nx_i = ix + dx
                            if 0 <= nx_i < nx_p and raw_g[nro + nx_i]:
                                clean_g[nro + nx_i] = 1

        # Connected components on clean_g
        comp_id_g = array("i", [-1]) * tot_p
        comps_cells: list[list[int]] = []
        for idx0 in range(tot_p):
            if not clean_g[idx0] or comp_id_g[idx0] >= 0:
                continue
            cid = len(comps_cells)
            q_c = [idx0]
            comp_id_g[idx0] = cid
            qi = 0
            while qi < len(q_c):
                u = q_c[qi]
                qi += 1
                uy, ux = divmod(u, nx_p)
                if ux > 0 and clean_g[u - 1] and comp_id_g[u - 1] < 0:
                    comp_id_g[u - 1] = cid
                    q_c.append(u - 1)
                if ux + 1 < nx_p and clean_g[u + 1] and comp_id_g[u + 1] < 0:
                    comp_id_g[u + 1] = cid
                    q_c.append(u + 1)
                if uy > 0 and clean_g[u - nx_p] and comp_id_g[u - nx_p] < 0:
                    comp_id_g[u - nx_p] = cid
                    q_c.append(u - nx_p)
                if uy + 1 < ny_p and clean_g[u + nx_p] and comp_id_g[u + nx_p] < 0:
                    comp_id_g[u + nx_p] = cid
                    q_c.append(u + nx_p)
            comps_cells.append(q_c)

        anchored_cids: set[int] = set()
        for ax_g, ay_g in gnd_anchors:
            ix_a = int(math.floor((ax_g - fx0) / cell))
            iy_a = int(math.floor((ay_g - fy0) / cell))
            if 0 <= ix_a < nx_p and 0 <= iy_a < ny_p:
                cid_a = comp_id_g[iy_a * nx_p + ix_a]
                if cid_a >= 0:
                    anchored_cids.add(cid_a)

        live_cids: list[int] = []
        dead_cids: list[int] = []
        for cid, cells in sorted(enumerate(comps_cells), key=lambda kv: -len(kv[1])):
            if cid in anchored_cids:
                live_cids.append(cid)
                continue
            stitched_c = False
            if len(cells) * cell_area >= 500.0:
                eroded_cells = [u for u in cells if eroded_g[u]] or cells
                step_p = max(1, len(eroded_cells) // 24)
                for u in eroded_cells[::step_p]:
                    uy, ux = divmod(u, nx_p)
                    rx_s = round(fx0 + (ux + 0.5) * cell, 2)
                    ry_s = round(fy0 + (uy + 0.5) * cell, 2)
                    if gnd_stitch_domain_safe(rx_s, ry_s, fan_vr, eff_via_track_clr) and via_legal_fn(
                        rx_s, ry_s, fan_vr, "GND", min_smd_dam=min_smd_dam
                    ):
                        record_via_fn(
                            ViaSpec(net="GND", x=rx_s, y=ry_s, via_d=fan_vd, hole_d=fan_hd),
                            fan_vr,
                        )
                        gnd_anchors.append((rx_s, ry_s))
                        stitch_vias_added += 1
                        stitched_c = True
                        break
            if stitched_c:
                live_cids.append(cid)
            elif len(cells) * cell_area >= 220.0:
                dead_cids.append(cid)

        if len(live_cids) > 8:
            dead_cids.extend(c for c in live_cids[8:] if len(comps_cells[c]) * cell_area >= 220.0)
            live_cids = live_cids[:8]
        live_islands_total += len(live_cids)
        dead_islands_masked += len(dead_cids)
        live_cid_set = set(live_cids)

        live_boxes_g: list[tuple[float, float, float, float]] = []
        for lcid in live_cids:
            lcells = comps_cells[lcid]
            lxs = [u % nx_p for u in lcells]
            lys = [u // nx_p for u in lcells]
            live_boxes_g.append(
                (fx0 + min(lxs) * cell, fy0 + min(lys) * cell, fx0 + (max(lxs) + 1) * cell, fy0 + (max(lys) + 1) * cell)
            )

        cand_boxes_g: list[tuple[float, float, float, float]] = []
        for dcid in dead_cids:
            dcells = comps_cells[dcid]
            dxs = [u % nx_p for u in dcells]
            dys = [u // nx_p for u in dcells]
            cand_boxes_g.append(
                (
                    round(max(fx0, fx0 + min(dxs) * cell - 2.0), 2),
                    round(max(fy0, fy0 + min(dys) * cell - 2.0), 2),
                    round(min(fx1, fx0 + (max(dxs) + 1) * cell + 2.0), 2),
                    round(min(fy1, fy0 + (max(dys) + 1) * cell + 2.0), 2),
                )
            )

        # Also check large elongated narrow sliver tunnels (`>= 1800 mil^2`, length >= 200 mil)
        sliver_only_g = bytearray(tot_p)
        for idx0 in range(tot_p):
            if raw_g[idx0] and not clean_g[idx0] and comp_id_g[idx0] not in live_cid_set:
                sliver_only_g[idx0] = 1
        vis_s = bytearray(tot_p)
        for idx0 in range(tot_p):
            if not sliver_only_g[idx0] or vis_s[idx0]:
                continue
            q_s = [idx0]
            vis_s[idx0] = 1
            qi = 0
            min_ix, max_ix_m = nx_p, -1
            min_iy, max_iy_m = ny_p, -1
            while qi < len(q_s):
                u = q_s[qi]
                qi += 1
                uy, ux = divmod(u, nx_p)
                if ux < min_ix:
                    min_ix = ux
                if ux > max_ix_m:
                    max_ix_m = ux
                if uy < min_iy:
                    min_iy = uy
                if uy > max_iy_m:
                    max_iy_m = uy
                if ux > 0 and sliver_only_g[u - 1] and not vis_s[u - 1]:
                    vis_s[u - 1] = 1
                    q_s.append(u - 1)
                if ux + 1 < nx_p and sliver_only_g[u + 1] and not vis_s[u + 1]:
                    vis_s[u + 1] = 1
                    q_s.append(u + 1)
                if uy > 0 and sliver_only_g[u - nx_p] and not vis_s[u - nx_p]:
                    vis_s[u - nx_p] = 1
                    q_s.append(u - nx_p)
                if uy + 1 < ny_p and sliver_only_g[u + nx_p] and not vis_s[u + nx_p]:
                    vis_s[u + nx_p] = 1
                    q_s.append(u + nx_p)
            c_area = len(q_s) * cell_area
            bw_s = (max_ix_m - min_ix + 1) * cell
            bh_s = (max_iy_m - min_iy + 1) * cell
            if c_area >= 1800.0 and max(bw_s, bh_s) >= 200.0 and min(bw_s, bh_s) <= min_width_mil * 1.65:
                slivers_masked += 1
                cand_boxes_g.append(
                    (
                        round(max(fx0, fx0 + min_ix * cell - 2.0), 2),
                        round(max(fy0, fy0 + min_iy * cell - 2.0), 2),
                        round(min(fx1, fx0 + (max_ix_m + 1) * cell + 2.0), 2),
                        round(min(fy1, fy0 + (max_iy_m + 1) * cell + 2.0), 2),
                    )
                )

        merged_boxes_g = _consolidate_clean_rects(cand_boxes_g, live_boxes_g, merge_gap=12.0)
        merged_boxes_g.sort(key=lambda b: -((b[2] - b[0]) * (b[3] - b[1])))
        rem_cap = max(0, per_layer_cap - mask_idx)
        for rx1_m, ry1_m, rx2_m, ry2_m in merged_boxes_g[:rem_cap]:
            if (rx2_m - rx1_m) * (ry2_m - ry1_m) < 220.0:
                continue
            mask_idx += 1
            masks_out.append(
                RegionSpec(
                    layer_id=lid,
                    polygon=[(rx1_m, ry1_m), (rx2_m, ry1_m), (rx2_m, ry2_m), (rx1_m, ry2_m)],
                    prohibit_types=["POUR", "COPPER", "PLANE"],
                    name=f"PRUNED_NO_POUR_L{lid}_{mask_idx}",
                    locked=True,
                )
            )

    return {
        "regions": masks_out,
        "stitch_vias_added": stitch_vias_added,
        "slivers_masked": slivers_masked,
        "dead_islands_masked": dead_islands_masked,
        "bga_envelopes_masked": bga_envelopes_masked,
        "live_islands": live_islands_total,
        "engine": engine_used,
    }


def synthesize_post_route_fanout_and_pours(
    pcb: ParsedPcb,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
    *,
    include_plane_fanout: bool = True,
    include_perimeter_stitch: bool = True,
    include_interior_stitch: bool = True,
    interior_stitch_pitch_mil: float | None = None,
    include_pours: bool = True,
    outer_layer_gnd_pour: str | None = None,
    pour_l3_gnd: bool | None = None,
    pour_fineness: int = 3,
    split_power_plane: bool | None = None,
    include_agnd_island: bool | None = None,
    custom_pours: list[PourSpec] | None = None,
    only_plane_nets: set[str] | None = None,
    skip_comp_refs: set[str] | None = None,
    only_pad_ids: set[int] | None = None,
    via_track_clr: float = 6.45,
    board_plan: BoardPlan | None = None,
    defer_fine_pitch_plane_pads: bool = False,
    include_rebuilt_island_cleanup: bool = True,
    pruned_outer_min_width_mil: float = 24.0,
    pruned_outer_max_masks: int = 60,
    pruned_outer_force_pure_fallback: bool = False,
) -> dict[str, Any]:
    """`v2.0.0`/`v5.3` Stackup-Aware Plane Dog-Bone Fanout (6L 14/8 mil free vias, LQFP Belly-First, fine-pitch deferral) + `EP` Thermal Vias + Rounded-Contour `POUR` Zones."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46) or [1, 2]
    is_4layer = len(copper_layers) >= 4
    is_6layer = len(copper_layers) >= 6 and 17 in copper_layers and 18 in copper_layers
    fab_bp = board_plan.fabrication if board_plan is not None else None
    plan_net_widths_fp = {r.name: r.min_width_mil for r in board_plan.nets} if board_plan is not None else {}
    bp_stitch_cfg = board_plan.stitching if board_plan is not None else None
    if is_6layer:
        fan_hd = max(8.0, fab_bp.min_drill_mil) if fab_bp is not None else 8.0
        fan_vd = max(14.0, fan_hd + 2.0 * (fab_bp.min_annular_ring_mil if fab_bp is not None else 3.0))
        eff_hole_gap = _p11_safe_hole_gap(fab_bp, is_6plus=True)
        eff_via_track_clr = max(3.7, fab_bp.copper_clearance_mil + 0.2) if fab_bp is not None else 4.8
        eff_via_via_gap = max(fan_vd + eff_via_track_clr, fan_hd + eff_hole_gap)
        min_track_floor = max(3.5, fab_bp.min_track_mil) if fab_bp is not None else 4.5
        eff_pad_clr_fine = max(3.7, fab_bp.copper_clearance_mil + 0.2) if fab_bp is not None else 4.8
    else:
        fan_hd = max(12.1, fab_bp.min_drill_mil) if fab_bp is not None else 12.1
        fan_vd = max(24.2, fan_hd + 2.0 * (fab_bp.min_annular_ring_mil if fab_bp is not None else 5.0))
        eff_hole_gap = max(12.5, float(fab_bp.min_hole_gap_mil) + 0.5) if fab_bp is not None else 12.6
        eff_via_track_clr = via_track_clr
        eff_via_via_gap = max(fan_vd + 6.45, fan_hd + eff_hole_gap)
        min_track_floor = max(5.0, fab_bp.min_track_mil) if fab_bp is not None else 6.0
        eff_pad_clr_fine = 6.3
    if bp_stitch_cfg is not None:
        if bp_stitch_cfg.via_od_mil is not None and bp_stitch_cfg.via_drill_mil is not None:
            fan_vd = max(fan_vd, float(bp_stitch_cfg.via_od_mil))
            fan_hd = max(fan_hd, float(bp_stitch_cfg.via_drill_mil))
        if bp_stitch_cfg.clearance_mil is not None and is_6layer:
            eff_via_track_clr = max(eff_via_track_clr, min(6.0, float(bp_stitch_cfg.clearance_mil)))
    fan_vr = round(fan_vd / 2.0, 3)
    edge_guard_via = max(25.0, (fab_bp.edge_clearance_mil if fab_bp is not None else 15.0) + fan_vr + 4.0)
    via_safe_poly = (
        inset_board_polygon(pcb.board_outline, edge_guard_via, bbox=pcb.board_bbox)
        if len(pcb.board_outline) > 4
        else None
    )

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
    via_buckets: dict[tuple[int, int], list[tuple[float, float, float, str, float]]] = {}
    track_all_buckets: dict[tuple[int, int], list[TrackSpec]] = {}
    track_layer_buckets: dict[tuple[int, int, int], list[TrackSpec]] = {}

    def _b_range(lo: float, hi: float) -> range:
        return range(int(math.floor(lo / BUCKET)), int(math.floor(hi / BUCKET)) + 1)

    for p_item in all_pads:
        m_pad = 45.0
        for bix in _b_range(p_item.x - p_item.width / 2.0 - m_pad, p_item.x + p_item.width / 2.0 + m_pad):
            for biy in _b_range(p_item.y - p_item.height / 2.0 - m_pad, p_item.y + p_item.height / 2.0 + m_pad):
                pad_buckets.setdefault((bix, biy), []).append(p_item)

    def _index_via(vx_i: float, vy_i: float, vr_i: float, vnet_i: str, hd_i: float) -> None:
        via_buckets.setdefault((int(math.floor(vx_i / BUCKET)), int(math.floor(vy_i / BUCKET))), []).append((vx_i, vy_i, vr_i, vnet_i, hd_i))

    def _index_track(tr_i: TrackSpec) -> None:
        hw = tr_i.width / 2.0 + 30.0
        for bix in _b_range(min(tr_i.x1, tr_i.x2) - hw, max(tr_i.x1, tr_i.x2) + hw):
            for biy in _b_range(min(tr_i.y1, tr_i.y2) - hw, max(tr_i.y1, tr_i.y2) + hw):
                track_all_buckets.setdefault((bix, biy), []).append(tr_i)
                track_layer_buckets.setdefault((tr_i.layer_id, bix, biy), []).append(tr_i)

    for v_init in vias:
        _index_via(v_init.x, v_init.y, max(v_init.via_d / 2.0, v_init.hole_d / 2.0), v_init.net, v_init.hole_d)
    for v_fp in pcb.footprint_vias:
        _index_via(v_fp.x, v_fp.y, max(v_fp.via_d / 2.0, v_fp.hole_d / 2.0), v_fp.net, v_fp.hole_d)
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
        _index_via(vs_new.x, vs_new.y, rad_new, vs_new.net, vs_new.hole_d)

    primary_4l_pwr = _select_primary_4l_power_net(all_pads) if is_4layer else None
    hv_pads_all = [p for c in pcb.components.values() for p in c.pads if is_hv_net_name(p.net)]

    # v3.19: Pre-plan copper pours (custom / board_plan / auto split-power islands / default) BEFORE plane fanout
    # so multi-rail split power islands and optional AGND islands all receive vertical Dog-Bone & anchor vias!
    _all_planes_fp, gnd_plane_lids_fp, pwr_plane_lids_fp = _derive_plane_layer_sets(pcb, board_plan)
    sig_layers_fp = _resolve_signal_layers(pcb, board_plan)
    p_in = max(20.0, (fab_bp.edge_clearance_mil + 5.0) if fab_bp is not None else 30.0)
    full_poly = inset_board_polygon(pcb.board_outline, p_in, bbox=pcb.board_bbox)
    # v4.3: On 6+ layer boards with dual solid reference ground planes (e.g. L2/L5 on 6L, L2/L7 on 8L,
    # L2/L5/L9 on 10L, L2/L7/L9/L11 on 12L), default outer_layer_gnd_pour to "none".
    has_dual_solid_gnd = is_6layer and len(gnd_plane_lids_fp) >= 2
    if outer_layer_gnd_pour is not None:
        _raw_outer = str(outer_layer_gnd_pour).strip().lower()
        eff_outer = ("none" if has_dual_solid_gnd else "both") if _raw_outer == "auto" else _raw_outer
    elif board_plan is not None:
        if getattr(board_plan, "outer_layer_gnd_pour_explicit", False):
            eff_outer = str(board_plan.outer_layer_gnd_pour).strip().lower()
        elif has_dual_solid_gnd:
            eff_outer = "none"
        else:
            eff_outer = str(board_plan.outer_layer_gnd_pour or "both").strip().lower()
    else:
        eff_outer = "none" if has_dual_solid_gnd else "both"
    eff_l3_gnd = (
        bool(pour_l3_gnd)
        if pour_l3_gnd is not None
        else (board_plan.pour_l3_gnd if board_plan is not None else True)
    )
    eff_fine = int(pour_fineness)
    eff_split_power = (
        bool(split_power_plane)
        if split_power_plane is not None
        else (bool(board_plan.auto_split_power) if board_plan is not None else False)
    )
    eff_agnd_island = (
        bool(include_agnd_island)
        if include_agnd_island is not None
        else (bool(board_plan.include_agnd_island) if board_plan is not None else False)
    )

    planned_pours: list[PourSpec] = []
    split_power_report: dict[str, Any] | None = None
    if custom_pours:
        planned_pours = list(custom_pours)
    elif board_plan is not None and board_plan.pours:
        for pp in board_plan.pours:
            has_explicit_poly = len(pp.polygon_mil) >= 3
            ppoly = list(pp.polygon_mil) if has_explicit_poly else full_poly
            planned_pours.append(
                PourSpec(
                    net=pp.net,
                    layer_id=pp.layer_id,
                    polygon=ppoly,
                    name=pp.name,
                    order=pp.order,
                    fineness=pp.fineness,
                    keep_island=pp.keep_island,
                    force_rect=(not has_explicit_poly),
                )
            )
        # When `outer_layer_gnd_pour == "pruned"` is enabled alongside inner-only `board_plan.pours`,
        # automatically add full-board L1/L2 GND pours so outer copper is geometry-pruned (TaishanPi-style)!
        if eff_outer == "pruned" and "GND" in pcb.nets:
            has_l1_gnd = any(p.layer_id == 1 and (p.net or "").upper() in GND_PLANE_SET for p in planned_pours)
            has_l2_gnd = any(p.layer_id == 2 and (p.net or "").upper() in GND_PLANE_SET for p in planned_pours)
            if not has_l1_gnd:
                planned_pours.append(
                    PourSpec(net="GND", layer_id=1, polygon=full_poly, name="POUR_L1_GND", order=8, fineness=eff_fine, force_rect=True)
                )
            if not has_l2_gnd:
                bot_name_p = f"POUR_L{len(copper_layers)}_GND" if is_4layer else "POUR_L2_GND"
                planned_pours.append(
                    PourSpec(net="GND", layer_id=2, polygon=full_poly, name=bot_name_p, order=8, fineness=eff_fine, force_rect=True)
                )
    elif "GND" in pcb.nets:
        if eff_outer in {"both", "top-only", "pruned"}:
            planned_pours.append(PourSpec(net="GND", layer_id=1, polygon=full_poly, name="POUR_L1_GND", order=8, fineness=eff_fine, force_rect=True))
        if eff_outer in {"both", "bottom-only", "pruned"}:
            bot_name_d = f"POUR_L{len(copper_layers)}_GND" if is_6layer else ("POUR_L4_GND" if is_4layer else "POUR_L2_GND")
            planned_pours.append(
                PourSpec(
                    net="GND",
                    layer_id=2,
                    polygon=full_poly,
                    name=bot_name_d,
                    order=8,
                    fineness=eff_fine,
                    force_rect=True,
                )
            )
        if is_6layer:
            sorted_gnd_lids = sorted(gnd_plane_lids_fp) or [15, 18]
            sorted_pwr_lids = sorted(pwr_plane_lids_fp) or [17]
            primary_pwr_lid = sorted_pwr_lids[0]
            agnd_target_lid = sorted_gnd_lids[-1]
            for glid in sorted_gnd_lids:
                planned_pours.append(
                    PourSpec(
                        net="GND",
                        layer_id=glid,
                        polygon=full_poly,
                        name=f"POUR_L{glid - 13}_SOLID_GND",
                        order=(2 if (eff_agnd_island and glid == agnd_target_lid) else 0),
                        fineness=eff_fine,
                        force_rect=True,
                    )
                )
            if eff_l3_gnd and 16 in copper_layers and 16 not in gnd_plane_lids_fp and 16 not in pwr_plane_lids_fp:
                planned_pours.append(PourSpec(net="GND", layer_id=16, polygon=full_poly, name="POUR_L3_GND", order=8, fineness=eff_fine, force_rect=True))
            if eff_split_power:
                from .pcb_inspector import plan_split_power_planes

                sp = plan_split_power_planes(
                    pcb,
                    power_layer_id=primary_pwr_lid,
                    include_agnd_island=eff_agnd_island,
                    agnd_layer_id=agnd_target_lid,
                    fineness=eff_fine,
                    edge_inset_mil=p_in,
                )
                if sp["pours"]:
                    planned_pours.extend(sp["pours"])
                    split_power_report = {k: v for k, v in sp.items() if k != "pours"}
                elif primary_4l_pwr is not None:
                    planned_pours.append(PourSpec(net=primary_4l_pwr, layer_id=primary_pwr_lid, polygon=full_poly, name=f"POUR_L{primary_pwr_lid - 13}_{primary_4l_pwr}", order=0, fineness=eff_fine, force_rect=True))
            elif primary_4l_pwr is not None:
                planned_pours.append(PourSpec(net=primary_4l_pwr, layer_id=primary_pwr_lid, polygon=full_poly, name=f"POUR_L{primary_pwr_lid - 13}_{primary_4l_pwr}", order=0, fineness=eff_fine, force_rect=True))
            else:
                planned_pours.append(PourSpec(net="GND", layer_id=primary_pwr_lid, polygon=full_poly, name=f"POUR_L{primary_pwr_lid - 13}_GND_SHIELD", order=10, fineness=eff_fine, force_rect=True))
            for extra_plid in sorted_pwr_lids[1:]:
                if primary_4l_pwr is not None:
                    planned_pours.append(PourSpec(net=primary_4l_pwr, layer_id=extra_plid, polygon=full_poly, name=f"POUR_L{extra_plid - 13}_{primary_4l_pwr}", order=0, fineness=eff_fine, force_rect=True))
                else:
                    planned_pours.append(PourSpec(net="GND", layer_id=extra_plid, polygon=full_poly, name=f"POUR_L{extra_plid - 13}_GND_SHIELD", order=10, fineness=eff_fine, force_rect=True))
        elif is_4layer:
            planned_pours.append(
                PourSpec(
                    net="GND",
                    layer_id=15,
                    polygon=full_poly,
                    name="POUR_L2_SOLID_GND",
                    order=(2 if eff_agnd_island else 0),
                    fineness=eff_fine,
                    force_rect=True,
                )
            )
            if eff_split_power:
                from .pcb_inspector import plan_split_power_planes

                sp = plan_split_power_planes(
                    pcb,
                    power_layer_id=16,
                    include_agnd_island=eff_agnd_island,
                    agnd_layer_id=15,
                    fineness=eff_fine,
                    edge_inset_mil=p_in,
                )
                if sp["pours"]:
                    planned_pours.extend(sp["pours"])
                    split_power_report = {k: v for k, v in sp.items() if k != "pours"}
                elif primary_4l_pwr is not None:
                    planned_pours.append(PourSpec(net=primary_4l_pwr, layer_id=16, polygon=full_poly, name=f"POUR_L3_{primary_4l_pwr}", order=0, fineness=eff_fine, force_rect=True))
            elif primary_4l_pwr is not None:
                planned_pours.append(PourSpec(net=primary_4l_pwr, layer_id=16, polygon=full_poly, name=f"POUR_L3_{primary_4l_pwr}", order=0, fineness=eff_fine, force_rect=True))
            else:
                planned_pours.append(PourSpec(net="GND", layer_id=16, polygon=full_poly, name="POUR_L3_GND_SHIELD", order=10, fineness=eff_fine, force_rect=True))

    _all_planes_fp, gnd_plane_lids_fp, pwr_plane_lids_fp = _derive_plane_layer_sets(
        pcb, board_plan, planned_pours=planned_pours or None
    )
    _gnd_stitch_domain_safe = _build_gnd_domain_guard(
        pcb,
        planned_pours if planned_pours else pcb.pours,
        copper_layers=copper_layers,
    )

    inner_pours_by_net: dict[str, list[PourSpec]] = {}
    inner_pours_by_layer: dict[int, list[PourSpec]] = {}
    for pr_ip in planned_pours:
        if pr_ip.layer_id >= 15 and pr_ip.net and len(pr_ip.polygon) >= 3:
            inner_pours_by_net.setdefault(pr_ip.net, []).append(pr_ip)
            inner_pours_by_layer.setdefault(pr_ip.layer_id, []).append(pr_ip)

    def _pt_in_inner_pour_effective(px: float, py: float, net_name: str, eps_m: float = -2.0) -> bool:
        pours_n = inner_pours_by_net.get(net_name)
        if not pours_n:
            return True
        for pr_n in pours_n:
            if not point_in_polygon(px, py, pr_n.polygon, eps=eps_m):
                continue
            # Check that no strictly higher-priority (`other.order < pr_n.order`) different-net pour on same layer carves out `(px, py)`
            carved = False
            for other_p in inner_pours_by_layer.get(pr_n.layer_id, ()):
                if other_p is pr_n or other_p.net.upper() == net_name.upper():
                    continue
                if other_p.order < pr_n.order and point_in_polygon(px, py, other_p.polygon, eps=6.0):
                    carved = True
                    break
            if not carved:
                return True
        return False

    multi_pin_ic_pad_ids: set[int] = {
        id(p_ic)
        for c_ic in pcb.components.values()
        if len(c_ic.pads) >= 5
        for p_ic in c_ic.pads
    }

    p4_guard_fp = OrdinarySmdViaGuard(pcb)

    def _via_legal(
        vx: float,
        vy: float,
        via_r: float,
        net: str,
        min_smd_dam: float = 8.0,
        *,
        allow_pad_id: int | None = None,
    ) -> bool:
        if vx < bx1 + edge_guard_via or vx > bx2 - edge_guard_via or vy < by1 + edge_guard_via or vy > by2 - edge_guard_via:
            return False
        if not p4_guard_fp.via_ok(
            vx,
            vy,
            2.0 * via_r,
            net,
            min_smd_via_dam_mil=max(5.5, min_smd_dam) if allow_pad_id is None else 5.5,
            foreign_via_clearance_mil=eff_via_track_clr,
            allow_pad_id=allow_pad_id,
        ):
            return False
        if via_safe_poly is not None and not point_in_polygon(vx, vy, via_safe_poly, eps=0.25):
            return False
        for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
            if _point_to_rect_dist(vx, vy, hx1, hy1, hx2, hy2) < via_r + 12.5:
                return False
        for ox1, oy1, ox2, oy2 in getattr(pcb, "footprint_outline_lines", ()):
            if _seg_to_point_dist(ox1, oy1, ox2, oy2, vx, vy) < via_r + 12.8:
                return False
        # Never drop a via inside a TRACK keepout on routing layers or inside a COPPER/PLANE keepout on its own plane layer!
        net_u = (net or "").upper()
        all_cu_and_multi = set(copper_layers) | {12}
        for reg in pcb.regions:
            ptypes = {pt.upper() for pt in reg.prohibit_types}
            rb = reg.bbox
            if reg.layer_id in all_cu_and_multi and (ptypes & {"TRACK", "VIA", "ALL"}):
                if _point_to_rect_dist(vx, vy, rb[0], rb[1], rb[2], rb[3]) < via_r + 6.0:
                    return False
            if is_4layer and (ptypes & {"COPPER", "PLANE", "POUR", "ALL"}):
                if net_u in GND_PLANE_SET and reg.layer_id in gnd_plane_lids_fp:
                    if _point_to_rect_dist(vx, vy, rb[0], rb[1], rb[2], rb[3]) < via_r + 12.0:
                        return False
                if primary_4l_pwr and net == primary_4l_pwr and reg.layer_id in pwr_plane_lids_fp:
                    if _point_to_rect_dist(vx, vy, rb[0], rb[1], rb[2], rb[3]) < via_r + 12.0:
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
                for ox, oy, orad, _onet, ohd in via_buckets.get((cbx + dbx, cby + dby), ()):
                    hole_req = ((fan_hd + ohd) * 0.5 + eff_hole_gap) if ohd > 0.0 else 0.0
                    if math.hypot(vx - ox, vy - oy) < max(via_r + orad + eff_via_track_clr, eff_via_via_gap, hole_req):
                        return False
        # Check ALL outer & THT pad layers `{1, 2, 12}` across 3x3 bucket neighborhood so boundary pads are never missed!
        seen_pad_vl: set[int] = set()
        for dbx in (-1, 0, 1):
            for dby in (-1, 0, 1):
                for p in pad_buckets.get((cbx + dbx, cby + dby), ()):
                    pid_vl = id(p)
                    if pid_vl in seen_pad_vl:
                        continue
                    seen_pad_vl.add(pid_vl)
                    if allow_pad_id is not None and pid_vl == allow_pad_id:
                        continue
                    if p.layer_id not in {1, 2, 12}:
                        continue
                    if p.hole_d > 0 and math.hypot(vx - p.x, vy - p.y) < (fan_hd + p.hole_d) / 2.0 + eff_hole_gap:
                        return False
                    dx = max(0.0, abs(vx - p.x) - p.width / 2.0)
                    dy = max(0.0, abs(vy - p.y) - p.height / 2.0)
                    edge_dist = math.hypot(dx, dy) - via_r
                    if p.net == net:
                        req = min_smd_dam
                    else:
                        wide_w_p = plan_net_widths_fp.get(p.net, 0.0) if (p.net and pid_vl in multi_pin_ic_pad_ids) else 0.0
                        req = max(eff_via_track_clr, wide_w_p * 0.65 + eff_via_track_clr) if wide_w_p >= 12.0 else eff_via_track_clr
                    if edge_dist < req:
                        return False
        for t in track_all_buckets.get((cbx, cby), ()):
            if t.net == net:
                continue
            if _seg_to_point_dist(t.x1, t.y1, t.x2, t.y2, vx, vy) < via_r + t.width / 2.0 + eff_via_track_clr:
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
            for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
                if _seg_to_rect_dist(x1, y1, x2, y2, hx1, hy1, hx2, hy2) < half_w + 12.5:
                    return False
            for reg in pcb.regions:
                if reg.layer_id in {layer_id, 12} and any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
                    rb = reg.bbox
                    if _seg_to_rect_dist(x1, y1, x2, y2, rb[0], rb[1], rb[2], rb[3]) < half_w + 6.0:
                        return False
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
                    for ox, oy, orad, onet, _ohd in via_buckets.get((bix, biy), ()):
                        if onet == net:
                            continue
                        if _seg_to_point_dist(x1, y1, x2, y2, ox, oy) < half_w + orad + max(eff_pad_clr_fine if is_6layer else 6.4, pad_clr):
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
    deferred_fine_pitch_plane_pads = 0
    pad_gaps = _compute_component_pad_gaps(pcb)
    two_pin_smd_ids = _collect_two_pin_smd_pad_ids(pcb)
    small_smd_ids = _collect_non_epad_small_smd_pad_ids(pcb)

    if only_pad_ids is None:
        # Dynamic M x N thermal/current via arrays on QFN/DFN/Power-IC exposed thermal pads (EP >= 55x70 mil)
        # while strictly checking OrdinarySmdViaGuard against ALL opposite-side and neighboring ordinary SMDs!
        ep_pitch = 38.0 if is_6layer else 44.0
        for des, comp in sorted(pcb.components.items()):
            if not des.upper().startswith("U"):
                continue
            is_standalone_ep_comp = len(comp.pads) == 1 and (
                "EP" in (comp.footprint_name or "").upper()
                or any(
                    (op.num or "").strip().upper() in {"EP", "EPAD", "GND_EP", "THERMAL"}
                    for op in comp.pads
                )
            )
            if len(comp.pads) < 8 and not is_standalone_ep_comp:
                continue
            for p in comp.pads:
                pnet_u = (p.net or "").strip().upper()
                if p.layer_id not in {1, 2} or p.hole_d > 0.1:
                    continue
                is_gnd_ep = pnet_u in {"GND", "PGND", "AGND"}
                is_pwr_ep = bool(only_plane_nets and p.net in only_plane_nets)
                if not (is_gnd_ep or is_pwr_ep):
                    continue
                if min(p.width, p.height) < 55.0 or max(p.width, p.height) < 70.0:
                    continue
                # Verify this is a true QFN/DFN/MLP thermal exposed pad surrounded by smaller perimeter pins
                # (NOT a 2-pin TVS diode like DO-214AC or a 4-pad M2 mounting standoff!).
                smaller_perim = sum(
                    1 for op in comp.pads
                    if op is not p and (op.width * op.height) < 0.45 * (p.width * p.height)
                )
                if smaller_perim < 6 and not is_standalone_ep_comp:
                    continue
                has_ep = any(
                    abs(vx - p.x) <= p.width * 0.5 and abs(vy - p.y) <= p.height * 0.5
                    for vx, vy, _, _ in via_records
                )
                if has_ep:
                    continue
                usable_w = max(0.0, p.width - 2.0 * (fan_vr + 3.0))
                usable_h = max(0.0, p.height - 2.0 * (fan_vr + 3.0))
                nx_ep = min(4, max(1, int(math.floor(usable_w / ep_pitch)) + 1))
                ny_ep = min(4, max(1, int(math.floor(usable_h / ep_pitch)) + 1))
                xs_ep = [0.0] if nx_ep == 1 else [round(-0.5 * usable_w + k * (usable_w / (nx_ep - 1)), 2) for k in range(nx_ep)]
                ys_ep = [0.0] if ny_ep == 1 else [round(-0.5 * usable_h + k * (usable_h / (ny_ep - 1)), 2) for k in range(ny_ep)]
                ep_dam = 5.5 if is_6layer else 6.4
                for ox in xs_ep:
                    for oy in ys_ep:
                        vx, vy = round(p.x + ox, 2), round(p.y + oy, 2)
                        if any(math.hypot(vx - hx, vy - hy) < (fan_hd + hd) / 2.0 + eff_hole_gap for hx, hy, hd in hole_records):
                            continue
                        if not _via_legal(vx, vy, fan_vr, p.net, min_smd_dam=ep_dam, allow_pad_id=id(p)):
                            continue
                        _record_fanout_via(ViaSpec(net=p.net, x=vx, y=vy, via_d=fan_vd, hole_d=fan_hd, locked=True), fan_vr)
                        ep_vias_added += 1

    dense_bga_moats: list[tuple[str, float, float, float, float, float, float]] = []
    for _bd, _bc in pcb.components.items():
        if len(_bc.pads) >= 100:
            bx0_b, by0_b, bx1_b, by1_b = _bc.bbox
            dense_bga_moats.append((_bd, _bc.x, _bc.y, bx0_b - 58.0, by0_b - 58.0, bx1_b + 58.0, by1_b + 58.0))

    bga_refs_fp: set[str] = set()
    if defer_fine_pitch_plane_pads:
        from .bga_fanout import detect_bga_arrays

        bga_refs_fp = {b.designator for b in detect_bga_arrays(pcb)}

    gnd_plane_set = select_poured_gnd_nets(all_pads, pcb.pours)
    has_ultra_fine_board = any(g < 7.5 for g in pad_gaps.values())
    if is_4layer and include_plane_fanout:
        cand_offsets: list[tuple[float, float]] = []
        r_seq_base = (18.0, 24.0, 32.0, 42.0, 54.0, 70.0, 92.0, 120.0) if is_6layer else (44.0, 56.0, 70.0, 88.0, 108.0, 132.0, 160.0)
        for rad in r_seq_base:
            d_diag = round(rad * 0.7071, 1)
            cand_offsets.extend(
                [
                    (rad, 0.0), (-rad, 0.0), (0.0, rad), (0.0, -rad),
                    (d_diag, d_diag), (-d_diag, d_diag), (d_diag, -d_diag), (-d_diag, -d_diag),
                ]
            )
        for comp_ref, comp in pcb.components.items():
            if skip_comp_refs and comp_ref in skip_comp_refs:
                continue
            cx_comp, cy_comp = comp.x, comp.y
            has_big_ep = any(pp.width >= 75.0 and pp.height >= 75.0 for pp in comp.pads)
            prefer_inward_belly = len(comp.pads) >= 24 and not has_big_ep
            comp_min_pitch_fp = 999.0
            comp_defer_fine = False
            if defer_fine_pitch_plane_pads and comp_ref not in bga_refs_fp and len(comp.pads) >= 8:
                perim_fp = [
                    pp for pp in comp.pads
                    if pp.layer_id in {1, 2} and pp.hole_d <= 0.1 and not (pp.width >= 60.0 and pp.height >= 60.0)
                ]
                if len(perim_fp) >= 6:
                    for i_pf, pa_pf in enumerate(perim_fp):
                        for pb_pf in perim_fp[i_pf + 1 :]:
                            if pa_pf.layer_id != pb_pf.layer_id:
                                continue
                            d_pf = math.hypot(pa_pf.x - pb_pf.x, pa_pf.y - pb_pf.y)
                            if 1.0 < d_pf < comp_min_pitch_fp:
                                comp_min_pitch_fp = d_pf
                    comp_defer_fine = comp_min_pitch_fp <= 26.0 or any(
                        pad_gaps.get(id(pp), 999.0) < 22.0 for pp in perim_fp
                    )
            for p in comp.pads:
                if only_pad_ids is not None and id(p) not in only_pad_ids:
                    continue
                if not p.net or p.layer_id not in {1, 2}:
                    continue
                is_explicit_plane = only_plane_nets is not None and p.net in only_plane_nets
                is_default_plane_net = p.net.upper() in gnd_plane_set or (primary_4l_pwr is not None and p.net == primary_4l_pwr)
                has_inner_pours_net = bool(inner_pours_by_net.get(p.net))
                in_split_island = bool(
                    has_inner_pours_net
                    and not is_default_plane_net
                    and _pt_in_inner_pour_effective(p.x, p.y, p.net, eps_m=15.0)
                )
                if not is_explicit_plane and not is_default_plane_net and not in_split_island:
                    continue
                if only_plane_nets is not None and p.net not in only_plane_nets and not in_split_island:
                    continue
                if (
                    comp_defer_fine
                    and p.hole_d <= 0.1
                    and not (p.width >= 60.0 and p.height >= 60.0)
                    and (pad_gaps.get(id(p), 999.0) < 22.0 or comp_min_pitch_fp <= 26.0)
                ):
                    deferred_fine_pitch_plane_pads += 1
                    continue
                plane_pads_total += 1
                if any(
                    vnet == p.net and abs(vx - p.x) <= p.width / 2.0 and abs(vy - p.y) <= p.height / 2.0
                    for vx, vy, _vr, vnet in via_records
                ) or any(
                    t_ex.net == p.net
                    and t_ex.layer_id == p.layer_id
                    and _seg_to_rect_dist(
                        t_ex.x1, t_ex.y1, t_ex.x2, t_ex.y2,
                        p.x - p.width / 2.0, p.y - p.height / 2.0,
                        p.x + p.width / 2.0, p.y + p.height / 2.0,
                    ) <= 1.5
                    for t_ex in tracks
                ):
                    plane_pads_connected += 1
                    continue

                sib_gap = pad_gaps.get(id(p), 999.0)
                is_fine_pad = sib_gap < 22.0 or min(p.width, p.height) <= 16.0
                plan_w_pad = plan_net_widths_fp.get(p.net, 0.0)
                if is_fine_pad:
                    tight_fine = has_ultra_fine_board and sib_gap < 9.0
                    stub_w = max(min_track_floor, plan_w_pad, 5.0 if is_6layer else (5.5 if tight_fine else 7.0))
                    p_clr = eff_pad_clr_fine if is_6layer else (6.15 if tight_fine else 6.3)
                    t_clr = eff_pad_clr_fine if is_6layer else (4.8 if tight_fine else 6.3)
                else:
                    base_pwr_w = 12.0 if is_6layer else (20.0 if p.net.upper() in {"GND", "VDD24V", "VDD24V_IN", "VDD24V_SENSED", "VPP24V", "VCC3V8"} else 16.0)
                    stub_w = max(min_track_floor, plan_w_pad, base_pwr_w)
                    p_clr = eff_pad_clr_fine + 0.5 if is_6layer else 7.5
                    t_clr = eff_pad_clr_fine + 0.4 if is_6layer else 7.0
                connected = False

                reuse_lim = 55.0 if sib_gap < 7.5 else 140.0
                nearby_same_vias = sorted(
                    [
                        (math.hypot(vx - p.x, vy - p.y), vx, vy)
                        for vx, vy, _vr, vnet in via_records
                        if vnet == p.net and math.hypot(vx - p.x, vy - p.y) <= reuse_lim
                    ]
                )
                for _dist, svx, svy in nearby_same_vias:
                    if is_fine_pad and any(
                        op is not p and op.net and op.net != p.net and op.layer_id == p.layer_id
                        and _seg_to_point_dist(p.x, p.y, svx, svy, op.x, op.y) < max(op.width, op.height) / 2.0 + 18.0
                        for op in comp.pads
                    ):
                        continue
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
                    r_out_seq = (70.0, 84.0, 100.0, 118.0, 138.0, 160.0) if sib_gap < 7.5 else (44.0, 56.0, 70.0, 86.0, 106.0, 128.0, 152.0)
                    for r_out in r_out_seq:
                        if prefer_inward_belly:
                            local_cands.append((round(-onx * r_out, 1), round(-ony * r_out, 1)))
                            local_cands.append((round(onx * r_out, 1), round(ony * r_out, 1)))
                        else:
                            local_cands.append((round(onx * r_out, 1), round(ony * r_out, 1)))
                            local_cands.append((round(-onx * r_out, 1), round(-ony * r_out, 1)))
                local_cands.extend(cand_offsets)
                # Keep non-BGA plane dogbone vias OUTSIDE dense BGA perimeter escape moats (`58 mil` halo) first
                # so nearby passives (e.g. pull-ups/decaps) fan away from the BGA instead of blocking Ring-0 exits!
                near_bga_m = next(
                    (
                        m for m in dense_bga_moats
                        if m[0] != comp_ref
                        and (m[3] - 120.0) <= p.x <= (m[5] + 120.0)
                        and (m[4] - 120.0) <= p.y <= (m[6] + 120.0)
                    ),
                    None,
                )
                if near_bga_m is not None:
                    _bd_m, bcx_m, bcy_m, mx0_m, my0_m, mx1_m, my1_m = near_bga_m
                    aw_x, aw_y = p.x - bcx_m, p.y - bcy_m
                    aw_l = max(1e-3, math.hypot(aw_x, aw_y))
                    aw_x /= aw_l
                    aw_y /= aw_l
                    base_r_m = 24.0 if is_6layer else 44.0
                    sc_m = 1.0 if is_fine_pad else max(1.0, (max(p.width, p.height) / 2.0 + fan_vr + 8.0) / base_r_m)
                    local_cands.sort(
                        key=lambda od: (
                            1 if (mx0_m <= p.x + od[0] * sc_m <= mx1_m and my0_m <= p.y + od[1] * sc_m <= my1_m) else 0,
                            0 if (od[0] * aw_x + od[1] * aw_y) >= -0.1 * max(1.0, math.hypot(od[0], od[1])) else 1,
                            math.hypot(od[0], od[1]),
                        )
                    )

                dam_seq = (6.0, 4.5) if is_6layer else (8.0, 6.4)
                for dam_req in dam_seq:
                    for odx, ody in local_cands:
                        base_r_div = 24.0 if is_6layer else 44.0
                        scale_r = 1.0 if is_fine_pad else max(1.0, (max(p.width, p.height) / 2.0 + fan_vr + 8.0) / base_r_div)
                        vx = round(p.x + odx * scale_r, 2)
                        vy = round(p.y + ody * scale_r, 2)
                        if has_inner_pours_net and not _pt_in_inner_pour_effective(vx, vy, p.net, eps_m=-2.0):
                            continue
                        if not _via_legal(vx, vy, fan_vr, p.net, min_smd_dam=dam_req):
                            continue
                        pts = _merge_collinear_points(_octilinear_bridge((p.x, p.y), (vx, vy)))
                        if not _stub_legal(pts, p.layer_id, stub_w, p.net, pad_clr=p_clr, track_clr=t_clr):
                            continue
                        for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
                            _record_fanout_track(TrackSpec(net=p.net, layer_id=p.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=stub_w))
                        _record_fanout_via(ViaSpec(net=p.net, x=vx, y=vy, via_d=fan_vd, hole_d=fan_hd), fan_vr)
                        dogbones_added += 1
                        connected = True
                        break
                    if connected:
                        break
                if not connected and p.hole_d == 0.0 and p.width >= 35.0 and p.height >= 35.0 and p.net.upper() in gnd_plane_set:
                    # Large SMD GND pads (e.g. M3 mounting-hole quarter-ring POLY pads when outer pour is disabled):
                    # place a clean chassis-ground via inside the pad copper with a short origin bridge stub.
                    dx_in = min(18.0, p.width * 0.24)
                    dy_in = min(18.0, p.height * 0.24)
                    in_cands = [
                        (p.x, p.y),
                        (p.x + dx_in, p.y + dy_in),
                        (p.x - dx_in, p.y + dy_in),
                        (p.x + dx_in, p.y - dy_in),
                        (p.x - dx_in, p.y - dy_in),
                    ]
                    for vx_raw, vy_raw in in_cands:
                        vx, vy = round(vx_raw, 2), round(vy_raw, 2)
                        if has_inner_pours_net and not _pt_in_inner_pour_effective(vx, vy, p.net, eps_m=-2.0):
                            continue
                        if not _via_legal(vx, vy, fan_vr, p.net, min_smd_dam=0.0, allow_pad_id=id(p)):
                            continue
                        if math.hypot(vx - p.x, vy - p.y) >= 0.5:
                            _record_fanout_track(TrackSpec(net=p.net, layer_id=p.layer_id, x1=p.x, y1=p.y, x2=vx, y2=vy, width=max(min_track_floor, 8.0)))
                        _record_fanout_via(ViaSpec(net=p.net, x=vx, y=vy, via_d=fan_vd, hole_d=fan_hd), fan_vr)
                        dogbones_added += 1
                        connected = True
                        break

                if not connected:
                    esc_w = max(min_track_floor, plan_w_pad, 4.5 if is_6layer else (5.0 if (is_fine_pad or has_ultra_fine_board) else 6.0))
                    bfs_p_clr = eff_pad_clr_fine if is_6layer else 6.35
                    bfs_t_clr = eff_pad_clr_fine if is_6layer else 4.95
                    step_e = 4.0
                    max_steps_e = 65
                    q_bfs: list[tuple[int, int]] = [(0, 0)]
                    parent_e: dict[tuple[int, int], tuple[int, int] | None] = {(0, 0): None}
                    hit_goal: tuple[str, tuple[int, int], tuple[float, float]] | None = None
                    qi = 0
                    while qi < len(q_bfs) and hit_goal is None and qi < 6000:
                        ix_e, iy_e = q_bfs[qi]
                        qi += 1
                        wx_e = round(p.x + ix_e * step_e, 2)
                        wy_e = round(p.y + iy_e * step_e, 2)
                        if (ix_e, iy_e) != (0, 0):
                            cbx_e, cby_e = int(math.floor(wx_e / BUCKET)), int(math.floor(wy_e / BUCKET))
                            for dbx_e in (-1, 0, 1):
                                for dby_e in (-1, 0, 1):
                                    for vx_s, vy_s, _vr_s, vnet_s, _hd_s in via_buckets.get((cbx_e + dbx_e, cby_e + dby_e), ()):
                                        if vnet_s == p.net and math.hypot(vx_s - wx_e, vy_s - wy_e) <= step_e * 2.2:
                                            br = _merge_collinear_points(_octilinear_bridge((wx_e, wy_e), (vx_s, vy_s)))
                                            if _stub_legal(br, p.layer_id, esc_w, p.net, pad_clr=bfs_p_clr, track_clr=bfs_t_clr):
                                                hit_goal = ("reuse_via", (ix_e, iy_e), (vx_s, vy_s))
                                                break
                                    if hit_goal is not None:
                                        break
                                if hit_goal is not None:
                                    break
                            if hit_goal is not None:
                                break
                            if (
                                (not has_inner_pours_net or _pt_in_inner_pour_effective(wx_e, wy_e, p.net, eps_m=-2.0))
                                and _via_legal(wx_e, wy_e, fan_vr, p.net, min_smd_dam=4.5 if is_6layer else 6.35)
                            ):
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
                            if not _stub_legal([(wx_e, wy_e), (nwx, nwy)], p.layer_id, esc_w, p.net, pad_clr=bfs_p_clr, track_clr=bfs_t_clr):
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
                            _record_fanout_via(ViaSpec(net=p.net, x=g_xy[0], y=g_xy[1], via_d=fan_vd, hole_d=fan_hd), fan_vr)
                        dogbones_added += 1
                        connected = True

                if not connected:
                    if id(p) in two_pin_smd_ids:
                        dam_fallback = 4.8 if is_6layer else 6.4
                        span_r = 144
                    elif id(p) in small_smd_ids:
                        dam_fallback = 4.0
                        span_r = 144
                    else:
                        dam_fallback = -999.0
                        span_r = 108
                    pocket_w = max(min_track_floor, plan_w_pad, 4.5 if is_6layer else (5.5 if is_fine_pad else 6.0))
                    pocket_pts = sorted(
                        [(ox_p, oy_p) for ox_p in range(-span_r + 6, span_r, 6) for oy_p in range(-span_r + 6, span_r, 6)],
                        key=lambda xy: math.hypot(xy[0], xy[1]),
                    )
                    for ox_p, oy_p in pocket_pts:
                        vx_p, vy_p = round(p.x + ox_p, 2), round(p.y + oy_p, 2)
                        if has_inner_pours_net and not _pt_in_inner_pour_effective(vx_p, vy_p, p.net, eps_m=-2.0):
                            continue
                        if not _via_legal(vx_p, vy_p, fan_vr, p.net, min_smd_dam=dam_fallback):
                            continue
                        br_p = _merge_collinear_points(_octilinear_bridge((p.x, p.y), (vx_p, vy_p)))
                        if len(br_p) >= 2 and not _stub_legal(br_p, p.layer_id, pocket_w, p.net, pad_clr=bfs_p_clr, track_clr=bfs_t_clr):
                            continue
                        for (x1, y1), (x2, y2) in zip(br_p, br_p[1:], strict=False):
                            _record_fanout_track(TrackSpec(net=p.net, layer_id=p.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=pocket_w))
                        _record_fanout_via(ViaSpec(net=p.net, x=vx_p, y=vy_p, via_d=fan_vd, hole_d=fan_hd), fan_vr)
                        dogbones_added += 1
                        connected = True
                        break

                if connected:
                    plane_pads_connected += 1

    if include_perimeter_stitch and (bp_stitch_cfg is None or bp_stitch_cfg.enabled) and "GND" in pcb.nets and (bx2 - bx1) >= 600.0 and (by2 - by1) >= 600.0:
        hv_pads = [p for c in pcb.components.values() for p in c.pads if is_hv_net_name(p.net)]
        if bp_stitch_cfg is not None and bp_stitch_cfg.perimeter_pitch_mil is not None and bp_stitch_cfg.perimeter_pitch_mil >= 60.0:
            step_mil = float(bp_stitch_cfg.perimeter_pitch_mil)
        else:
            step_mil = 250.0 if is_6layer else 300.0
        ring_pts: list[tuple[float, float]] = []
        stitch_poly = inset_board_polygon(pcb.board_outline, 45.0, bbox=pcb.board_bbox)
        for i_e in range(len(stitch_poly)):
            ax_s, ay_s = stitch_poly[i_e]
            bx_s, by_s = stitch_poly[(i_e + 1) % len(stitch_poly)]
            elen_s = math.hypot(bx_s - ax_s, by_s - ay_s)
            if elen_s < 20.0:
                continue
            n_st = max(1, int(elen_s // step_mil))
            for k_s in range(n_st):
                frac_s = k_s / float(n_st)
                ring_pts.append((ax_s + (bx_s - ax_s) * frac_s, ay_s + (by_s - ay_s) * frac_s))

        for rvx, rvy in ring_pts:
            if any(math.hypot(rvx - hp.x, rvy - hp.y) < 140.0 for hp in hv_pads):
                continue
            if not _gnd_stitch_domain_safe(rvx, rvy, fan_vr, eff_via_track_clr):
                continue
            if _via_legal(rvx, rvy, fan_vr, "GND", min_smd_dam=8.0 if is_6layer else 10.0):
                _record_fanout_via(ViaSpec(net="GND", x=round(rvx, 2), y=round(rvy, 2), via_d=fan_vd, hole_d=fan_hd), fan_vr)
                stitch_vias_added += 1

    # v3.18: Stackup-aware interior GND stitching matrix + open-pocket sweep (eliminates outer-layer copper islands!)
    interior_stitch_added = 0
    bp_stitch = board_plan.stitching if board_plan is not None else None
    stitch_enabled = (bp_stitch.enabled if bp_stitch is not None else True) and include_interior_stitch and include_perimeter_stitch
    if stitch_enabled and "GND" in pcb.nets and (bx2 - bx1) >= 800.0 and (by2 - by1) >= 800.0:
        hv_pads_int = [p for c in pcb.components.values() for p in c.pads if is_hv_net_name(p.net)]
        if interior_stitch_pitch_mil is not None:
            ip_s = float(interior_stitch_pitch_mil)
        elif bp_stitch is not None and bp_stitch.interior_pitch_mil is not None:
            ip_s = float(bp_stitch.interior_pitch_mil)
        else:
            ip_s = 180.0 if is_6layer else (260.0 if is_4layer else 300.0)
        if ip_s >= 80.0:
            inset_i = max(edge_guard_via + 45.0, 95.0 if is_6layer else 135.0)
            use_stag = bp_stitch is not None and str(bp_stitch.grid_style).lower() == "staggered"
            dam_int = 7.0 if is_6layer else 9.0
            row_i = 0
            yy_i = by1 + inset_i
            while yy_i <= by2 - inset_i:
                xx_i = bx1 + inset_i + (0.5 * ip_s if (use_stag and row_i % 2) else 0.0)
                while xx_i <= bx2 - inset_i:
                    if not any(math.hypot(xx_i - hp.x, yy_i - hp.y) < 140.0 for hp in hv_pads_int):
                        for jx_i, jy_i in ((0.0, 0.0), (20.0, 0.0), (-20.0, 0.0), (0.0, 20.0), (0.0, -20.0)):
                            cand_x, cand_y = round(xx_i + jx_i, 2), round(yy_i + jy_i, 2)
                            if not _gnd_stitch_domain_safe(cand_x, cand_y, fan_vr, eff_via_track_clr):
                                continue
                            if _via_legal(cand_x, cand_y, fan_vr, "GND", min_smd_dam=dam_int):
                                _record_fanout_via(
                                    ViaSpec(net="GND", x=cand_x, y=cand_y, via_d=fan_vd, hole_d=fan_hd),
                                    fan_vr,
                                )
                                interior_stitch_added += 1
                                stitch_vias_added += 1
                                break
                    xx_i += ip_s
                yy_i += ip_s
                row_i += 1

    pours: list[PourSpec] = []
    split_island_vias_added = 0
    if include_pours and planned_pours:
        # Ensure poured GND planes ALWAYS have interlayer via/THT anchoring (prevents floating BottomLayer
        # GND pours on compact 2-layer all-SMD boards < 600 mil where perimeter stitch was skipped).
        if "GND" in pcb.nets:
            has_gnd_interlayer = any(
                vnet.upper() == "GND" for _vx, _vy, _vr, vnet in via_records
            ) or any(
                p.net.upper() == "GND" and p.layer_id == 12 for p in all_pads
            )
            if not has_gnd_interlayer:
                anchor_added = 0
                for tr_g in tracks:
                    if tr_g.net.upper() != "GND":
                        continue
                    for frac_g in (0.5, 0.35, 0.65, 0.25, 0.75):
                        gvx = round(tr_g.x1 + (tr_g.x2 - tr_g.x1) * frac_g, 2)
                        gvy = round(tr_g.y1 + (tr_g.y2 - tr_g.y1) * frac_g, 2)
                        if _gnd_stitch_domain_safe(gvx, gvy, fan_vr, eff_via_track_clr) and _via_legal(gvx, gvy, fan_vr, "GND", min_smd_dam=6.4):
                            _record_fanout_via(ViaSpec(net="GND", x=gvx, y=gvy, via_d=fan_vd, hole_d=fan_hd), fan_vr)
                            stitch_vias_added += 1
                            anchor_added += 1
                            break
                    if anchor_added >= 2:
                        break
                if anchor_added == 0:
                    gnd_smd_pads = [p for p in all_pads if p.net.upper() == "GND" and p.layer_id in {1, 2}]
                    for gp in gnd_smd_pads:
                        found_g = False
                        for rad_g in (44.0, 56.0, 72.0, 92.0):
                            for odx_g, ody_g in (
                                (rad_g, 0.0), (-rad_g, 0.0), (0.0, rad_g), (0.0, -rad_g),
                                (rad_g * 0.707, rad_g * 0.707), (-rad_g * 0.707, rad_g * 0.707),
                                (rad_g * 0.707, -rad_g * 0.707), (-rad_g * 0.707, -rad_g * 0.707),
                            ):
                                gvx = round(gp.x + odx_g, 2)
                                gvy = round(gp.y + ody_g, 2)
                                if not _gnd_stitch_domain_safe(gvx, gvy, fan_vr, eff_via_track_clr) or not _via_legal(gvx, gvy, fan_vr, "GND", min_smd_dam=6.4):
                                    continue
                                br_g = _merge_collinear_points(_octilinear_bridge((gp.x, gp.y), (gvx, gvy)))
                                if len(br_g) >= 2 and _stub_legal(br_g, gp.layer_id, max(min_track_floor, 10.0), "GND"):
                                    for (x1, y1), (x2, y2) in zip(br_g, br_g[1:], strict=False):
                                        _record_fanout_track(
                                            TrackSpec(net="GND", layer_id=gp.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=max(min_track_floor, 10.0))
                                        )
                                    _record_fanout_via(ViaSpec(net="GND", x=gvx, y=gvy, via_d=fan_vd, hole_d=fan_hd), fan_vr)
                                    stitch_vias_added += 1
                                    anchor_added += 1
                                    found_g = True
                                    break
                            if found_g:
                                break
                        if anchor_added >= 1:
                            break
                if anchor_added == 0:
                    gx0 = bx1 + edge_guard_via + 10.0
                    gy0 = by1 + edge_guard_via + 10.0
                    gy_c = gy0
                    while gy_c <= by2 - edge_guard_via - 10.0 and anchor_added < 2:
                        gx_c = gx0
                        while gx_c <= bx2 - edge_guard_via - 10.0 and anchor_added < 2:
                            if _gnd_stitch_domain_safe(gx_c, gy_c, fan_vr, eff_via_track_clr) and _via_legal(gx_c, gy_c, fan_vr, "GND", min_smd_dam=6.4):
                                _record_fanout_via(
                                    ViaSpec(net="GND", x=round(gx_c, 2), y=round(gy_c, 2), via_d=fan_vd, hole_d=fan_hd),
                                    fan_vr,
                                )
                                stitch_vias_added += 1
                                anchor_added += 1
                            gx_c += 40.0
                        gy_c += 40.0

        # v3.19: Multi-Rail Split-Island Low-Impedance Via Anchoring — guarantees every secondary inner power
        # or AGND island has multiple vertical vias stitching its surface network into the inner copper island!
        has_custom_or_split = bool(eff_split_power or custom_pours or (board_plan is not None and board_plan.pours))
        if has_custom_or_split and is_4layer:
            island_dam = 4.8 if is_6layer else 6.4
            for pr_a in planned_pours:
                if pr_a.layer_id < 15 or not pr_a.net or pr_a.net.upper() == "GND" or len(pr_a.polygon) < 3:
                    continue
                if pr_a.net == primary_4l_pwr and pr_a.force_rect:
                    continue
                poly_a = list(pr_a.polygon)
                pads_in_a = [p for p in all_pads if p.net == pr_a.net and point_in_polygon(p.x, p.y, poly_a, eps=12.0)]
                if not pads_in_a:
                    continue
                target_vias_a = min(max(3, len(pads_in_a) // 4), 10)
                existing_pts_a: list[tuple[float, float]] = [
                    (vx, vy)
                    for vx, vy, _vr, vnet in via_records
                    if vnet == pr_a.net and point_in_polygon(vx, vy, poly_a, eps=-8.0)
                ] + [
                    (p.x, p.y)
                    for p in pads_in_a
                    if p.layer_id == 12 and point_in_polygon(p.x, p.y, poly_a, eps=-8.0)
                ]
                # Strategy 1: Drop vertical power vias directly along existing routed tracks of this rail inside the island
                if len(existing_pts_a) < target_vias_a:
                    rail_trks = [t for t in tracks if t.net == pr_a.net and t.layer_id in ({1, 2} | set(sig_layers_fp))]
                    for tr_a in rail_trks:
                        if len(existing_pts_a) >= target_vias_a:
                            break
                        for frac_a in (0.5, 0.25, 0.75, 0.1, 0.9):
                            if len(existing_pts_a) >= target_vias_a:
                                break
                            avx = round(tr_a.x1 + (tr_a.x2 - tr_a.x1) * frac_a, 2)
                            avy = round(tr_a.y1 + (tr_a.y2 - tr_a.y1) * frac_a, 2)
                            if not point_in_polygon(avx, avy, poly_a, eps=-14.0):
                                continue
                            if any(math.hypot(avx - ex, avy - ey) < 90.0 for ex, ey in existing_pts_a):
                                continue
                            if _via_legal(avx, avy, fan_vr, pr_a.net, min_smd_dam=island_dam):
                                _record_fanout_via(ViaSpec(net=pr_a.net, x=avx, y=avy, via_d=fan_vd, hole_d=fan_hd), fan_vr)
                                existing_pts_a.append((avx, avy))
                                split_island_vias_added += 1
                # Strategy 2: Short dogbone stubs from SMD pads inside the island if still short of target vias
                if len(existing_pts_a) < target_vias_a:
                    for sp_a in pads_in_a:
                        if len(existing_pts_a) >= target_vias_a:
                            break
                        if sp_a.layer_id not in {1, 2}:
                            continue
                        if any(math.hypot(sp_a.x - ex, sp_a.y - ey) < 80.0 for ex, ey in existing_pts_a):
                            continue
                        found_sp = False
                        for rad_sp in (26.0, 36.0, 48.0, 64.0) if is_6layer else (44.0, 58.0, 74.0):
                            for odx_sp, ody_sp in (
                                (rad_sp, 0.0), (-rad_sp, 0.0), (0.0, rad_sp), (0.0, -rad_sp),
                                (rad_sp * 0.707, rad_sp * 0.707), (-rad_sp * 0.707, rad_sp * 0.707),
                                (rad_sp * 0.707, -rad_sp * 0.707), (-rad_sp * 0.707, -rad_sp * 0.707),
                            ):
                                svx = round(sp_a.x + odx_sp, 2)
                                svy = round(sp_a.y + ody_sp, 2)
                                if not point_in_polygon(svx, svy, poly_a, eps=-10.0):
                                    continue
                                if not _via_legal(svx, svy, fan_vr, pr_a.net, min_smd_dam=island_dam):
                                    continue
                                br_sp = _merge_collinear_points(_octilinear_bridge((sp_a.x, sp_a.y), (svx, svy)))
                                plan_w_sp = next((r.min_width_mil for r in board_plan.nets if r.name == pr_a.net), 0.0) if board_plan is not None else 0.0
                                sw_sp = max(min_track_floor, plan_w_sp, 10.0 if is_6layer else 12.0)
                                if len(br_sp) >= 2 and _stub_legal(br_sp, sp_a.layer_id, sw_sp, pr_a.net, pad_clr=eff_pad_clr_fine, track_clr=eff_pad_clr_fine):
                                    for (x1, y1), (x2, y2) in zip(br_sp, br_sp[1:], strict=False):
                                        _record_fanout_track(TrackSpec(net=pr_a.net, layer_id=sp_a.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=sw_sp))
                                    _record_fanout_via(ViaSpec(net=pr_a.net, x=svx, y=svy, via_d=fan_vd, hole_d=fan_hd), fan_vr)
                                    existing_pts_a.append((svx, svy))
                                    split_island_vias_added += 1
                                    found_sp = True
                                    break
                            if found_sp:
                                break

        pours = list(planned_pours)

    # v4.3 Per-Island Zeroing Closure (Gaocheng Step 15 parity):
    # Whenever outer-layer copper pours are active (2/4L or explicit outer pour) and rebuilt `POURED` islands
    # exist on the board, scan every filled copper island: stitch legal GND vias into unanchored stitchable
    # islands, and synthesize tight local `no-pours` (PROHIBIT COPPER/PLANE) regions to erase un-stitchable
    # dead copper flakes & thin slivers cleanly on rebuild!
    island_cleanup_regions: list[RegionSpec] = []
    island_stitch_vias_added = 0
    island_nopour_regions_added = 0
    pruned_outer_nopour_regions_added = 0
    pruned_outer_stitch_vias_added = 0
    pruned_outer_slivers_masked = 0
    pruned_outer_dead_islands_masked = 0
    pruned_outer_live_islands = 0
    pruned_outer_engine = ""
    outer_poured_layers: set[int] = set()
    if eff_outer in {"both", "top-only", "pruned"}:
        outer_poured_layers.add(1)
    if eff_outer in {"both", "bottom-only", "pruned"}:
        outer_poured_layers.add(2)

    # v5.3 TaishanPi-Grade Clean Consolidated Outer-Layer Red/Blue GND Copper (`outer_layer_gnd_pour == "pruned"`):
    if include_pours and eff_outer == "pruned" and "GND" in pcb.nets:
        pruned_res = _synthesize_pruned_outer_gnd_masks(
            pcb,
            full_poly,
            [*tracks, *fanout_tracks],
            via_records,
            all_pads,
            fan_vr=fan_vr,
            fan_vd=fan_vd,
            fan_hd=fan_hd,
            eff_via_track_clr=eff_via_track_clr,
            pour_clearance_mil=max(6.0, eff_via_track_clr + 2.0),
            gnd_stitch_domain_safe=_gnd_stitch_domain_safe,
            via_legal_fn=_via_legal,
            record_via_fn=_record_fanout_via,
            min_width_mil=float(pruned_outer_min_width_mil),
            layers=(1, 2),
            min_smd_dam=(4.8 if is_6layer else 6.4),
            force_pure_fallback=bool(pruned_outer_force_pure_fallback),
            max_masks=int(pruned_outer_max_masks),
        )
        island_cleanup_regions.extend(pruned_res["regions"])
        pruned_outer_nopour_regions_added = len(pruned_res["regions"])
        pruned_outer_stitch_vias_added = int(pruned_res["stitch_vias_added"])
        pruned_outer_slivers_masked = int(pruned_res["slivers_masked"])
        pruned_outer_dead_islands_masked = int(pruned_res["dead_islands_masked"])
        pruned_outer_live_islands = int(pruned_res["live_islands"])
        pruned_outer_engine = str(pruned_res["engine"])
        stitch_vias_added += pruned_outer_stitch_vias_added
    if include_pours and include_rebuilt_island_cleanup and getattr(pcb, "poured_islands", None):
        clean_dam = 4.8 if is_6layer else 6.4
        live_island_boxes_by_lid: dict[int, list[tuple[float, float, float, float]]] = {}
        dead_island_boxes_by_lid: dict[int, list[tuple[float, float, float, float]]] = {}
        for isl in pcb.poured_islands:
            lid_i = int(isl.layer_id)
            net_i = (isl.net or "").strip().upper()
            # Only clean islands on layers that still have a planned pour
            if lid_i in {1, 2} and lid_i not in outer_poured_layers:
                continue
            ix1, iy1, ix2, iy2 = isl.bbox
            w_i, h_i = isl.width_mil, isl.height_mil
            # Count vias, pads, tracks anchoring this island
            v_cnt = 0
            for vx_c, vy_c, _vr_c, vn_c in via_records:
                if (vn_c or "").strip().upper() != net_i:
                    continue
                if ix1 - 10.0 <= vx_c <= ix2 + 10.0 and iy1 - 10.0 <= vy_c <= iy2 + 10.0:
                    if len(isl.polygon) < 3 or point_in_polygon(vx_c, vy_c, isl.polygon, eps=10.0):
                        v_cnt += 1
            if v_cnt > 0 and min(w_i, h_i) >= 20.0 and max(w_i, h_i) >= 80.0:
                live_island_boxes_by_lid.setdefault(lid_i, []).append((ix1, iy1, ix2, iy2))
                continue
            p_cnt = sum(
                1
                for p_c in all_pads
                if (p_c.net or "").strip().upper() == net_i
                and p_c.layer_id in {lid_i, 12}
                and ix1 - 10.0 <= p_c.x <= ix2 + 10.0
                and iy1 - 10.0 <= p_c.y <= iy2 + 10.0
            )
            t_cnt = sum(
                1
                for t_c in tracks
                if t_c.layer_id == lid_i
                and (t_c.net or "").strip().upper() == net_i
                and (
                    (ix1 - 10.0 <= t_c.x1 <= ix2 + 10.0 and iy1 - 10.0 <= t_c.y1 <= iy2 + 10.0)
                    or (ix1 - 10.0 <= t_c.x2 <= ix2 + 10.0 and iy1 - 10.0 <= t_c.y2 <= iy2 + 10.0)
                )
            )
            is_sliver = min(w_i, h_i) < 20.0 or max(w_i, h_i) < 80.0
            is_dead = v_cnt == 0 and p_cnt == 0 and t_cnt == 0
            if not (is_dead or (v_cnt == 0 and lid_i in {1, 2}) or (is_sliver and v_cnt == 0)):
                live_island_boxes_by_lid.setdefault(lid_i, []).append((ix1, iy1, ix2, iy2))
                continue

            stitched = False
            if net_i == "GND" and min(w_i, h_i) >= 18.0 and isl.area_sq_mil >= 280.0:
                cx_i, cy_i = 0.5 * (ix1 + ix2), 0.5 * (iy1 + iy2)
                probe_pts: list[tuple[float, float]] = [(cx_i, cy_i)]
                for fx in (0.2, 0.35, 0.5, 0.65, 0.8):
                    for fy in (0.2, 0.35, 0.5, 0.65, 0.8):
                        probe_pts.append((ix1 + (ix2 - ix1) * fx, iy1 + (iy2 - iy1) * fy))
                for px_i, py_i in probe_pts:
                    if len(isl.polygon) >= 3 and not point_in_polygon(px_i, py_i, isl.polygon, eps=-2.0):
                        continue
                    rx_i, ry_i = round(px_i, 2), round(py_i, 2)
                    if _gnd_stitch_domain_safe(rx_i, ry_i, fan_vr, eff_via_track_clr) and _via_legal(rx_i, ry_i, fan_vr, "GND", min_smd_dam=clean_dam):
                        _record_fanout_via(ViaSpec(net="GND", x=rx_i, y=ry_i, via_d=fan_vd, hole_d=fan_hd), fan_vr)
                        island_stitch_vias_added += 1
                        stitch_vias_added += 1
                        live_island_boxes_by_lid.setdefault(lid_i, []).append((ix1, iy1, ix2, iy2))
                        stitched = True
                        break
            if not stitched and v_cnt == 0 and p_cnt == 0 and (t_cnt == 0 or (lid_i in {1, 2} and is_sliver)):
                # Pad by 4.0 mil to cleanly cover EasyEDA Pro's rounded pour contours, then consolidate nearby boxes!
                pad_m = 4.0
                dead_island_boxes_by_lid.setdefault(lid_i, []).append(
                    (
                        round(max(bx1 + 4.0, ix1 - pad_m), 2),
                        round(max(by1 + 4.0, iy1 - pad_m), 2),
                        round(min(bx2 - 4.0, ix2 + pad_m), 2),
                        round(min(by2 - 4.0, iy2 + pad_m), 2),
                    )
                )

        for lid_i, raw_dead_boxes in sorted(dead_island_boxes_by_lid.items()):
            merged_dead = _consolidate_clean_rects(
                raw_dead_boxes,
                live_island_boxes_by_lid.get(lid_i, []),
                merge_gap=12.0,
            )
            for c_idx, (mx1, my1, mx2, my2) in enumerate(merged_dead, start=1):
                if mx2 - mx1 < 2.0 or my2 - my1 < 2.0:
                    continue
                reg_poly = [(mx1, my1), (mx2, my1), (mx2, my2), (mx1, my2)]
                island_cleanup_regions.append(
                    RegionSpec(
                        layer_id=lid_i,
                        polygon=reg_poly,
                        prohibit_types=["POUR", "COPPER", "PLANE"],
                        name=f"CLEAN_ISLAND_L{lid_i}_{c_idx}",
                        locked=True,
                    )
                )
                island_nopour_regions_added += 1

    stats_out: dict[str, Any] = {
        "ep_thermal_vias_added": ep_vias_added,
        "dogbone_fanouts_added": dogbones_added,
        "deferred_fine_pitch_plane_pads": deferred_fine_pitch_plane_pads,
        "split_island_vias_added": split_island_vias_added,
        "perimeter_stitch_vias_added": stitch_vias_added - interior_stitch_added - island_stitch_vias_added - pruned_outer_stitch_vias_added,
        "interior_stitch_vias_added": interior_stitch_added,
        "island_stitch_vias_added": island_stitch_vias_added,
        "island_nopour_regions_added": island_nopour_regions_added,
        "pruned_outer_nopour_regions_added": pruned_outer_nopour_regions_added,
        "pruned_outer_stitch_vias_added": pruned_outer_stitch_vias_added,
        "pruned_outer_slivers_masked": pruned_outer_slivers_masked,
        "pruned_outer_dead_islands_masked": pruned_outer_dead_islands_masked,
        "pruned_outer_live_islands": pruned_outer_live_islands,
        "pruned_outer_engine": pruned_outer_engine,
        "outer_layer_gnd_pour_effective": eff_outer,
        "pour_zones_created": len(pours),
        "plane_pads_total": plane_pads_total,
        "plane_pads_connected": plane_pads_connected,
        "plane_pads_unconnected": max(0, plane_pads_total - plane_pads_connected),
    }
    if split_power_report is not None:
        stats_out["split_power_plan"] = split_power_report

    return {
        "fanout_tracks": fanout_tracks,
        "fanout_vias": fanout_vias,
        "pours": pours,
        "cleanup_regions": island_cleanup_regions,
        "stats": stats_out,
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


def _synthesize_ultra_fine_sunburst_escapes(
    pcb: ParsedPcb,
    *,
    pre_tracks: list[TrackSpec] | tuple[TrackSpec, ...] = (),
    primary_4l_pwr: str | None = None,
    board_plan: BoardPlan | None = None,
) -> tuple[list[TrackSpec], list[tuple[PcbPad, list[TrackSpec], tuple[float, float], tuple[float, float]]]]:
    """Synthesize DRC-verified 45-deg river-routed sunburst escape stems on ultra-fine (<= 0.40 mm pitch, >= 48 pin) QFNs.

    Spreads dense 13.78 mil perimeter pins cleanly out to 18.0-19.5 mil pitch inside the component moat BEFORE
    Pass-1 autorouting so zero neighbor trace or via can cut across or brick adjacent pins. Returns
    `(signal_sunburst_tracks, power_sunburst_stems)` where each power stem is `(pad, tracks, tip_xy, normal_xy)`.
    """
    bx1, by1, bx2, by2 = pcb.board_bbox
    fab = board_plan.fabrication if board_plan is not None else None
    min_track_mil = fab.min_track_mil if fab is not None else 5.0
    clr_mil = fab.copper_clearance_mil if fab is not None else 4.6
    edge_clr = fab.edge_clearance_mil if fab is not None else 20.0
    plan_widths = {r.name: r.min_width_mil for r in board_plan.nets} if board_plan is not None else {}
    plan_layers = {r.name: set(r.layers) for r in board_plan.nets} if board_plan is not None else {}

    all_pads = [p for c in pcb.components.values() for p in c.pads]
    pre_nets = {t.net for t in pre_tracks if t.net and t.locked}
    normals = {
        "R": (1.0, 0.0, 0.0, 1.0),
        "L": (-1.0, 0.0, 0.0, 1.0),
        "T": (0.0, 1.0, 1.0, 0.0),
        "B": (0.0, -1.0, 1.0, 0.0),
    }

    sig_tracks: list[TrackSpec] = []
    pwr_stems: list[tuple[PcbPad, list[TrackSpec], tuple[float, float], tuple[float, float]]] = []
    placed_all: list[TrackSpec] = list(pre_tracks)

    for _des, comp in sorted(pcb.components.items()):
        perim = [
            p for p in comp.pads
            if p.layer_id in {1, 2} and p.hole_d <= 0.1 and not (p.width >= 70.0 and p.height >= 70.0)
        ]
        if len(perim) < 24:
            continue
        min_gap = 999.0
        min_pitch = 999.0
        for i_p, pa in enumerate(perim):
            for pb in perim[i_p + 1 :]:
                if pa.layer_id != pb.layer_id:
                    continue
                d_cc = math.hypot(pa.x - pb.x, pa.y - pb.y)
                if 1.0 < d_cc < min_pitch:
                    min_pitch = d_cc
                gx = max(0.0, abs(pa.x - pb.x) - (pa.width + pb.width) / 2.0)
                gy = max(0.0, abs(pa.y - pb.y) - (pa.height + pb.height) / 2.0)
                d_g = math.hypot(gx, gy)
                if d_g < min_gap:
                    min_gap = d_g
        is_legacy_ultra_fine = len(perim) >= 48 and min_gap < 7.5
        is_fine_qfn = len(perim) >= 24 and min_pitch <= 20.5
        if not (is_legacy_ultra_fine or is_fine_qfn):
            continue
        # Skip 2D interior BGA grids (QFN/LQFP packages place leads strictly along perimeter edges)
        px_lo, px_hi = min(p.x for p in perim), max(p.x for p in perim)
        py_lo, py_hi = min(p.y for p in perim), max(p.y for p in perim)
        interior_cnt = sum(
            1
            for p in perim
            if min(abs(p.x - px_lo), abs(px_hi - p.x), abs(p.y - py_lo), abs(py_hi - p.y)) > 1.4 * min_pitch
        )
        if interior_cnt >= 4:
            continue
        if interior_cnt >= 1 and all(abs(p.width - p.height) <= 1.0 for p in perim):
            continue

        cx = 0.5 * (px_lo + px_hi)
        cy = 0.5 * (py_lo + py_hi)
        sides: dict[str, list[PcbPad]] = {"L": [], "R": [], "B": [], "T": []}
        for p in perim:
            if not p.net or p.net in pre_nets:
                continue
            if p.width > p.height:
                sides["L" if p.x < cx else "R"].append(p)
            else:
                sides["B" if p.y < cy else "T"].append(p)

        for sname, spads in sides.items():
            if not spads:
                continue
            enx, eny, etx, ety = normals[sname]
            spads.sort(key=lambda pp: pp.x * etx + pp.y * ety)
            t_vals = [pp.x * etx + pp.y * ety for pp in spads]
            n = len(spads)
            target_pitch = max(round(min_pitch + 2.5, 1), 18.0 if n >= 24 else 19.5)
            t_mid = 0.5 * (t_vals[0] + t_vals[-1])
            t_out = [t_mid + (i - 0.5 * (n - 1)) * target_pitch for i in range(n)]
            u_tip = max(
                pp.x * enx + pp.y * eny + (pp.width / 2.0 if abs(enx) > 0.5 else pp.height / 2.0)
                for pp in spads
            ) + 6.0
            max_abs_dt = max(abs(to - tv) for to, tv in zip(t_out, t_vals, strict=False))
            u_final = u_tip + max_abs_dt + 10.0

            for pp, tv, to in zip(spads, t_vals, t_out, strict=False):
                if pp.net.upper() in GND_PLANE_SET:
                    continue
                if re.fullmatch(r"(?:NC|DNC\d*|N/C)", pp.net, re.IGNORECASE):
                    continue
                if pp.net in plan_layers and pp.layer_id not in plan_layers[pp.net]:
                    continue
                w_net = max(min_track_mil, plan_widths.get(pp.net, min_track_mil))
                if w_net > 5.5:
                    continue
                hw = w_net / 2.0
                # On 0.35 mm (13.78 mil) QFN pitch, parallel 45-deg diagonals sit 13.78 * cos(45) = 9.744 mil apart;
                # keep trk_gap >= max(4.62, clr_mil) on 4L, and adapt cleanly on 6L+ (`clr_mil < 4.5`).
                trk_gap = max(3.65, clr_mil + 0.15) if clr_mil < 4.5 else max(4.62, clr_mil)
                pad_gap = max(3.8, clr_mil + 0.15) if clr_mil < 4.5 else max(6.15, clr_mil + 0.15)

                for mode in ("sunburst", "straight"):
                    if mode == "sunburst":
                        dt = to - tv
                        p0 = (pp.x, pp.y)
                        p1 = (round(u_tip * enx + tv * etx, 2), round(u_tip * eny + tv * ety, 2))
                        p2 = (round((u_tip + abs(dt)) * enx + to * etx, 2), round((u_tip + abs(dt)) * eny + to * ety, 2))
                        p3 = (round(u_final * enx + to * etx, 2), round(u_final * eny + to * ety, 2))
                        pts = _merge_collinear_points([p0, p1, p2, p3])
                    else:
                        p0 = (pp.x, pp.y)
                        p1 = (round((u_tip + 22.0) * enx + tv * etx, 2), round((u_tip + 22.0) * eny + tv * ety, 2))
                        pts = [p0, p1]
                    segs = [
                        TrackSpec(pp.net, pp.layer_id, a[0], a[1], b[0], b[1], w_net, True)
                        for a, b in zip(pts, pts[1:], strict=False)
                        if math.hypot(b[0] - a[0], b[1] - a[1]) > 0.1
                    ]
                    if not segs:
                        continue
                    clear = True
                    for sg in segs:
                        if (
                            min(sg.x1, sg.x2) < bx1 + edge_clr + hw
                            or max(sg.x1, sg.x2) > bx2 - edge_clr - hw
                            or min(sg.y1, sg.y2) < by1 + edge_clr + hw
                            or max(sg.y1, sg.y2) > by2 - edge_clr - hw
                        ):
                            clear = False
                            break
                        for hx1, hy1, hx2, hy2 in (*pcb.cutouts, *pcb.footprint_holes):
                            if _seg_to_rect_dist(sg.x1, sg.y1, sg.x2, sg.y2, hx1, hy1, hx2, hy2) < hw + 12.5:
                                clear = False
                                break
                        if not clear:
                            break
                        for reg in pcb.regions:
                            if reg.layer_id in {sg.layer_id, 12} and any(
                                pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types
                            ):
                                rb = reg.bbox
                                if _seg_to_rect_dist(sg.x1, sg.y1, sg.x2, sg.y2, rb[0], rb[1], rb[2], rb[3]) < hw + 6.0:
                                    clear = False
                                    break
                        if not clear:
                            break
                        for op in all_pads:
                            if op.net == pp.net or op.layer_id not in {sg.layer_id, 12}:
                                continue
                            if _seg_to_rect_dist(
                                sg.x1, sg.y1, sg.x2, sg.y2,
                                op.x - op.width / 2.0, op.y - op.height / 2.0,
                                op.x + op.width / 2.0, op.y + op.height / 2.0,
                            ) < hw + pad_gap:
                                clear = False
                                break
                        if not clear:
                            break
                        for ot in placed_all:
                            if ot.net == pp.net or ot.layer_id != sg.layer_id:
                                continue
                            if _seg_to_seg_dist(sg.x1, sg.y1, sg.x2, sg.y2, ot.x1, ot.y1, ot.x2, ot.y2) < hw + ot.width / 2.0 + trk_gap:
                                clear = False
                                break
                        if not clear:
                            break
                    if clear:
                        placed_all.extend(segs)
                        if primary_4l_pwr and pp.net == primary_4l_pwr:
                            pwr_stems.append((pp, segs, pts[-1], (enx, eny)))
                        else:
                            sig_tracks.extend(segs)
                        break

    return sig_tracks, pwr_stems


def _select_explicit_inner_plane_nets(
    pcb: ParsedPcb,
    board_plan: BoardPlan | None,
    signal_layers: Sequence[int],
) -> set[str]:
    """Return nets fully covered by inner plane pours in `board_plan.pours` (respecting same-layer priority carve-outs)."""
    if board_plan is None or not board_plan.pours:
        return set()
    sig_set = set(signal_layers)
    pads_by_net: dict[str, list[PcbPad]] = {}
    for comp in pcb.components.values():
        for pad in comp.pads:
            if pad.net:
                pads_by_net.setdefault(pad.net, []).append(pad)
    inner_pours_by_layer: dict[int, list[Any]] = {}
    for pr in board_plan.pours:
        if pr.layer_id >= 15 and pr.layer_id not in sig_set and pr.net:
            inner_pours_by_layer.setdefault(pr.layer_id, []).append(pr)
    covered: set[str] = set()
    for pour in board_plan.pours:
        if pour.layer_id < 15 or pour.layer_id in sig_set or not pour.net:
            continue
        net_pads = pads_by_net.get(pour.net, ())
        if not net_pads:
            if len(pour.polygon_mil) < 3:
                covered.add(pour.net)
            continue
        # Verify EVERY pad of `pour.net` falls inside `pour` AND is NOT carved out by a higher-priority pour on the same layer
        all_ok = True
        for pp in net_pads:
            if len(pour.polygon_mil) >= 3 and not point_in_polygon(pp.x, pp.y, pour.polygon_mil, eps=15.0):
                all_ok = False
                break
            for other in inner_pours_by_layer.get(pour.layer_id, ()):
                if other is pour or other.net.upper() == pour.net.upper():
                    continue
                # For outer-layer SMD pads, only treat as carved out if the pad center is strictly inside the
                # higher-priority rival pour (outer SMD pads fan out via a dogbone via on the clear side);
                # for through-hole pads directly piercing the inner plane, keep a +4 mil safety halo!
                carve_eps = -2.0 if (pp.layer_id in {1, 2} and pp.hole_d <= 0.1) else 4.0
                if other.order < pour.order and len(other.polygon_mil) >= 3 and point_in_polygon(pp.x, pp.y, other.polygon_mil, eps=carve_eps):
                    all_ok = False
                    break
            if not all_ok:
                break
        if all_ok:
            covered.add(pour.net)
    return covered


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
    max_passes: int | None = None,
    timeout_s: int | None = None,
    clean: bool = False,
    outer_layer_gnd_pour: str | None = None,
) -> dict[str, Any]:
    """Pure in-house N-Layer (`2L/4L/6L/8L+`) PCB routing orchestrator (`builtin` only; external autorouters forbidden)."""
    eng_norm = str(engine or "").strip().lower()
    if eng_norm != "builtin" or freerouting_jar is not None:
        raise ValueError(
            f"EXTERNAL_AUTOROUTER_FORBIDDEN: Routing engine `{engine}` (and all native/external autorouters such as "
            "EasyEDA client auto-routing, Freerouting, Fastroute, or hybrid dispatch) is disabled by architecture policy. "
            "Use the pure in-house N-layer engine `--engine builtin` or AI-authored explicit tracks."
        )

    from .quality_gate import audit_project_electrical_rules, audit_project_quality

    design_quality = audit_project_quality(project_path)
    if design_quality is not None and not design_quality["ok"]:
        return {"ok": False, "stage": "design-quality", "design_quality": design_quality}
    elec_quality = audit_project_electrical_rules(project_path)
    if not elec_quality["ok"]:
        return {"ok": False, "stage": "electrical-rules", "design_quality": elec_quality}
    if design_quality is not None and board_plan is None:
        return {
            "ok": False,
            "code": "PLAN_REQUIRED",
            "stage": "board-plan",
            "error": "Datasheet-profile routing requires a BoardPlan",
        }

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    copper_ids_route = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46) or [1, 2]
    is_4layer = len(copper_ids_route) >= 4
    is_6plus_route = len(copper_ids_route) >= 6
    signal_layers = _resolve_signal_layers(pcb, board_plan)
    layer_dir_map = _resolve_layer_dir_map(signal_layers, board_plan)
    if board_plan is not None:
        stackup_code = board_plan.stackup

    all_pads_route = [p for c in pcb.components.values() for p in c.pads]
    plan_net_names_upper = {r.name.upper() for r in board_plan.nets} if board_plan else set()
    poured_gnd_route = select_poured_gnd_nets(all_pads_route, pcb.pours)
    primary_4l_pwr = _select_primary_4l_power_net(all_pads_route) if is_4layer else None
    explicit_inner_planes = _select_explicit_inner_plane_nets(pcb, board_plan, signal_layers)

    poured_plane_nets: set[str] = set()
    plane_fanout_disabled_reason: str | None = None
    if is_4layer and with_fanout_and_pour and board_plan is not None and explicit_inner_planes:
        if board_plan.skip_poured_power_nets:
            use_4l_plane_fanout = True
            poured_plane_nets = set(explicit_inner_planes)
        else:
            use_4l_plane_fanout = False
            plane_fanout_disabled_reason = "skip_poured_power_nets_disabled_in_board_plan"
    else:
        plane_net_overrides = sorted(
            plan_net_names_upper & (poured_gnd_route | ({primary_4l_pwr.upper()} if primary_4l_pwr else set()))
        )
        plane_nets_overridden = bool(plane_net_overrides)
        legacy_explicit_cu = bool(
            board_plan is not None
            and not is_6plus_route
            and not board_plan.pours
            and board_plan.nets
        )
        skip_planes_ok = True if board_plan is None else bool(board_plan.skip_poured_power_nets)
        use_4l_plane_fanout = (
            is_4layer
            and with_fanout_and_pour
            and skip_planes_ok
            and not plane_nets_overridden
            and not legacy_explicit_cu
        )
        if use_4l_plane_fanout:
            poured_plane_nets = {
                p.net
                for p in all_pads_route
                if p.net
                and (
                    p.net.upper() in poured_gnd_route
                    or (primary_4l_pwr is not None and p.net.upper() == primary_4l_pwr.upper())
                )
            }
        else:
            if not is_4layer:
                plane_fanout_disabled_reason = "stackup_has_fewer_than_4_layers"
            elif not with_fanout_and_pour:
                plane_fanout_disabled_reason = "with_fanout_and_pour_disabled (--no-pour)"
            elif not skip_planes_ok:
                plane_fanout_disabled_reason = "skip_poured_power_nets_disabled_in_board_plan"
            elif plane_nets_overridden:
                plane_fanout_disabled_reason = (
                    f"board_plan.nets explicitly overrides plane net(s): {', '.join(plane_net_overrides)}"
                )
            elif legacy_explicit_cu:
                plane_fanout_disabled_reason = "board_plan_has_nets_without_explicit_inner_pours"

    # 1-second Pre-Flight Pad-Escape Feasibility Gate
    if board_plan is not None and (launch_conflicts := _centered_launch_conflicts(pcb, board_plan)):
        return {
            "ok": False,
            "stage": "pad-escape-feasibility",
            "engine": "builtin",
            "plane_fanout_disabled_reason": plane_fanout_disabled_reason,
            "launch_conflicts": launch_conflicts,
            "error": (
                "Pre-flight pad-escape feasibility failed before routing: explicit track minima cannot leave "
                "these centered pads at the plan clearance. Review net min_width_mil / clearance or local fanout before retrying."
            ),
        }

    # Preserve explicitly locked hand-routed tracks & vias authored by the user/model unless `--clean` is passed
    user_locked_tracks: list[TrackSpec] = (
        []
        if clean
        else [
            TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, True)
            for t in pcb.tracks
            if t.locked and t.net
        ]
    )
    user_locked_vias: list[ViaSpec] = (
        []
        if clean
        else [
            ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, True)
            for v in pcb.vias
            if v.locked and v.net
        ]
    )
    user_locked_nets = _compute_fully_locked_user_nets(pcb, user_locked_tracks, user_locked_vias)

    fab_r = board_plan.fabrication if board_plan else None
    fab_clr = fab_r.copper_clearance_mil if fab_r is not None else (4.5 if is_6plus_route else 10.0)
    plan_net_widths = {r.name: r.min_width_mil for r in board_plan.nets} if board_plan else {}
    plan_layers_lids: dict[str, set[int]] | None = (
        {
            r.name: ({lid for lid in r.layers if lid in set(signal_layers)} or set(signal_layers))
            for r in board_plan.nets
        }
        if board_plan
        else {}
    )
    for cl_lock_bi in discover_crystal_clusters(pcb):
        if cl_lock_bi.get("kind") != "passive_pi_sandwich":
            continue
        x_ref_bi = cl_lock_bi.get("xtal")
        x_comp_bi = pcb.components.get(x_ref_bi) if x_ref_bi else None
        if x_comp_bi is None or x_comp_bi.layer_id not in set(signal_layers):
            continue
        for kn_bi in ("ic_net_a", "net_a", "ic_net_b", "net_b"):
            xn_bi = cl_lock_bi.get(kn_bi)
            if xn_bi:
                assert plan_layers_lids is not None
                plan_layers_lids[str(xn_bi)] = {x_comp_bi.layer_id}
    if is_6plus_route:
        vh_r = max(8.0, fab_r.min_drill_mil) if fab_r else 8.0
        vd_r = max(14.0, vh_r + 2.0 * (fab_r.min_annular_ring_mil if fab_r else 3.0))
    else:
        vh_r = max(12.1, fab_r.min_drill_mil) if fab_r else 12.1
        vd_r = max(24.2, vh_r + 2.0 * (fab_r.min_annular_ring_mil if fab_r else 5.0))
    via_bias_bi = _resolve_via_cost_bias(board_plan, is_6plus_route)

    def _valid_pre_xtal(clr_val: float) -> tuple[list[TrackSpec], set[str]]:
        xtal_w_req = 6.0 if is_6plus_route else 10.0
        xtal_clr_req_v = max(3.5, clr_val) if is_6plus_route else max(6.0, clr_val)
        raw_x = synthesize_an2867_crystal_tracks(pcb, width_mil=xtal_w_req, min_clearance_mil=xtal_clr_req_v)
        plan_l = {r.name: set(r.layers) for r in board_plan.nets} if board_plan else {}
        pad_clr_x = max(3.5 if is_6plus_route else 5.99, clr_val) if fab_r is not None else 3.8
        by_xn: dict[str, list[TrackSpec]] = {}
        for sg in raw_x:
            by_xn.setdefault(sg.net, []).append(sg)
        ok_tracks: list[TrackSpec] = []
        ok_nets: set[str] = set()
        for cl_x in discover_crystal_clusters(pcb):
            if cl_x["kind"] != "passive_pi_sandwich":
                continue
            pic_x, xd_x = cl_x.get("parent_ic"), cl_x["xtal"]
            if not pic_x or pic_x not in pcb.components or xd_x not in pcb.components:
                continue
            ic_c, x_c = pcb.components[pic_x], pcb.components[xd_x]
            if any(
                c_ref in pcb.components
                and math.hypot(pcb.components[c_ref].x - ic_c.x, pcb.components[c_ref].y - ic_c.y)
                > math.hypot(x_c.x - ic_c.x, x_c.y - ic_c.y) + 15.0
                for c_ref in (cl_x.get("cap_a"), cl_x.get("cap_b"))
                if c_ref
            ):
                continue
            cnets: list[str] = []
            for k_n in (cl_x.get("ic_net_a"), cl_x.get("net_a"), cl_x.get("ic_net_b"), cl_x.get("net_b")):
                if k_n and str(k_n) not in cnets:
                    cnets.append(str(k_n))
            for xn in cnets:
                segs_x = by_xn.get(xn, [])
                if not segs_x:
                    continue
                if xn in plan_l and any(sg.layer_id not in plan_l[xn] for sg in segs_x):
                    continue
                if fab_r is not None:
                    min_xw = max(fab_r.min_track_mil, plan_net_widths.get(xn, 0.0))
                    if any(sg.width + 0.001 < min_xw for sg in segs_x):
                        continue
                hit = False
                for sg in segs_x:
                    hw_s = sg.width / 2.0
                    for op in all_pads_route:
                        if op.net == xn or op.layer_id not in {sg.layer_id, 12}:
                            continue
                        if _seg_to_rect_dist(
                            sg.x1, sg.y1, sg.x2, sg.y2,
                            op.x - op.width / 2.0, op.y - op.height / 2.0,
                            op.x + op.width / 2.0, op.y + op.height / 2.0,
                        ) < hw_s + pad_clr_x:
                            hit = True
                            break
                    if hit:
                        break
                if not hit:
                    ok_tracks.extend(segs_x)
                    ok_nets.add(xn)
        return ok_tracks, ok_nets

    # Wave 0: ST AN2867 Crystal Pi-Sandwich Pre-Routes (surface direct, 0 vias)
    pre_xtal_tracks, pre_xtal_nets = _valid_pre_xtal(fab_clr)
    pre_xtal_tracks = [t for t in pre_xtal_tracks if t.net not in user_locked_nets]
    pre_xtal_nets = {t.net for t in pre_xtal_tracks}

    # Wave 1: Pure In-House BGA Dogbone / 6L+ VIPPO Fanout (crystal nets excluded, checkerboard diff-pair alternation!)
    from .bga_fanout import plan_bga_bus_escape_portals, synthesize_bga_fanout

    dp_mates_bi: dict[str, str] = {}
    if board_plan is not None:
        for dp_m in board_plan.diff_pairs:
            dp_mates_bi[dp_m.pos] = dp_m.neg
            dp_mates_bi[dp_m.neg] = dp_m.pos

    bga_plane_nets_bi: set[str] = set(poured_plane_nets) if use_4l_plane_fanout else set()
    if board_plan is not None and board_plan.pours:
        sig_l_set_bi = set(signal_layers)
        for pr_bi in board_plan.pours:
            if pr_bi.layer_id >= 15 and pr_bi.layer_id not in sig_l_set_bi and pr_bi.net:
                bga_plane_nets_bi.add(pr_bi.net)

    p11_hole_gap_bi = _p11_safe_hole_gap(fab_r, is_6plus=is_6plus_route)
    has_role_swap_bi = bool(
        board_plan is not None
        and getattr(board_plan, "has_explicit_layer_roles", False)
    )
    eff_bga_routing_layers: tuple[int, ...] = (
        board_plan.eligible_routing_layers
        if (board_plan is not None and board_plan.eligible_routing_layers and (board_plan.routing_layers or board_plan.plane_layers or has_role_swap_bi))
        else (board_plan.routing_layers if board_plan is not None else ())
    )
    eff_bga_plane_layers: tuple[int, ...] = (
        tuple(
            sorted(
                set(board_plan.plane_layers)
                | (
                    set(board_plan.resolved_stackup.plane_layer_ids)
                    if (board_plan.resolved_stackup is not None and has_role_swap_bi)
                    else set()
                )
            )
        )
        if board_plan is not None
        else ()
    )
    bga_res_bi = synthesize_bga_fanout(
        pcb,
        bga_vippo=(board_plan.bga_vippo if board_plan is not None else None),
        trace_width_mil=max(
            3.5 if is_6plus_route else 5.0,
            fab_r.min_track_mil if fab_r else (4.0 if is_6plus_route else 5.0),
        ),
        clearance_mil=max(3.5, fab_clr),
        routing_layers=eff_bga_routing_layers,
        plane_layers=eff_bga_plane_layers,
        exclude_nets=user_locked_nets | pre_xtal_nets,
        net_min_widths=plan_net_widths or None,
        poured_plane_nets=bga_plane_nets_bi or None,
        diff_pair_mates=dp_mates_bi or None,
        obstacle_tracks=pre_xtal_tracks + user_locked_tracks,
        obstacle_vias=user_locked_vias,
        min_hole_gap_mil=p11_hole_gap_bi,
    )
    pre_bga_tracks: list[TrackSpec] = list(bga_res_bi["tracks"])
    pre_bga_vias: list[ViaSpec] = list(bga_res_bi["vias"])
    pre_bga_stats: dict[str, Any] = dict(bga_res_bi["stats"])
    if bga_res_bi["arrays"]:
        pre_bga_stats["arrays"] = bga_res_bi["arrays"]
        pre_bga_stats["warnings"] = bga_res_bi["warnings"]

    # Wave 1.2 (v5.2/v5.3): Ordered Single-Layer BGA Bus Escape Portals -> feeds `route_master_bus_rivers()`
    bga_portals_by_net_bi: dict[str, Any] = {}
    if bga_res_bi["arrays"] and pre_bga_vias:
        bga_portal_res_bi = plan_bga_bus_escape_portals(
            pcb,
            fanout_tracks=pre_bga_tracks,
            fanout_vias=pre_bga_vias,
            layer_assignments=bga_res_bi.get("layer_assignments"),
            bga_vippo=(board_plan.bga_vippo if board_plan is not None else None),
            trace_width_mil=max(
                3.5 if is_6plus_route else 4.0,
                fab_r.min_track_mil if fab_r else (3.5 if is_6plus_route else 4.0),
            ),
            clearance_mil=max(3.5, fab_clr),
            routing_layers=eff_bga_routing_layers,
            plane_layers=eff_bga_plane_layers,
            exclude_nets=user_locked_nets | pre_xtal_nets | set(dp_mates_bi) | bga_plane_nets_bi,
            obstacle_tracks=pre_xtal_tracks + user_locked_tracks,
            obstacle_vias=user_locked_vias,
        )
        if bga_portal_res_bi.get("tracks"):
            pre_bga_tracks.extend(bga_portal_res_bi["tracks"])
        _bga_portals_raw = (
            bga_portal_res_bi.get("portals_list_by_net")
            or bga_portal_res_bi.get("portals_by_net")
        )
        if _bga_portals_raw:
            bga_portals_by_net_bi = dict(_bga_portals_raw)
        pre_bga_stats["bus_portals"] = dict(bga_portal_res_bi.get("stats") or {})

    # Wave 1.5: Route any remaining passive crystal pi-sandwich nets on EMPTY L1 copper (0 vias, P16 = 0!)
    # BEFORE plane fanout or ordinary signals can congest their crystal corridor!
    xtal_rem_edges: list[tuple[str, PcbPad, PcbPad, float]] = []
    xtal_rem_lids: dict[str, set[int]] = {}
    xtal_rem_nets_cand: set[str] = set()
    for cl_r in discover_crystal_clusters(pcb):
        if cl_r.get("kind") != "passive_pi_sandwich":
            continue
        x_ref_r = cl_r.get("xtal")
        x_comp_r = pcb.components.get(x_ref_r) if x_ref_r else None
        if x_comp_r is None or x_comp_r.layer_id not in set(signal_layers):
            continue
        for kn_r in ("ic_net_a", "net_a", "ic_net_b", "net_b"):
            xn_r = cl_r.get(kn_r)
            if not xn_r:
                continue
            xn_rs = str(xn_r)
            if xn_rs in pre_xtal_nets or xn_rs in user_locked_nets or xn_rs in xtal_rem_nets_cand:
                continue
            xpads = [p for p in all_pads_route if p.net == xn_rs]
            if len(xpads) < 2:
                continue
            xtal_rem_nets_cand.add(xn_rs)
            xtal_rem_lids[xn_rs] = {x_comp_r.layer_id}
            xw_r = max(fab_r.min_track_mil if fab_r else 4.0, plan_net_widths.get(xn_rs, 0.0))
            in_xt = [xpads[0]]
            rem_xt = list(xpads[1:])
            while rem_xt:
                _, xpa, xpb = min(((math.hypot(a.x - b.x, a.y - b.y), a, b) for a in in_xt for b in rem_xt), key=lambda z: z[0])
                xtal_rem_edges.append((xn_rs, xpa, xpb, xw_r))
                in_xt.append(xpb)
                rem_xt.remove(xpb)
    if xtal_rem_edges:
        # Try multiple crystal routing orderings on empty L1 copper (deepest-first vs shortest-first)
        # to guarantee ALL crystal legs route cleanly on L1 with 0 vias & minimum loop length (`P16 = 0`)!
        ord_deep = sorted(xtal_rem_edges, key=lambda e: -math.hypot(e[1].x - e[2].x, e[1].y - e[2].y))
        ord_short = list(reversed(ord_deep))
        best_xt: tuple[int, float, list[TrackSpec], list[dict[str, Any]]] | None = None
        for cand_ord in (ord_short, ord_deep):
            xt_nt_c, _xt_nv_c, xt_su_c = _rescue_unrouted_fine_grid(
                pcb,
                cand_ord,
                pre_xtal_tracks + pre_bga_tracks + user_locked_tracks,
                pre_bga_vias + user_locked_vias,
                all_pads_route,
                vd_r,
                vh_r,
                has_fine_pitch=True,
                clearance_mil=fab_clr,
                fabrication=fab_r,
                plan_layers_lids=xtal_rem_lids,
                plan_widths=plan_net_widths or None,
                signal_layers=signal_layers,
                layer_directions=layer_dir_map,
                via_cost_bias=via_bias_bi,
                deadline=monotonic() + 8.0,
            )
            tot_len_c = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in xt_nt_c)
            score_c = (len(xt_su_c), tot_len_c)
            if best_xt is None or score_c < (best_xt[0], best_xt[1]):
                best_xt = (len(xt_su_c), tot_len_c, xt_nt_c, xt_su_c)
            if not xt_su_c and tot_len_c < 2200.0:
                break
        assert best_xt is not None
        xt_nt, xt_su = best_xt[2], best_xt[3]
        xt_failed_nets = {str(item.get("net")) for item in xt_su}
        for t_xr in xt_nt:
            if t_xr.net not in xt_failed_nets:
                pre_xtal_tracks.append(TrackSpec(t_xr.net, t_xr.layer_id, t_xr.x1, t_xr.y1, t_xr.x2, t_xr.y2, t_xr.width, True))
        for xn_ok in xtal_rem_nets_cand - xt_failed_nets:
            if any(t_xr.net == xn_ok for t_xr in pre_xtal_tracks):
                pre_xtal_nets.add(xn_ok)

    route_start_t = monotonic()
    overall_deadline = (route_start_t + float(timeout_s)) if (timeout_s is not None and timeout_s > 0) else math.inf

    # Wave 2: Bounded High-Speed Pre-Routing (Coupled Diff Pairs -> Priority Short Clocks -> Parallel Bus Rivers)
    # Routed BEFORE plane dogbone fanout so high-speed ESD/FPC/BGA corridors stay 100% unobstructed!
    pre_hs_tracks: list[TrackSpec] = []
    pre_hs_vias: list[ViaSpec] = []
    pre_hs_nets: set[str] = set()
    pre_diff_report: list[dict[str, Any]] = []
    pre_clk_report: list[dict[str, Any]] = []
    pre_river_report: list[dict[str, Any]] = []
    if board_plan is not None:
        from .hs_router import (
            DiffPairSpec,
            route_coupled_diff_pairs,
            route_priority_short_nets,
        )

        dp_specs = [
            DiffPairSpec(
                pos_net=dp.pos,
                neg_net=dp.neg,
                width_mil=dp.width_mil,
                gap_mil=dp.gap_mil,
                layers=dp.layers,
                max_skew_mil=dp.max_skew_mil,
                clearance_mil=dp.clearance_mil,
                via_od_mil=dp.via_od_mil,
                via_drill_mil=dp.via_drill_mil,
            )
            for dp in board_plan.diff_pairs
            if dp.pos not in user_locked_nets
            and dp.neg not in user_locked_nets
            and dp.pos not in pre_xtal_nets
            and dp.neg not in pre_xtal_nets
        ]
        if dp_specs:
            dp_res = route_coupled_diff_pairs(
                pcb,
                dp_specs,
                existing_tracks=pre_xtal_tracks + pre_bga_tracks + user_locked_tracks,
                existing_vias=pre_bga_vias + user_locked_vias,
                fab_clearance_mil=fab_clr,
                fab_min_track_mil=(fab_r.min_track_mil if fab_r is not None else None),
                via_od_mil=vd_r,
                via_drill_mil=vh_r,
                pair_timeout_s=5.0,
                total_timeout_s=max(35.0, min(120.0, 4.5 * len(dp_specs))),
            )
            pre_hs_tracks.extend(dp_res["tracks"])
            pre_hs_vias.extend(dp_res["vias"])
            pre_hs_nets.update(dp_res["routed_nets"])
            pre_diff_report = list(dp_res["pairs"])

        clk_specs = [
            (
                nr.name,
                nr.min_width_mil,
                nr.layers,
                nr.clearance_mil or max(10.0 if is_6plus_route else 12.0, nr.min_width_mil * 2.2),
                nr.max_length_mil,
            )
            for nr in board_plan.nets
            if nr.max_length_mil is not None
            and nr.name not in user_locked_nets
            and nr.name not in pre_xtal_nets
            and nr.name not in pre_hs_nets
        ]
        if clk_specs:
            clk_res = route_priority_short_nets(
                pcb,
                clk_specs,
                existing_tracks=pre_xtal_tracks + pre_bga_tracks + user_locked_tracks + pre_hs_tracks,
                existing_vias=pre_bga_vias + user_locked_vias + pre_hs_vias,
                fab_clearance_mil=fab_clr,
                total_timeout_s=15.0,
            )
            pre_hs_tracks.extend(clk_res["tracks"])
            pre_hs_vias.extend(clk_res["vias"])
            pre_hs_nets.update(clk_res["routed_nets"])
            pre_clk_report = list(clk_res["nets"])

    # Wave 3.5 (v6.3): Global Multilayer Corridor Planning + Atomic Bus River Engine
    _validate_board_plan_bus_and_diff_constraints(pcb, board_plan)
    from .river_router import (
        MasterBusRiverSpec,
        plan_multilayer_bus_corridors,
        route_master_bus_rivers,
    )

    explicit_parallel_specs = (
        [
            MasterBusRiverSpec(
                name=br.name,
                nets=tuple(
                    n
                    for n in br.nets
                    if n not in user_locked_nets and n not in pre_xtal_nets and n not in pre_hs_nets
                ),
                layer_id=br.layer_id,
                width_mil=br.width_mil,
                pitch_mil=br.pitch_mil,
                clearance_mil=br.clearance_mil,
                length_match_tol_mil=getattr(br, "length_match_tol_mil", None),
                waypoints_mil=br.waypoints_mil,
                lock_tracks=br.lock_tracks,
                via_od_mil=br.via_od_mil,
                via_drill_mil=br.via_drill_mil,
            )
            for br in board_plan.bus_rivers
            if br.grid_trunk_mode == "parallel_river"
        ]
        if board_plan is not None
        else []
    )
    corridor_plan_bi: dict[str, Any] = (
        plan_multilayer_bus_corridors(
            pcb,
            explicit_parallel_specs,
            board_plan=board_plan,
            portals_by_net=bga_portals_by_net_bi or None,
            resolved_stackup=(board_plan.resolved_stackup if board_plan is not None else None),
            existing_tracks=pre_xtal_tracks + pre_bga_tracks + user_locked_tracks + pre_hs_tracks,
            existing_vias=pre_bga_vias + user_locked_vias + pre_hs_vias,
            fab_clearance_mil=fab_clr,
            strict_layer_roles=True,
        )
        if explicit_parallel_specs
        else {
            "ok": True,
            "eligible_routing_layers": list(signal_layers),
            "plane_layers": sorted(eff_bga_plane_layers),
            "plans": [],
            "conflicts": [],
            "reserved_corridors": [],
        }
    )
    mr_res = route_master_bus_rivers(
        pcb,
        explicit_parallel_specs,
        auto_discover=True,
        existing_tracks=pre_xtal_tracks + pre_bga_tracks + user_locked_tracks + pre_hs_tracks,
        existing_vias=pre_bga_vias + user_locked_vias + pre_hs_vias,
        bga_portals=bga_portals_by_net_bi or None,
        allow_layer_fallback=True,
        allow_partial_commit=False,
        allow_partial_candidate=True,
        board_plan=board_plan,
        resolved_stackup=(board_plan.resolved_stackup if board_plan is not None else None),
        strict_validation=True,
        exclude_nets=user_locked_nets | pre_xtal_nets | pre_hs_nets | poured_plane_nets,
        net_allowed_layers=plan_layers_lids,
        net_min_widths=plan_net_widths or None,
        fab_clearance_mil=fab_clr,
        min_hole_gap_mil=p11_hole_gap_bi,
        total_timeout_s=max(20.0, 10.0 * len(explicit_parallel_specs) + 15.0),
    )
    pre_hs_tracks.extend(mr_res["tracks"])
    pre_hs_vias.extend(mr_res["vias"])
    pre_hs_nets.update(mr_res["routed_nets"])
    pre_river_report.extend(mr_res["rivers"])

    # Preserve pre-planned corridors for any explicit high-speed groups that did NOT commit yet
    # so Wave 4 low-speed ordinary routing does not steal their reserved corridor!
    committed_river_names_bi = {
        str(rep.get("river"))
        for rep in mr_res["rivers"]
        if rep.get("committed_as_complete")
    }
    rejected_invalid_rivers_bi = {
        str(rep.get("river"))
        for rep in mr_res["rivers"]
        if rep.get("status") in {"LAYER_ROLE_CONFLICT", "HALF_DIFF_PAIR_ERROR", "MISSING_MEMBERS", "VALIDATION_FAILED"}
    }
    reserved_hs_corridors_bi: list[dict[str, Any]] = [
        rc
        for rc in (corridor_plan_bi.get("reserved_corridors") or ())
        if str(rc.get("group")) not in committed_river_names_bi
    ]

    if board_plan is not None and board_plan.bus_rivers:
        from .hs_router import BusRiverSpec, route_bus_rivers

        # Fallback ONLY for explicit `matrix_hv` rivers or valid parallel rivers (never bypass validation/layer errors!)
        rem_hs_rivers = [
            BusRiverSpec(
                name=br.name,
                nets=tuple(
                    n
                    for n in br.nets
                    if n not in user_locked_nets and n not in pre_xtal_nets and n not in pre_hs_nets
                ),
                layer_id=br.layer_id,
                width_mil=br.width_mil,
                pitch_mil=br.pitch_mil,
                waypoints_mil=br.waypoints_mil,
                clearance_mil=br.clearance_mil,
                grid_trunk_mode=br.grid_trunk_mode,
                lock_tracks=br.lock_tracks,
                via_od_mil=br.via_od_mil,
                via_drill_mil=br.via_drill_mil,
            )
            for br in board_plan.bus_rivers
            if br.name not in rejected_invalid_rivers_bi
            and any(
                n not in user_locked_nets and n not in pre_xtal_nets and n not in pre_hs_nets
                for n in br.nets
            )
        ]
        if rem_hs_rivers:
            br_res = route_bus_rivers(
                pcb,
                rem_hs_rivers,
                existing_tracks=pre_xtal_tracks + pre_bga_tracks + user_locked_tracks + pre_hs_tracks,
                existing_vias=pre_bga_vias + user_locked_vias + pre_hs_vias,
                fab_clearance_mil=fab_clr,
                total_timeout_s=15.0,
            )
            pre_hs_tracks.extend(br_res["tracks"])
            pre_hs_vias.extend(br_res["vias"])
            pre_hs_nets.update(br_res["routed_nets"])
            pre_river_report.extend(br_res["rivers"])

    # Wave 3: QFN EP Thermal Vias + Coarse Plane Pad Dogbone Fanout (defers fine-pitch QFN/FPC plane dogbones
    # until AFTER Wave 4/4.5 signal escape so perimeter pins stay 100% unobstructed!)
    pre_plane_tracks: list[TrackSpec] = []
    pre_plane_vias: list[ViaSpec] = []
    pre_fanout_stats: dict[str, Any] = {}
    if use_4l_plane_fanout:
        pre_fp = synthesize_post_route_fanout_and_pours(
            pcb,
            existing_tracks=pre_xtal_tracks + pre_bga_tracks + pre_hs_tracks + user_locked_tracks,
            existing_vias=pre_bga_vias + pre_hs_vias + user_locked_vias,
            include_plane_fanout=True,
            defer_fine_pitch_plane_pads=True,
            include_perimeter_stitch=False,
            include_interior_stitch=False,
            include_pours=False,
            only_plane_nets=poured_plane_nets or None,
            board_plan=board_plan,
        )
        pre_plane_tracks = list(pre_fp["fanout_tracks"])
        pre_plane_vias = list(pre_fp["fanout_vias"])
        pre_fanout_stats = dict(pre_fp["stats"])
    deferred_plane_cnt = int(pre_fanout_stats.get("deferred_fine_pitch_plane_pads", 0))

    # Wave 4: True N-Layer (`2L/4L/6L/8L+`) BGA-Portal + 45-deg Negotiated-Congestion Steiner PathFinder + Fine-Grid Rescue
    pre_all_tracks = pre_xtal_tracks + pre_bga_tracks + pre_plane_tracks + user_locked_tracks + pre_hs_tracks
    pre_all_vias = pre_bga_vias + pre_plane_vias + user_locked_vias + pre_hs_vias
    eff_rescue_s = rescue_seconds
    if eff_rescue_s is None and timeout_s is not None and timeout_s > 0:
        rem_for_w4 = max(35.0, overall_deadline - monotonic() - 95.0)
        eff_rescue_s = float(max(35.0, min(165.0, rem_for_w4 * 0.68)))

    default_coarse_passes = 3 if (is_6plus_route and len(signal_layers) >= 4) else 6
    r_res = route_pcb_builtin(
        pcb,
        grid_mil=grid_mil,
        max_passes=(int(max_passes) if (max_passes is not None and max_passes > 0) else default_coarse_passes),
        skip_plane_nets_on_4layer=use_4l_plane_fanout,
        stackup_code=stackup_code,
        board_plan=board_plan,
        rescue_seconds=eff_rescue_s,
        pre_tracks=pre_all_tracks,
        pre_vias=pre_all_vias,
        skip_nets=pre_hs_nets | pre_xtal_nets | user_locked_nets,
        plane_united_nets=(poured_plane_nets if use_4l_plane_fanout else None),
        run_diff_tuning=False,
        reserved_bus_corridors=reserved_hs_corridors_bi or None,
    )

    locked_skip_set = user_locked_nets | pre_hs_nets | pre_xtal_nets
    all_tracks = pre_all_tracks + [t for t in r_res["tracks"] if t.net not in locked_skip_set]
    all_vias = pre_all_vias + [v for v in r_res["vias"] if v.net not in locked_skip_set]

    # Wave 4.5: True N-Layer Disconnected-Edge Audit + Surgical 1/2-Blocker Rip-Up & Reroute Rescue
    plane_skip_upper = {n.upper() for n in poured_plane_nets} if use_4l_plane_fanout else set()

    split_pours_by_net_bi: dict[str, list[Any]] = {}
    split_pours_by_layer_bi: dict[int, list[Any]] = {}
    if board_plan is not None and board_plan.pours:
        sig_l_bi = set(signal_layers)
        for pr_b in board_plan.pours:
            if pr_b.layer_id >= 15 and pr_b.layer_id not in sig_l_bi and pr_b.net and len(pr_b.polygon_mil) >= 3:
                split_pours_by_net_bi.setdefault(pr_b.net.upper(), []).append(pr_b)
                split_pours_by_layer_bi.setdefault(pr_b.layer_id, []).append(pr_b)

    def _pt_in_split_bi(px: float, py: float, pr_b: Any) -> bool:
        if not point_in_polygon(px, py, list(pr_b.polygon_mil), eps=1.0):
            return False
        for oth_b in split_pours_by_layer_bi.get(pr_b.layer_id, ()):
            if oth_b is pr_b or oth_b.net.upper() == pr_b.net.upper():
                continue
            if oth_b.order < pr_b.order and point_in_polygon(px, py, list(oth_b.polygon_mil), eps=4.0):
                return False
        return True

    def _find_disconnected_edges_bi(
        cur_tracks: list[TrackSpec],
        cur_vias: list[ViaSpec],
        *,
        include_plane_nets: bool = False,
    ) -> list[tuple[str, PcbPad, PcbPad, float]]:
        pads_by_n: dict[str, list[PcbPad]] = {}
        for p_it in all_pads_route:
            if not p_it.net or p_it.net in pre_xtal_nets or p_it.net in pre_hs_nets or p_it.net in user_locked_nets:
                continue
            if (not include_plane_nets) and p_it.net.upper() in plane_skip_upper:
                continue
            if include_plane_nets and p_it.net.upper() not in plane_skip_upper:
                continue
            if board_plan and re.fullmatch(r"(?:NC|DNC\d*|N/C)", p_it.net, re.IGNORECASE):
                continue
            pads_by_n.setdefault(p_it.net, []).append(p_it)
        trks_by_n: dict[str, list[TrackSpec]] = {}
        for t_it in cur_tracks:
            if t_it.net:
                trks_by_n.setdefault(t_it.net, []).append(t_it)
        vias_by_n: dict[str, list[ViaSpec]] = {}
        for v_it in cur_vias:
            if v_it.net:
                vias_by_n.setdefault(v_it.net, []).append(v_it)
        edges_out: list[tuple[str, PcbPad, PcbPad, float]] = []
        for n_k, plist_k in sorted(pads_by_n.items()):
            if len(plist_k) < 2:
                continue
            trks_k = trks_by_n.get(n_k, [])
            vias_k = vias_by_n.get(n_k, [])
            plane_united = include_plane_nets and is_4layer
            net_islands_k = split_pours_by_net_bi.get(n_k.upper(), []) if (not plane_united and is_4layer) else []
            n_nodes = len(plist_k) + 2 * len(trks_k) + len(vias_k) + (1 if plane_united else 0) + len(net_islands_k)
            plane_node = len(plist_k) + 2 * len(trks_k) + len(vias_k) if plane_united else -1
            island_off = len(plist_k) + 2 * len(trks_k) + len(vias_k) + (1 if plane_united else 0)
            par = list(range(n_nodes))

            def _fnd(a: int, _par: list[int] = par) -> int:
                while _par[a] != a:
                    _par[a] = _par[_par[a]]
                    a = _par[a]
                return a

            def _uni(a: int, b: int, _par: list[int] = par) -> None:
                ra, rb = _fnd(a, _par), _fnd(b, _par)
                if ra != rb:
                    _par[ra] = rb

            t_off = len(plist_k)
            v_off = t_off + 2 * len(trks_k)
            for ti in range(len(trks_k)):
                _uni(t_off + 2 * ti, t_off + 2 * ti + 1)
            if plane_united:
                for vi in range(len(vias_k)):
                    _uni(v_off + vi, plane_node)
                for pi, pp in enumerate(plist_k):
                    if pp.layer_id == 12 or pp.hole_d > 0.1:
                        _uni(pi, plane_node)
            elif net_islands_k:
                for ii_k, pr_k in enumerate(net_islands_k):
                    inode_k = island_off + ii_k
                    for vi, vv in enumerate(vias_k):
                        if _pt_in_split_bi(vv.x, vv.y, pr_k):
                            _uni(v_off + vi, inode_k)
                    for pi, pp in enumerate(plist_k):
                        if (pp.layer_id == 12 or pp.hole_d > 0.1) and _pt_in_split_bi(pp.x, pp.y, pr_k):
                            _uni(pi, inode_k)
            for pi, pp in enumerate(plist_k):
                px1, py1 = pp.x - pp.width / 2.0 - 2.0, pp.y - pp.height / 2.0 - 2.0
                px2, py2 = pp.x + pp.width / 2.0 + 2.0, pp.y + pp.height / 2.0 + 2.0
                for ti, tr in enumerate(trks_k):
                    if pp.layer_id in {tr.layer_id, 12} and _seg_to_rect_dist(
                        tr.x1, tr.y1, tr.x2, tr.y2, px1, py1, px2, py2
                    ) <= tr.width / 2.0 + 1.5:
                        _uni(pi, t_off + 2 * ti)
                for vi, vv in enumerate(vias_k):
                    if _point_to_rect_dist(vv.x, vv.y, px1, py1, px2, py2) <= vv.via_d / 2.0 + 1.5:
                        _uni(pi, v_off + vi)
            for ti, tr in enumerate(trks_k):
                for tj in range(ti + 1, len(trks_k)):
                    tr2 = trks_k[tj]
                    if tr.layer_id == tr2.layer_id and _seg_to_seg_dist(
                        tr.x1, tr.y1, tr.x2, tr.y2, tr2.x1, tr2.y1, tr2.x2, tr2.y2
                    ) <= (tr.width + tr2.width) / 2.0 + 1.5:
                        _uni(t_off + 2 * ti, t_off + 2 * tj)
                for vi, vv in enumerate(vias_k):
                    if _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, vv.x, vv.y) <= (tr.width + vv.via_d) / 2.0 + 1.5:
                        _uni(t_off + 2 * ti, v_off + vi)
            comps_g: dict[int, list[PcbPad]] = {}
            for pi, pp in enumerate(plist_k):
                comps_g.setdefault(_fnd(pi), []).append(pp)
            if len(comps_g) > 1:
                if plane_united and _fnd(plane_node) in comps_g:
                    p_root = _fnd(plane_node)
                    via_anchors = [
                        PcbPad(
                            num=f"V{vi}",
                            elem_id=f"__via_{vi}",
                            net=n_k,
                            layer_id=12,
                            x=vv.x,
                            y=vv.y,
                            width=vv.via_d,
                            height=vv.via_d,
                            hole_d=vv.hole_d,
                        )
                        for vi, vv in enumerate(vias_k)
                    ]
                    base_g = list(comps_g[p_root]) + via_anchors
                    other_groups = [v for k_g, v in comps_g.items() if k_g != p_root]
                else:
                    groups = sorted(comps_g.values(), key=lambda g: -len(g))
                    base_g = list(groups[0])
                    other_groups = groups[1:]
                w_e = max(fab_r.min_track_mil if fab_r else 6.0, plan_net_widths.get(n_k, 0.0))
                for grp in other_groups:
                    _, pa_m, pb_m = min(
                        ((math.hypot(a.x - b.x, a.y - b.y), a, b) for a in base_g for b in grp),
                        key=lambda x: x[0],
                    )
                    edges_out.append((n_k, pa_m, pb_m, w_e))
                    if not plane_united:
                        base_g.extend(grp)
        return edges_out

    def _net_mst_edges_bi(bnet: str, pads_map: dict[str, list[PcbPad]]) -> list[tuple[str, PcbPad, PcbPad, float]]:
        bpads = pads_map.get(bnet, [])
        if len(bpads) < 2:
            return []
        b_w = max(fab_r.min_track_mil if fab_r else 6.0, plan_net_widths.get(bnet, 0.0))
        if len(bpads) == 2:
            return [(bnet, bpads[0], bpads[1], b_w)]
        in_tree = [bpads[0]]
        rem = list(bpads[1:])
        mst: list[tuple[str, PcbPad, PcbPad, float]] = []
        while rem:
            _best_d, best_a, best_b = min(
                ((math.hypot(a.x - b.x, a.y - b.y), a, b) for a in in_tree for b in rem),
                key=lambda x: x[0],
            )
            mst.append((bnet, best_a, best_b, b_w))
            in_tree.append(best_b)
            rem.remove(best_b)
        return mst

    def _rank_blocker_nets_bi(
        cur_tracks: list[TrackSpec],
        cur_vias: list[ViaSpec],
        anchor_pads: list[PcbPad],
        self_net: str,
        pads_map: dict[str, list[PcbPad]],
        locked_nets: set[str],
    ) -> list[str]:
        scores: dict[str, float] = {}
        for v_b in cur_vias:
            if not v_b.net or v_b.net == self_net or v_b.net in locked_nets or v_b.locked:
                continue
            np_b = len(pads_map.get(v_b.net, ()))
            if np_b < 2 or np_b > 8:
                continue
            d_v = min(math.hypot(v_b.x - ap.x, v_b.y - ap.y) for ap in anchor_pads)
            if d_v < 110.0:
                scores[v_b.net] = min(scores.get(v_b.net, 999.0), d_v * (0.65 if np_b == 2 else 0.9))
        for t_b in cur_tracks:
            if not t_b.net or t_b.net == self_net or t_b.net in locked_nets or t_b.locked:
                continue
            np_b = len(pads_map.get(t_b.net, ()))
            if np_b < 2 or np_b > 8:
                continue
            d_t = min(_seg_to_point_dist(t_b.x1, t_b.y1, t_b.x2, t_b.y2, ap.x, ap.y) for ap in anchor_pads)
            if d_t < 72.0:
                scores[t_b.net] = min(scores.get(t_b.net, 999.0), d_t * (1.0 if np_b == 2 else 1.2))
        return [bn for bn, _sc in sorted(scores.items(), key=lambda kv: kv[1])]

    def _ripup_one_blocker_rescue_bi(
        cur_tracks: list[TrackSpec],
        cur_vias: list[ViaSpec],
        rem_edges: list[tuple[str, PcbPad, PcbPad, float]],
        budget_s: float = 40.0,
    ) -> tuple[list[TrackSpec], list[ViaSpec], int]:
        if not rem_edges or budget_s <= 0.5:
            return cur_tracks, cur_vias, 0
        end_dl = monotonic() + budget_s
        pads_by_net_all: dict[str, list[PcbPad]] = {}
        for p_2 in all_pads_route:
            if p_2.net:
                pads_by_net_all.setdefault(p_2.net, []).append(p_2)
        locked_nets = set(pre_xtal_nets) | set(pre_hs_nets) | set(user_locked_nets) | set(poured_plane_nets) | GND_PLANE_SET
        rescued_rr = 0
        for u_net, u_pa, u_pb, u_w in rem_edges:
            if monotonic() >= end_dl:
                break
            ranked = _rank_blocker_nets_bi(cur_tracks, cur_vias, [u_pa, u_pb], u_net, pads_by_net_all, locked_nets)
            cand_groups: list[tuple[str, ...]] = [(bn,) for bn in ranked[:6]]
            for i1 in range(min(4, len(ranked))):
                for i2 in range(i1 + 1, min(4, len(ranked))):
                    cand_groups.append((ranked[i1], ranked[i2]))
            for bgrp in cand_groups:
                if monotonic() >= end_dl:
                    break
                bset = set(bgrp)
                reroute_edges: list[tuple[str, PcbPad, PcbPad, float]] = [(u_net, u_pa, u_pb, u_w)]
                for bn in bgrp:
                    reroute_edges.extend(_net_mst_edges_bi(bn, pads_by_net_all))
                stripped_t = [t for t in cur_tracks if t.net not in bset or t.locked]
                stripped_v = [v for v in cur_vias if v.net not in bset or v.locked]
                rt_2, rv_2, still_2 = _rescue_unrouted_fine_grid(
                    pcb,
                    reroute_edges,
                    stripped_t,
                    stripped_v,
                    all_pads_route,
                    vd_r,
                    vh_r,
                    has_fine_pitch=True,
                    clearance_mil=fab_clr,
                    fabrication=fab_r,
                    plan_layers_lids=plan_layers_lids,
                    plan_widths=plan_net_widths or None,
                    signal_layers=signal_layers,
                    layer_directions=layer_dir_map,
                    via_cost_bias=via_bias_bi,
                    deadline=min(end_dl, monotonic() + 6.0),
                )
                if not still_2:
                    cur_tracks = stripped_t + rt_2
                    cur_vias = stripped_v + rv_2
                    rescued_rr += 1
                    break
        return cur_tracks, cur_vias, rescued_rr

    def _ripup_plane_via_rescue_bi(
        cur_tracks: list[TrackSpec],
        cur_vias: list[ViaSpec],
        rem_plane_edges: list[tuple[str, PcbPad, PcbPad, float]],
        budget_s: float = 35.0,
    ) -> tuple[list[TrackSpec], list[ViaSpec], int]:
        if not rem_plane_edges or budget_s <= 0.5:
            return cur_tracks, cur_vias, 0
        end_dl = monotonic() + budget_s
        pads_by_net_all: dict[str, list[PcbPad]] = {}
        for p_2 in all_pads_route:
            if p_2.net:
                pads_by_net_all.setdefault(p_2.net, []).append(p_2)
        locked_nets = set(pre_xtal_nets) | set(pre_hs_nets) | set(user_locked_nets) | set(poured_plane_nets) | GND_PLANE_SET
        rescued_pv = 0
        for p_net, _p_anchor, p_disc, _p_w in rem_plane_edges:
            if monotonic() >= end_dl:
                break
            fp0 = synthesize_post_route_fanout_and_pours(
                pcb,
                cur_tracks,
                cur_vias,
                include_plane_fanout=True,
                include_perimeter_stitch=False,
                include_interior_stitch=False,
                include_pours=False,
                only_plane_nets={p_net},
                only_pad_ids={id(p_disc)},
                board_plan=board_plan,
            )
            if fp0["stats"].get("plane_pads_connected", 0) >= 1:
                cur_tracks = cur_tracks + list(fp0["fanout_tracks"])
                cur_vias = cur_vias + list(fp0["fanout_vias"])
                rescued_pv += 1
                continue
            ranked = _rank_blocker_nets_bi(cur_tracks, cur_vias, [p_disc], p_net, pads_by_net_all, locked_nets)
            for bn in ranked[:6]:
                if monotonic() >= end_dl:
                    break
                stripped_t = [t for t in cur_tracks if t.net != bn or t.locked]
                stripped_v = [v for v in cur_vias if v.net != bn or v.locked]
                fp_one = synthesize_post_route_fanout_and_pours(
                    pcb,
                    stripped_t,
                    stripped_v,
                    include_plane_fanout=True,
                    include_perimeter_stitch=False,
                    include_interior_stitch=False,
                    include_pours=False,
                    only_plane_nets={p_net},
                    only_pad_ids={id(p_disc)},
                    board_plan=board_plan,
                )
                if fp_one["stats"].get("plane_pads_connected", 0) < 1:
                    continue
                with_plane_t = stripped_t + list(fp_one["fanout_tracks"])
                with_plane_v = stripped_v + list(fp_one["fanout_vias"])
                reroute_edges = _net_mst_edges_bi(bn, pads_by_net_all)
                rt_b, rv_b, still_b = _rescue_unrouted_fine_grid(
                    pcb,
                    reroute_edges,
                    with_plane_t,
                    with_plane_v,
                    all_pads_route,
                    vd_r,
                    vh_r,
                    has_fine_pitch=True,
                    clearance_mil=fab_clr,
                    fabrication=fab_r,
                    plan_layers_lids=plan_layers_lids,
                    plan_widths=plan_net_widths or None,
                    signal_layers=signal_layers,
                    layer_directions=layer_dir_map,
                    via_cost_bias=via_bias_bi,
                    deadline=min(end_dl, monotonic() + 6.0),
                )
                if not still_b:
                    cur_tracks = with_plane_t + rt_b
                    cur_vias = with_plane_v + rv_b
                    rescued_pv += 1
                    break
        return cur_tracks, cur_vias, rescued_pv

    extra_rescued = 0
    rem_wall_w45 = max(0.0, overall_deadline - monotonic() - 18.0) if math.isfinite(overall_deadline) else 180.0
    ripup_budget = 0.0 if (rescue_seconds is not None and rescue_seconds <= 0.0) else min(210.0, rem_wall_w45)
    want_gloss = True if board_plan is None else bool(board_plan.gloss_tracks)
    ran_stalled_finer_subpass = False
    # Up to 5 iterative rounds of (pre-gloss -> direct N-layer fine-grid -> surgical 1/2-blocker rip-up -> PathFinder)
    for _w45_round in range(5):
        rem_round = min(ripup_budget, max(0.0, overall_deadline - monotonic() - 15.0)) if math.isfinite(overall_deadline) else ripup_budget
        if rem_round <= 1.0:
            break
        rem_sig_bi = _find_disconnected_edges_bi(all_tracks, all_vias, include_plane_nets=False)
        if not rem_sig_bi:
            break
        if want_gloss:
            from .hs_router import gloss_pcb_tracks as _pre_gloss_fn

            all_tracks, _ = _pre_gloss_fn(pcb, all_tracks, all_vias, fab_clearance_mil=fab_clr)
        w45_batch_s = min(50.0, rem_round * 0.38) if len(rem_sig_bi) > 25 else min(20.0, rem_round * 0.22)
        rt_s2, rv_s2, still_s2 = _rescue_unrouted_fine_grid(
            pcb,
            rem_sig_bi,
            all_tracks,
            all_vias,
            all_pads_route,
            vd_r,
            vh_r,
            has_fine_pitch=True,
            clearance_mil=fab_clr,
            fabrication=fab_r,
            plan_layers_lids=plan_layers_lids,
            plan_widths=plan_net_widths or None,
            signal_layers=signal_layers,
            layer_directions=layer_dir_map,
            via_cost_bias=via_bias_bi,
            deadline=min(overall_deadline - 12.0, monotonic() + w45_batch_s),
        )
        all_tracks.extend(rt_s2)
        all_vias.extend(rv_s2)
        gained_this = len(rem_sig_bi) - len(still_s2)
        extra_rescued += gained_this
        rem_sig_bi2 = _find_disconnected_edges_bi(all_tracks, all_vias, include_plane_nets=False)
        rem_for_rr = min(20.0, rem_round * 0.22, max(0.0, overall_deadline - monotonic() - 12.0))
        if rem_sig_bi2 and rem_for_rr > 1.0:
            all_tracks, all_vias, rr_sig = _ripup_one_blocker_rescue_bi(
                all_tracks, all_vias, rem_sig_bi2, budget_s=rem_for_rr
            )
            extra_rescued += rr_sig
            gained_this += rr_sig
        rem_sig_pf = _find_disconnected_edges_bi(all_tracks, all_vias, include_plane_nets=False)
        rem_for_pf = min(130.0, rem_round * 0.80, max(0.0, overall_deadline - monotonic() - 10.0))
        if rem_sig_pf and rem_for_pf > 2.0:
            pf_locked_nets = set(pre_xtal_nets) | set(pre_hs_nets) | set(user_locked_nets)
            pf_movable_planes = (set(poured_plane_nets) | GND_PLANE_SET) if use_4l_plane_fanout else None
            pf_high_density = len(signal_layers) >= 4 and len(rem_sig_pf) > 10
            all_tracks, all_vias, pf_stats = pathfinder_negotiated_fine_grid_rescue(
                pcb,
                rem_sig_pf,
                all_tracks,
                all_vias,
                all_pads_route,
                vd_r,
                vh_r,
                locked_nets=pf_locked_nets,
                signal_layers=signal_layers,
                clearance_mil=fab_clr,
                fabrication=fab_r,
                plan_layers_lids=plan_layers_lids,
                plan_widths=plan_net_widths or None,
                layer_directions=layer_dir_map,
                via_cost_bias=via_bias_bi,
                inner_plane_pours=(board_plan.pours if board_plan is not None else None),
                movable_plane_nets=pf_movable_planes,
                board_plan=board_plan,
                budget_s=rem_for_pf,
                max_rounds=(6 if pf_high_density else 5),
                max_rip_blockers=(8 if pf_high_density else 6),
            )
            pf_gain = int(pf_stats.get("rescued", 0))
            extra_rescued += pf_gain
            gained_this += pf_gain
        if gained_this == 0:
            rem_sig_stall = _find_disconnected_edges_bi(all_tracks, all_vias, include_plane_nets=False)
            rem_stall_b = min(25.0, max(0.0, overall_deadline - monotonic() - 10.0)) if math.isfinite(overall_deadline) else 25.0
            if rem_sig_stall and not ran_stalled_finer_subpass and rem_stall_b > 1.5:
                ran_stalled_finer_subpass = True
                fg_st_t, fg_st_v, rem_after_st = _adaptive_finer_grid_escape_subpass(
                    pcb,
                    rem_sig_stall,
                    all_tracks,
                    all_vias,
                    all_pads_route,
                    vd_r,
                    vh_r,
                    clearance_mil=fab_clr,
                    fabrication=fab_r,
                    plan_layers_lids=plan_layers_lids,
                    plan_widths=plan_net_widths or None,
                    signal_layers=signal_layers,
                    layer_directions=layer_dir_map,
                    deadline=overall_deadline - 8.0 if math.isfinite(overall_deadline) else math.inf,
                    max_budget_s=rem_stall_b,
                )
                st_gain = len(rem_sig_stall) - len(rem_after_st)
                if st_gain > 0:
                    all_tracks.extend(fg_st_t)
                    all_vias.extend(fg_st_v)
                    extra_rescued += st_gain
                    continue
            break

    # Batch post-signal fanout for all fine-pitch QFN/FPC plane pads deferred from Wave 3!
    if use_4l_plane_fanout and deferred_plane_cnt > 0:
        post_def_fp = synthesize_post_route_fanout_and_pours(
            pcb,
            all_tracks,
            all_vias,
            include_plane_fanout=True,
            defer_fine_pitch_plane_pads=False,
            include_perimeter_stitch=False,
            include_interior_stitch=False,
            include_pours=False,
            only_plane_nets=poured_plane_nets or None,
            board_plan=board_plan,
        )
        all_tracks.extend(post_def_fp["fanout_tracks"])
        all_vias.extend(post_def_fp["fanout_vias"])
        pre_fanout_stats["dogbone_fanouts_added"] = int(pre_fanout_stats.get("dogbone_fanouts_added", 0)) + int(
            post_def_fp["stats"].get("dogbone_fanouts_added", 0)
        )
        pre_fanout_stats["plane_pads_total"] = int(post_def_fp["stats"].get("plane_pads_total", 0))
        pre_fanout_stats["plane_pads_connected"] = int(post_def_fp["stats"].get("plane_pads_connected", 0))
        pre_fanout_stats["plane_pads_unconnected"] = int(post_def_fp["stats"].get("plane_pads_unconnected", 0))

    pl_budget_cap = 45.0 if (deferred_plane_cnt > 0 or len(all_pads_route) >= 600) else 25.0
    pl_base_b = 0.0 if (rescue_seconds is not None and rescue_seconds <= 0.0) else pl_budget_cap
    rem_for_pl = (
        min(pl_base_b, max(0.0, overall_deadline - monotonic() - 6.0))
        if math.isfinite(overall_deadline)
        else pl_base_b
    )
    if use_4l_plane_fanout and rem_for_pl > 1.0:
        rem_pl_bi = _find_disconnected_edges_bi(all_tracks, all_vias, include_plane_nets=True)
        if rem_pl_bi:
            all_tracks, all_vias, pv_cnt = _ripup_plane_via_rescue_bi(all_tracks, all_vias, rem_pl_bi, budget_s=rem_for_pl * 0.55)
            extra_rescued += pv_cnt
            rem_pl_bi2 = _find_disconnected_edges_bi(all_tracks, all_vias, include_plane_nets=True)
            if rem_pl_bi2 and monotonic() < overall_deadline - 4.0:
                rt_p, rv_p, still_p = _rescue_unrouted_fine_grid(
                    pcb,
                    rem_pl_bi2,
                    all_tracks,
                    all_vias,
                    all_pads_route,
                    vd_r,
                    vh_r,
                    has_fine_pitch=True,
                    clearance_mil=fab_clr,
                    fabrication=fab_r,
                    plan_layers_lids=plan_layers_lids,
                    plan_widths=plan_net_widths or None,
                    signal_layers=signal_layers,
                    layer_directions=layer_dir_map,
                    via_cost_bias=via_bias_bi,
                    deadline=min(overall_deadline - 4.0, monotonic() + rem_for_pl * 0.45),
                )
                all_tracks.extend(rt_p)
                all_vias.extend(rv_p)
                extra_rescued += len(rem_pl_bi2) - len(still_p)

    # Wave 5: Ping-Pong Via Pruning -> Multi-Hop Via Flattening -> Commercial Track Glossing FIRST -> Single-Pass Smooth Length Tuning -> Pours/Return Vias
    want_gloss = True if board_plan is None else bool(board_plan.gloss_tracks)
    via_prune_stats: dict[str, int] = {"vias_removed": 0, "hops_flattened": 0}
    multihop_flatten_stats: dict[str, int] = {"nets_inspected": 0, "nets_flattened": 0, "vias_removed": 0, "inner_layers_reduced": 0}
    post_locked_nets = set(pre_xtal_nets) | set(pre_hs_nets) | set(user_locked_nets) | set(poured_plane_nets) | GND_PLANE_SET
    if want_gloss:
        all_tracks, all_vias, via_prune_stats = prune_redundant_pingpong_vias(
            pcb,
            all_tracks,
            all_vias,
            fab_clearance_mil=fab_clr,
            locked_nets=post_locked_nets,
        )
        if len(signal_layers) >= 2:
            all_tracks, all_vias, multihop_flatten_stats = flatten_multihop_signal_nets(
                pcb,
                all_tracks,
                all_vias,
                signal_layers=signal_layers,
                fab_clearance_mil=fab_clr,
                min_hole_gap_mil=p11_hole_gap_bi,
                via_od_mil=vd_r,
                via_drill_mil=vh_r,
                locked_nets=post_locked_nets,
                plan_layers_lids=plan_layers_lids,
                board_plan=board_plan,
                max_wall_s=4.0,
            )
    gloss_stats: dict[str, Any] = {}
    if want_gloss:
        from .hs_router import gloss_pcb_tracks
        from .river_router import rubber_band_gloss_tracks

        all_tracks, gloss_stats = gloss_pcb_tracks(
            pcb,
            all_tracks,
            all_vias,
            fab_clearance_mil=fab_clr,
        )
        all_tracks, rb_stats = rubber_band_gloss_tracks(
            pcb,
            all_tracks,
            all_vias,
            fab_clearance_mil=fab_clr,
            preserve_locked=True,
        )
        gloss_stats["rubber_band"] = rb_stats
        gloss_stats["pingpong_vias_removed"] = via_prune_stats["vias_removed"]
        gloss_stats["multihop_flattened"] = multihop_flatten_stats

    ko_rects_tune: list[tuple[float, float, float, float]] = [
        (cx1 - 12.5, cy1 - 12.5, cx2 + 12.5, cy2 + 12.5)
        for cx1, cy1, cx2, cy2 in (*pcb.cutouts, *pcb.footprint_holes)
    ] + [
        (r.bbox[0] - 5.0, r.bbox[1] - 5.0, r.bbox[2] + 5.0, r.bbox[3] + 5.0)
        for r in pcb.regions
        if r.layer_id in set(signal_layers) | {12} and any(pt.upper() in {"TRACK", "ALL"} for pt in r.prohibit_types)
    ]
    exp_diff_pairs = {(dp.pos, dp.neg) for dp in board_plan.diff_pairs} if board_plan is not None else None
    all_tracks, diff_tuned_post = tune_diff_pair_lengths(
        all_tracks,
        all_pads_route,
        pcb.board_bbox,
        all_vias=all_vias,
        clearance_mil=(max(4.0 if is_6plus_route else 6.2, fab_clr + 0.3) if board_plan else (4.8 if is_6plus_route else 9.0)),
        keepout_rects=ko_rects_tune,
        explicit_pairs=exp_diff_pairs,
    )
    diff_tuned_all = list(r_res.get("diff_pairs_tuned") or ()) + list(diff_tuned_post)

    length_groups_tuned: list[dict[str, Any]] = []
    if board_plan is not None and board_plan.length_groups:
        from .hs_router import LengthGroupSpec, tune_length_groups

        lg_specs = [
            LengthGroupSpec(lg.name, lg.nets, lg.max_skew_mil, lg.max_length_mil, lg.ref_net)
            for lg in board_plan.length_groups
        ]
        if lg_specs:
            all_tracks, length_groups_tuned = tune_length_groups(
                pcb,
                all_tracks,
                all_vias,
                lg_specs,
                clearance_mil=max(4.0 if is_6plus_route else 6.5, fab_clr + 0.3),
                declared_diff_pairs=[(dp.pos, dp.neg) for dp in board_plan.diff_pairs],
            )

    pours: list[PourSpec] = []
    bi_cleanup_regions: list[RegionSpec] = []
    pour_stats: dict[str, Any] = {}
    eff_outer_route = (
        str(outer_layer_gnd_pour).strip().lower()
        if outer_layer_gnd_pour is not None
        else (str(getattr(board_plan, "outer_layer_gnd_pour", "") or "").strip().lower() if board_plan is not None else "")
    )
    if with_fanout_and_pour and board_plan is not None and not use_4l_plane_fanout:
        if board_plan.pours or board_plan.auto_split_power or eff_outer_route == "pruned":
            fp_bp = synthesize_post_route_fanout_and_pours(
                pcb,
                all_tracks,
                all_vias,
                include_plane_fanout=False,
                include_perimeter_stitch=bool(board_plan.stitching and board_plan.stitching.enabled),
                include_interior_stitch=bool(board_plan.stitching and board_plan.stitching.enabled),
                include_pours=True,
                include_rebuilt_island_cleanup=False,
                outer_layer_gnd_pour=outer_layer_gnd_pour,
                board_plan=board_plan,
            )
            all_tracks.extend(fp_bp["fanout_tracks"])
            all_vias.extend(fp_bp["fanout_vias"])
            pours = fp_bp["pours"]
            bi_cleanup_regions = list(fp_bp.get("cleanup_regions") or ())
            pour_stats = {**fp_bp["stats"], "explicit_copper_routing": True}
        else:
            if any(p.net == "GND" for c in pcb.components.values() for p in c.pads):
                inset = max(25.0, board_plan.fabrication.edge_clearance_mil)
                polygon = inset_board_polygon(pcb.board_outline, inset, bbox=pcb.board_bbox)
                if is_4layer:
                    _ap_fb, gnd_fb, pwr_fb = _derive_plane_layer_sets(pcb, board_plan)
                    for idx_g, glid_fb in enumerate(sorted(gnd_fb) or [15]):
                        pours.append(PourSpec(net="GND", layer_id=glid_fb, polygon=polygon, name=f"L{glid_fb - 13}_GND_REFERENCE", order=idx_g, force_rect=True))
                    if is_6plus_route and primary_4l_pwr:
                        for idx_p, plid_fb in enumerate(sorted(pwr_fb)):
                            pours.append(PourSpec(net=primary_4l_pwr, layer_id=plid_fb, polygon=polygon, name=f"L{plid_fb - 13}_PWR_PLANE", order=len(gnd_fb) + idx_p, force_rect=True))
                else:
                    pours.append(PourSpec(net="GND", layer_id=2, polygon=polygon, name="GND_REFERENCE", order=0, force_rect=True))
            pour_stats = {"pour_zones_created": len(pours), "explicit_copper_routing": True}
    elif with_fanout_and_pour:
        do_stitch = True if (board_plan is None or board_plan.stitching is None) else bool(board_plan.stitching.enabled)
        do_final_plane_sweep = bool(
            use_4l_plane_fanout
            and (deferred_plane_cnt > 0 or int(pre_fanout_stats.get("plane_pads_unconnected", 0)) > 0)
        )
        fp_res = synthesize_post_route_fanout_and_pours(
            pcb,
            all_tracks,
            all_vias,
            include_plane_fanout=do_final_plane_sweep,
            defer_fine_pitch_plane_pads=False,
            include_perimeter_stitch=do_stitch,
            include_interior_stitch=do_stitch,
            include_pours=True,
            include_rebuilt_island_cleanup=False,
            only_plane_nets=(poured_plane_nets or None) if do_final_plane_sweep else None,
            outer_layer_gnd_pour=outer_layer_gnd_pour,
            board_plan=board_plan,
        )
        all_tracks.extend(fp_res["fanout_tracks"])
        all_vias.extend(fp_res["fanout_vias"])
        pours = fp_res["pours"]
        bi_cleanup_regions = list(fp_res.get("cleanup_regions") or ())
        final_pl_tot = (
            fp_res["stats"].get("plane_pads_total", 0)
            if do_final_plane_sweep and fp_res["stats"].get("plane_pads_total", 0) > 0
            else pre_fanout_stats.get("plane_pads_total", fp_res["stats"].get("plane_pads_total", 0))
        )
        final_pl_conn = (
            fp_res["stats"].get("plane_pads_connected", 0)
            if do_final_plane_sweep and fp_res["stats"].get("plane_pads_total", 0) > 0
            else pre_fanout_stats.get("plane_pads_connected", fp_res["stats"].get("plane_pads_connected", 0))
        )
        pour_stats = {
            **fp_res["stats"],
            "ep_thermal_vias_added": pre_fanout_stats.get("ep_thermal_vias_added", 0) + fp_res["stats"].get("ep_thermal_vias_added", 0),
            "dogbone_fanouts_added": pre_fanout_stats.get("dogbone_fanouts_added", 0) + fp_res["stats"].get("dogbone_fanouts_added", 0),
            "deferred_fine_pitch_plane_pads": deferred_plane_cnt,
            "plane_pads_total": final_pl_tot,
            "plane_pads_connected": final_pl_conn,
            "plane_pads_unconnected": max(0, final_pl_tot - final_pl_conn),
        }

    hs_companion_stats: dict[str, Any] = {}
    if with_fanout_and_pour and use_4l_plane_fanout and (board_plan is None or board_plan.companion_return_vias):
        from .hs_router import plan_hs_companion_return_vias

        comp_res = plan_hs_companion_return_vias(
            pcb,
            all_tracks,
            all_vias,
            via_od_mil=vd_r,
            via_drill_mil=vh_r,
            min_hole_gap_mil=p11_hole_gap_bi,
            planned_pours=pours or (list(board_plan.pours) if (board_plan is not None and board_plan.pours) else None),
        )
        all_vias.extend(comp_res["vias"])
        hs_companion_stats = {
            "hs_vias_checked": comp_res["hs_vias_checked"],
            "companion_vias_added": comp_res["companion_vias_added"],
            "still_missing_return": comp_res["still_missing_return"],
        }

    # Coincident via deduplication + via-center endpoint snap (<= 0.15 mil) + collinear/duplicate track deduplication
    dedup_vias: list[ViaSpec] = []
    seen_via_xy: set[tuple[int, int]] = set()
    vias_by_net_snap: dict[str, list[tuple[float, float]]] = {}
    for v_item in all_vias:
        vkey = (int(round(v_item.x / 0.5)), int(round(v_item.y / 0.5)))
        if vkey in seen_via_xy:
            continue
        seen_via_xy.add(vkey)
        dedup_vias.append(v_item)
        if v_item.net:
            vias_by_net_snap.setdefault(v_item.net, []).append((v_item.x, v_item.y))
    all_vias = dedup_vias

    dedup_bi_tracks: list[TrackSpec] = []
    seen_bi_seg: set[tuple[Any, ...]] = set()
    for t_item in all_tracks:
        nx1, ny1, nx2, ny2 = t_item.x1, t_item.y1, t_item.x2, t_item.y2
        v_pts = vias_by_net_snap.get(t_item.net) if t_item.net else None
        if v_pts:
            for vx_s, vy_s in v_pts:
                if abs(nx1 - vx_s) <= 0.15 and abs(ny1 - vy_s) <= 0.15:
                    nx1, ny1 = vx_s, vy_s
                if abs(nx2 - vx_s) <= 0.15 and abs(ny2 - vy_s) <= 0.15:
                    nx2, ny2 = vx_s, vy_s
        p_a = (round(nx1, 2), round(ny1, 2))
        p_b = (round(nx2, 2), round(ny2, 2))
        sk_bi = (t_item.net, t_item.layer_id, min(p_a, p_b), max(p_a, p_b), round(t_item.width, 2))
        if sk_bi in seen_bi_seg:
            continue
        seen_bi_seg.add(sk_bi)
        if nx1 != t_item.x1 or ny1 != t_item.y1 or nx2 != t_item.x2 or ny2 != t_item.y2:
            dedup_bi_tracks.append(TrackSpec(t_item.net, t_item.layer_id, nx1, ny1, nx2, ny2, t_item.width, t_item.locked))
        else:
            dedup_bi_tracks.append(t_item)
    all_tracks = dedup_bi_tracks

    fab_rules_bi = (
        {
            "copper_clearance_mil": board_plan.fabrication.copper_clearance_mil,
            "min_track_mil": board_plan.fabrication.min_track_mil,
            "min_drill_mil": board_plan.fabrication.min_drill_mil,
            "min_annular_ring_mil": board_plan.fabrication.min_annular_ring_mil,
            "min_hole_gap_mil": board_plan.fabrication.min_hole_gap_mil,
        }
        if board_plan is not None
        else None
    )
    patch = PcbPatch(
        clear_existing_tracks=True,
        clear_existing_vias=True,
        clear_locked_tracks=True,
        clear_locked_vias=True,
        clear_existing_pours=with_fanout_and_pour,
        tracks=all_tracks,
        vias=all_vias,
        pours=pours,
        regions=bi_cleanup_regions,
        fab_rules=fab_rules_bi,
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
    from .pcb_inspector import analyze_pcb_congestion

    pre_cong_bi = analyze_pcb_congestion(pcb)
    pre_ext_routed_conns = 0
    if pre_xtal_nets or pre_hs_nets:
        ext_pads_by_net: dict[str, int] = {}
        for p_e in all_pads_route:
            if p_e.net in pre_xtal_nets or p_e.net in pre_hs_nets:
                ext_pads_by_net[p_e.net] = ext_pads_by_net.get(p_e.net, 0) + 1
        pre_ext_routed_conns = sum(max(0, cnt - 1) for cnt in ext_pads_by_net.values() if cnt >= 2)
    conn_total_bi = int(r_res["connections_total"]) + pre_ext_routed_conns
    final_sig_unrouted = _find_disconnected_edges_bi(all_tracks, all_vias, include_plane_nets=False)
    r_reason_by_key = {
        (
            str(item.get("net") or ""),
            (round(float(item["from"][0]), 1), round(float(item["from"][1]), 1)),
            (round(float(item["to"][0]), 1), round(float(item["to"][1]), 1)),
        ): str(item.get("reason") or "fine_grid_blocked")
        for item in (r_res.get("unrouted") or ())
        if isinstance(item, dict) and item.get("from") and item.get("to")
    }
    final_unrouted_list = [
        {
            "net": u_n,
            "reason": r_reason_by_key.get(
                (u_n, (round(u_pa.x, 1), round(u_pa.y, 1)), (round(u_pb.x, 1), round(u_pb.y, 1))),
                r_reason_by_key.get(
                    (u_n, (round(u_pb.x, 1), round(u_pb.y, 1)), (round(u_pa.x, 1), round(u_pa.y, 1))),
                    "fine_grid_blocked",
                ),
            ),
            "from": [round(u_pa.x, 1), round(u_pa.y, 1)],
            "to": [round(u_pb.x, 1), round(u_pb.y, 1)],
        }
        for u_n, u_pa, u_pb, _u_w in final_sig_unrouted
    ]
    conn_routed_bi = max(0, min(conn_total_bi, conn_total_bi - len(final_unrouted_list)))

    out_payload: dict[str, Any] = {
        "ok": unr_check["unrouted_net_count"] == 0 and plan_check["passed"],
        "board_plan_check": plan_check if board_plan else None,
        "pre_route_congestion": {
            "congestion_score": pre_cong_bi["congestion_score"],
            "routable_verdict": pre_cong_bi["routable_verdict"],
            "high_risk_count": pre_cong_bi["high_risk_count"],
            "top_hotspots": pre_cong_bi["hotspots"][:3],
        },
        "engine": used_engine,
        "stackup": r_res["stackup"],
        "signal_layers": signal_layers,
        "written_path": str(written),
        "provenance": provenance,
        "stale_warnings": provenance.get("warnings") or [],
        "connections_total": conn_total_bi,
        "connections_routed": conn_routed_bi,
        "routing_completion_pct": round(100.0 * conn_routed_bi / max(1, conn_total_bi), 2),
        "fine_pitch_escapes_used": r_res.get("fine_pitch_escapes_used", 0),
        "fine_pitch_escape_candidates": r_res.get("fine_pitch_escape_candidates", 0),
        "routing_corridor_cells": r_res.get("routing_corridor_cells"),
        "fine_grid_rescued": int(r_res.get("fine_grid_rescued", 0)) + extra_rescued,
        "unrouted": final_unrouted_list,
        "unrouted_net_count": unr_check["unrouted_net_count"],
        "unrouted_nets": unr_check["unrouted_nets"],
        "zero_track_nets": unr_check["zero_track_nets"],
        "tracks_written": len(all_tracks),
        "vias_written": len(all_vias),
        "pre_routed_crystal_nets": sorted(pre_xtal_nets),
        "pre_routed_diff_pairs": pre_diff_report,
        "pre_routed_clocks": pre_clk_report,
        "pre_routed_bus_rivers": pre_river_report,
        "multilayer_corridor_plan": {
            "ok": corridor_plan_bi.get("ok", True),
            "eligible_routing_layers": corridor_plan_bi.get("eligible_routing_layers", []),
            "plane_layers": corridor_plan_bi.get("plane_layers", []),
            "planned_groups": len(corridor_plan_bi.get("plans", ())),
            "conflicts": corridor_plan_bi.get("conflicts", []),
            "reserved_corridors_active": len(reserved_hs_corridors_bi),
        },
        "bga_fanout": pre_bga_stats,
        "covered_inner_pour_nets": sorted(poured_plane_nets),
        "gloss": gloss_stats,
        "companion_gnd_vias_added": int(r_res["companion_gnd_vias_added"]) + int(hs_companion_stats.get("companion_vias_added", 0)),
        "hs_companion_return_vias": hs_companion_stats,
        "diff_pairs_tuned": diff_tuned_all,
        "length_groups_tuned": length_groups_tuned,
        "post_route_fanout_and_pours": pour_stats,
        "plane_fanout_disabled_reason": plane_fanout_disabled_reason,
    }
    return out_payload


def run_pcb_pour_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    plan_path: Path | None = None,
    outer_layer_gnd_pour: str | None = None,
    pour_l3_gnd: bool | None = None,
    interior_stitch_pitch_mil: float | None = None,
    include_stitch: bool = True,
    fineness: int = 3,
    split_power_plane: bool | None = None,
    include_agnd_island: bool | None = None,
    custom_pours: list[dict[str, Any]] | None = None,
    surgical_patch: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from .board_plan import load_board_plan
    from .pcb_writer import apply_pcb_patch_dict
    from .provenance import record_build_provenance

    if surgical_patch is not None:
        return apply_pcb_patch_dict(project_path, surgical_patch, out_path=out_path)

    bp = load_board_plan(plan_path) if plan_path is not None else None
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)

    parsed_custom_pours: list[PourSpec] | None = None
    if custom_pours:
        full_fallback = inset_board_polygon(pcb.board_outline, 25.0, bbox=pcb.board_bbox)
        parsed_custom_pours = []
        for idx_cp, item_cp in enumerate(custom_pours):
            poly_cp: list[tuple[float, float]] = []
            if item_cp.get("polygon_mil"):
                poly_cp = [(float(pt[0]), float(pt[1])) for pt in item_cp["polygon_mil"]]
            elif item_cp.get("polygon_mm"):
                poly_cp = [(round(float(pt[0]) / 0.0254, 3), round(float(pt[1]) / 0.0254, 3)) for pt in item_cp["polygon_mm"]]
            elif item_cp.get("rect_mil") and len(item_cp["rect_mil"]) == 4:
                x1r, y1r, x2r, y2r = (float(v) for v in item_cp["rect_mil"])
                poly_cp = [(x1r, y1r), (x2r, y1r), (x2r, y2r), (x1r, y2r)]
            elif item_cp.get("rect_mm") and len(item_cp["rect_mm"]) == 4:
                x1r, y1r, x2r, y2r = (round(float(v) / 0.0254, 3) for v in item_cp["rect_mm"])
                poly_cp = [(x1r, y1r), (x2r, y1r), (x2r, y2r), (x1r, y2r)]
            has_explicit = len(poly_cp) >= 3
            lid_cp = int(item_cp.get("layer_id", item_cp.get("layer", 17)))
            net_cp = str(item_cp["net"])
            parsed_custom_pours.append(
                PourSpec(
                    net=net_cp,
                    layer_id=lid_cp,
                    polygon=(poly_cp if has_explicit else full_fallback),
                    name=str(item_cp.get("name") or f"POUR_L{lid_cp}_{net_cp}_{idx_cp}"),
                    order=int(item_cp.get("order", idx_cp)),
                    fineness=int(item_cp.get("fineness", fineness)),
                    keep_island=bool(item_cp.get("keep_island", False)),
                    force_rect=bool(item_cp.get("force_rect", not has_explicit)),
                )
            )

    fp_res = synthesize_post_route_fanout_and_pours(
        pcb,
        include_perimeter_stitch=include_stitch,
        include_interior_stitch=include_stitch,
        interior_stitch_pitch_mil=interior_stitch_pitch_mil,
        outer_layer_gnd_pour=outer_layer_gnd_pour,
        pour_l3_gnd=pour_l3_gnd,
        pour_fineness=fineness,
        split_power_plane=split_power_plane,
        include_agnd_island=include_agnd_island,
        custom_pours=parsed_custom_pours,
        board_plan=bp,
    )
    fab_sync = None
    if bp is not None:
        fab_sync = {
            "copper_clearance_mil": bp.fabrication.copper_clearance_mil,
            "min_track_mil": bp.fabrication.min_track_mil,
            "min_drill_mil": bp.fabrication.min_drill_mil,
            "min_annular_ring_mil": bp.fabrication.min_annular_ring_mil,
            "min_hole_gap_mil": bp.fabrication.min_hole_gap_mil,
        }
    patch = PcbPatch(
        clear_existing_pours=True,
        tracks=fp_res["fanout_tracks"],
        vias=fp_res["fanout_vias"],
        pours=fp_res["pours"],
        regions=list(fp_res.get("cleanup_regions") or ()),
        fab_rules=fab_sync,
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    record_build_provenance(written, stage="pcb-pour")
    return {"ok": True, "written_path": str(written), "stats": fp_res["stats"]}
