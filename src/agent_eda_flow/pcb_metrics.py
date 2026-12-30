"""Pure read-only PCB geometry, SI/timing metrics, copper verification, and EMC rule helpers.

Extracted cleanly during the Wave 3 legacy auto-solver removal so active audit, signoff,
inspection, view, and writer modules share one lightweight, solver-free metrics module.
"""

from __future__ import annotations

import collections
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    active_copper_layers,
    is_copper_layer_id,
    point_in_polygon,
)
from .evidence import digest
from .pcb_writer import CutoutSlotSpec, RegionSpec

# ===========================================================================
# Section 1: BGA Array Detection & VIPPO Exemption (read-only)
# ===========================================================================

NC_NET_RE = re.compile(r"^(?:|NC|N/C|DNC\d*|NO_CONNECT)$", re.IGNORECASE)

GND_NET_RE = re.compile(r"^(?:GND|AGND|PGND|DGND|VSS|VSSA|AVSS|DVSS|GND_\w+|VSS_\w+)$", re.IGNORECASE)

PWR_NET_RE = re.compile(
    r"^(?:VDD|VCC|VPP|VBAT|VBUS|VIN|DVDD|AVDD|DVCC|AVCC|VDDIO|VDDC|VREF|VCAP|VSYS|V3V3|V1V8|3V3|1V8|1V2|1V1|0V8|5V|\+?\d+[VP]\d*)",
    re.IGNORECASE,
)

@dataclass(frozen=True)
class BgaBall:
    pad: PcbPad
    row_idx: int
    col_idx: int
    ring_depth: int
    quadrant: str  # "NE" | "NW" | "SE" | "SW"
    net_role: str  # "nc" | "gnd" | "pwr" | "sig"

@dataclass(frozen=True)
class BgaArrayInfo:
    designator: str
    layer_id: int
    pitch_mil: float
    pitch_mm: float
    center_x: float
    center_y: float
    rows: int
    cols: int
    ball_count: int
    interior_count: int
    pad_elem_ids: frozenset[str]
    pad_nums: frozenset[str]
    bbox: tuple[float, float, float, float]
    balls: tuple[BgaBall, ...]

def _classify_ball_net(net: str) -> str:
    s = (net or "").strip()
    if not s or NC_NET_RE.match(s):
        return "nc"
    if GND_NET_RE.match(s):
        return "gnd"
    if PWR_NET_RE.match(s):
        return "pwr"
    return "sig"

def _cluster_coords(vals: list[float], tol: float) -> list[float]:
    if not vals:
        return []
    sv = sorted(vals)
    groups: list[list[float]] = [[sv[0]]]
    for v in sv[1:]:
        if abs(v - groups[-1][-1]) <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [sum(g) / len(g) for g in groups]

def _nearest_axis_index(val: float, centers: list[float]) -> int:
    return min(range(len(centers)), key=lambda i: abs(centers[i] - val))

def _estimate_ball_pitch_mil(pads: list[PcbPad]) -> float:
    """Return median nearest-neighbor center-to-center spacing among candidate BGA balls."""
    nn_dists: list[float] = []
    for i, a in enumerate(pads):
        best = float("inf")
        for j, b in enumerate(pads):
            if i == j:
                continue
            d = math.hypot(a.x - b.x, a.y - b.y)
            if d > 2.0 and d < best:
                best = d
        if math.isfinite(best):
            nn_dists.append(best)
    if not nn_dists:
        return 0.0
    nn_dists.sort()
    mid = len(nn_dists) // 2
    return nn_dists[mid] if len(nn_dists) % 2 == 1 else 0.5 * (nn_dists[mid - 1] + nn_dists[mid])

def _component_bga_info(comp: PcbComponent) -> BgaArrayInfo | None:
    # Filter to compact, near-square/circular SMD balls (exclude TH pins & huge exposed EPADs)
    smd_balls = [
        p
        for p in comp.pads
        if p.hole_d <= 0.1
        and p.layer_id in {1, 2}
        and max(p.width, p.height) < 80.0
        and min(p.width, p.height) >= 4.0
        and (max(p.width, p.height) / max(1.0, min(p.width, p.height))) <= 1.6
    ]
    if len(smd_balls) < 36:
        return None
    layer_id = max({p.layer_id for p in smd_balls}, key=lambda lid: sum(1 for p in smd_balls if p.layer_id == lid))
    smd_balls = [p for p in smd_balls if p.layer_id == layer_id]
    if len(smd_balls) < 36:
        return None

    pitch_mil = _estimate_ball_pitch_mil(smd_balls)
    pitch_mm = pitch_mil * 0.0254
    # 0.40 mm .. 1.00 mm (small rounding cushion so 0.40/0.50/0.65/0.80/1.00 mm always pass cleanly)
    if not (15.0 <= pitch_mil <= 40.5):
        return None

    xs = _cluster_coords([p.x for p in smd_balls], tol=pitch_mil * 0.35)
    ys = _cluster_coords([p.y for p in smd_balls], tol=pitch_mil * 0.35)
    n_cols, n_rows = len(xs), len(ys)
    if n_cols < 5 or n_rows < 5:
        return None

    min_x, max_x = xs[0], xs[-1]
    min_y, max_y = ys[0], ys[-1]
    interior_count = sum(
        1
        for p in smd_balls
        if (min_x + 0.7 * pitch_mil) <= p.x <= (max_x - 0.7 * pitch_mil)
        and (min_y + 0.7 * pitch_mil) <= p.y <= (max_y - 0.7 * pitch_mil)
    )
    # Single-ring QFN / LQFP has 0 interior pads; genuine 2D BGA grids always contain interior balls.
    if interior_count < 4:
        return None

    cx = 0.5 * (min_x + max_x)
    cy = 0.5 * (min_y + max_y)
    # Deduplicate grid occupancy to compute exact topological ring_depth even on depopulated BGAs
    grid_rc: list[tuple[PcbPad, int, int]] = [
        (p, _nearest_axis_index(p.y, ys), _nearest_axis_index(p.x, xs)) for p in smd_balls
    ]
    balls: list[BgaBall] = []
    for p, r_i, c_i in grid_rc:
        ring_depth = min(r_i, n_rows - 1 - r_i, c_i, n_cols - 1 - c_i)
        q_ns = "N" if p.y >= cy else "S"
        q_ew = "E" if p.x >= cx else "W"
        balls.append(
            BgaBall(
                pad=p,
                row_idx=r_i,
                col_idx=c_i,
                ring_depth=ring_depth,
                quadrant=f"{q_ns}{q_ew}",
                net_role=_classify_ball_net(p.net),
            )
        )

    bbox = (
        min(p.x - p.width * 0.5 for p in smd_balls),
        min(p.y - p.height * 0.5 for p in smd_balls),
        max(p.x + p.width * 0.5 for p in smd_balls),
        max(p.y + p.height * 0.5 for p in smd_balls),
    )
    return BgaArrayInfo(
        designator=comp.designator,
        layer_id=layer_id,
        pitch_mil=round(pitch_mil, 3),
        pitch_mm=round(pitch_mm, 3),
        center_x=round(cx, 3),
        center_y=round(cy, 3),
        rows=n_rows,
        cols=n_cols,
        ball_count=len(balls),
        interior_count=interior_count,
        pad_elem_ids=frozenset(p.elem_id for p in smd_balls if p.elem_id),
        pad_nums=frozenset(p.num for p in smd_balls),
        bbox=bbox,
        balls=tuple(balls),
    )

def detect_bga_arrays(pcb: ParsedPcb) -> list[BgaArrayInfo]:
    """Return all genuine 2D BGA ball arrays detected in `pcb` (sorted by designator)."""
    out: list[BgaArrayInfo] = []
    for _des, comp in sorted(pcb.components.items()):
        info = _component_bga_info(comp)
        if info is not None:
            out.append(info)
    return out

def is_exempt_bga_vippo_pad(
    bga_arrays: list[BgaArrayInfo],
    des: str,
    pad: PcbPad,
    layer_count: int,
    *,
    bga_vippo: bool | None = None,
) -> bool:
    """Return True strictly when `(des, pad)` belongs to a legal `6L+` 2D BGA VIPPO array."""
    if layer_count < 6 or pad.hole_d > 0.1 or pad.layer_id not in {1, 2}:
        return False
    for arr in bga_arrays:
        if arr.designator != des or arr.layer_id != pad.layer_id:
            continue
        if pad.elem_id and pad.elem_id not in arr.pad_elem_ids and pad.num not in arr.pad_nums:
            continue
        if not pad.elem_id and pad.num not in arr.pad_nums:
            continue
        if bga_vippo is True:
            return True
        if bga_vippo is None and 0.40 <= arr.pitch_mm <= 0.65:
            return True
    return False


# ===========================================================================
# Section 2: Octilinear Geometry, Propagation Delay, Diff-Pair Coupling & Routing Audits (read-only)
# ===========================================================================

MIL_TO_MM = 0.0254

C0_MM_PER_PS = 0.299792458  # Speed of light in vacuum: 299.792458 mm/ns = 0.299792458 mm/ps

_BOARD_ONLY_REF_PLANES: frozenset[str] = frozenset(
    {"BOARD_ONLY", "BOARD_PIN_TO_PIN", "PCB_ONLY", "PCB_PAD_TO_PAD", "PAD_TO_PAD", "PIN_TO_PIN", "BALL_TO_BALL"}
)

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

def _is_octilinear_seg(a: tuple[float, float], b: tuple[float, float], tol_deg: float = 1.5) -> bool:
    dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
    if math.hypot(dx, dy) < 0.15:
        return True
    ang = math.degrees(math.atan2(dy, dx)) % 45.0
    return min(ang, 45.0 - ang) <= tol_deg

def _point_to_rect_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx = max(0.0, x1 - px, px - x2)
    dy = max(0.0, y1 - py, py - y2)
    return math.hypot(dx, dy)

def _pt_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 < 1e-9 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))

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

def audit_pcb_timing_and_diff_pairs(pcb: ParsedPcb) -> dict[str, Any]:
    """Quantitative SI/Timing X-ray: diff-pair true coupling & skew, bus length spread, clock detours & 3W summary."""
    from .pcb_audit import DIFF_SUFFIX_PAIRS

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


# ===========================================================================
# Section 3: PCB Geometry Fingerprinting, Copper Connectivity & Violation Detection (read-only)
# ===========================================================================

GEOMETRY_FINGERPRINT_VERSION = "aef-pcb-geom-v2"

GEOMETRY_COORD_QUANT_MIL = 0.001  # 0.001 mil (0.0254 um), matching .epcb2 3-decimal precision; half-step threshold 0.0005 mil

GEOMETRY_ANGLE_QUANT_DEG = 0.01   # 0.01 deg normalized mod 360 deg into [0, 36000)

_COORD_SCALE = 1000.0

_ANGLE_SCALE = 100.0

COPPER_CONTACT_EPS_MIL = 0.05

_NC_NETS = {"NC", "N/C", "NO_CONNECT"}

_POWER_OR_GND_NET_RE = re.compile(
    r"^(?:GND|AGND|DGND|PGND|VSS|VSSA|EARTH|GNDA|GNDD|"
    r"VDD|VCC|AVDD|AVCC|DVDD|PVDD|VBAT|VBUS|VSYS|VIN|VOUT|PWR|"
    r"3V3|5V|1V8|1V2|1V1|0V8|24V|12V)(?:$|_|\d)",
    re.IGNORECASE,
)

def _quantize_mil(val: Any) -> int | None:
    """Quantize a mil coordinate to integer thousandths of a mil (0.001 mil, round half away from zero)."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if not math.isfinite(fval):
        return None
    mag = int(math.floor(abs(fval) * _COORD_SCALE + 0.5))
    if mag == 0:
        return 0
    return -mag if fval < 0.0 else mag

def _quantize_angle_deg(val: Any) -> int | None:
    """Quantize an angle in degrees mod 360 to 0.01-deg integer steps in [0, 36000)."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if not math.isfinite(fval):
        return None
    norm = fval % 360.0
    return int(math.floor(norm * _ANGLE_SCALE + 0.5)) % 36000

def _orient_int(ax: int, ay: int, bx: int, by: int, cx: int, cy: int) -> int:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)

def _on_seg_int(px: int, py: int, ax: int, ay: int, bx: int, by: int) -> bool:
    return min(ax, bx) <= px <= max(ax, bx) and min(ay, by) <= py <= max(ay, by)

def _segments_intersect_int(
    a: tuple[int, int],
    b: tuple[int, int],
    c: tuple[int, int],
    d: tuple[int, int],
) -> bool:
    """Exact integer 2D closed-segment intersection test."""
    o1 = _orient_int(a[0], a[1], b[0], b[1], c[0], c[1])
    o2 = _orient_int(a[0], a[1], b[0], b[1], d[0], d[1])
    o3 = _orient_int(c[0], c[1], d[0], d[1], a[0], a[1])
    o4 = _orient_int(c[0], c[1], d[0], d[1], b[0], b[1])
    if (o1 > 0 and o2 < 0 or o1 < 0 and o2 > 0) and (o3 > 0 and o4 < 0 or o3 < 0 and o4 > 0):
        return True
    if o1 == 0 and _on_seg_int(c[0], c[1], a[0], a[1], b[0], b[1]):
        return True
    if o2 == 0 and _on_seg_int(d[0], d[1], a[0], a[1], b[0], b[1]):
        return True
    if o3 == 0 and _on_seg_int(a[0], a[1], c[0], c[1], d[0], d[1]):
        return True
    if o4 == 0 and _on_seg_int(b[0], b[1], c[0], c[1], d[0], d[1]):
        return True
    return False

def _ring_has_self_intersection(ring: list[tuple[int, int]]) -> bool:
    """Return True if a simple-ring vertex sequence has crossing edges or 180-deg fold-back overlaps."""
    n = len(ring)
    if n < 3:
        return False
    # Check adjacent edges folding directly back onto each other (0-area spike)
    for i in range(n):
        prev_pt = ring[(i - 1) % n]
        cur_pt = ring[i]
        next_pt = ring[(i + 1) % n]
        if _orient_int(prev_pt[0], prev_pt[1], cur_pt[0], cur_pt[1], next_pt[0], next_pt[1]) == 0:
            v1x, v1y = cur_pt[0] - prev_pt[0], cur_pt[1] - prev_pt[1]
            v2x, v2y = next_pt[0] - cur_pt[0], next_pt[1] - cur_pt[1]
            if v1x * v2x + v1y * v2y < 0:
                return True
    if n < 4:
        return False
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue  # adjacent closing edge
            c, d = ring[j], ring[(j + 1) % n]
            if _segments_intersect_int(a, b, c, d):
                return True
    return False

def _canonicalize_ring(
    points: list[tuple[float, float]],
) -> tuple[tuple[tuple[int, int], ...] | None, str | None]:
    """Canonicalize a single closed polygon ring under cyclic origin rotation & CW/CCW reversal.

    Removes consecutive duplicates and explicit closing vertex, preserves exact cyclic edge
    adjacency (never globally sorting the vertex set), and validates non-degenerate simple topology.
    """
    if not points:
        return None, "EMPTY_RING"
    quant: list[tuple[int, int]] = []
    for pt in points:
        if not isinstance(pt, (tuple, list)) or len(pt) < 2:
            return None, "MALFORMED_POINT"
        qx = _quantize_mil(pt[0])
        qy = _quantize_mil(pt[1])
        if qx is None or qy is None:
            return None, "NON_FINITE_COORD"
        qp = (qx, qy)
        if not quant or quant[-1] != qp:
            quant.append(qp)
    while len(quant) > 1 and quant[-1] == quant[0]:
        quant.pop()
    if len(quant) < 3:
        return None, "DEGENERATE_RING_LT3"

    # Dihedral canonicalization over all cyclic shifts of forward & reversed sequences
    min_pt = min(quant)
    rev = list(reversed(quant))
    cands = [tuple(quant[i:] + quant[:i]) for i, pt in enumerate(quant) if pt == min_pt]
    cands.extend(tuple(rev[i:] + rev[:i]) for i, pt in enumerate(rev) if pt == min_pt)
    canon = min(cands)

    if len(set(quant)) < len(quant):
        return canon, "SELF_TOUCHING_RING"

    area2 = 0
    n = len(quant)
    for i in range(n):
        x1, y1 = quant[i]
        x2, y2 = quant[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
    if area2 == 0:
        return canon, "ZERO_AREA_RING"

    if _ring_has_self_intersection(quant):
        return canon, "SELF_INTERSECTING_RING"

    return canon, None

def _canonicalize_copper_subset(
    pcb: ParsedPcb,
    *,
    net_filter: str | None = None,
) -> dict[str, Any]:
    """Shared canonical geometry representation for tracks, vias, and copper pours.

    Used by BOTH `_pcb_geometry_fingerprint` (full board) and `_net_copper_signature` (locked nets)
    so precision, endpoint sorting, via span/ring metadata, pour ring canonicalization, duplicate
    object multiplicity, and unsupported-geometry disclosure are strictly identical.
    """
    unsupported_items: list[dict[str, Any]] = []
    tracks_out: list[list[Any]] = []
    vias_out: list[list[Any]] = []
    pours_out: list[list[Any]] = []

    # 1. Tracks: sort the two full (x, y) endpoint pairs, keep net, layer, and width.
    for t in pcb.tracks:
        tnet = (t.net or "").strip()
        if net_filter is not None and tnet != net_filter:
            continue
        qx1, qy1 = _quantize_mil(t.x1), _quantize_mil(t.y1)
        qx2, qy2 = _quantize_mil(t.x2), _quantize_mil(t.y2)
        qw = _quantize_mil(t.width)
        lid = int(t.layer_id)
        if None in (qx1, qy1, qx2, qy2, qw) or (qw is not None and qw <= 0) or not is_copper_layer_id(lid):
            unsupported_items.append(
                {
                    "code": "GEOMETRY_CORRUPT_TRACK",
                    "object_type": "track",
                    "id": t.track_id,
                    "net": tnet,
                    "layer_id": lid,
                    "message": f"Track '{t.track_id}' on '{tnet}' has invalid coordinates, width, or non-copper layer {lid}.",
                }
            )
            tracks_out.append([tnet, lid, [qx1, qy1], [qx2, qy2], qw, "CORRUPT"])
            continue
        assert qx1 is not None and qy1 is not None and qx2 is not None and qy2 is not None and qw is not None
        p1, p2 = (qx1, qy1), (qx2, qy2)
        if p2 < p1:
            p1, p2 = p2, p1
        tracks_out.append([tnet, lid, [p1[0], p1[1]], [p2[0], p2[1]], qw])

    # 2. Vias: keep position, outer/hole diameters, and provable layer span; disclose unsupported ring/span.
    for v in pcb.vias:
        vnet = (v.net or "").strip()
        if net_filter is not None and vnet != net_filter:
            continue
        qx, qy = _quantize_mil(v.x), _quantize_mil(v.y)
        qvd, qhd = _quantize_mil(v.via_d), _quantize_mil(v.hole_d)
        vtype = str(getattr(v, "via_type", "NORMAL") or "NORMAL").strip().upper() or "NORMAL"
        s_lid = getattr(v, "start_layer_id", None)
        e_lid = getattr(v, "end_layer_id", None)
        unused_inner = sorted(int(x) for x in (getattr(v, "unused_inner_layers", ()) or ()))
        raw_unsup = getattr(v, "unsupported_reason", None)

        reasons: list[str] = []
        if raw_unsup:
            reasons.extend(str(raw_unsup).split(";"))
        if vtype not in {"NORMAL", "THROUGH"}:
            reasons.append(f"UNSUPPORTED_VIA_TYPE:{vtype}")
        if s_lid is not None or e_lid is not None:
            reasons.append(f"UNSUPPORTED_VIA_LAYER_SPAN:{s_lid}->{e_lid}")
        if unused_inner:
            reasons.append(f"UNSUPPORTED_VIA_UNUSED_INNER_LAYERS:{unused_inner}")
        if None in (qx, qy, qvd, qhd) or (qhd is not None and qhd <= 0) or (qvd is not None and qvd <= 0) or (
            qhd is not None and qvd is not None and qhd > qvd
        ):
            reasons.append("INVALID_VIA_RING_DIMENSIONS")

        dedup_reasons = list(dict.fromkeys(r for r in reasons if r))
        if dedup_reasons:
            is_span = any("SPAN" in r or "TYPE" in r or "LAYER" in r for r in dedup_reasons)
            unsupported_items.append(
                {
                    "code": "GEOMETRY_UNSUPPORTED_VIA_SPAN" if is_span else "GEOMETRY_UNSUPPORTED_VIA_RING",
                    "object_type": "via",
                    "id": v.via_id,
                    "net": vnet,
                    "via_type": vtype,
                    "start_layer_id": s_lid,
                    "end_layer_id": e_lid,
                    "unused_inner_layers": unused_inner,
                    "reasons": dedup_reasons,
                    "message": f"Via '{v.via_id}' on '{vnet}' has unsupported span/ring geometry: {dedup_reasons}.",
                }
            )
            span_repr: Any = ["UNSUPPORTED", vtype, s_lid, e_lid, unused_inner, dedup_reasons]
        else:
            span_repr = ["THROUGH", "ALL_COPPER"]

        vias_out.append([vnet, qx, qy, qvd, qhd, span_repr])

    # 3. Copper pours: compare by net, layer, and canonical single-ring boundary (never by name or vertex count).
    for pr in pcb.pours:
        pnet = (pr.net or "").strip()
        if net_filter is not None and pnet != net_filter:
            continue
        lid = int(pr.layer_id)
        ring_cnt = int(getattr(pr, "raw_ring_count", 1))
        utoks = list(getattr(pr, "unsupported_tokens", ()) or ())
        canon_ring, ring_err = _canonicalize_ring(pr.polygon)
        layer_bad = not is_copper_layer_id(lid)

        pour_issues: list[str] = []
        if layer_bad:
            pour_issues.append(f"NON_COPPER_LAYER:{lid}")
        if ring_cnt != 1 and "MULTI_RING" not in utoks:
            pour_issues.append(f"RING_COUNT:{ring_cnt}")
        pour_issues.extend(utoks)
        if ring_err:
            pour_issues.append(ring_err)
        dedup_pissues = list(dict.fromkeys(pour_issues))

        if dedup_pissues:
            is_unsup = bool(utoks) or ring_cnt > 1
            unsupported_items.append(
                {
                    "code": "GEOMETRY_UNSUPPORTED_POUR_CONTOUR" if is_unsup else "GEOMETRY_CORRUPT_POUR_CONTOUR",
                    "object_type": "pour",
                    "id": pr.pour_id,
                    "net": pnet,
                    "layer_id": lid,
                    "raw_ring_count": ring_cnt,
                    "unsupported_tokens": utoks,
                    "ring_error": ring_err,
                    "reasons": dedup_pissues,
                    "message": f"Pour '{pr.pour_id}' on '{pnet}' layer {lid} has unsupported or corrupt contour: {dedup_pissues}.",
                }
            )
        ring_repr = [[x, y] for x, y in canon_ring] if canon_ring is not None else None
        pours_out.append([pnet, lid, ring_repr, ring_cnt, utoks, ring_err])

    tracks_out.sort(key=lambda item: json.dumps(item, separators=(",", ":")))
    vias_out.sort(key=lambda item: json.dumps(item, separators=(",", ":")))
    pours_out.sort(key=lambda item: json.dumps(item, separators=(",", ":")))
    return {
        "tracks": tracks_out,
        "vias": vias_out,
        "pours": pours_out,
        "unsupported_items": unsupported_items,
        "comparable": not unsupported_items,
    }

def describe_pcb_geometry(pcb: ParsedPcb) -> dict[str, Any]:
    """Compute versioned canonical PCB geometry payload, SHA-256 fingerprint, and unsupported-geometry disclosures."""
    unsupported_items: list[dict[str, Any]] = []

    # Board outline (canonical single ring; disclose unsupported tokens or corrupt contour)
    outline_utoks = list(getattr(pcb, "board_outline_unsupported", ()) or ())
    outline_ring, outline_err = _canonicalize_ring(pcb.board_outline) if pcb.board_outline else (None, None)
    outline_issues = list(dict.fromkeys([*outline_utoks, *([outline_err] if outline_err else [])]))
    if outline_issues:
        unsupported_items.append(
            {
                "code": "GEOMETRY_UNSUPPORTED_OUTLINE" if outline_utoks else "GEOMETRY_CORRUPT_OUTLINE",
                "object_type": "outline",
                "net": None,
                "unsupported_tokens": outline_utoks,
                "ring_error": outline_err,
                "reasons": outline_issues,
                "message": f"Board outline has unsupported or corrupt contour: {outline_issues}.",
            }
        )
    outline_repr = [[x, y] for x, y in outline_ring] if outline_ring is not None else None

    # Components (pose: ref, x, y, normalized angle, layer)
    comps_out: list[list[Any]] = []
    for ref in sorted(pcb.components):
        c = pcb.components[ref]
        qx, qy = _quantize_mil(c.x), _quantize_mil(c.y)
        qa = _quantize_angle_deg(c.angle)
        lid = int(c.layer_id)
        if None in (qx, qy, qa):
            unsupported_items.append(
                {
                    "code": "GEOMETRY_CORRUPT_COMPONENT_POSE",
                    "object_type": "component",
                    "id": ref,
                    "net": None,
                    "message": f"Component '{ref}' has non-finite pose ({c.x}, {c.y}, {c.angle}).",
                }
            )
        comps_out.append([ref, qx, qy, qa, lid])

    copper = _canonicalize_copper_subset(pcb, net_filter=None)
    unsupported_items.extend(copper["unsupported_items"])

    payload = {
        "version": GEOMETRY_FINGERPRINT_VERSION,
        "coord_quant_mil": GEOMETRY_COORD_QUANT_MIL,
        "angle_quant_deg": GEOMETRY_ANGLE_QUANT_DEG,
        "outline": {"ring": outline_repr, "issues": outline_issues},
        "components": comps_out,
        "tracks": copper["tracks"],
        "vias": copper["vias"],
        "pours": copper["pours"],
    }
    return {
        "version": GEOMETRY_FINGERPRINT_VERSION,
        "coord_quant_mil": GEOMETRY_COORD_QUANT_MIL,
        "angle_quant_deg": GEOMETRY_ANGLE_QUANT_DEG,
        "comparable": not unsupported_items,
        "unsupported_items": unsupported_items,
        "outline_issues": outline_issues,
        "payload": payload,
        "sha256": digest(payload),
    }

def _required_nets_from_pcb(pcb: ParsedPcb, explicit: list[str] | None = None) -> set[str]:
    if explicit:
        return set(explicit)
    counts: dict[str, int] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            net = (p.net or "").strip()
            if net and net.upper() not in {"NC", "N/C", "NO_CONNECT"}:
                counts[net] = counts.get(net, 0) + 1
    return {net for net, cnt in counts.items() if cnt >= 2}

def _seg_seg_dist(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> float:
    """Exact 2D Euclidean distance between two line segments (handles endpoints, T-taps, and X-crossings)."""
    def _orient(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    def _on_seg(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> bool:
        return min(px, rx) - 1e-9 <= qx <= max(px, rx) + 1e-9 and min(py, ry) - 1e-9 <= qy <= max(py, ry) + 1e-9

    o1 = _orient(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient(bx1, by1, bx2, by2, ax2, ay2)
    if (o1 > 0.0) != (o2 > 0.0) and (o3 > 0.0) != (o4 > 0.0):
        return 0.0
    if abs(o1) <= 1e-9 and _on_seg(ax1, ay1, bx1, by1, ax2, ay2):
        return 0.0
    if abs(o2) <= 1e-9 and _on_seg(ax1, ay1, bx2, by2, ax2, ay2):
        return 0.0
    if abs(o3) <= 1e-9 and _on_seg(bx1, by1, ax1, ay1, bx2, by2):
        return 0.0
    if abs(o4) <= 1e-9 and _on_seg(bx1, by1, ax2, ay2, bx2, by2):
        return 0.0
    return min(
        _pt_seg_dist(ax1, ay1, bx1, by1, bx2, by2),
        _pt_seg_dist(ax2, ay2, bx1, by1, bx2, by2),
        _pt_seg_dist(bx1, by1, ax1, ay1, ax2, ay2),
        _pt_seg_dist(bx2, by2, ax1, ay1, ax2, ay2),
    )

def _seg_rect_dist(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    rx1: float,
    ry1: float,
    rx2: float,
    ry2: float,
) -> float:
    if (rx1 <= x1 <= rx2 and ry1 <= y1 <= ry2) or (rx1 <= x2 <= rx2 and ry1 <= y2 <= ry2):
        return 0.0
    return min(
        _seg_seg_dist(x1, y1, x2, y2, rx1, ry1, rx2, ry1),
        _seg_seg_dist(x1, y1, x2, y2, rx2, ry1, rx2, ry2),
        _seg_seg_dist(x1, y1, x2, y2, rx2, ry2, rx1, ry2),
        _seg_seg_dist(x1, y1, x2, y2, rx1, ry2, rx1, ry1),
    )

def _pt_in_or_on_polygon(x: float, y: float, poly: list[tuple[float, float]], eps: float = COPPER_CONTACT_EPS_MIL) -> bool:
    n = len(poly)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if _pt_seg_dist(x, y, xj, yj, xi, yi) <= eps:
            return True
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside

def _pad_keys_from_pcb(pcb: ParsedPcb) -> list[tuple[tuple[str, str, str], str, Any]]:
    """Return deterministic `(pad_key, pin_label, PcbPad)` entries preserving multi-pad pins."""
    entries: list[tuple[tuple[str, str, str], str, Any]] = []
    for ref, comp in sorted(pcb.components.items()):
        seen_num: dict[str, int] = {}
        for p in comp.pads:
            pnum = str(p.num)
            occ = seen_num.get(pnum, 0)
            seen_num[pnum] = occ + 1
            key = (ref, pnum, p.elem_id or f"#{occ}")
            entries.append((key, f"{ref}.{pnum}", p))
    return entries

def _is_electrical_net(net: str) -> bool:
    cleaned = net.strip()
    return bool(cleaned) and cleaned.upper() not in _NC_NETS

def verify_candidate_copper_connectivity(
    pcb: ParsedPcb,
    baseline_pcb: ParsedPcb,
    frozen_required_nets: set[str],
    *,
    extra_nets: set[str] | None = None,
    eps_mil: float = COPPER_CONTACT_EPS_MIL,
) -> dict[str, Any]:
    """Verify true physical disk copper connectivity against frozen baseline endpoints.

    Never trusts net-name track existence, lying router reports, GND exemptions, or >20-track
    thresholds. Unions pads, tracks, and plated vias strictly by exact 2D per-layer copper
    contact + plated interlayer barrels; copper pours connect only same-net primitives inside
    the pour polygon on the pour layer. Detects physical opens, cross-net shorts, missing
    endpoints, and unmeasurable geometry (which strictly forbids PASS/delivery).
    """
    check_nets = set(frozen_required_nets) | set(extra_nets or ())
    active_cu = set(active_copper_layers(pcb))
    unmeasured_reasons: list[dict[str, Any]] = []
    unmeasured_nets: set[str] = set()

    if not pcb.components or not active_cu:
        unmeasured_reasons.append(
            {
                "code": "COPPER_NO_BOARD_GEOMETRY",
                "message": "Candidate PCB has no components or no active copper layers.",
            }
        )
        return {
            "verified": False,
            "unmeasured_reasons": unmeasured_reasons,
            "unmeasured_nets": sorted(check_nets),
            "missing_endpoint_nets": [],
            "open_nets": [],
            "short_groups": [],
            "checked_nets": sorted(check_nets),
        }

    # 1. Freeze expected endpoints per net from baseline_pcb.
    baseline_by_net: dict[str, list[tuple[tuple[str, str, str], str]]] = {}
    for key, label, pad in _pad_keys_from_pcb(baseline_pcb):
        net = (pad.net or "").strip()
        if _is_electrical_net(net):
            baseline_by_net.setdefault(net, []).append((key, label))

    # 2. Index candidate pads and validate pad geometry/layers.
    cand_entries = _pad_keys_from_pcb(pcb)
    n_p = len(cand_entries)
    key_to_pad_idx: dict[tuple[str, str, str], int] = {}
    ref_num_to_pad_indices: dict[tuple[str, str], list[int]] = {}
    pad_layers: list[set[int]] = []
    pad_valid: list[bool] = []
    pad_bboxes: list[tuple[float, float, float, float]] = []

    for idx, (key, label, p) in enumerate(cand_entries):
        key_to_pad_idx[key] = idx
        ref_num_to_pad_indices.setdefault((key[0], key[1]), []).append(idx)
        net = (p.net or "").strip()
        geom_ok = (
            all(math.isfinite(v) for v in (p.x, p.y, p.width, p.height))
            and p.width > 0.0
            and p.height > 0.0
        )
        layers: set[int] = set()
        if not geom_ok:
            if net in check_nets:
                unmeasured_nets.add(net)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_INVALID_PAD_GEOMETRY",
                        "net": net,
                        "pin": label,
                        "message": f"Pad {label} on '{net}' has invalid dimensions ({p.width}x{p.height}).",
                    }
                )
        elif p.layer_id == 12:
            if p.plated:
                layers = set(active_cu)
            elif net in check_nets:
                unmeasured_nets.add(net)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_UNPLATED_REQUIRED_PAD",
                        "net": net,
                        "pin": label,
                        "message": f"Required pad {label} on '{net}' is non-plated through-hole.",
                    }
                )
        elif p.layer_id in active_cu:
            layers = {p.layer_id}
        elif net in check_nets:
            unmeasured_nets.add(net)
            unmeasured_reasons.append(
                {
                    "code": "COPPER_UNKNOWN_PAD_LAYER",
                    "net": net,
                    "pin": label,
                    "layer_id": p.layer_id,
                    "message": f"Required pad {label} on '{net}' lies on non-copper layer {p.layer_id}.",
                }
            )
        pad_layers.append(layers)
        pad_valid.append(bool(geom_ok and layers))
        if geom_ok:
            pad_bboxes.append((p.x - p.width / 2.0, p.y - p.height / 2.0, p.x + p.width / 2.0, p.y + p.height / 2.0))
        else:
            pad_bboxes.append((0.0, 0.0, 0.0, 0.0))

    # 3. Validate tracks, vias, and pours before building physical contact graph.
    valid_tracks: list[Any] = []
    for t in pcb.tracks:
        tnet = (t.net or "").strip()
        geom_ok = all(math.isfinite(v) for v in (t.x1, t.y1, t.x2, t.y2, t.width)) and t.width > 0.0
        if not geom_ok:
            if tnet in check_nets or not tnet:
                if tnet:
                    unmeasured_nets.add(tnet)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_INVALID_TRACK_GEOMETRY",
                        "net": tnet or None,
                        "track_id": t.track_id,
                        "message": f"Track '{t.track_id}' has invalid width/coordinates.",
                    }
                )
            continue
        if not is_copper_layer_id(t.layer_id) or t.layer_id not in active_cu:
            if tnet in check_nets:
                unmeasured_nets.add(tnet)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_UNKNOWN_TRACK_LAYER",
                        "net": tnet,
                        "track_id": t.track_id,
                        "layer_id": t.layer_id,
                        "message": f"Track '{t.track_id}' on '{tnet}' uses non-copper layer {t.layer_id}.",
                    }
                )
            continue
        valid_tracks.append(t)

    all_vias_raw = [*pcb.vias, *pcb.footprint_vias]
    valid_vias: list[tuple[Any, float]] = []
    for v in all_vias_raw:
        vnet = (v.net or "").strip()
        v_unsup = getattr(v, "unsupported_reason", None)
        v_type = str(getattr(v, "via_type", "NORMAL") or "NORMAL").strip().upper() or "NORMAL"
        v_span_unsup = (
            v_type not in {"NORMAL", "THROUGH"}
            or getattr(v, "start_layer_id", None) is not None
            or getattr(v, "end_layer_id", None) is not None
            or bool(getattr(v, "unused_inner_layers", ()))
        )
        r = max(float(v.via_d), float(v.hole_d)) / 2.0 if all(math.isfinite(x) for x in (v.x, v.y, v.via_d, v.hole_d)) else -1.0
        ring_invalid = r <= 0.0 or (
            all(math.isfinite(x) for x in (v.hole_d, v.via_d))
            and (v.hole_d <= 0.0 or v.via_d <= 0.0 or v.hole_d > v.via_d)
        )
        if v_unsup or v_span_unsup or ring_invalid:
            if vnet in check_nets or not vnet:
                if vnet:
                    unmeasured_nets.add(vnet)
                code = (
                    "COPPER_UNSUPPORTED_VIA_SPAN"
                    if v_span_unsup or (v_unsup and ("SPAN" in v_unsup or "TYPE" in v_unsup or "LAYER" in v_unsup))
                    else "COPPER_INVALID_VIA_GEOMETRY"
                )
                unmeasured_reasons.append(
                    {
                        "code": code,
                        "net": vnet or None,
                        "via_id": v.via_id,
                        "reason": v_unsup or ("UNSUPPORTED_VIA_SPAN" if v_span_unsup else "INVALID_VIA_RING_DIMENSIONS"),
                        "message": f"Via '{v.via_id}' has unsupported span/ring geometry and cannot be assumed through-connected.",
                    }
                )
            continue
        valid_vias.append((v, r))

    valid_pours: list[Any] = []
    invalid_pour_nets: set[str] = set()
    for pr in pcb.pours:
        pnet = (pr.net or "").strip()
        ring_cnt = int(getattr(pr, "raw_ring_count", 1))
        utoks = tuple(getattr(pr, "unsupported_tokens", ()) or ())
        _c_ring, ring_err = _canonicalize_ring(pr.polygon)
        poly_ok = (
            pr.layer_id in active_cu
            and ring_cnt == 1
            and not utoks
            and ring_err is None
            and len(pr.polygon) >= 3
            and all(math.isfinite(px) and math.isfinite(py) for px, py in pr.polygon)
        )
        if not poly_ok:
            if pnet in check_nets:
                invalid_pour_nets.add(pnet)
                unmeasured_nets.add(pnet)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_UNSUPPORTED_POUR_CONTOUR" if (utoks or ring_cnt > 1) else "COPPER_CORRUPT_POUR_CONTOUR",
                        "net": pnet,
                        "pour_id": pr.pour_id,
                        "layer_id": pr.layer_id,
                        "raw_ring_count": ring_cnt,
                        "unsupported_tokens": list(utoks),
                        "ring_error": ring_err,
                        "message": f"Required net '{pnet}' pour '{pr.pour_id}' has unsupported or corrupt contour.",
                    }
                )
            continue
        if pnet:
            valid_pours.append(pr)

    # 4. Build physical copper union-find (spatial-hashed per layer; NEVER union by net string!).
    n_t = len(valid_tracks)
    n_v = len(valid_vias)
    n_pr = len(valid_pours)
    trk_off = n_p
    via_off = n_p + n_t
    pour_off = n_p + n_t + n_v
    parent = list(range(n_p + n_t + n_v + n_pr))

    def _find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    cell = 100.0

    def _cells(x1: float, y1: float, x2: float, y2: float) -> list[tuple[int, int]]:
        cx0 = int(math.floor(x1 / cell))
        cx1 = int(math.floor(x2 / cell))
        cy0 = int(math.floor(y1 / cell))
        cy1 = int(math.floor(y2 / cell))
        return [(cx, cy) for cx in range(cx0, cx1 + 1) for cy in range(cy0, cy1 + 1)]

    # Spatial index for valid pads per layer
    pad_grid: dict[tuple[int, int, int], list[int]] = {}
    for i in range(n_p):
        if not pad_valid[i]:
            continue
        rx1, ry1, rx2, ry2 = pad_bboxes[i]
        for lid in pad_layers[i]:
            for cx, cy in _cells(rx1 - eps_mil, ry1 - eps_mil, rx2 + eps_mil, ry2 + eps_mil):
                pad_grid.setdefault((lid, cx, cy), []).append(i)

    # 4a. Pad <-> Pad physical contact on shared active layer
    seen_pp: set[tuple[int, int]] = set()
    for bucket in pad_grid.values():
        if len(bucket) < 2:
            continue
        for bi in range(len(bucket)):
            ia = bucket[bi]
            ax1, ay1, ax2, ay2 = pad_bboxes[ia]
            for bj in range(bi + 1, len(bucket)):
                ib = bucket[bj]
                pair = (ia, ib) if ia < ib else (ib, ia)
                if pair in seen_pp or _find(ia) == _find(ib):
                    continue
                seen_pp.add(pair)
                bx1, by1, bx2, by2 = pad_bboxes[ib]
                dx = max(0.0, max(ax1 - bx2, bx1 - ax2))
                dy = max(0.0, max(ay1 - by2, by1 - ay2))
                if math.hypot(dx, dy) <= eps_mil:
                    _union(ia, ib)

    # Spatial index for vias (all copper layers)
    via_grid: dict[tuple[int, int], list[int]] = {}
    for vi, (v, vr) in enumerate(valid_vias):
        for cx, cy in _cells(v.x - vr - eps_mil, v.y - vr - eps_mil, v.x + vr + eps_mil, v.y + vr + eps_mil):
            via_grid.setdefault((cx, cy), []).append(vi)

    # 4b. Via <-> Pad & Via <-> Via
    for vi, (v, vr) in enumerate(valid_vias):
        vnode = via_off + vi
        rad_eps = vr + eps_mil
        cand_pads: set[int] = set()
        for cx, cy in _cells(v.x - rad_eps, v.y - rad_eps, v.x + rad_eps, v.y + rad_eps):
            for lid in active_cu:
                cand_pads.update(pad_grid.get((lid, cx, cy), ()))
        for pi in cand_pads:
            if _find(pi) == _find(vnode):
                continue
            rx1, ry1, rx2, ry2 = pad_bboxes[pi]
            dx = max(0.0, max(rx1 - v.x, v.x - rx2))
            dy = max(0.0, max(ry1 - v.y, v.y - ry2))
            if math.hypot(dx, dy) <= rad_eps:
                _union(pi, vnode)

        cand_vias: set[int] = set()
        for cx, cy in _cells(v.x - rad_eps, v.y - rad_eps, v.x + rad_eps, v.y + rad_eps):
            cand_vias.update(via_grid.get((cx, cy), ()))
        for vj in cand_vias:
            if vj <= vi or _find(vnode) == _find(via_off + vj):
                continue
            v2, vr2 = valid_vias[vj]
            if math.hypot(v.x - v2.x, v.y - v2.y) <= vr + vr2 + eps_mil:
                _union(vnode, via_off + vj)

    # 4c. Track <-> Pad, Track <-> Via, and Track <-> Track (same layer only!)
    trk_grid: dict[tuple[int, int, int], list[int]] = {}
    trk_bboxes: list[tuple[float, float, float, float]] = []
    for ti, t in enumerate(valid_tracks):
        hw = t.width / 2.0 + eps_mil
        tx1, tx2 = min(t.x1, t.x2) - hw, max(t.x1, t.x2) + hw
        ty1, ty2 = min(t.y1, t.y2) - hw, max(t.y1, t.y2) + hw
        trk_bboxes.append((tx1, ty1, tx2, ty2))
        tnode = trk_off + ti
        tcells = _cells(tx1, ty1, tx2, ty2)

        cand_pads: set[int] = set()
        cand_vias: set[int] = set()
        cand_trks: set[int] = set()
        for cx, cy in tcells:
            cand_pads.update(pad_grid.get((t.layer_id, cx, cy), ()))
            cand_vias.update(via_grid.get((cx, cy), ()))
            cand_trks.update(trk_grid.get((t.layer_id, cx, cy), ()))
            trk_grid.setdefault((t.layer_id, cx, cy), []).append(ti)

        for pi in cand_pads:
            if _find(pi) == _find(tnode):
                continue
            rx1, ry1, rx2, ry2 = pad_bboxes[pi]
            if tx2 < rx1 or tx1 > rx2 or ty2 < ry1 or ty1 > ry2:
                continue
            if _seg_rect_dist(t.x1, t.y1, t.x2, t.y2, rx1, ry1, rx2, ry2) <= hw:
                _union(pi, tnode)

        for vi in cand_vias:
            vnode = via_off + vi
            if _find(vnode) == _find(tnode):
                continue
            v, vr = valid_vias[vi]
            if tx2 < v.x - vr or tx1 > v.x + vr or ty2 < v.y - vr or ty1 > v.y + vr:
                continue
            if _pt_seg_dist(v.x, v.y, t.x1, t.y1, t.x2, t.y2) <= vr + hw:
                _union(vnode, tnode)

        for tj in cand_trks:
            onode = trk_off + tj
            if _find(onode) == _find(tnode):
                continue
            ox1, oy1, ox2, oy2 = trk_bboxes[tj]
            if tx2 < ox1 or tx1 > ox2 or ty2 < oy1 or ty1 > oy2:
                continue
            ot = valid_tracks[tj]
            if _seg_seg_dist(t.x1, t.y1, t.x2, t.y2, ot.x1, ot.y1, ot.x2, ot.y2) <= (t.width + ot.width) / 2.0 + eps_mil:
                _union(tnode, onode)

    # 4d. Copper pours (design-level same-net copper polygon flood on matching layer)
    for pi_pr, pr in enumerate(valid_pours):
        prnode = pour_off + pi_pr
        bx1, by1, bx2, by2 = pr.bbox
        pnet = pr.net.strip()
        plid = pr.layer_id

        def _in_pour(px: float, py: float, _bx1: float = bx1, _by1: float = by1, _bx2: float = bx2, _by2: float = by2, _poly: list[tuple[float, float]] = pr.polygon) -> bool:
            if not (_bx1 - eps_mil <= px <= _bx2 + eps_mil and _by1 - eps_mil <= py <= _by2 + eps_mil):
                return False
            return _pt_in_or_on_polygon(px, py, _poly, eps=eps_mil)

        for i, (_k, _lbl, p) in enumerate(cand_entries):
            if pad_valid[i] and (p.net or "").strip() == pnet and plid in pad_layers[i] and _in_pour(p.x, p.y):
                _union(i, prnode)
        for vi, (v, _vr) in enumerate(valid_vias):
            if (v.net or "").strip() == pnet and _in_pour(v.x, v.y):
                _union(via_off + vi, prnode)
        for ti, t in enumerate(valid_tracks):
            if (t.net or "").strip() == pnet and t.layer_id == plid:
                mx, my = (t.x1 + t.x2) / 2.0, (t.y1 + t.y2) / 2.0
                if _in_pour(t.x1, t.y1) or _in_pour(t.x2, t.y2) or _in_pour(mx, my):
                    _union(trk_off + ti, prnode)

    # 5. Evaluate every checked net against frozen baseline endpoints + global cross-net shorts.
    missing_endpoint_nets: list[dict[str, Any]] = []
    open_nets: list[dict[str, Any]] = []

    for net in sorted(check_nets):
        expected_eps = baseline_by_net.get(net, [])
        if len(expected_eps) < 2:
            missing_endpoint_nets.append(
                {
                    "code": "REQUIRED_NET_MISSING_ENDPOINTS",
                    "severity": "error",
                    "net": net,
                    "expected_count": len(expected_eps),
                    "missing_endpoints": [],
                    "message": f"Required net '{net}' has only {len(expected_eps)} baseline pad(s) (need >= 2).",
                }
            )
            continue

        matched_indices: list[tuple[int, str]] = []
        missing_labels: list[str] = []
        used_fallback: set[int] = set()
        for key, label in expected_eps:
            pidx = key_to_pad_idx.get(key)
            if pidx is None:
                cands = [ci for ci in ref_num_to_pad_indices.get((key[0], key[1]), ()) if ci not in used_fallback]
                if cands:
                    pidx = cands[0]
                    used_fallback.add(pidx)
            if pidx is None:
                missing_labels.append(label)
            else:
                matched_indices.append((pidx, label))

        if missing_labels:
            missing_endpoint_nets.append(
                {
                    "code": "REQUIRED_NET_MISSING_ENDPOINTS",
                    "severity": "error",
                    "net": net,
                    "expected_count": len(expected_eps),
                    "missing_endpoints": sorted(missing_labels),
                    "message": f"Required net '{net}' lost frozen endpoint(s): {sorted(missing_labels)}.",
                }
            )
            continue

        if net in unmeasured_nets:
            continue

        groups_by_root: dict[int, list[str]] = {}
        first_pad = cand_entries[matched_indices[0][0]][2]
        for pidx, label in matched_indices:
            groups_by_root.setdefault(_find(pidx), []).append(label)

        if len(groups_by_root) > 1:
            if net in invalid_pour_nets:
                unmeasured_nets.add(net)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_INVALID_POUR_GEOMETRY",
                        "net": net,
                        "message": f"Required net '{net}' has invalid pour polygon and is not connected by tracks alone.",
                    }
                )
                continue
            endpoint_groups = sorted(sorted(g) for g in groups_by_root.values())
            open_nets.append(
                {
                    "code": "COPPER_OPEN",
                    "severity": "error",
                    "net": net,
                    "pad_count": len(matched_indices),
                    "islands": len(endpoint_groups),
                    "endpoint_groups": endpoint_groups,
                    "x_mil": round(first_pad.x, 3),
                    "y_mil": round(first_pad.y, 3),
                    "message": (
                        f"Net '{net}' ({len(matched_indices)} frozen endpoints) is split into "
                        f"{len(endpoint_groups)} disconnected copper islands: {endpoint_groups}."
                    ),
                }
            )

    # Global cross-net physical shorts (any copper island touching >= 2 distinct electrical nets).
    island_nets: dict[int, set[str]] = {}
    island_pins: dict[int, list[tuple[str, float, float]]] = {}
    for i, (_k, label, p) in enumerate(cand_entries):
        if not pad_valid[i]:
            continue
        net = (p.net or "").strip()
        if not _is_electrical_net(net):
            continue
        r = _find(i)
        island_nets.setdefault(r, set()).add(net)
        island_pins.setdefault(r, []).append((label, p.x, p.y))

    short_groups: list[dict[str, Any]] = []
    for root_id, nset in island_nets.items():
        if len(nset) >= 2:
            pins = sorted(island_pins[root_id])
            short_groups.append(
                {
                    "code": "COPPER_SHORT",
                    "severity": "error",
                    "nets": sorted(nset),
                    "endpoints": [lbl for lbl, _, _ in pins],
                    "x_mil": round(pins[0][1], 3),
                    "y_mil": round(pins[0][2], 3),
                    "message": f"Physical copper island shorts nets {sorted(nset)} across endpoints {[lbl for lbl, _, _ in pins][:8]}.",
                }
            )
    short_groups.sort(key=lambda g: g["nets"])

    return {
        "verified": not unmeasured_reasons,
        "unmeasured_reasons": unmeasured_reasons,
        "unmeasured_nets": sorted(unmeasured_nets),
        "missing_endpoint_nets": missing_endpoint_nets,
        "open_nets": open_nets,
        "short_groups": short_groups,
        "checked_nets": sorted(check_nets),
    }

def _detect_pour_masked_unrouted_signals(pcb: ParsedPcb) -> list[str]:
    """Detect non-power/non-GND signal nets whose connectivity relies ONLY on a copper pour/plane.

    Never allows a copper pour to hide unrouted true signal pins!
    """
    from dataclasses import replace as _dc_replace

    if not pcb.pours and not getattr(pcb, "fills", ()):
        return []
    sig_nets: set[str] = set()
    pad_counts: dict[str, int] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            n = (p.net or "").strip()
            if _is_electrical_net(n) and not _POWER_OR_GND_NET_RE.match(n):
                pad_counts[n] = pad_counts.get(n, 0) + 1
    sig_nets = {n for n, cnt in pad_counts.items() if cnt >= 2}
    if not sig_nets:
        return []

    # Re-evaluate physical copper connectivity with pours stripped for signal nets
    no_pour_pcb = _dc_replace(pcb, pours=[], fills=[])
    conn_no_pour = verify_candidate_copper_connectivity(no_pour_pcb, pcb, sig_nets)
    return sorted({item["net"] for item in conn_no_pour["open_nets"] if item["net"] in sig_nets})

def _detect_pcb_half_diff_violations(
    pcb: ParsedPcb,
    unrouted_signal_nets: set[str],
) -> list[dict[str, Any]]:
    """Detect both pad-level unpaired differential nets and routed half-diff pairs."""
    from .interface_topology import find_diff_pair_map

    pad_net_counts: dict[str, int] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            n = (p.net or "").strip()
            if _is_electrical_net(n):
                pad_net_counts[n] = pad_net_counts.get(n, 0) + 1
    track_nets = {(t.net or "").strip() for t in pcb.tracks if (t.net or "").strip()}

    pairs_map, pad_half = find_diff_pair_map(sorted(pad_net_counts))
    violations: list[dict[str, Any]] = []
    for hv in pad_half:
        violations.append(
            {
                "code": "HALF_DIFF_PAIR",
                "severity": "error",
                "stem": hv["stem"],
                "net": hv["present_net"],
                "present_members": [hv["present_net"]],
                "missing_members": [hv["expected_mate"]],
                "message": (
                    f"Differential pair '{hv['stem']}' has only '{hv['present_net']}' "
                    f"(missing mate '{hv['expected_mate']}')."
                ),
            }
        )

    for stem, (p_net, n_net) in sorted(pairs_map.items()):
        if not p_net or not n_net:
            continue
        if pad_net_counts.get(p_net, 0) < 2 or pad_net_counts.get(n_net, 0) < 2:
            continue
        p_routed = (p_net in track_nets) and (p_net not in unrouted_signal_nets)
        n_routed = (n_net in track_nets) and (n_net not in unrouted_signal_nets)
        if p_routed != n_routed:
            routed_leg = p_net if p_routed else n_net
            unrouted_leg = n_net if p_routed else p_net
            violations.append(
                {
                    "code": "HALF_DIFF_PAIR",
                    "severity": "error",
                    "stem": stem,
                    "net": unrouted_leg,
                    "present_members": [routed_leg],
                    "missing_members": [unrouted_leg],
                    "routed_half_diff": True,
                    "message": (
                        f"Differential pair '{stem}' is half-routed: '{routed_leg}' is routed "
                        f"while mate '{unrouted_leg}' is unrouted."
                    ),
                }
            )
    return violations

def _detect_layer_role_violations(pcb: ParsedPcb, board_plan: Any | None) -> list[dict[str, Any]]:
    """Detect signal tracks illegally routed on declared plane layers."""
    if board_plan is None:
        return []
    plane_layers = {int(lid) for lid in (getattr(board_plan, "plane_layers", ()) or ())}
    if not plane_layers:
        return []
    violations: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for t in pcb.tracks:
        net = (t.net or "").strip()
        if int(t.layer_id) in plane_layers and not _POWER_OR_GND_NET_RE.match(net):
            key = (net, int(t.layer_id))
            if key in seen:
                continue
            seen.add(key)
            violations.append(
                {
                    "code": "LAYER_ROLE_CONFLICT",
                    "severity": "error",
                    "net": net,
                    "layer_id": int(t.layer_id),
                    "message": f"Signal net '{net}' has copper track routed on declared PLANE layer {t.layer_id}.",
                }
            )
    return violations


# ===========================================================================
# Section 4: Crystal Cluster Discovery, Layout Grade Normalization & EMC Keepouts/Slots
# ===========================================================================

POWER_RAIL_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|\+?3V3|\+?5V|\+?12V|\+?24V|\+?1V8|\+?1V2)$",
    re.IGNORECASE,
)

GND_RAIL_RE = re.compile(r"^(GND|AGND|PGND|DGND|VSS)$", re.IGNORECASE)

_FIDUCIAL_REF_RE = re.compile(r"^(?:MARK|FID)(?:[\d_-].*)?$", re.IGNORECASE)

_FIDUCIAL_META_RE = re.compile(r"(?:fiducial|mark[-_ ]?point|optical[-_ ]?mark)", re.IGNORECASE)

_OSC_PWR_RE = re.compile(
    r"^(?:\+?(?:1V\d|2V\d|3V3|5V)\w*|P\dV\d\w*|V(?:DD|CC|IO|PP|3P3|1P8)\w*|.*_(?:VDD|VCC|3V3|1V8|5V))$",
    re.IGNORECASE,
)

_OSC_ACTIVE_CTRL_OR_OUT_RE = re.compile(
    r"(?:^|_)(?:EN|OE|STBY|TRI|INH|ENABLE|STANDBY|OUT|CLK|REF_?CLK|MCLK|SCLK|SYSCLK|50M|25M|24M|27M|OSC_?OUT)(?:$|_|\d)",
    re.IGNORECASE,
)

_OSC_ACTIVE_META_RE = re.compile(r"(?:^|[^A-Z])(?:OSC|XO|TCXO|VCXO|SG-8018|SIT\d{4}|CMOS[-_ ]?OSC|ACTIVE[-_ ]?OSC)(?:[^A-Z]|$)", re.IGNORECASE)

_CMC_META_RE = re.compile(r"(?:ACT45B|\bCMC\d*\b|COMMON[-_ ]?MODE|DLW[0-9A-Z]*|ACM\d{3,4}|WCM\d{3,4}|CHOKE)", re.IGNORECASE)

def _is_optical_fiducial(des: str, comp: PcbComponent) -> bool:
    """Return True for optical fiducials (`MARK*`, `FID*`, `Mark-Point*`) — never M3 mounting holes."""
    if _FIDUCIAL_REF_RE.match((des or "").strip()):
        return True
    meta = f"{comp.footprint_name} {comp.mpn} {comp.value}"
    return bool(_FIDUCIAL_META_RE.search(meta))

def _is_active_cmos_oscillator(
    des: str,
    comp: PcbComponent,
    xtal_cluster: dict[str, Any] | None = None,
) -> bool:
    """Return True for 4-pin active CMOS oscillators (`VDD`/`VCC` + `EN`/`OE`/`STBY` + `OUT`/`CLK`), NOT passive XTALs."""
    if xtal_cluster is not None and xtal_cluster.get("kind") == "active_xo":
        return True
    if len(comp.pads) < 4:
        return False
    nets = [str(p.net or "").strip() for p in comp.pads if p.net]
    has_pwr = any(_OSC_PWR_RE.match(n) and not GND_RAIL_RE.match(n) for n in nets)
    if not has_pwr:
        return False
    has_active_sig = any(
        _OSC_ACTIVE_CTRL_OR_OUT_RE.search(n) and not GND_RAIL_RE.match(n) and not _OSC_PWR_RE.match(n)
        for n in nets
    )
    meta = f"{des} {comp.mpn} {comp.value} {comp.footprint_name}"
    if has_active_sig or _OSC_ACTIVE_META_RE.search(meta) or any(GND_RAIL_RE.match(n) for n in nets):
        return True
    return False

def _is_common_mode_choke(des: str, comp: PcbComponent) -> bool:
    """Return True for 4-pin common-mode chokes (`ACT45B`, `CMC`, `DLW*`) — excluded from `BUCK_SLVA477` keepouts."""
    meta = f"{des} {comp.mpn} {comp.value} {comp.footprint_name}"
    if _CMC_META_RE.search(meta):
        return True
    if len(comp.pads) == 4:
        non_gnd_nets = {p.net for p in comp.pads if p.net and not GND_RAIL_RE.match(p.net)}
        if len(non_gnd_nets) >= 3 or all(not GND_RAIL_RE.match(p.net or "") for p in comp.pads):
            return True
    return False

def _region_geom_signature(
    layer_id: int,
    prohibit_types: list[str] | tuple[str, ...],
    polygon: list[tuple[float, float]] | tuple[tuple[float, float], ...],
    bbox: tuple[float, float, float, float] | None = None,
) -> tuple[int, tuple[str, ...], tuple[float, ...]]:
    proh_key = tuple(sorted(str(t).upper() for t in prohibit_types))
    if polygon:
        xs = [float(p[0]) for p in polygon]
        ys = [float(p[1]) for p in polygon]
        box_key = (
            round(min(xs) * 2.0) / 2.0,
            round(min(ys) * 2.0) / 2.0,
            round(max(xs) * 2.0) / 2.0,
            round(max(ys) * 2.0) / 2.0,
            float(len(polygon)),
        )
    elif bbox is not None:
        box_key = (
            round(float(bbox[0]) * 2.0) / 2.0,
            round(float(bbox[1]) * 2.0) / 2.0,
            round(float(bbox[2]) * 2.0) / 2.0,
            round(float(bbox[3]) * 2.0) / 2.0,
            0.0,
        )
    else:
        box_key = (0.0, 0.0, 0.0, 0.0, 0.0)
    return (int(layer_id), proh_key, box_key)

def _dedup_region_specs(regions: list[RegionSpec]) -> list[RegionSpec]:
    """Deduplicate `RegionSpec`s by `(layer_id, name)` and geometric signature so repeated runs never double keepouts."""
    out: list[RegionSpec] = []
    seen_names: set[tuple[int, str]] = set()
    seen_geoms: set[tuple[int, tuple[str, ...], tuple[float, ...]]] = set()
    for reg in regions:
        nm = (reg.name or "").strip()
        nk = (int(reg.layer_id), nm) if nm else None
        gk = _region_geom_signature(reg.layer_id, reg.prohibit_types, reg.polygon)
        if (nk is not None and nk in seen_names) or gk in seen_geoms:
            continue
        if nk is not None:
            seen_names.add(nk)
        seen_geoms.add(gk)
        out.append(reg)
    return out

def normalize_layout_score_grade(layout_score: dict[str, Any]) -> dict[str, Any]:
    """Guarantee a low layout score (`< 60`) or `hard_blocked=True` NEVER maps to `'GOOD'` or `'CARBON'`."""
    out = dict(layout_score)
    score = int(out.get("score", 0))
    hard_blocked = bool(out.get("hard_blocked", False))
    overlaps = int(out.get("overlaps", 0) or 0)
    offboard = int(out.get("offboard", 0) or 0)
    if hard_blocked:
        out["grade"] = "BLOCKED" if score >= 55 else "POOR"
    elif score >= 92 and overlaps == 0 and offboard == 0:
        out["grade"] = "CARBON"
    elif score >= 75:
        out["grade"] = "GOOD"
    elif score >= 55:
        out["grade"] = "FAIR"
    else:
        out["grade"] = "POOR"
    return out

def _comp_size(comp: PcbComponent) -> tuple[float, float]:
    bx1, by1, bx2, by2 = comp.bbox
    return (max(45.0, bx2 - bx1), max(45.0, by2 - by1))

def _rotated_comp_size(comp: PcbComponent, new_angle: float) -> tuple[float, float]:
    w, h = _comp_size(comp)
    if int(round(abs(new_angle - comp.angle))) % 180 == 90:
        return (h, w)
    return (w, h)

def _rotated_pad_offset(pdx0: float, pdy0: float, base_angle: float, new_angle: float) -> tuple[float, float]:
    diff = (new_angle - base_angle) % 360.0
    if abs(diff) < 1e-3:
        return (pdx0, pdy0)
    rad = math.radians(diff)
    ca, sa = math.cos(rad), math.sin(rad)
    return (pdx0 * ca - pdy0 * sa, pdx0 * sa + pdy0 * ca)

def _boxes_overlap_area(a: tuple[float, float, float, float], b: tuple[float, float, float, float], margin: float = 15.0) -> float:
    ox = min(a[2] + margin, b[2] + margin) - max(a[0] - margin, b[0] - margin)
    oy = min(a[3] + margin, b[3] + margin) - max(a[1] - margin, b[1] - margin)
    if ox <= 0.0 or oy <= 0.0:
        return 0.0
    return ox * oy

def _rect_poly(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [
        (round(x0, 2), round(y0, 2)),
        (round(x1, 2), round(y0, 2)),
        (round(x1, 2), round(y1, 2)),
        (round(x0, 2), round(y1, 2)),
    ]

def _world_pads_for_comp(
    comp: PcbComponent,
    placement: tuple[float, float, float, int] | None = None,
) -> list[tuple[float, float, float, float, str, str]]:
    if placement is None:
        return [(p.x, p.y, p.width, p.height, p.net, p.num) for p in comp.pads]
    cx, cy, ang, _lid = placement
    rot90 = int(round(abs(ang - comp.angle))) % 180 == 90
    out: list[tuple[float, float, float, float, str, str]] = []
    for p in comp.pads:
        rdx, rdy = _rotated_pad_offset(p.x - comp.x, p.y - comp.y, comp.angle, ang)
        pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
        out.append((cx + rdx, cy + rdy, pw, ph, p.net, p.num))
    return out

def discover_crystal_clusters(pcb: ParsedPcb) -> list[dict[str, Any]]:
    """Discover ST `AN2867` passive Pi-sandwich crystals (`IC -> C_L1/C_L2 -> X`) and active 4-pin `XO` clusters.

    Enforces the Golden Inline Pi-Sandwich topology (`IC -> inward-signal/outward-GND load caps C_L1/C_L2 -> Crystal X`),
    eliminating the classic `IC -> X -> C_L` open-stub anti-pattern and ensuring keepouts cover the entire cluster.
    """
    comps = pcb.components
    ic_set = {d for d, c in comps.items() if d.upper().startswith("U") or len(c.pads) >= 6}
    net_to_comps: dict[str, list[str]] = {}
    for des, comp in comps.items():
        for p in comp.pads:
            if p.net:
                net_to_comps.setdefault(p.net, []).append(des)

    clusters: list[dict[str, Any]] = []
    for des, comp in sorted(comps.items()):
        ud = des.upper()
        if not ud.startswith(("X", "Y")) or len(comp.pads) < 2:
            continue
        sig_nets: list[str] = []
        vdd_nets: list[str] = []
        for p in comp.pads:
            if not p.net:
                continue
            if GND_RAIL_RE.match(p.net):
                continue
            if POWER_RAIL_RE.match(p.net) or _OSC_PWR_RE.match(p.net):
                if p.net not in vdd_nets:
                    vdd_nets.append(p.net)
            elif p.net not in sig_nets:
                sig_nets.append(p.net)

        # Case 1: Passive 2-pad or 4-pad Crystal (`0` VDD rail pads, `2` resonant signal nets)
        if not vdd_nets and len(sig_nets) == 2:
            net_a, net_b = sig_nets[0], sig_nets[1]
            series_parts: list[str] = []

            def _ics_reaching_osc(
                osc_net: str,
                x_des: str = des,
                ser_out: list[str] = series_parts,
            ) -> tuple[set[str], dict[str, str]]:
                found = {d for d in net_to_comps.get(osc_net, []) if d in ic_set and d != x_des}
                ic_net_map = {d: osc_net for d in found}
                if found:
                    return found, ic_net_map
                # Follow 1-hop 2-pin series component (e.g. ESP32-C6 XTAL_P 24 nH inductor / 0Ω resistor)
                for cand in sorted(set(net_to_comps.get(osc_net, []))):
                    if cand == x_des or not cand.upper().startswith(("L", "R")) or cand.upper().startswith("LED"):
                        continue
                    cpads = comps[cand].pads
                    if len(cpads) != 2:
                        continue
                    other_nets = [cp.net for cp in cpads if cp.net and cp.net != osc_net and not GND_RAIL_RE.match(cp.net) and not POWER_RAIL_RE.match(cp.net)]
                    for onet in other_nets:
                        hop_ics = {d for d in net_to_comps.get(onet, []) if d in ic_set and d != x_des}
                        if hop_ics:
                            if cand not in ser_out:
                                ser_out.append(cand)
                            for hic in hop_ics:
                                ic_net_map[hic] = onet
                            found |= hop_ics
                return found, ic_net_map

            ics_a, map_a = _ics_reaching_osc(net_a)
            ics_b, map_b = _ics_reaching_osc(net_b)
            shared_ics = sorted(ics_a & ics_b)
            parent_ic = shared_ics[0] if shared_ics else (sorted(ics_a | ics_b)[0] if (ics_a | ics_b) else None)
            ic_net_a = map_a.get(parent_ic or "", net_a)
            ic_net_b = map_b.get(parent_ic or "", net_b)

            def _find_shunt_load_cap(osc_net: str, x_des: str = des) -> str | None:
                for cand in sorted(set(net_to_comps.get(osc_net, []))):
                    if cand == x_des or not cand.upper().startswith("C"):
                        continue
                    c_pads = comps[cand].pads
                    if len(c_pads) == 2 and any(GND_RAIL_RE.match(cp.net or "") for cp in c_pads):
                        return cand
                return None

            cap_a = _find_shunt_load_cap(net_a)
            cap_b = _find_shunt_load_cap(net_b)
            members = [des] + [c for c in (cap_a, cap_b) if c] + list(series_parts)
            clusters.append(
                {
                    "kind": "passive_pi_sandwich",
                    "xtal": des,
                    "parent_ic": parent_ic,
                    "net_a": net_a,
                    "net_b": net_b,
                    "ic_net_a": ic_net_a,
                    "ic_net_b": ic_net_b,
                    "cap_a": cap_a,
                    "cap_b": cap_b,
                    "series_parts": series_parts,
                    "members": members,
                }
            )
        # Case 2: Active 4-pin Oscillator (`VDD` pad + `GND` pad + clock/OE signal nets)
        elif vdd_nets and sig_nets:
            members_set = {des}
            damping_res: list[str] = []
            oe_res: list[str] = []
            decap: str | None = None
            for snet in sig_nets:
                for peer in sorted(set(net_to_comps.get(snet, []))):
                    if peer == des or not peer.upper().startswith("R") or len(comps[peer].pads) != 2:
                        continue
                    other_nets = [pp.net for pp in comps[peer].pads if pp.net and pp.net != snet]
                    if other_nets and POWER_RAIL_RE.match(other_nets[0]):
                        oe_res.append(peer)
                    else:
                        damping_res.append(peer)
                    members_set.add(peer)
            # Find nearest local 2-pad decoupling cap on the same VDD rail (within 260 mil if placed)
            best_d = 260.0
            for peer in sorted(set(net_to_comps.get(vdd_nets[0], []))):
                if not peer.upper().startswith("C") or len(comps[peer].pads) != 2:
                    continue
                if not any(GND_RAIL_RE.match(pp.net or "") for pp in comps[peer].pads):
                    continue
                dist = math.hypot(comps[peer].x - comp.x, comps[peer].y - comp.y)
                if dist <= best_d:
                    best_d = dist
                    decap = peer
            if decap:
                members_set.add(decap)
            clusters.append(
                {
                    "kind": "active_xo",
                    "xtal": des,
                    "vdd_net": vdd_nets[0],
                    "sig_nets": sig_nets,
                    "damping_resistors": damping_res,
                    "oe_resistors": oe_res,
                    "decap": decap,
                    "members": sorted(members_set),
                }
            )
    return clusters

def synthesize_emc_keepouts_and_slots(
    pcb: ParsedPcb,
    placements: dict[str, tuple[float, float, float, int]] | None = None,
    board_bbox: tuple[float, float, float, float] | None = None,
) -> tuple[list[RegionSpec], list[CutoutSlotSpec]]:
    """Synthesize full 4-layer industrial EMC & safety keepouts + segmented `1.60 mm` HV milled slots (`v0.9.0`):

      1. ST `AN2867` §7.2 Crystals (`{X + C_L1 + C_L2}` full-cluster bbox!): `L1` `no-pours`,
         **`L2_GND (15)` 100% UNCUT solid Faraday shield**, `L3 (16)` & `L4 (2)` `no-wires + no-pours`;
      2. TI `SLVA477` Shielded Buck Inductors (`L*` >= 120 mil): `L1` body `no-pours` + pad-inset (`18 mil`)
         central belly `L1 / L3 / L4` `no-wires` (zero pad self-lock!), **`L2_GND (15)` 100% UNCUT**;
      3. IEEE 802.3 RJ45 Magnetics Secondary (`HR911105A` / `ETH_SHIELD`): all-4-layer `no-pours` over secondary
         half while preserving `L2_GND` under primary `TD/RD` differential pins;
      4. IEC 60664-1 `220VAC` Relays (`RLY*` + HV terminals): all-4-layer `no-pours` (`L2/L3` `no-wires`) +
         primary-to-secondary 4-layer `no-wires` barrier + segmented `63 mil (1.60 mm)` physical milled slots
         (`CutoutSlotSpec`) with FR-4 structural ribs;
      5. M3 Mounting Holes (`TP1..TP4` zero-pad holes): inner-layer `15/16` anti-burr pullback;
      6. NEVER cuts `L2_GND` under common-ground optocouplers (`EL357N`) or `50-ohm` coaxial connectors (`U.FL/SMA`).
    """
    from .pcb_macros import classify_relay_pads, collect_true_hv_nets_and_refs

    regions: list[RegionSpec] = []
    slots: list[CutoutSlotSpec] = []
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46) or [1, 2]
    inner_copper_layers = [lid for lid in copper_layers if 15 <= lid <= 46]
    has_4layer = len(inner_copper_layers) >= 2
    xtal_clusters = {cl["xtal"]: cl for cl in discover_crystal_clusters(pcb)}

    def _comp_world_bbox(d_ref: str) -> tuple[float, float, float, float]:
        c_obj = pcb.components[d_ref]
        if placements and d_ref in placements:
            px, py, pang, _plid = placements[d_ref]
            pw, ph = _rotated_comp_size(c_obj, pang)
            return (px - pw / 2.0, py - ph / 2.0, px + pw / 2.0, py + ph / 2.0)
        cw, ch = _comp_size(c_obj)
        return (c_obj.x - cw / 2.0, c_obj.y - ch / 2.0, c_obj.x + cw / 2.0, c_obj.y + ch / 2.0)

    hv_nets, _hv_refs_top, _rly_map = collect_true_hv_nets_and_refs(pcb)
    relay_lv_xs: list[float] = []
    rotated_relay_gaps: list[tuple[str, int, float, float, float, float]] = []
    relay_hv_xs: list[float] = []
    relay_ys: list[float] = []
    relay_coil_nets_by_ref: dict[str, set[str]] = {}
    relay_hv_nets_by_ref: dict[str, set[str]] = {}

    for des in pcb.components:
        if des.upper().startswith("RLY"):
            rinfo = classify_relay_pads(pcb, des)
            relay_coil_nets_by_ref[des] = set(rinfo["coil_nets"])
            relay_hv_nets_by_ref[des] = set(rinfo["hv_nets"])
            hv_nets.update(rinfo["hv_nets"])

    has_6layer = len(copper_layers) >= 6

    # Precompute world pad boxes per copper layer so auto-synthesized EMI TRACK keepouts
    # NEVER land on top of a crystal's own pads or an opposite-side component's pads!
    world_pads_by_layer: dict[int, list[tuple[float, float, float, float]]] = {}
    for p_des, p_comp in pcb.components.items():
        if placements and p_des in placements:
            px_c, py_c, pang_c, plid_c = placements[p_des]
            rot90_c = int(round(abs(pang_c - p_comp.angle))) % 180 == 90
            for pad_c in p_comp.pads:
                odx_c, ody_c = _rotated_pad_offset(pad_c.x - p_comp.x, pad_c.y - p_comp.y, p_comp.angle, pang_c)
                pwx = px_c + odx_c
                pwy = py_c + ody_c
                pw_c = pad_c.height if rot90_c else pad_c.width
                ph_c = pad_c.width if rot90_c else pad_c.height
                t_lids = (1, 2) if pad_c.layer_id == 12 else (int(plid_c),)
                for tl in t_lids:
                    world_pads_by_layer.setdefault(tl, []).append(
                        (pwx - pw_c / 2.0, pwy - ph_c / 2.0, pwx + pw_c / 2.0, pwy + ph_c / 2.0)
                    )
        else:
            for pad_c in p_comp.pads:
                t_lids = (1, 2) if pad_c.layer_id == 12 else (pad_c.layer_id if pad_c.layer_id in {1, 2} else 1,)
                for tl in t_lids:
                    world_pads_by_layer.setdefault(tl, []).append(
                        (pad_c.x - pad_c.width / 2.0, pad_c.y - pad_c.height / 2.0, pad_c.x + pad_c.width / 2.0, pad_c.y + pad_c.height / 2.0)
                    )

    def _rect_hits_layer_pad(rx0: float, ry0: float, rx1: float, ry1: float, lid_chk: int, pad_margin: float = 8.0) -> bool:
        for px0, py0, px1, py1 in world_pads_by_layer.get(lid_chk, ()):
            if min(rx1 + pad_margin, px1) > max(rx0 - pad_margin, px0) and min(ry1 + pad_margin, py1) > max(ry0 - pad_margin, py0):
                return True
        return False

    for des, comp in sorted(pcb.components.items()):
        if placements and des in placements:
            cx, cy, ang, _lid = placements[des]
            mount_lid = int(_lid) if int(_lid) in {1, 2} else 1
            w, h = _rotated_comp_size(comp, ang)
            rot90 = int(round(abs(ang - comp.angle))) % 180 == 90
            pads_world = [
                (
                    cx + _rotated_pad_offset(p.x - comp.x, p.y - comp.y, comp.angle, ang)[0],
                    cy + _rotated_pad_offset(p.x - comp.x, p.y - comp.y, comp.angle, ang)[1],
                    p.height if rot90 else p.width,
                    p.width if rot90 else p.height,
                    p.net,
                )
                for p in comp.pads
            ]
        else:
            cx, cy = comp.x, comp.y
            mount_lid = comp.layer_id if comp.layer_id in {1, 2} else 1
            w, h = _comp_size(comp)
            pads_world = [(p.x, p.y, p.width, p.height, p.net) for p in comp.pads]
        opp_lid = 2 if mount_lid == 1 else 1

        u_des = des.upper()

        # (1) ST AN2867 §7.2 Full-Cluster `{X + C_L1 + C_L2}` Passive Crystal Stack (layer-aware for dual-side & 6L!)
        #     Exclude 4-pin active CMOS oscillators (`VDD`/`VCC` + `EN`/`OE`/`STBY` + `OUT`/`CLK`) from passive XTAL keepouts!
        is_active_xo = u_des.startswith(("X", "Y")) and _is_active_cmos_oscillator(des, comp, xtal_clusters.get(des))
        if u_des.startswith(("X", "Y")) and des in xtal_clusters and not is_active_xo:
            cl_members = [
                m
                for m in xtal_clusters[des]["members"]
                if m in pcb.components
                and (
                    m == des
                    or math.hypot(_comp_world_bbox(m)[0] - (cx - w / 2.0), _comp_world_bbox(m)[1] - (cy - h / 2.0)) <= 420.0
                )
            ]
            m_boxes = [_comp_world_bbox(m) for m in cl_members]
            kx0 = min(b[0] for b in m_boxes)
            ky0 = min(b[1] for b in m_boxes)
            kx1 = max(b[2] for b in m_boxes)
            ky1 = max(b[3] for b in m_boxes)
            halo1, halo34 = 14.0, 20.0
            rx0, ry0, rx1, ry1 = kx0 - halo1, ky0 - halo1, kx1 + halo1, ky1 + halo1
            # Clamp L1 XTAL keepout >= 15 mil away from neighboring connector GND pads (never starve connector ground pours)
            cl_set_ko = set(cl_members)
            for c_des_k, c_comp_k in pcb.components.items():
                if c_des_k in cl_set_ko or not c_des_k.upper().startswith(("CN", "J", "USB", "RJ", "TB")):
                    continue
                if placements and c_des_k in placements:
                    cpads_k = _world_pads_for_comp(c_comp_k, placements[c_des_k])
                else:
                    cpads_k = [(p.x, p.y, p.width, p.height, p.net, p.layer_id) for p in c_comp_k.pads]
                for px_k, py_k, pw_k, ph_k, pn_k, pl_k in cpads_k:
                    if pl_k not in {mount_lid, 12} or not GND_RAIL_RE.match(pn_k or ""):
                        continue
                    px0, py0, px1, py1 = px_k - pw_k / 2.0 - 15.0, py_k - ph_k / 2.0 - 15.0, px_k + pw_k / 2.0 + 15.0, py_k + ph_k / 2.0 + 15.0
                    if rx1 <= px0 or rx0 >= px1 or ry1 <= py0 or ry0 >= py1:
                        continue
                    # Trim only the overlapping halo side while preserving full {X, C_L1, C_L2} coverage
                    if py0 > ky1 and ry1 > py0:
                        ry1 = max(ky1 + 2.0, py0)
                    elif py1 < ky0 and ry0 < py1:
                        ry0 = min(ky0 - 2.0, py1)
                    elif px0 > kx1 and rx1 > px0:
                        rx1 = max(kx1 + 2.0, px0)
                    elif px1 < kx0 and rx0 < px1:
                        rx0 = min(kx0 - 2.0, px1)
            regions.append(
                RegionSpec(
                    layer_id=mount_lid,
                    polygon=_rect_poly(rx0, ry0, rx1, ry1),
                    prohibit_types=["COPPER", "PLANE"],
                    name=f"XTAL_AN2867_L1_{des}" if mount_lid == 1 else f"XTAL_AN2867_L{mount_lid}_{des}",
                )
            )
            if has_4layer and not has_6layer:
                regions.append(
                    RegionSpec(
                        layer_id=16,
                        polygon=_rect_poly(kx0 - halo34, ky0 - halo34, kx1 + halo34, ky1 + halo34),
                        prohibit_types=["TRACK", "COPPER", "PLANE"],
                        name=f"XTAL_AN2867_L3_{des}",
                    )
                )
            if opp_lid in copper_layers and not has_6layer and not _rect_hits_layer_pad(
                kx0 - halo34, ky0 - halo34, kx1 + halo34, ky1 + halo34, opp_lid
            ):
                regions.append(
                    RegionSpec(
                        layer_id=opp_lid,
                        polygon=_rect_poly(kx0 - halo34, ky0 - halo34, kx1 + halo34, ky1 + halo34),
                        prohibit_types=["COMPONENT", "TRACK", "COPPER", "PLANE"],
                        name=f"XTAL_AN2867_L4_{des}" if opp_lid == 2 else f"XTAL_AN2867_OPP_L{opp_lid}_{des}",
                    )
                )
        elif u_des.startswith("X") and not is_active_xo:
            halo1, halo34 = 16.0, 24.0
            regions.append(
                RegionSpec(
                    layer_id=mount_lid,
                    polygon=_rect_poly(cx - w / 2 - halo1, cy - h / 2 - halo1, cx + w / 2 + halo1, cy + h / 2 + halo1),
                    prohibit_types=["COPPER", "PLANE"],
                    name=f"XTAL_AN2867_L1_{des}" if mount_lid == 1 else f"XTAL_AN2867_L{mount_lid}_{des}",
                )
            )
            if has_4layer and not has_6layer:
                regions.append(
                    RegionSpec(
                        layer_id=16,
                        polygon=_rect_poly(cx - w / 2 - halo34, cy - h / 2 - halo34, cx + w / 2 + halo34, cy + h / 2 + halo34),
                        prohibit_types=["TRACK", "COPPER", "PLANE"],
                        name=f"XTAL_AN2867_L3_{des}",
                    )
                )
            if opp_lid in copper_layers and not has_6layer and not _rect_hits_layer_pad(
                cx - w / 2 - halo34, cy - h / 2 - halo34, cx + w / 2 + halo34, cy + h / 2 + halo34, opp_lid
            ):
                regions.append(
                    RegionSpec(
                        layer_id=opp_lid,
                        polygon=_rect_poly(cx - w / 2 - halo34, cy - h / 2 - halo34, cx + w / 2 + halo34, cy + h / 2 + halo34),
                        prohibit_types=["COMPONENT", "TRACK", "COPPER", "PLANE"],
                        name=f"XTAL_AN2867_L4_{des}" if opp_lid == 2 else f"XTAL_AN2867_OPP_L{opp_lid}_{des}",
                    )
                )

        # (2) TI SLVA477 Buck Shielded Power Inductor (layer-aware for dual-side & 6L dual-GND isolation!)
        #     Exclude 4-pin common-mode chokes (`ACT45B`, `CMC`, `DLW*`) from Buck power-inductor keepouts!
        elif (
            u_des.startswith("L")
            and not u_des.startswith("LED")
            and max(w, h) >= 120.0
            and not _is_common_mode_choke(des, comp)
        ):
            regions.append(
                RegionSpec(
                    layer_id=mount_lid,
                    polygon=_rect_poly(cx - w / 2 - 8.0, cy - h / 2 - 8.0, cx + w / 2 + 8.0, cy + h / 2 + 8.0),
                    prohibit_types=["COPPER", "PLANE"],
                    name=f"BUCK_SLVA477_BODY_L{mount_lid}_{des}",
                )
            )
            if len(pads_world) == 2:
                (x_a, y_a, wa, ha, _), (x_b, y_b, wb, hb, _) = pads_world
                if abs(x_a - x_b) >= abs(y_a - y_b):
                    lx_max = min(x_a + wa / 2, x_b + wb / 2) if x_a < x_b else (x_b + wb / 2)
                    rx_min = (x_b - wb / 2) if x_a < x_b else (x_a - wa / 2)
                    gx0, gx1 = lx_max + 18.0, rx_min - 18.0
                    gy0, gy1 = cy - h / 2 + 6.0, cy + h / 2 - 6.0
                else:
                    by_max = (y_a + ha / 2) if y_a < y_b else (y_b + hb / 2)
                    ty_min = (y_b - hb / 2) if y_a < y_b else (y_a - ha / 2)
                    gx0, gx1 = cx - w / 2 + 6.0, cx + w / 2 - 6.0
                    gy0, gy1 = by_max + 18.0, ty_min - 18.0
                if gx1 - gx0 >= 20.0 and gy1 - gy0 >= 20.0:
                    belly_poly = _rect_poly(gx0, gy0, gx1, gy1)
                    belly_lids = [mount_lid] if has_6layer else [lid for lid in (1, 16, 2) if lid in copper_layers]
                    for blid in belly_lids:
                        if blid != mount_lid and _rect_hits_layer_pad(gx0, gy0, gx1, gy1, blid):
                            continue
                        regions.append(
                            RegionSpec(
                                layer_id=blid,
                                polygon=belly_poly,
                                prohibit_types=["TRACK", "COPPER", "PLANE"],
                                name=f"BUCK_SLVA477_BELLY_L{blid}_{des}",
                            )
                        )

        # (3) IEEE 802.3 Ethernet RJ45 Magnetics Secondary (`ETH_SHIELD` / `HR911105A`)
        elif any(pn == "ETH_SHIELD" for *_, pn in pads_world) and len(pads_world) >= 8:
            prim_ys = [py + ph / 2 for _, py, _, ph, pn in pads_world if pn.startswith("ETH_T") or pn.startswith("ETH_R")]
            sec_ys = [py for _, py, _, _, pn in pads_world if pn == "ETH_SHIELD"]
            if prim_ys and sec_ys and max(sec_ys) > max(prim_ys):
                y_split = max(prim_ys) + 35.0
                rj_poly = _rect_poly(cx - w / 2 - 5.0, y_split, cx + w / 2 + 5.0, cy + h / 2)
                for clid in copper_layers:
                    p_types = ["TRACK", "COPPER", "PLANE"] if 15 <= clid <= 46 else ["COPPER", "PLANE"]
                    regions.append(RegionSpec(layer_id=clid, polygon=rj_poly, prohibit_types=p_types, name=f"ETH_RJ45_ISO_L{clid}_{des}"))

        # (4) Collect 220VAC Relay primary vs secondary pad X separation for barrier & milled slot!
        #     Uses pure-topology coil/contact classification (100% immune to EasyEDA client auto-nets like `$2N14`!)
        if u_des.startswith("RLY") and pads_world:
            r_coil = relay_coil_nets_by_ref.get(des, set())
            r_hv = relay_hv_nets_by_ref.get(des, set())
            lv = [pad for pad in pads_world if pad[-1] in r_coil or (pad[-1] not in r_hv and (
                POWER_RAIL_RE.match(pad[-1] or "") or "COIL" in (pad[-1] or "").upper()
            ))]
            hv = [pad for pad in pads_world if pad[-1] in r_hv or (pad[-1] in hv_nets and pad[-1] not in r_coil)]
            gaps = []
            if lv and hv:
                for axis in (0, 1):
                    for left, right in ((lv, hv), (hv, lv)):
                        lo = max(pad[axis] + pad[axis + 2] / 2 for pad in left)
                        hi = min(pad[axis] - pad[axis + 2] / 2 for pad in right)
                        gaps.append((hi - lo, axis, lo, hi, left is lv))
            if gaps:
                gap, axis, lo, hi, lv_first = max(gaps)
                if gap >= 120.0:
                    if axis == 0 and lv_first:
                        relay_lv_xs.append(lo)
                        relay_hv_xs.append(hi)
                        relay_ys.extend([cy - h / 2, cy + h / 2])
                    else:
                        along = (cy - h / 2, cy + h / 2) if axis == 0 else (cx - w / 2, cx + w / 2)
                        rotated_relay_gaps.append((des, axis, lo, hi, *along))

        # (4b) HV Terminals all-4-layer pour keepout
        touches_hv = any(pn in hv_nets for *_, pn in pads_world)
        if touches_hv and u_des.startswith(("CN", "J", "TB")):
            halo_hv = 55.0
            poly_hv = _rect_poly(cx - w / 2 - halo_hv, cy - h / 2 - halo_hv, cx + w / 2 + halo_hv, cy + h / 2 + halo_hv)
            for clid in copper_layers:
                p_types = ["TRACK", "COPPER", "PLANE"] if 15 <= clid <= 46 else ["COPPER", "PLANE"]
                regions.append(RegionSpec(layer_id=clid, polygon=poly_hv, prohibit_types=p_types, name=f"KEEP_HV_ALL_{des}_L{clid}"))

        # (5) Surgical Mounting-Hole Keepouts (`M3*` / `MH*` / `HOLE*` / explicit mounting `TP1..TP4`):
        #     Exclude optical fiducials (`MARK*`, `FID*`, `Mark-Point*`), SMD testpoints/logos, and non-mounting parts
        #     so we NEVER emit bloated 290x290 mil keepout clutter on non-mounting components!
        is_fiducial = _is_optical_fiducial(des, comp)
        max_drill_mil = max((max(pad.hole_d, pad.hole_w, pad.hole_h) for pad in comp.pads), default=0.0)
        mount_ref = re.fullmatch(r"(M[2345]|MH|HOLE)_?\d*", u_des)
        meta_m = f"{comp.mpn} {comp.footprint_name} {comp.value}"
        is_explicit_mount_meta = bool(re.search(r"(?:M[2345](?:_|\b)|MOUNT|HOLE|NPTH|STANDOFF|SCREW)", meta_m, re.IGNORECASE))
        is_tp_mount = (
            (not pads_world)
            and (u_des in {"TP1", "TP2", "TP3", "TP4"})
            and (is_explicit_mount_meta or max(w, h) >= 110.0)
        )
        grounded_hole = bool(
            not is_fiducial
            and mount_ref
            and comp.pads
            and max_drill_mil >= 70.0
            and any(pad.hole_d >= 70.0 for pad in comp.pads)
            and all(not pad.net or pad.net.upper() in {"GND", "CHASSIS_GND", "PE"} for pad in comp.pads)
        )
        if not is_fiducial and not (comp.pads and max_drill_mil < 70.0) and (
            grounded_hole or (not pads_world and (mount_ref or is_tp_mount))
        ):
            # Scale keepout radius surgically to actual mounting hole size (M3 keeps exact 145/115 mil; M2/M2.5 uses smaller radius)
            is_small_mount = (
                (70.0 <= max_drill_mil < 110.0)
                or (
                    max_drill_mil == 0.0
                    and bool(re.search(r"\bM2(?:\.5)?\b", f"{u_des} {meta_m}", re.IGNORECASE))
                    and not bool(re.search(r"\bM3\b", f"{u_des} {meta_m}", re.IGNORECASE))
                )
            )
            if is_small_mount:
                eff_drill = max_drill_mil if max_drill_mil >= 70.0 else 86.6
                outer_r = round(eff_drill * 0.5 + 55.0, 1)
                inner_r = round(eff_drill * 0.5 + 32.0, 1)
            else:
                outer_r, inner_r = 145.0, 115.0
            m3_outer_poly = _rect_poly(cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r)
            for olid in (l_id for l_id in (1, 2) if l_id in copper_layers):
                regions.append(RegionSpec(layer_id=olid, polygon=m3_outer_poly, prohibit_types=["COPPER", "PLANE"], name=f"M3_BODY_KEEPOUT_L{olid}_{des}"))
            if has_4layer:
                m3_inner_poly = _rect_poly(cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r)
                for ilid in inner_copper_layers:
                    regions.append(RegionSpec(layer_id=ilid, polygon=m3_inner_poly, prohibit_types=["COPPER", "PLANE"], name=f"M3_ANTIBURR_L{ilid}_{des}"))

    # Synthesize unified 220VAC Primary<->Secondary 4-Layer No-Wires Barrier + Segmented 1.60mm (63 mil) Milled Slots!
    # v2.0.0: Clip all slots strictly inside board outline (>= 50 mil margin) and ensure 0 collision with pads/bodies!
    bx1_b, by1_b, bx2_b, by2_b = board_bbox if board_bbox is not None else pcb.board_bbox
    slot_edge_guard = 50.0
    all_comp_boxes: list[tuple[str, tuple[float, float, float, float]]] = [
        (d_k, _comp_world_bbox(d_k)) for d_k in pcb.components
    ]
    all_pad_boxes: list[tuple[float, float, float, float]] = []
    for d_k, c_k in pcb.components.items():
        if placements and d_k in placements:
            px_k, py_k, ang_k, _lk = placements[d_k]
            rot90_k = int(round(abs(ang_k - c_k.angle))) % 180 == 90
            for p_k in c_k.pads:
                rx_k, ry_k = _rotated_pad_offset(p_k.x - c_k.x, p_k.y - c_k.y, c_k.angle, ang_k)
                pw_k = p_k.height if rot90_k else p_k.width
                ph_k = p_k.width if rot90_k else p_k.height
                all_pad_boxes.append((px_k + rx_k - pw_k / 2.0, py_k + ry_k - ph_k / 2.0, px_k + rx_k + pw_k / 2.0, py_k + ry_k + ph_k / 2.0))
        else:
            for p_k in c_k.pads:
                all_pad_boxes.append((p_k.x - p_k.width / 2.0, p_k.y - p_k.height / 2.0, p_k.x + p_k.width / 2.0, p_k.y + p_k.height / 2.0))

    def _slot_is_clear(sx0: float, sy0: float, sx1: float, sy1: float, *, allow_relay_body: bool | str = False) -> bool:
        if sx1 - sx0 < 20.0 or sy1 - sy0 < 20.0:
            return False
        if sx0 < bx1_b + slot_edge_guard - 0.5 or sx1 > bx2_b - slot_edge_guard + 0.5:
            return False
        if sy0 < by1_b + slot_edge_guard - 0.5 or sy1 > by2_b - slot_edge_guard + 0.5:
            return False
        sb = (sx0, sy0, sx1, sy1)
        for pb in all_pad_boxes:
            if _boxes_overlap_area(sb, pb, margin=25.0) > 0.0:
                return False
        for d_k, cb in all_comp_boxes:
            if allow_relay_body is True and d_k.upper().startswith("RLY") or allow_relay_body == d_k:
                continue
            if _boxes_overlap_area(sb, cb, margin=12.0) > 0.0:
                return False
        return True

    def _clip_slot(sx0: float, sy0: float, sx1: float, sy1: float) -> tuple[float, float, float, float] | None:
        cx0 = max(bx1_b + slot_edge_guard, sx0)
        cy0 = max(by1_b + slot_edge_guard, sy0)
        cx1 = min(bx2_b - slot_edge_guard, sx1)
        cy1 = min(by2_b - slot_edge_guard, sy1)
        if cx1 - cx0 < 25.0 or cy1 - cy0 < 25.0:
            return None
        return (round(cx0, 2), round(cy0, 2), round(cx1, 2), round(cy1, 2))

    if relay_lv_xs and relay_hv_xs:
        lv_edge = max(relay_lv_xs)
        hv_edge = min(relay_hv_xs)
        if hv_edge - lv_edge >= 130.0:
            mid_x = 0.5 * (lv_edge + hv_edge)
            y_lo = max(by1_b + slot_edge_guard, min(relay_ys) - 20.0)
            y_hi = min(by2_b - slot_edge_guard, max(relay_ys) + 15.0)
            bar_x0 = max(bx1_b + 20.0, lv_edge + 35.0)
            bar_x1 = min(bx2_b - 20.0, hv_edge - 35.0)
            if bar_x1 - bar_x0 >= 20.0 and y_hi - y_lo >= 40.0:
                bar_poly = _rect_poly(bar_x0, y_lo, bar_x1, y_hi)
                for clid in copper_layers:
                    regions.append(
                        RegionSpec(
                            layer_id=clid,
                            polygon=bar_poly,
                            prohibit_types=["TRACK", "COPPER", "PLANE"],
                            name=f"HV_RELAY_BARRIER_L{clid}",
                        )
                    )
            # Segmented 63 mil (1.60 mm) physical air-isolation slots with 140 mil central FR-4 rib!
            # Prefer a body-clear corridor outside the relay housings first; fall back to pad-clear inter-pin corridor only if clear.
            slot_half_w = 31.5
            relay_boxes = [cb for d_k, cb in all_comp_boxes if d_k.upper().startswith("RLY")]
            outer_left_x = (min(b[0] for b in relay_boxes) - slot_half_w - 24.0) if relay_boxes else mid_x
            outer_right_x = (max(b[2] for b in relay_boxes) + slot_half_w + 24.0) if relay_boxes else mid_x
            cand_xs = [
                (outer_left_x, False),
                (outer_right_x, False),
                (mid_x, False),
                (mid_x, True),
            ]
            chosen_slot_x: float | None = None
            chosen_allow_rly = False
            for cx_cand, allow_r in cand_xs:
                clipped_test = _clip_slot(cx_cand - slot_half_w, y_lo, cx_cand + slot_half_w, y_hi)
                if clipped_test and _slot_is_clear(*clipped_test, allow_relay_body=allow_r):
                    chosen_slot_x = cx_cand
                    chosen_allow_rly = allow_r
                    break

            span_h = y_hi - y_lo
            if chosen_slot_x is not None and span_h >= 120.0:
                if span_h >= 900.0:
                    rib_mid = 0.5 * (y_lo + y_hi)
                    for nm, sy0_c, sy1_c in (
                        ("HV_SLOT_UPPER", rib_mid + 70.0, y_hi),
                        ("HV_SLOT_LOWER", y_lo, rib_mid - 70.0),
                    ):
                        cl_s = _clip_slot(chosen_slot_x - slot_half_w, sy0_c, chosen_slot_x + slot_half_w, sy1_c)
                        if cl_s and _slot_is_clear(*cl_s, allow_relay_body=chosen_allow_rly):
                            slots.append(CutoutSlotSpec(polygon=_rect_poly(*cl_s), name=nm))
                else:
                    cl_s = _clip_slot(chosen_slot_x - slot_half_w, y_lo, chosen_slot_x + slot_half_w, y_hi)
                    if cl_s and _slot_is_clear(*cl_s, allow_relay_body=chosen_allow_rly):
                        slots.append(CutoutSlotSpec(polygon=_rect_poly(*cl_s), name="HV_SLOT_MAIN"))

            # Automatic L-shaped horizontal 1.60 mm creepage slot when LV parts sit directly above or below the HV island!
            lv_above_ys: list[float] = []
            lv_below_ys: list[float] = []
            for odes, ocomp in pcb.components.items():
                if any((op.net in hv_nets) for op in ocomp.pads) or odes.upper().startswith(("RLY", "TP", "MARK")):
                    continue
                ob = _comp_world_bbox(odes)
                if ob[2] < mid_x + 40.0:
                    continue
                if ob[1] >= y_hi + 20.0 and ob[1] <= y_hi + 420.0:
                    lv_above_ys.append(ob[1])
                elif ob[3] <= y_lo - 20.0 and ob[3] >= y_lo - 420.0:
                    lv_below_ys.append(ob[3])
            hx1 = min(bx2_b - 130.0, max(hv_edge + 450.0, bx2_b - 150.0))
            if lv_above_ys and min(lv_above_ys) - y_hi >= 65.0 and hx1 - (mid_x + 45.0) >= 200.0:
                hy_top = 0.5 * (y_hi + min(lv_above_ys))
                cl_t = _clip_slot(mid_x + 45.0, hy_top - slot_half_w, hx1, hy_top + slot_half_w)
                if cl_t and _slot_is_clear(*cl_t, allow_relay_body=False):
                    slots.append(CutoutSlotSpec(polygon=_rect_poly(*cl_t), name="HV_SLOT_HORIZ_TOP"))
            if lv_below_ys and y_lo - max(lv_below_ys) >= 65.0 and hx1 - (mid_x + 45.0) >= 200.0:
                hy_bot = 0.5 * (y_lo + max(lv_below_ys))
                cl_b = _clip_slot(mid_x + 45.0, hy_bot - slot_half_w, hx1, hy_bot + slot_half_w)
                if cl_b and _slot_is_clear(*cl_b, allow_relay_body=False):
                    slots.append(CutoutSlotSpec(polygon=_rect_poly(*cl_b), name="HV_SLOT_HORIZ_BOT"))

    for ref, axis, lo, hi, tangent_lo, tangent_hi in rotated_relay_gaps:
        mid = (lo + hi) / 2
        # A slot can pass under its own relay in the inter-bank PCB gap.
        # A slot displaced to the outside of both terminal banks cannot substitute for this gap.
        if axis == 0:
            slot_box = (mid - 31.5, tangent_lo - 20, mid + 31.5, tangent_hi + 20)
        else:
            slot_box = (tangent_lo - 20, mid - 31.5, tangent_hi + 20, mid + 31.5)
        clipped = _clip_slot(*slot_box)
        if not clipped or not _slot_is_clear(*clipped, allow_relay_body=ref):
            continue
        slots.append(CutoutSlotSpec(polygon=_rect_poly(*clipped), name=f"HV_SLOT_{ref}"))
        for layer in copper_layers:
            regions.append(RegionSpec(
                layer_id=layer, polygon=_rect_poly(*clipped), prohibit_types=["TRACK", "COPPER", "PLANE"],
                name=f"HV_RELAY_BARRIER_{ref}_L{layer}",
            ))

    return _dedup_region_specs(regions), slots


# ===========================================================================
# Section 5: Ground Plane Set & Primary 4L Power Net Classification (read-only)
# ===========================================================================

GND_PLANE_SET = {"GND", "AGND", "PGND", "DGND"}

PLANE_NET_SET = {
    "GND",
    "AGND",
    "PGND",
    "DGND",
    "VDD3V3",
    "VCC3V3",
    "VDD_3V3",
    "VCC_3V3",
    "VDD_3V3_DIG",
    "VCC_3V3_DIG",
    "VDD_3V3_SYS",
    "VCC_3V3_SYS",
    "V3V3",
    "V3V3_DIG",
    "V3V3_SYS",
    "3V3",
    "+3V3",
    "3.3V",
    "VDD3V3_ETH",
    "VDD_CORE",
    "VCC_CORE",
    "VDD_1V8",
    "VCC_1V8",
    "VCC5V",
    "VDD5V",
    "VCC_5V",
    "VDD_5V",
    "VDD_5V_SYS",
    "VCC_5V_SYS",
    "V5V",
    "VBUS",
    "VBUS_5V",
    "5V",
    "+5V",
    "VDD24V",
    "VDD24V_IN",
    "VDD24V_SENSED",
    "VPP24V",
    "VIN_24V",
    "VCC3V8",
}

def select_primary_4l_power_net(all_pads: list[PcbPad]) -> str | None:
    """Pick at most ONE dominant non-GND core power rail for inner power plane pour (ranked by pad count)."""
    counts: dict[str, int] = {}
    for p in all_pads:
        if not p.net:
            continue
        nu = p.net.upper()
        if nu in PLANE_NET_SET and nu not in GND_PLANE_SET:
            counts[p.net] = counts.get(p.net, 0) + 1
    eligible = {n: c for n, c in counts.items() if c >= 4}
    if not eligible:
        return None
    core_3v3 = {
        "VDD_3V3_DIG", "VCC_3V3_DIG", "VDD_3V3_SYS", "VCC_3V3_SYS",
        "VDD3V3", "VCC3V3", "VDD_3V3", "VCC_3V3", "V3V3", "V3V3_DIG", "V3V3_SYS", "3V3", "+3V3", "3.3V",
    }
    elig_3v3 = {n: c for n, c in eligible.items() if n.upper() in core_3v3}
    if elig_3v3:
        return max(elig_3v3.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return max(eligible.items(), key=lambda kv: (kv[1], kv[0]))[0]


# ===========================================================================
# Section 11: Unified Round Pad & Native 11.8 mil Slot/Cutout Geometry Helpers
# ===========================================================================

NATIVE_SLOT_CLEARANCE_MIL: float = 11.8


@dataclass(frozen=True)
class SlotHoleGeom:
    hole_id: str
    kind: str  # "cutout" | "footprint_hole"
    owner: str
    bbox: tuple[float, float, float, float]
    polygon: tuple[tuple[float, float], ...]
    circle: tuple[float, float, float] | None = None


def _detect_circle_polygon(
    pts: Sequence[tuple[float, float]],
    bbox: tuple[float, float, float, float],
) -> tuple[float, float, float] | None:
    """Return `(cx, cy, r)` when `pts` is a sampled circle (`>= 12` pts within 0.5 mil of constant radius)."""
    if len(pts) < 12:
        return None
    x1, y1, x2, y2 = bbox
    w, h = x2 - x1, y2 - y1
    if w <= 0.1 or h <= 0.1 or abs(w - h) > 1.0:
        return None
    cx, cy = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
    radii = [math.hypot(px - cx, py - cy) for px, py in pts]
    r_mean = sum(radii) / len(radii)
    if r_mean <= 0.1:
        return None
    if max(abs(r - r_mean) for r in radii) <= 0.5:
        return (cx, cy, r_mean)
    return None


def point_to_pad_edge_dist(
    px: float,
    py: float,
    pad_x: float,
    pad_y: float,
    pad_w: float,
    pad_h: float,
    pad_shape: str = "RECT",
) -> float:
    """Exact edge distance from point `(px, py)` to a round CIRCLE/ELLIPSE pad or conservative RECT pad.

    Equal-aspect `CIRCLE` and `ELLIPSE` pads use exact circular geometry (preventing false BGA dogbone
    collisions); `OVAL`, `SLOT`, `RECT`, and non-circular `ELLIPSE` stay conservative rectangles.
    """
    shape = (pad_shape or "RECT").strip().upper()
    if shape in {"CIRCLE", "ELLIPSE"} and abs(pad_w - pad_h) <= 0.1:
        return max(0.0, math.hypot(px - pad_x, py - pad_y) - 0.5 * pad_w)
    return _point_to_rect_dist(
        px, py, pad_x - 0.5 * pad_w, pad_y - 0.5 * pad_h, pad_x + 0.5 * pad_w, pad_y + 0.5 * pad_h
    )


def seg_to_pad_edge_dist(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    pad_x: float,
    pad_y: float,
    pad_w: float,
    pad_h: float,
    pad_shape: str = "RECT",
) -> float:
    """Exact edge distance from segment `(ax, ay)-(bx, by)` to a round CIRCLE/ELLIPSE pad or conservative RECT."""
    shape = (pad_shape or "RECT").strip().upper()
    if shape in {"CIRCLE", "ELLIPSE"} and abs(pad_w - pad_h) <= 0.1:
        return max(0.0, _seg_to_point_dist(ax, ay, bx, by, pad_x, pad_y) - 0.5 * pad_w)
    rx1, ry1 = pad_x - 0.5 * pad_w, pad_y - 0.5 * pad_h
    rx2, ry2 = pad_x + 0.5 * pad_w, pad_y + 0.5 * pad_h
    if (rx1 <= ax <= rx2 and ry1 <= ay <= ry2) or (rx1 <= bx <= rx2 and ry1 <= by <= ry2):
        return 0.0
    return min(
        _seg_seg_dist(ax, ay, bx, by, rx1, ry1, rx2, ry1),
        _seg_seg_dist(ax, ay, bx, by, rx2, ry1, rx2, ry2),
        _seg_seg_dist(ax, ay, bx, by, rx2, ry2, rx1, ry2),
        _seg_seg_dist(ax, ay, bx, by, rx1, ry2, rx1, ry1),
    )


def collect_pcb_slot_holes(pcb: ParsedPcb) -> list[SlotHoleGeom]:
    """Collect unified board cutouts + footprint slots/holes with exact polygons, circles, and owners."""
    out: list[SlotHoleGeom] = []
    cut_polys = list(getattr(pcb, "cutout_polygons", ()) or ())
    for idx, bbox in enumerate(pcb.cutouts):
        poly = tuple((float(p[0]), float(p[1])) for p in cut_polys[idx]) if idx < len(cut_polys) else ()
        circ = _detect_circle_polygon(poly, bbox) if poly else None
        out.append(
            SlotHoleGeom(
                hole_id=f"cutout#{idx}",
                kind="cutout",
                owner="",
                bbox=bbox,
                polygon=poly,
                circle=circ,
            )
        )
    fp_polys = list(getattr(pcb, "footprint_hole_polygons", ()) or ())
    fp_owners = list(getattr(pcb, "footprint_hole_owners", ()) or ())
    for idx, bbox in enumerate(pcb.footprint_holes):
        poly = tuple((float(p[0]), float(p[1])) for p in fp_polys[idx]) if idx < len(fp_polys) else ()
        owner = str(fp_owners[idx]) if idx < len(fp_owners) else ""
        circ = _detect_circle_polygon(poly, bbox) if poly else None
        out.append(
            SlotHoleGeom(
                hole_id=f"hole#{idx}" + (f"({owner})" if owner else ""),
                kind="footprint_hole",
                owner=owner,
                bbox=bbox,
                polygon=poly,
                circle=circ,
            )
        )
    return out


def point_to_hole_edge_dist(px: float, py: float, hole: SlotHoleGeom) -> float:
    """Exact edge distance from point `(px, py)` to a board cutout or footprint slot/hole."""
    if hole.circle is not None:
        cx, cy, r = hole.circle
        return max(0.0, math.hypot(px - cx, py - cy) - r)
    if len(hole.polygon) >= 3:
        poly_l = list(hole.polygon)
        if point_in_polygon(px, py, poly_l, eps=0.0):
            return 0.0
        n = len(poly_l)
        return min(
            _seg_to_point_dist(poly_l[i][0], poly_l[i][1], poly_l[(i + 1) % n][0], poly_l[(i + 1) % n][1], px, py)
            for i in range(n)
        )
    x1, y1, x2, y2 = hole.bbox
    return _point_to_rect_dist(px, py, x1, y1, x2, y2)


def seg_to_hole_edge_dist(ax: float, ay: float, bx: float, by: float, hole: SlotHoleGeom) -> float:
    """Exact edge distance from line segment `(ax, ay)-(bx, by)` to a board cutout or footprint slot/hole."""
    if hole.circle is not None:
        cx, cy, r = hole.circle
        return max(0.0, _seg_to_point_dist(ax, ay, bx, by, cx, cy) - r)
    if len(hole.polygon) >= 3:
        poly_l = list(hole.polygon)
        if point_in_polygon(ax, ay, poly_l, eps=0.0) or point_in_polygon(bx, by, poly_l, eps=0.0):
            return 0.0
        n = len(poly_l)
        return min(
            _seg_seg_dist(ax, ay, bx, by, poly_l[i][0], poly_l[i][1], poly_l[(i + 1) % n][0], poly_l[(i + 1) % n][1])
            for i in range(n)
        )
    x1, y1, x2, y2 = hole.bbox
    if (x1 <= ax <= x2 and y1 <= ay <= y2) or (x1 <= bx <= x2 and y1 <= by <= y2):
        return 0.0
    return min(
        _seg_seg_dist(ax, ay, bx, by, x1, y1, x2, y1),
        _seg_seg_dist(ax, ay, bx, by, x2, y1, x2, y2),
        _seg_seg_dist(ax, ay, bx, by, x2, y2, x1, y2),
        _seg_seg_dist(ax, ay, bx, by, x1, y2, x1, y1),
    )


def pad_to_hole_edge_dist(pad: PcbPad, hole: SlotHoleGeom) -> float:
    """Exact edge distance from a `PcbPad` to a board cutout or footprint slot/hole."""
    shape = (getattr(pad, "pad_shape", "RECT") or "RECT").strip().upper()
    if shape in {"CIRCLE", "ELLIPSE"} and abs(pad.width - pad.height) <= 0.1:
        return max(0.0, point_to_hole_edge_dist(pad.x, pad.y, hole) - 0.5 * pad.width)
    rx1, ry1 = pad.x - 0.5 * pad.width, pad.y - 0.5 * pad.height
    rx2, ry2 = pad.x + 0.5 * pad.width, pad.y + 0.5 * pad.height
    if hole.circle is not None:
        cx, cy, r = hole.circle
        return max(0.0, _point_to_rect_dist(cx, cy, rx1, ry1, rx2, ry2) - r)
    hx1, hy1, hx2, hy2 = hole.bbox
    if len(hole.polygon) >= 3:
        poly_l = list(hole.polygon)
        if (
            point_in_polygon(pad.x, pad.y, poly_l, eps=0.0)
            or any(point_in_polygon(px, py, poly_l, eps=0.0) for px, py in ((rx1, ry1), (rx2, ry1), (rx2, ry2), (rx1, ry2)))
            or any(rx1 <= vx <= rx2 and ry1 <= vy <= ry2 for vx, vy in poly_l)
        ):
            return 0.0
        pad_edges = (
            (rx1, ry1, rx2, ry1),
            (rx2, ry1, rx2, ry2),
            (rx2, ry2, rx1, ry2),
            (rx1, ry2, rx1, ry1),
        )
        return min(seg_to_hole_edge_dist(ax, ay, bx, by, hole) for ax, ay, bx, by in pad_edges)
    dx = max(0.0, max(rx1 - hx2, hx1 - rx2))
    dy = max(0.0, max(ry1 - hy2, hy1 - ry2))
    return math.hypot(dx, dy)


def audit_slot_clearances(
    pcb: ParsedPcb,
    *,
    min_clearance_mil: float = NATIVE_SLOT_CLEARANCE_MIL,
    pad_min_clearance_mil: float | None = None,
) -> list[dict[str, Any]]:
    """Audit tracks, vias, and foreign component pads against board cutouts & footprint holes (`>= 11.8 mil`).

    Exempts a component's own pads against its own footprint's internal mechanical slots (matching
    EasyEDA Pro V4's 'Clearance Error in the same footprint' separation) while catching any foreign
    component pad (e.g. an IC/passive colliding with a connector mounting slot) and every track/via.
    """
    holes = collect_pcb_slot_holes(pcb)
    if not holes:
        return []
    req = float(min_clearance_mil)
    pad_req = float(pad_min_clearance_mil) if pad_min_clearance_mil is not None else req
    tol = 0.05
    hits: list[dict[str, Any]] = []

    # 1. Tracks vs holes
    for tr in pcb.tracks:
        hw = 0.5 * float(tr.width)
        tx1, ty1 = min(tr.x1, tr.x2) - hw - req, min(tr.y1, tr.y2) - hw - req
        tx2, ty2 = max(tr.x1, tr.x2) + hw + req, max(tr.y1, tr.y2) + hw + req
        for hole in holes:
            hx1, hy1, hx2, hy2 = hole.bbox
            if tx2 < hx1 or tx1 > hx2 or ty2 < hy1 or ty1 > hy2:
                continue
            gap = seg_to_hole_edge_dist(tr.x1, tr.y1, tr.x2, tr.y2, hole) - hw
            if gap < req - tol:
                hits.append(
                    {
                        "kind": "track_slot",
                        "item": f"{tr.net or 'UNNET'} (L{tr.layer_id})",
                        "net": tr.net,
                        "layer_id": int(tr.layer_id),
                        "hole_id": hole.hole_id,
                        "hole_kind": hole.kind,
                        "gap_mil": round(gap, 3),
                        "required_mil": round(req, 3),
                        "crossing": gap <= 0.05,
                        "x": round(0.5 * (tr.x1 + tr.x2), 2),
                        "y": round(0.5 * (tr.y1 + tr.y2), 2),
                    }
                )

    # 2. Vias vs holes
    for v in pcb.vias:
        vr = 0.5 * float(v.via_d)
        lim = vr + req
        for hole in holes:
            hx1, hy1, hx2, hy2 = hole.bbox
            if v.x + lim < hx1 or v.x - lim > hx2 or v.y + lim < hy1 or v.y - lim > hy2:
                continue
            gap = point_to_hole_edge_dist(v.x, v.y, hole) - vr
            if gap < req - tol:
                hits.append(
                    {
                        "kind": "via_slot",
                        "item": f"VIA({v.net or 'UNNET'})",
                        "net": v.net,
                        "layer_id": 12,
                        "hole_id": hole.hole_id,
                        "hole_kind": hole.kind,
                        "gap_mil": round(gap, 3),
                        "required_mil": round(req, 3),
                        "crossing": gap <= 0.05,
                        "x": round(v.x, 2),
                        "y": round(v.y, 2),
                    }
                )

    # 3. Foreign component pads vs holes (catches e.g. U148 SOT23-5 pad landing on connector hole#16!)
    for des, comp in pcb.components.items():
        cx1, cy1, cx2, cy2 = comp.bbox
        for hole in holes:
            if hole.owner and hole.owner == des:
                continue
            hx1, hy1, hx2, hy2 = hole.bbox
            if cx2 + pad_req < hx1 or cx1 - pad_req > hx2 or cy2 + pad_req < hy1 or cy1 - pad_req > hy2:
                continue
            # Legacy synthetic ParsedPcb without footprint_hole_owners: skip if comp bbox strictly encloses hole
            if hole.kind == "footprint_hole" and not hole.owner:
                if cx1 <= hx1 and cy1 <= hy1 and cx2 >= hx2 and cy2 >= hy2:
                    continue
            for p in comp.pads:
                prx1, pry1 = p.x - 0.5 * p.width - pad_req, p.y - 0.5 * p.height - pad_req
                prx2, pry2 = p.x + 0.5 * p.width + pad_req, p.y + 0.5 * p.height + pad_req
                if prx2 < hx1 or prx1 > hx2 or pry2 < hy1 or pry1 > hy2:
                    continue
                gap = pad_to_hole_edge_dist(p, hole)
                if gap < pad_req - tol:
                    hits.append(
                        {
                            "kind": "pad_slot",
                            "item": f"{des}.{p.num}({p.net or 'NC'})",
                            "ref": des,
                            "pin": str(p.num),
                            "net": p.net,
                            "layer_id": int(p.layer_id),
                            "hole_id": hole.hole_id,
                            "hole_kind": hole.kind,
                            "gap_mil": round(gap, 3),
                            "required_mil": round(pad_req, 3),
                            "crossing": gap <= 0.05,
                            "x": round(p.x, 2),
                            "y": round(p.y, 2),
                        }
                    )

    return hits


# ===========================================================================
# Section 6: IPC-7351 Placement DFM, Mounting Holes & Silkscreen BBox Helpers (Wave 7.3)
# ===========================================================================

DEFAULT_COURTYARD_ERROR_MIL = 8.0
DEFAULT_COURTYARD_WARN_MIL = 12.0
DEFAULT_MOUNTING_HOLE_MIN_DIAM_MIL = 75.0
DEFAULT_MOUNTING_HOLE_KEEPOUT_MIL = 50.0
DEFAULT_PASSIVE_VIA_CHANNEL_MIL = 24.0

_EXEMPT_MECH_REF_RE = re.compile(
    r"^(?:H|MH|M|FID|MARK|LOGO|SHIELD|HS|MECH|TP|HOLE|MTG)\d*$",
    re.IGNORECASE,
)
_EXEMPT_MECH_META_RE = re.compile(
    r"(?:散热|HEATSINK|HEAT_?SINK|SHIELD_?CAN|BRACKET|STANDOFF|MOUNTING_?HOLE|"
    r"FIDUCIAL|LOGO|TEST_?POINT|SMTWE\d|SMD_BD\d|SCREW_?HOLE|螺丝|螺母|\bSCREW\b|\bNUT\b|\bBOLT\b|M[2345](?:\.5)?\s*HOLE)",
    re.IGNORECASE,
)
_HOLLOW_CONNECTOR_FP_RE = re.compile(
    r"(?:TF[-_]?(?:PUSH|SMD|CARD|SLOT)|MICRO[-_]?SD|SD[-_]?CARD|SD[-_]?SLOT|"
    r"RJ[-_]?(?:45|11|12)|MAGJACK|HDMI|USB[-_]?(?:A|B|C|MICRO|MINI)|TYPE[-_]?C|"
    r"AUDIO|JACK|PJ[-_]?\d+|FPC|FFC|SIM[-_]?(?:CARD|SLOT|SMD)|CARD[-_]?SLOT|"
    r"SATA|DISPLAYPORT|DP[-_]?CONN|MINI[-_]?DP|QSFP|SFP)",
    re.IGNORECASE,
)
_HOLLOW_CONNECTOR_REF_RE = re.compile(
    r"^(?:RJ|HDMI|USB|CARD|TF|SD|SIM|AUDIO|JACK|FPC|FFC|TYPEC)\d*$",
    re.IGNORECASE,
)
_MOUNTING_HOLE_REF_RE = re.compile(r"^(?:H|MH|M|HOLE|MTG)\d+$", re.IGNORECASE)
_MOUNTING_HOLE_META_RE = re.compile(
    r"(?:M[2345](?:\.5)?(?:[\s_-]|$)|MOUNT|STANDOFF|SMTWE\d|SCREW|散热|HEATSINK|HEAT_?SINK|HOLE)",
    re.IGNORECASE,
)
_CONNECTOR_OR_POWER_REF_RE = re.compile(
    r"^(?:J|CN|P|CON|CONN|USB|RJ|DC|HDMI|DP|VGA|DVI|CARD|SD|TF|SIM|AUDIO|JACK|"
    r"FPC|FFC|SW|KEY|BTN|RLY|RELAY|F|FUSE|L|IND|TB|HDR|X|ANT|SMA|IPEX|BAT|BATT)\d*$",
    re.IGNORECASE,
)
_SMD_PASSIVE_REF_RE = re.compile(r"^(?:R|C|L|FB)\d+$", re.IGNORECASE)


@dataclass(frozen=True)
class MountingHoleGeom:
    """Canonical mounting hole / standoff geometry (M2/M2.5/M3/M4+) in board mil coordinates."""

    hole_id: str
    owner: str
    cx: float
    cy: float
    hole_d_mil: float
    outer_ring_r_mil: float
    source: str  # "pad_hole" | "standoff_fp_hole" | "mech_component" | "board_cutout"


def is_hollow_cavity_connector(comp: PcbComponent) -> bool:
    """Return True for hollow/overhanging connector shells (TF-PUSH, RJ45, HDMI/USB/Audio/FPC)
    whose interior housing cavity legally permits small SMD passives beneath/inside the shell.

    Callers MUST still check pad-to-pad electrical clearance strictly between actual copper pads!
    """
    fp = (comp.footprint_name or "").strip()
    if fp and _HOLLOW_CONNECTOR_FP_RE.search(fp):
        return True
    des = (comp.designator or "").strip()
    if des and _HOLLOW_CONNECTOR_REF_RE.match(des):
        return True
    return False


def _rect_corners(bb: tuple[float, float, float, float]) -> list[tuple[float, float]]:
    return [(bb[0], bb[1]), (bb[2], bb[1]), (bb[2], bb[3]), (bb[0], bb[3])]


def _obb_corners_from_local(
    cx: float,
    cy: float,
    angle_deg: float,
    layer_id: int,
    local_bb: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    rad = math.radians(float(angle_deg) % 360.0)
    ca, sa = math.cos(rad), math.sin(rad)
    is_bot = int(layer_id) == 2
    out: list[tuple[float, float]] = []
    for lx, ly in _rect_corners(local_bb):
        ly_s = -ly if is_bot else ly
        out.append((cx + lx * ca - ly_s * sa, cy + lx * sa + ly_s * ca))
    return out


def component_obb_corners(comp: PcbComponent, kind: str = "body") -> list[tuple[float, float]]:
    """Return world-space 4-corner Oriented Bounding Box (OBB) for a component's body/silk/pad envelope.

    Uses `*_bbox_local` rotated by `comp.angle` (mirroring local Y on bottom layer 2). Falls back cleanly
    to the world-space AABB when synthetic components lack local-frame bounds.
    """
    if kind == "silk":
        local_bb = getattr(comp, "silk_bbox_local", None)
        world_fn = component_silk_bbox
    elif kind == "pad":
        local_bb = getattr(comp, "pad_bbox_local", None)
        world_fn = component_pad_bbox
    else:
        local_bb = getattr(comp, "body_bbox_local", None)
        world_fn = component_body_bbox
    if local_bb and local_bb != (0.0, 0.0, 0.0, 0.0):
        return _obb_corners_from_local(comp.x, comp.y, comp.angle, comp.layer_id, local_bb)
    return _rect_corners(world_fn(comp))


def pad_obb_corners(pad: PcbPad) -> list[tuple[float, float]]:
    """Return world-space 4-corner rotated OBB polygon for an individual SMD/THT pad."""
    lw = float(getattr(pad, "pad_local_w", 0.0) or 0.0)
    lh = float(getattr(pad, "pad_local_h", 0.0) or 0.0)
    pang = float(getattr(pad, "pad_angle", 0.0) or 0.0)
    if lw > 0.0 and lh > 0.0:
        hw, hh = 0.5 * lw, 0.5 * lh
        rad = math.radians(pang % 360.0)
        ca, sa = math.cos(rad), math.sin(rad)
        return [
            (pad.x + lx * ca - ly * sa, pad.y + lx * sa + ly * ca)
            for lx, ly in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh))
        ]
    hw, hh = 0.5 * float(pad.width), 0.5 * float(pad.height)
    return _rect_corners((pad.x - hw, pad.y - hh, pad.x + hw, pad.y + hh))


def convex_poly_signed_distance(
    poly_a: Sequence[tuple[float, float]],
    poly_b: Sequence[tuple[float, float]],
) -> float:
    """Exact signed gap between two convex polygons (negative = SAT penetration depth, positive = Euclidean gap)."""
    na, nb = len(poly_a), len(poly_b)
    if na < 3 or nb < 3:
        return 0.0
    max_sep = -float("inf")
    for poly in (poly_a, poly_b):
        n = len(poly)
        for i in range(n):
            ax, ay = poly[i]
            bx, by = poly[(i + 1) % n]
            ex, ey = bx - ax, by - ay
            elen = math.hypot(ex, ey)
            if elen < 1e-9:
                continue
            nx, ny = -ey / elen, ex / elen
            min_a = min(px * nx + py * ny for px, py in poly_a)
            max_a = max(px * nx + py * ny for px, py in poly_a)
            min_b = min(px * nx + py * ny for px, py in poly_b)
            max_b = max(px * nx + py * ny for px, py in poly_b)
            sep = max(min_b - max_a, min_a - max_b)
            if sep > max_sep:
                max_sep = sep
    if max_sep <= 0.0:
        return float(max_sep)
    best_d = float("inf")
    for i in range(na):
        p1, p2 = poly_a[i], poly_a[(i + 1) % na]
        for q in poly_b:
            d = _seg_to_point_dist(p1[0], p1[1], p2[0], p2[1], q[0], q[1])
            if d < best_d:
                best_d = d
    for j in range(nb):
        q1, q2 = poly_b[j], poly_b[(j + 1) % nb]
        for p in poly_a:
            d = _seg_to_point_dist(q1[0], q1[1], q2[0], q2[1], p[0], p[1])
            if d < best_d:
                best_d = d
    return float(best_d)


def component_pad_bbox(comp: PcbComponent) -> tuple[float, float, float, float]:
    """Return exact copper pad bounding box `(x1, y1, x2, y2)` in mil, falling back to `comp.bbox` if padless."""
    pb = getattr(comp, "pad_bbox", None)
    if not comp.pads:
        return pb if (pb and pb != (0.0, 0.0, 0.0, 0.0)) else comp.bbox
    return (
        min(p.x - 0.5 * p.width for p in comp.pads),
        min(p.y - 0.5 * p.height for p in comp.pads),
        max(p.x + 0.5 * p.width for p in comp.pads),
        max(p.y + 0.5 * p.height for p in comp.pads),
    )


def component_body_bbox(comp: PcbComponent) -> tuple[float, float, float, float]:
    """Return physical body envelope `(x1, y1, x2, y2)` in mil (`L48 POLY+FILL` -> `L50` -> `pad_bbox` fallback)."""
    bb = getattr(comp, "body_bbox", None)
    if bb and bb != (0.0, 0.0, 0.0, 0.0):
        return bb
    return component_pad_bbox(comp)


def component_silk_bbox(comp: PcbComponent) -> tuple[float, float, float, float]:
    """Return footprint silkscreen/courtyard envelope `(x1, y1, x2, y2)` in mil (`L3/L4` -> `body_bbox` fallback)."""
    sb = getattr(comp, "silk_bbox", None)
    if sb and sb != (0.0, 0.0, 0.0, 0.0):
        return sb
    return component_body_bbox(comp)


_ULTRA_FINE_PKG_RE = re.compile(r"(?:^|[RCFL_\-])(?:01005|0201)(?:\b|_)|DFN[-_]?1006|SOD[-_]?882|SOD[-_]?723", re.IGNORECASE)
_COMPACT_PKG_RE = re.compile(r"(?:^|[RCFL_\-])(?:0402|0603|0805)(?:\b|_)|SOT[-_]?(?:23|323|363|523)|SOD[-_]?(?:323|523)", re.IGNORECASE)


def classify_package_tier(comp: PcbComponent) -> str:
    """Classify component package tier for physically calibrated SMD pad clearance checks."""
    fp = (comp.footprint_name or "").strip()
    if fp and _ULTRA_FINE_PKG_RE.search(fp):
        return "ultra_fine"
    if fp and _COMPACT_PKG_RE.search(fp):
        return "compact"
    pb = component_pad_bbox(comp)
    max_span = max(pb[2] - pb[0], pb[3] - pb[1])
    if len(comp.pads) == 2 and max_span <= 42.0:
        return "ultra_fine"
    if len(comp.pads) <= 3 and max_span <= 110.0:
        return "compact"
    return "standard"


def tiered_pad_clearance_limits(c1: PcbComponent, c2: PcbComponent) -> tuple[float, float]:
    """Return `(error_mil, warn_mil)` pad-to-pad spacing thresholds tiered by package pair size."""
    t1, t2 = classify_package_tier(c1), classify_package_tier(c2)
    if t1 == "ultra_fine" and t2 == "ultra_fine":
        return (4.0, 6.0)
    if t1 in {"ultra_fine", "compact"} and t2 in {"ultra_fine", "compact"}:
        return (6.5, 10.5)
    return (8.0, 12.0)


def compute_edge_alignment_offsets(comp: PcbComponent) -> dict[str, Any]:
    """Return exact four-side offsets from component origin `(x, y)` to body/silk/pad edges (for board-edge alignment)."""
    bb = component_body_bbox(comp)
    sb = component_silk_bbox(comp)
    pb = component_pad_bbox(comp)

    def _offsets(box: tuple[float, float, float, float], ox: float, oy: float) -> dict[str, float]:
        return {
            "left_mil": round(ox - box[0], 3),
            "right_mil": round(box[2] - ox, 3),
            "bottom_mil": round(oy - box[1], 3),
            "top_mil": round(box[3] - oy, 3),
        }

    return {
        "origin_world_mil": [round(comp.x, 3), round(comp.y, 3)],
        "layer_id": int(comp.layer_id),
        "angle_deg": round(float(comp.angle), 2),
        "body_bbox_mil": [round(v, 3) for v in bb],
        "silk_bbox_mil": [round(v, 3) for v in sb],
        "pad_bbox_mil": [round(v, 3) for v in pb],
        "origin_to_body_edge_world_mil": _offsets(bb, comp.x, comp.y),
        "origin_to_silk_edge_world_mil": _offsets(sb, comp.x, comp.y),
        "origin_to_pad_edge_world_mil": _offsets(pb, comp.x, comp.y),
    }


def component_local_envelope_info(comp: PcbComponent) -> dict[str, Any]:
    """Return real local-frame `body_bbox_local` / `silk_bbox_local` / `pad_bbox_local` & origin-to-edge distances."""
    bl = getattr(comp, "body_bbox_local", None)
    sl = getattr(comp, "silk_bbox_local", None)
    pl = getattr(comp, "pad_bbox_local", None)
    if not bl or bl == (0.0, 0.0, 0.0, 0.0):
        wb = component_body_bbox(comp)
        bl = (wb[0] - comp.x, wb[1] - comp.y, wb[2] - comp.x, wb[3] - comp.y)
    if not sl or sl == (0.0, 0.0, 0.0, 0.0):
        ws = component_silk_bbox(comp)
        sl = (ws[0] - comp.x, ws[1] - comp.y, ws[2] - comp.x, ws[3] - comp.y)
    if not pl or pl == (0.0, 0.0, 0.0, 0.0):
        wp = component_pad_bbox(comp)
        pl = (wp[0] - comp.x, wp[1] - comp.y, wp[2] - comp.x, wp[3] - comp.y)
    return {
        "pad_bbox_local_mil": [round(v, 3) for v in pl],
        "body_bbox_local_mil": [round(v, 3) for v in bl],
        "silk_bbox_local_mil": [round(v, 3) for v in sl],
        "body_size_mil": [round(bl[2] - bl[0], 2), round(bl[3] - bl[1], 2)],
        "silk_size_mil": [round(sl[2] - sl[0], 2), round(sl[3] - sl[1], 2)],
        "origin_to_body_edge_mil": {
            "left": round(-bl[0], 3),
            "right": round(bl[2], 3),
            "bottom": round(-bl[1], 3),
            "top": round(bl[3], 3),
        },
        "origin_to_silk_edge_mil": {
            "left": round(-sl[0], 3),
            "right": round(sl[2], 3),
            "bottom": round(-sl[1], 3),
            "top": round(sl[3], 3),
        },
        "body_source": str(getattr(comp, "body_source", "pad")),
        "silk_source": str(getattr(comp, "silk_source", "pad")),
    }


def _point_in_poly_ray(px: float, py: float, poly: Sequence[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        if (ay > py) != (by > py) and px < (bx - ax) * (py - ay) / (by - ay) + ax:
            inside = not inside
    return inside


def compute_layout_health_profile(pcb: ParsedPcb) -> dict[str, Any]:
    """Read-only physical layout health diagnostic profile (NEVER a hard blank-ratio or density blocker!).

    Reports objective physical quantities so Agents and human reviewers can judge layout compactness
    and critical loop quality without imposing rigid empty-area or pour prohibitions:
      1. `body_area_coverage_pct` (top, bottom, combined summed body envelope / board area);
      2. `largest_contiguous_empty_pct` (coarse occupancy grid BFS largest contiguous open zone);
      3. `decoupling_cap_to_pwr_pin_mil` (median / p90 / max / worst pair);
      4. `buck_hot_loop_perimeter_mil` (CIN-IC-SW-L-COUT bounding loop estimate per detected Buck);
      5. `esd_to_connector_pad_mil` (distance from ESD/TVS diodes to shared connector signal pins);
      6. `long_isolated_track_pct` (share of signal track length > 300 mil with no neighbor within 40 mil).
    """
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw = max(1.0, bx2 - bx1)
    bh = max(1.0, by2 - by1)
    poly = pcb.board_outline
    if len(poly) >= 3:
        n_p = len(poly)
        board_area = abs(
            sum(poly[i][0] * poly[(i + 1) % n_p][1] - poly[(i + 1) % n_p][0] * poly[i][1] for i in range(n_p))
        ) * 0.5
        if board_area < 1.0:
            board_area = bw * bh
    else:
        board_area = bw * bh

    top_body_area = 0.0
    bot_body_area = 0.0
    valid_comps: list[tuple[str, PcbComponent, tuple[float, float, float, float]]] = []
    for des, comp in sorted(pcb.components.items()):
        if not comp.pads or is_exempt_structural_component(comp):
            continue
        bb = component_body_bbox(comp)
        valid_comps.append((des, comp, bb))
        area_c = max(0.0, bb[2] - bb[0]) * max(0.0, bb[3] - bb[1])
        if comp.layer_id == 1:
            top_body_area += area_c
        elif comp.layer_id == 2:
            bot_body_area += area_c

    # Coarse grid (~50 mil cells, capped at 96x96) for largest contiguous empty region (both sides combined)
    nx = max(8, min(96, int(round(bw / 50.0))))
    ny = max(8, min(96, int(round(bh / 50.0))))
    dx_c, dy_c = bw / nx, bh / ny
    in_board = [[True] * nx for _ in range(ny)]
    occ = [[False] * nx for _ in range(ny)]
    total_board_cells = 0
    for iy in range(ny):
        cy_m = by1 + (iy + 0.5) * dy_c
        for ix in range(nx):
            cx_m = bx1 + (ix + 0.5) * dx_c
            if len(poly) >= 3:
                inside = _point_in_poly_ray(cx_m, cy_m, poly)
            else:
                inside = True
            in_board[iy][ix] = inside
            if inside:
                total_board_cells += 1
    for _des, comp, bb in valid_comps:
        sb = component_silk_bbox(comp)
        ex1, ey1, ex2, ey2 = min(bb[0], sb[0]), min(bb[1], sb[1]), max(bb[2], sb[2]), max(bb[3], sb[3])
        gx0 = max(0, int(math.floor((ex1 - bx1) / dx_c)))
        gx1 = min(nx - 1, int(math.floor((ex2 - bx1) / dx_c)))
        gy0 = max(0, int(math.floor((ey1 - by1) / dy_c)))
        gy1 = min(ny - 1, int(math.floor((ey2 - by1) / dy_c)))
        for iy in range(gy0, gy1 + 1):
            for ix in range(gx0, gx1 + 1):
                occ[iy][ix] = True

    visited = [[False] * nx for _ in range(ny)]
    max_empty_cells = 0
    for iy in range(ny):
        for ix in range(nx):
            if visited[iy][ix] or not in_board[iy][ix] or occ[iy][ix]:
                continue
            stack = [(ix, iy)]
            visited[iy][ix] = True
            cnt = 0
            while stack:
                cx_i, cy_i = stack.pop()
                cnt += 1
                for ox_i, oy_i in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx_i, ny_i = cx_i + ox_i, cy_i + oy_i
                    if 0 <= nx_i < nx and 0 <= ny_i < ny and not visited[ny_i][nx_i]:
                        if in_board[ny_i][nx_i] and not occ[ny_i][nx_i]:
                            visited[ny_i][nx_i] = True
                            stack.append((nx_i, ny_i))
            if cnt > max_empty_cells:
                max_empty_cells = cnt
    largest_empty_pct = round(100.0 * max_empty_cells / max(1, total_board_cells), 2)

    # Decoupling cap -> IC power pin distance
    decap_dists: list[tuple[float, str]] = []
    decap_pads: list[tuple[str, PcbPad]] = []
    for des, comp, _bb in valid_comps:
        if re.match(r"^C\d+$", des, re.I) and len(comp.pads) == 2:
            n0, n1 = (comp.pads[0].net or "").upper(), (comp.pads[1].net or "").upper()
            if GND_NET_RE.match(n0) and POWER_RAIL_RE.match(n1) and not GND_NET_RE.match(n1):
                decap_pads.append((des, comp.pads[1]))
            elif GND_NET_RE.match(n1) and POWER_RAIL_RE.match(n0) and not GND_NET_RE.match(n0):
                decap_pads.append((des, comp.pads[0]))
    if decap_pads:
        for des, comp, _bb in valid_comps:
            if not re.match(r"^U\d+$", des, re.I):
                continue
            for p in comp.pads:
                pu = (p.net or "").upper()
                if not pu or GND_NET_RE.match(pu) or not POWER_RAIL_RE.match(pu):
                    continue
                same_rail = [(cd, cp) for cd, cp in decap_pads if (cp.net or "").upper() == pu]
                if not same_rail:
                    continue
                best_d, best_cd = min((math.hypot(p.x - cp.x, p.y - cp.y), cd) for cd, cp in same_rail)
                decap_dists.append((best_d, f"{des}.{p.num}({p.net})->{best_cd}"))
    decap_dists.sort(key=lambda kv: kv[0])

    def _pctile(vals: list[float], q: float) -> float | None:
        if not vals:
            return None
        pos = (len(vals) - 1) * q
        lo = int(math.floor(pos))
        hi = min(len(vals) - 1, lo + 1)
        return round(vals[lo] + (vals[hi] - vals[lo]) * (pos - lo), 2)

    dvals = [d for d, _ in decap_dists]

    # Buck switching loop perimeter estimate (real power inductor SW node only, excluding FB* & RF match)
    buck_loops: list[dict[str, Any]] = []
    sw_ind_re = re.compile(r"(?:^|_)(?:SW|LX|PH)(?:$|_|\d)|BUCK.*SW|SW_?\d*$", re.I)
    rf_net_re = re.compile(r"(?:^|_)(?:RF|ANT|WIFI|BLE|BT|2G4)(?:$|_|\d)", re.I)
    for des, comp, _bb in valid_comps:
        if not re.match(r"^L\d+$", des, re.I) or len(comp.pads) != 2:
            continue
        p0, p1 = comp.pads[0], comp.pads[1]
        n0, n1 = (p0.net or "").strip(), (p1.net or "").strip()
        if rf_net_re.search(n0) or rf_net_re.search(n1):
            continue
        val_s = f"{comp.value} {comp.mpn}".upper()
        if re.search(r"\b\d+(?:\.\d+)?\s*NH\b", val_s):
            continue
        sw_net = n0 if sw_ind_re.search(n0) else (n1 if sw_ind_re.search(n1) else "")
        out_net = n1 if sw_net == n0 else n0
        if not sw_net or not out_net:
            continue
        sw_ic = next(
            (
                (ud, uc, up)
                for ud, uc, _ubb in valid_comps
                if re.match(r"^U\d+$", ud, re.I)
                for up in uc.pads
                if up.net == sw_net
            ),
            None,
        )
        if sw_ic is None:
            continue
        ud, uc, up = sw_ic
        # Find nearest output cap on out_net and input cap on IC VIN/VBUS/5V/24V/VSYS pins
        pts_loop: list[tuple[float, float]] = [(up.x, up.y), (p0.x, p0.y), (p1.x, p1.y)]
        cout_cands = [
            (math.hypot(cc.x - comp.x, cc.y - comp.y), cc.x, cc.y)
            for cd, cc, _cb in valid_comps
            if re.match(r"^C\d+$", cd, re.I) and any(cp.net == out_net for cp in cc.pads)
        ]
        if cout_cands:
            cout_cands.sort(key=lambda t: t[0])
            pts_loop.append((cout_cands[0][1], cout_cands[0][2]))
        vin_nets = {
            vp.net
            for vp in uc.pads
            if vp.net and vp.net != sw_net and vp.net != out_net and not GND_NET_RE.match(vp.net.upper()) and POWER_RAIL_RE.match(vp.net.upper())
        }
        cin_cands = [
            (math.hypot(cc.x - uc.x, cc.y - uc.y), cc.x, cc.y)
            for cd, cc, _cb in valid_comps
            if re.match(r"^C\d+$", cd, re.I) and any(cp.net in vin_nets for cp in cc.pads)
        ]
        if cin_cands:
            cin_cands.sort(key=lambda t: t[0])
            pts_loop.append((cin_cands[0][1], cin_cands[0][2]))
        xs_l = [pt[0] for pt in pts_loop]
        ys_l = [pt[1] for pt in pts_loop]
        perim = 2.0 * ((max(xs_l) - min(xs_l)) + (max(ys_l) - min(ys_l)))
        buck_loops.append(
            {
                "ic": ud,
                "inductor": des,
                "sw_net": sw_net,
                "out_net": out_net,
                "bbox_perimeter_mil": round(perim, 1),
                "bbox_perimeter_mm": round(perim * MIL_TO_MM, 2),
            }
        )

    # ESD / TVS distance to connector pads sharing the same non-power/non-GND net
    esd_re = re.compile(r"(?:TVS|ESD|PESD|USBLC|SMF|SMBJ|PRTR|SRV05|LESD|D\d+.*ESD)", re.I)
    conn_re = re.compile(r"^(?:J|CN|CON|P|USB|RJ|HDMI|CARD|FPC)\d", re.I)
    conn_pads_by_net: dict[str, list[tuple[str, PcbPad]]] = {}
    for des, comp, _bb in valid_comps:
        if not conn_re.match(des):
            continue
        for p in comp.pads:
            pn = (p.net or "").strip()
            if pn and not GND_NET_RE.match(pn.upper()) and not NC_NET_RE.match(pn.upper()):
                conn_pads_by_net.setdefault(pn, []).append((des, p))
    esd_dists: list[tuple[float, str]] = []
    for des, comp, _bb in valid_comps:
        meta_e = f"{des} {comp.mpn} {comp.value}"
        if not (re.match(r"^(?:TVS|ESD|D)\d+$", des, re.I) and esd_re.search(meta_e)):
            continue
        for p in comp.pads:
            pn = (p.net or "").strip()
            if pn in conn_pads_by_net:
                best_e, best_j = min((math.hypot(p.x - cp.x, p.y - cp.y), jd) for jd, cp in conn_pads_by_net[pn])
                esd_dists.append((best_e, f"{des}.{p.num}({pn})->{best_j}"))
    esd_dists.sort(key=lambda kv: kv[0])
    evals = [d for d, _ in esd_dists]

    # Long isolated signal track fraction (> 300 mil net length with zero parallel foreign segment within 40 mil)
    sig_len_total = 0.0
    sig_len_isolated = 0.0
    sig_tracks_by_layer: dict[int, list[Any]] = {}
    len_by_sig_net: dict[str, float] = {}
    for t in pcb.tracks:
        nu = (t.net or "").upper()
        if not nu or GND_NET_RE.match(nu) or POWER_RAIL_RE.match(nu):
            continue
        seg_l = math.hypot(t.x2 - t.x1, t.y2 - t.y1)
        len_by_sig_net[t.net] = len_by_sig_net.get(t.net, 0.0) + seg_l
        sig_tracks_by_layer.setdefault(int(t.layer_id), []).append(t)
    for _lid, tlist in sig_tracks_by_layer.items():
        if len(tlist) > 2500:
            # Cap quadratic proximity scan on ultra-large SoC boards; report explicit metric below
            sig_len_total = -1.0
            break
        for i, t in enumerate(tlist):
            if len_by_sig_net.get(t.net, 0.0) < 300.0:
                continue
            seg_l = math.hypot(t.x2 - t.x1, t.y2 - t.y1)
            sig_len_total += seg_l
            mx, my = 0.5 * (t.x1 + t.x2), 0.5 * (t.y1 + t.y2)
            has_nbr = False
            for j, ot in enumerate(tlist):
                if i == j or ot.net == t.net:
                    continue
                if max(ot.x1, ot.x2) + 40.0 < mx or min(ot.x1, ot.x2) - 40.0 > mx:
                    continue
                if max(ot.y1, ot.y2) + 40.0 < my or min(ot.y1, ot.y2) - 40.0 > my:
                    continue
                if _seg_to_point_dist(ot.x1, ot.y1, ot.x2, ot.y2, mx, my) <= 40.0:
                    has_nbr = True
                    break
            if not has_nbr:
                sig_len_isolated += seg_l

    return {
        "diagnostic_only": True,
        "note": "Read-only physical layout health profile — never a hard blank-ratio or density blocker.",
        "board_area_mm2": round(board_area * (MIL_TO_MM ** 2), 2),
        "body_area_coverage_pct": {
            "top_pct": round(100.0 * top_body_area / board_area, 2),
            "bottom_pct": round(100.0 * bot_body_area / board_area, 2),
            "total_pct": round(100.0 * (top_body_area + bot_body_area) / board_area, 2),
        },
        "largest_contiguous_empty_pct": largest_empty_pct,
        "decoupling_cap_to_pwr_pin_mil": {
            "pairs_checked": len(dvals),
            "median_mil": _pctile(dvals, 0.5),
            "p90_mil": _pctile(dvals, 0.9),
            "max_mil": round(dvals[-1], 2) if dvals else None,
            "worst_pair": decap_dists[-1][1] if decap_dists else None,
        },
        "buck_hot_loop_perimeter_mil": buck_loops if buck_loops else "UNMEASURED_NO_BUCK",
        "esd_to_connector_pad_mil": {
            "pairs_checked": len(evals),
            "median_mil": _pctile(evals, 0.5),
            "max_mil": round(evals[-1], 2) if evals else None,
            "worst_pair": esd_dists[-1][1] if esd_dists else None,
        },
        "long_isolated_track_pct": (
            "UNMEASURED_LARGE_LAYER"
            if sig_len_total < 0.0
            else (round(100.0 * sig_len_isolated / sig_len_total, 2) if sig_len_total > 0.0 else 0.0)
        ),
    }


def is_exempt_structural_component(comp: PcbComponent) -> bool:
    """Return True for hollow structural frames, heatsinks (`U1`), mounting holes (`M1..M4`), fiducials & markers."""
    if not comp.pads:
        return True
    des = (comp.designator or "").strip()
    if _EXEMPT_MECH_REF_RE.match(des):
        return True
    meta = " ".join(
        s for s in (comp.footprint_name, comp.value, comp.mpn) if s
    )
    if meta and _EXEMPT_MECH_META_RE.search(meta):
        return True
    # Hollow frame heuristic (e.g., 38x38mm heatsink or RF shield frame with 2..4 corner mounting posts
    # enclosing an empty interior over the SoC): large span >= 400 mil, <= 4 pads, and < 5% pad copper fill.
    if len(comp.pads) <= 4:
        pb = component_pad_bbox(comp)
        bw = max(0.0, pb[2] - pb[0])
        bh = max(0.0, pb[3] - pb[1])
        if max(bw, bh) >= 400.0 and bw * bh >= 100_000.0:
            pad_area = sum(p.width * p.height for p in comp.pads)
            if (pad_area / (bw * bh)) < 0.05:
                return True
    return False


def is_smd_two_pin_passive(comp: PcbComponent) -> bool:
    """Return True for standard 2-pin SMD passives (`R*`/`C*`/`L*`/`FB*`, zero drill)."""
    if len(comp.pads) != 2:
        return False
    if comp.layer_id not in {1, 2}:
        return False
    if not _SMD_PASSIVE_REF_RE.match((comp.designator or "").strip()):
        return False
    return all(p.hole_d <= 0.1 and p.layer_id in {1, 2} for p in comp.pads)


def estimate_silk_text_bbox(
    sx: float,
    sy: float,
    text: str,
    font_size: float,
    angle_deg: float,
    origin: str = "CENTER_MIDDLE",
    *,
    mirror: bool = False,
) -> tuple[float, float, float, float]:
    """Estimate world-space silkscreen text bounding box considering font size, length, rotation, origin & bottom mirror."""
    fsize = max(18.0, float(font_size or 40.0))
    txt = (text or "").strip()
    tw = max(16.0, len(txt) * fsize * 0.55)
    th = max(14.0, fsize * 0.85)
    org = (origin or "CENTER_MIDDLE").strip().upper()
    if org.startswith("LEFT"):
        lx1, lx2 = 0.0, tw
    elif org.startswith("RIGHT"):
        lx1, lx2 = -tw, 0.0
    else:
        lx1, lx2 = -0.5 * tw, 0.5 * tw
    if mirror:
        lx1, lx2 = -lx2, -lx1
    if org.endswith("BOTTOM"):
        ly1, ly2 = 0.0, th
    elif org.endswith("TOP"):
        ly1, ly2 = -th, 0.0
    else:
        ly1, ly2 = -0.5 * th, 0.5 * th
    rad = math.radians(float(angle_deg) % 360.0)
    ca, sa = math.cos(rad), math.sin(rad)
    xs: list[float] = []
    ys: list[float] = []
    for lx, ly in ((lx1, ly1), (lx2, ly1), (lx2, ly2), (lx1, ly2)):
        xs.append(sx + lx * ca - ly * sa)
        ys.append(sy + lx * sa + ly * ca)
    return (min(xs), min(ys), max(xs), max(ys))


def detect_pcb_mounting_holes(
    pcb: ParsedPcb,
    *,
    min_hole_diam_mil: float = DEFAULT_MOUNTING_HOLE_MIN_DIAM_MIL,
) -> list[MountingHoleGeom]:
    """Deterministically detect M2/M2.5/M3/M4+ mounting holes & SMT standoffs while excluding connector guide pegs.

    Recognizes:
      1. Component pads with drill diameter >= `min_hole_diam_mil` (75 mil / ~1.9 mm) on mounting/heatsink/non-connector parts;
      2. Footprint NPTH holes (`footprint_holes`) >= `min_hole_diam_mil` owned by mounting standoffs (`SMTWE*`, `H*`/`MH*`/`M*`)
         or non-connector `<= 4`-unique-pin mechanical parts;
      3. Dedicated mounting-hole footprints (`H*`/`MH*`/`M*` with M2/M2.5/M3/M4/MOUNT/HOLE metadata, even when drawn as keepout outline);
      4. Standalone circular board cutouts with diameter in `[min_hole_diam_mil, 260.0]` mil.
    """
    min_d = float(min_hole_diam_mil)
    holes: list[MountingHoleGeom] = []
    seen_xy: list[tuple[float, float, float]] = []

    def _add_unique(mh: MountingHoleGeom) -> None:
        for sx, sy, sr in seen_xy:
            if math.hypot(mh.cx - sx, mh.cy - sy) <= max(12.0, 0.35 * min(mh.outer_ring_r_mil, sr)):
                return
        seen_xy.append((mh.cx, mh.cy, mh.outer_ring_r_mil))
        holes.append(mh)

    def _is_connector_comp(des: str, comp: PcbComponent | None) -> bool:
        if _MOUNTING_HOLE_REF_RE.match(des):
            return False
        if _CONNECTOR_OR_POWER_REF_RE.match(des):
            return True
        if comp is not None and len({str(p.num) for p in comp.pads}) >= 5:
            meta_c = " ".join(s for s in (comp.footprint_name, comp.value, comp.mpn) if s)
            if not _MOUNTING_HOLE_META_RE.search(meta_c):
                return True
        return False

    # 1. Plated / NPTH large-drill pads on mounting holes, standoffs, and heatsink mounts
    for des, comp in sorted(pcb.components.items()):
        if _is_connector_comp(des, comp):
            continue
        meta = " ".join(s for s in (comp.footprint_name, comp.value, comp.mpn) if s)
        is_mh_named = bool(_MOUNTING_HOLE_REF_RE.match(des) or (meta and _MOUNTING_HOLE_META_RE.search(meta)))
        uniq_pins = len({str(p.num) for p in comp.pads})
        for p in comp.pads:
            hd = max(float(p.hole_d or 0.0), float(p.hole_w or 0.0), float(p.hole_h or 0.0))
            if hd < min_d - 0.1:
                continue
            if not is_mh_named and uniq_pins > 4:
                continue
            ring_r = max(0.5 * hd, 0.5 * max(float(p.width or 0.0), float(p.height or 0.0)))
            _add_unique(
                MountingHoleGeom(
                    hole_id=f"{des}.{p.num}" if p.num else des,
                    owner=des,
                    cx=round(p.x, 3),
                    cy=round(p.y, 3),
                    hole_d_mil=round(hd, 2),
                    outer_ring_r_mil=round(ring_r, 2),
                    source="pad_hole",
                )
            )

    # 2. Footprint NPTH holes (`footprint_holes`) >= min_d on mounting standoffs / non-connectors
    owners = list(getattr(pcb, "footprint_hole_owners", ()))
    for idx, fbbox in enumerate(getattr(pcb, "footprint_holes", ())):
        fw = fbbox[2] - fbbox[0]
        fh = fbbox[3] - fbbox[1]
        if fw <= 0.1 or fh <= 0.1:
            continue
        aspect = max(fw, fh) / max(0.1, min(fw, fh))
        eff_d = 0.5 * (fw + fh)
        if aspect > 1.35 or eff_d < min_d - 0.1:
            continue
        own = owners[idx] if idx < len(owners) else ""
        comp = pcb.components.get(own) if own else None
        if own and _is_connector_comp(own, comp):
            continue
        hcx = 0.5 * (fbbox[0] + fbbox[2])
        hcy = 0.5 * (fbbox[1] + fbbox[3])
        ring_r = 0.5 * eff_d
        if comp is not None and comp.pads:
            # Standoff / SMT nut (e.g. SMTWE2050MTJ): outer ring spans its surrounding copper pads
            pb = component_pad_bbox(comp)
            if pb[0] - 5.0 <= hcx <= pb[2] + 5.0 and pb[1] - 5.0 <= hcy <= pb[3] + 5.0:
                pb_r = 0.5 * max(pb[2] - pb[0], pb[3] - pb[1])
                if pb_r <= 2.5 * eff_d:
                    ring_r = max(ring_r, pb_r)
        _add_unique(
            MountingHoleGeom(
                hole_id=f"{own}:mh#{idx}" if own else f"fp_mh#{idx}",
                owner=own,
                cx=round(hcx, 3),
                cy=round(hcy, 3),
                hole_d_mil=round(eff_d, 2),
                outer_ring_r_mil=round(ring_r, 2),
                source="standoff_fp_hole",
            )
        )

    # 3. Padless mechanical mounting hole components (e.g. `M1..M4` with `m3 125x300` keepout outline)
    for des, comp in sorted(pcb.components.items()):
        if not _MOUNTING_HOLE_REF_RE.match(des):
            continue
        meta = " ".join(s for s in (comp.footprint_name, comp.value, comp.mpn) if s)
        bw = comp.bbox[2] - comp.bbox[0]
        bh = comp.bbox[3] - comp.bbox[1]
        if bw < min_d - 0.1 or bh < min_d - 0.1:
            continue
        if max(bw, bh) / max(0.1, min(bw, bh)) > 1.35:
            continue
        if not meta or not _MOUNTING_HOLE_META_RE.search(meta):
            if comp.pads:
                continue
        ring_r = 0.5 * max(bw, bh)
        hole_est = min(max(min_d, 0.55 * max(bw, bh)), max(bw, bh))
        m_num = re.search(r"\bM(\d(?:\.\d)?)\b", meta, re.IGNORECASE)
        if m_num:
            hole_est = round(float(m_num.group(1)) / 0.0254 + 8.0, 2)
        _add_unique(
            MountingHoleGeom(
                hole_id=des,
                owner=des,
                cx=round(0.5 * (comp.bbox[0] + comp.bbox[2]), 3),
                cy=round(0.5 * (comp.bbox[1] + comp.bbox[3]), 3),
                hole_d_mil=round(hole_est, 2),
                outer_ring_r_mil=round(ring_r, 2),
                source="mech_component",
            )
        )

    # 4. Standalone circular board-level NPTH cutouts (M2..M6 mounting holes)
    for idx, cb in enumerate(getattr(pcb, "cutouts", ())):
        cw = cb[2] - cb[0]
        ch = cb[3] - cb[1]
        if cw <= 0.1 or ch <= 0.1:
            continue
        aspect = max(cw, ch) / max(0.1, min(cw, ch))
        eff_d = 0.5 * (cw + ch)
        if aspect <= 1.25 and (min_d - 0.1) <= eff_d <= 260.0:
            _add_unique(
                MountingHoleGeom(
                    hole_id=f"cutout_mh#{idx}",
                    owner="",
                    cx=round(0.5 * (cb[0] + cb[2]), 3),
                    cy=round(0.5 * (cb[1] + cb[3]), 3),
                    hole_d_mil=round(eff_d, 2),
                    outer_ring_r_mil=round(0.5 * eff_d, 2),
                    source="board_cutout",
                )
            )

    return holes


__all__ = [
    "BgaArrayInfo",
    "BgaBall",
    "C0_MM_PER_PS",
    "COPPER_CONTACT_EPS_MIL",
    "DEFAULT_COURTYARD_ERROR_MIL",
    "DEFAULT_COURTYARD_WARN_MIL",
    "DEFAULT_MOUNTING_HOLE_KEEPOUT_MIL",
    "DEFAULT_MOUNTING_HOLE_MIN_DIAM_MIL",
    "DEFAULT_PASSIVE_VIA_CHANNEL_MIL",
    "GEOMETRY_ANGLE_QUANT_DEG",
    "GEOMETRY_COORD_QUANT_MIL",
    "GEOMETRY_FINGERPRINT_VERSION",
    "GND_NET_RE",
    "GND_PLANE_SET",
    "GND_RAIL_RE",
    "MIL_TO_MM",
    "MountingHoleGeom",
    "NATIVE_SLOT_CLEARANCE_MIL",
    "NC_NET_RE",
    "PLANE_NET_SET",
    "POWER_RAIL_RE",
    "PWR_NET_RE",
    "SlotHoleGeom",
    "_detect_layer_role_violations",
    "_detect_pcb_half_diff_violations",
    "_detect_pour_masked_unrouted_signals",
    "_is_octilinear_seg",
    "_required_nets_from_pcb",
    "_seg_to_point_dist",
    "_seg_to_seg_dist",
    "audit_pcb_routing_aesthetics",
    "audit_pcb_timing_and_diff_pairs",
    "audit_slot_clearances",
    "classify_package_tier",
    "collect_pcb_slot_holes",
    "component_body_bbox",
    "component_local_envelope_info",
    "component_obb_corners",
    "component_pad_bbox",
    "component_silk_bbox",
    "convex_poly_signed_distance",
    "compute_diff_pair_coupling_metrics",
    "compute_edge_alignment_offsets",
    "compute_layout_health_profile",
    "compute_path_propagation_delay_ps",
    "describe_pcb_geometry",
    "detect_bga_arrays",
    "detect_pcb_mounting_holes",
    "discover_crystal_clusters",
    "estimate_silk_text_bbox",
    "is_exempt_bga_vippo_pad",
    "is_exempt_structural_component",
    "is_hollow_cavity_connector",
    "is_smd_two_pin_passive",
    "normalize_layout_score_grade",
    "pad_obb_corners",
    "pad_to_hole_edge_dist",
    "point_to_hole_edge_dist",
    "point_to_pad_edge_dist",
    "seg_to_hole_edge_dist",
    "seg_to_pad_edge_dist",
    "select_primary_4l_power_net",
    "synthesize_emc_keepouts_and_slots",
    "tiered_pad_clearance_limits",
    "verify_candidate_copper_connectivity",
]
