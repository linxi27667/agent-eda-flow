"""Pure Deterministic Mathematical PCB Geometry Rulers (Zero Black-Box Solvers).

Charter compliance (`docs/PLUGIN_AND_BASE_CHARTER.md` Iron Rule 1):
  - NO auto-placement, NO auto-routing, NO pathfinding / A* / maze solver, NO hidden geometry moves.
  - The AI Agent makes 100% of architectural & routing decisions (centerline polyline, layer, width,
    gap, quadrant/angle, via spec, corridor box). These rulers perform exact analytical math and
    emit transparent, `draw-pcb`-ready JSON fragments (`tracks`, `vias`) plus quantitative metrics
    and read-only collision / channel-capacity reports.

Three rulers:
  1. `diff_pair`   — Tightly coupled parallel differential-pair rail generator with 45° symmetric
                     pad fan-in/fan-out, exact constant-gap corner mitering, 135°/45° compact
                     phase-compensation & coupled target-length meanders, and companion return vias.
  2. `bga_fanout`  — Deterministic BGA dogbone / VIPPO fanout calculator with escape coordinates
                     and immediate non-mutating collision pre-check.
  3. `corridor`    — Read-only local routing corridor obstacle projection and exact channel capacity
                     / centerline coordinate query.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbPad,
    PcbTrack,
    active_copper_layers,
    is_copper_layer_id,
    load_project_docs,
    parse_pcb_from_docs,
)
from .pcb_metrics import (
    _point_to_rect_dist,
    _seg_seg_dist,
    _seg_to_point_dist,
    compute_diff_pair_coupling_metrics,
)

SCHEMA = "agent-eda-flow/pcb-ruler/v1"
_NC_RE = re.compile(r"^(?:|NC|N/C|DNC\d*|NO_CONNECT)$", re.IGNORECASE)
_SQRT2 = math.sqrt(2.0)


# ---------------------------------------------------------------------------
# Basic Numeric & Vector Helpers
# ---------------------------------------------------------------------------


def _finite_float(val: Any, label: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError(f"{label} must be a finite number, got {val!r}")
    return float(val)


def _pos_float(val: Any, label: str) -> float:
    v = _finite_float(val, label)
    if v <= 0.0:
        raise ValueError(f"{label} must be > 0, got {val!r}")
    return v


def _pt2(val: Any, label: str) -> tuple[float, float]:
    if not isinstance(val, (list, tuple)) or len(val) != 2:
        raise ValueError(f"{label} must be [x_mil, y_mil], got {val!r}")
    return (round(_finite_float(val[0], f"{label}[0]"), 3), round(_finite_float(val[1], f"{label}[1]"), 3))


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _unit_vec(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length <= 1e-9:
        return (0.0, 0.0, 0.0)
    return (dx / length, dy / length, length)


def _polyline_length(pts: Sequence[tuple[float, float]]) -> float:
    return sum(_dist(a, b) for a, b in zip(pts, pts[1:], strict=False))


def _dedup_polyline(pts: Sequence[tuple[float, float]], eps: float = 0.05) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for p in pts:
        rp = (round(float(p[0]), 3), round(float(p[1]), 3))
        if not out or _dist(out[-1], rp) > eps:
            out.append(rp)
    return out


def _collapse_collinear(pts: Sequence[tuple[float, float]], eps_cross: float = 1e-3) -> list[tuple[float, float]]:
    dedup = _dedup_polyline(pts)
    if len(dedup) <= 2:
        return dedup
    out: list[tuple[float, float]] = [dedup[0]]
    for i in range(1, len(dedup) - 1):
        ax, ay = out[-1]
        bx, by = dedup[i]
        cx, cy = dedup[i + 1]
        u1x, u1y, l1 = _unit_vec((ax, ay), (bx, by))
        u2x, u2y, l2 = _unit_vec((bx, by), (cx, cy))
        if l1 <= 1e-6 or l2 <= 1e-6:
            continue
        cross = abs(u1x * u2y - u1y * u2x)
        dot = u1x * u2x + u1y * u2y
        if cross <= eps_cross and dot > 0.999:
            continue
        out.append((bx, by))
    if _dist(out[-1], dedup[-1]) > 0.05:
        out.append(dedup[-1])
    return out


def _load_pcb_optional(project_path: Path | None, pcb: ParsedPcb | None) -> ParsedPcb | None:
    if pcb is not None:
        return pcb
    if project_path is None:
        return None
    docs = load_project_docs(Path(project_path))
    return parse_pcb_from_docs(docs)


def _resolve_pad_xy(pcb: ParsedPcb, ref_pin: str, label: str) -> tuple[float, float]:
    s = str(ref_pin or "").strip()
    if "." not in s:
        raise ValueError(f"{label} must be 'REF.PIN' (e.g. 'CN2.A6'), got {ref_pin!r}")
    ref, pin = s.split(".", 1)
    comp = pcb.components.get(ref)
    if comp is None:
        raise ValueError(f"{label}: unknown component {ref!r} in PCB")
    matches = [p for p in comp.pads if str(p.num) == pin]
    if not matches:
        avail = sorted({str(p.num) for p in comp.pads})
        raise ValueError(f"{label}: unknown pin {pin!r} on {ref!r}; available pins: {avail[:24]}")
    if len(matches) > 1:
        # Average identical multi-pad pins only if exact same coordinates, else fail clearly
        xs = {round(p.x, 2) for p in matches}
        ys = {round(p.y, 2) for p in matches}
        if len(xs) > 1 or len(ys) > 1:
            raise ValueError(f"{label}: ambiguous multi-pad pin {ref_pin!r}; pass explicit [x, y] coordinates")
    p0 = matches[0]
    return (round(float(p0.x), 3), round(float(p0.y), 3))


# ---------------------------------------------------------------------------
# Ruler 1: Tightly Coupled Differential Pair + 135° Meanders + Return Vias
# ---------------------------------------------------------------------------


def _expand_90deg_chamfers(
    centerline: list[tuple[float, float]],
    chamfer_mil: float,
) -> tuple[list[tuple[float, float]], list[int]]:
    """Replace ~90° bends in `centerline` with crisp 45° miters; return `(pts, seg_origin_indices)`."""
    n = len(centerline)
    if n <= 2 or chamfer_mil <= 0.0:
        return list(centerline), list(range(n - 1))

    out_pts: list[tuple[float, float]] = [centerline[0]]
    seg_origins: list[int] = []

    for i in range(1, n - 1):
        a = out_pts[-1]
        b = centerline[i]
        c = centerline[i + 1]
        u1x, u1y, l1 = _unit_vec(a, b)
        u2x, u2y, l2 = _unit_vec(b, c)
        if l1 <= 1e-6 or l2 <= 1e-6:
            continue
        dot = u1x * u2x + u1y * u2y
        # Chamfer near-90° (or sharper) corners so differential rails get clean 135° bends
        if abs(dot) < 0.25:
            d = min(chamfer_mil, l1 * 0.35, l2 * 0.35)
            if d >= 2.0:
                p1 = (round(b[0] - u1x * d, 3), round(b[1] - u1y * d, 3))
                p2 = (round(b[0] + u2x * d, 3), round(b[1] + u2y * d, 3))
                if _dist(out_pts[-1], p1) > 0.05:
                    out_pts.append(p1)
                    seg_origins.append(i - 1)
                if _dist(out_pts[-1], p2) > 0.05:
                    out_pts.append(p2)
                    seg_origins.append(-1)  # corner chamfer bridge
                continue
        if _dist(out_pts[-1], b) > 0.05:
            out_pts.append(b)
            seg_origins.append(i - 1)

    if _dist(out_pts[-1], centerline[-1]) > 0.05:
        out_pts.append(centerline[-1])
        seg_origins.append(n - 2)
    return out_pts, seg_origins


def _offset_polyline(
    pts: Sequence[tuple[float, float]],
    offset: float,
    warnings: list[str],
) -> list[tuple[float, float]]:
    """Compute exact parallel offset polyline (`+offset` = left of travel, `-offset` = right)."""
    n = len(pts)
    if n < 2:
        return list(pts)
    tangents: list[tuple[float, float]] = []
    normals: list[tuple[float, float]] = []
    for a, b in zip(pts, pts[1:], strict=False):
        ux, uy, _ = _unit_vec(a, b)
        tangents.append((ux, uy))
        normals.append((-uy, ux))

    out: list[tuple[float, float]] = []
    # Start point
    out.append((round(pts[0][0] + offset * normals[0][0], 3), round(pts[0][1] + offset * normals[0][1], 3)))

    # Interior exact miter intersections
    for i in range(1, n - 1):
        n0x, n0y = normals[i - 1]
        n1x, n1y = normals[i]
        denom = 1.0 + (n0x * n1x + n0y * n1y)
        if denom < 0.15:
            # Near-180° hairpin: clamp bevel to avoid huge miter spike
            warnings.append(f"Sharp hairpin corner at centerline vertex {i} ({pts[i]}); clamped miter.")
            p_a = (round(pts[i][0] + offset * n0x, 3), round(pts[i][1] + offset * n0y, 3))
            p_b = (round(pts[i][0] + offset * n1x, 3), round(pts[i][1] + offset * n1y, 3))
            out.append(p_a)
            out.append(p_b)
            continue
        mx = (n0x + n1x) / denom
        my = (n0y + n1y) / denom
        out.append((round(pts[i][0] + offset * mx, 3), round(pts[i][1] + offset * my, 3)))

    # End point
    out.append((round(pts[-1][0] + offset * normals[-1][0], 3), round(pts[-1][1] + offset * normals[-1][1], 3)))
    return out


def _build_fan_connection(
    p_pad: tuple[float, float],
    n_pad: tuple[float, float],
    origin: tuple[float, float],
    tx: float,
    ty: float,
    nx: float,
    ny: float,
    p_v: float,
    n_v: float,
    p_limit_u: float,
    n_limit_u: float,
    pitch: float,
    warnings: list[str],
    side_label: str,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], float, float]:
    """Compute exact 45° symmetric fan-in from `(p_pad, n_pad)` into coupled rails `(v=p_v, v=n_v)`.

    Returns `(p_fan_pts, n_fan_pts, u_join_p, u_join_n)` in world coordinates (from pad to join point).
    """

    def to_local(pt: tuple[float, float]) -> tuple[float, float]:
        dx, dy = pt[0] - origin[0], pt[1] - origin[1]
        return (dx * tx + dy * ty, dx * nx + dy * ny)

    def to_world(u: float, v: float) -> tuple[float, float]:
        return (round(origin[0] + u * tx + v * nx, 3), round(origin[1] + u * ty + v * ny, 3))

    u_p, v_p = to_local(p_pad)
    u_n, v_n = to_local(n_pad)
    dv_p = p_v - v_p
    dv_n = n_v - v_n
    u_min_p = u_p + abs(dv_p)
    u_min_n = u_n + abs(dv_n)

    # Check if both pads shift laterally in the SAME direction -> stagger outer 45° ramp by (sqrt(2)-1)*pitch
    # so the parallel 45° diagonals preserve exact perpendicular separation == pitch!
    same_shift_dir = (dv_p > 0.25 and dv_n > 0.25) or (dv_p < -0.25 and dv_n < -0.25)
    miter_stagger = (_SQRT2 - 1.0) * pitch

    if same_shift_dir:
        # Track whose target v is further from the shift destination must bend later along +u
        outer_is_p = (p_v > n_v) if dv_p < 0.0 else (p_v < n_v)
        if outer_is_p:
            u_join_n = max(u_min_n, u_min_p - miter_stagger)
            u_join_p = u_join_n + miter_stagger
        else:
            u_join_p = max(u_min_p, u_min_n - miter_stagger)
            u_join_n = u_join_p + miter_stagger
    else:
        u_common = max(u_min_p, u_min_n)
        u_join_p = u_common
        u_join_n = u_common

    max_u_p = p_limit_u - 1.0
    max_u_n = n_limit_u - 1.0
    if u_join_p > max_u_p or u_join_n > max_u_n:
        warnings.append(
            f"{side_label} fanout join ({u_join_p:.1f}/{u_join_n:.1f} mil) exceeds first straight segment "
            f"({p_limit_u:.1f}/{n_limit_u:.1f} mil); clamping to segment limit."
        )
        u_join_p = min(u_join_p, max_u_p)
        u_join_n = min(u_join_n, max_u_n)

    def _make_one_fan(u0: float, v0: float, v_tgt: float, u_join: float) -> list[tuple[float, float]]:
        dv = v_tgt - v0
        pts_l: list[tuple[float, float]] = [(u0, v0)]
        if abs(dv) <= 0.05:
            if abs(u_join - u0) > 0.05:
                pts_l.append((u_join, v_tgt))
        else:
            u_bend = u_join - abs(dv)
            if u_bend > u0 + 0.05:
                pts_l.append((u_bend, v0))
                pts_l.append((u_join, v_tgt))
            else:
                # Pad sits tight near join: direct 45° or diagonal step
                pts_l.append((u_join, v_tgt))
        return _dedup_polyline([to_world(u, v) for u, v in pts_l])

    p_fan = _make_one_fan(u_p, v_p, p_v, u_join_p)
    n_fan = _make_one_fan(u_n, v_n, n_v, u_join_n)
    return p_fan, n_fan, u_join_p, u_join_n


def _build_135deg_wave_points(
    p0: tuple[float, float],
    tx: float,
    ty: float,
    nx: float,
    ny: float,
    s_start: float,
    height: float,
    flat_top: float,
    chamfer: float,
    side_sign: float,
    *,
    wave_kind: str = "auto",
) -> tuple[list[tuple[float, float]], float]:
    """Generate a single 135°-cornered trapezoid or chamfered-trombone wave along `(p0, T, N)`.

    Returns `(wave_points, base_span_consumed)`. Every segment stays >= 12 mil when called via
    `_solve_single_wave_height`, guaranteeing zero sawtooth micro-segments.
    """
    sx, sy = side_sign * nx, side_sign * ny

    def wp(s: float, h: float) -> tuple[float, float]:
        return (round(p0[0] + s * tx + h * sx, 3), round(p0[1] + s * ty + h * sy, 3))

    use_trapezoid = (
        wave_kind == "trapezoid"
        or (wave_kind == "auto" and height <= 2.0 * chamfer + 12.0)
    )
    if use_trapezoid:
        # Pure 3-segment 45°/135° trapezoid: extra length = 2 * height * (sqrt(2) - 1)
        span = 2.0 * height + flat_top
        pts = [
            wp(s_start, 0.0),
            wp(s_start + height, height),
            wp(s_start + height + flat_top, height),
            wp(s_start + span, 0.0),
        ]
        return pts, span

    # 7-segment 135°-chamfered trombone: ALL 8 corners strictly 135°, extra length = 2*h - 4*c*(2 - sqrt(2))
    c = chamfer
    span = 4.0 * c + flat_top
    pts = [
        wp(s_start, 0.0),
        wp(s_start + c, c),
        wp(s_start + c, height - c),
        wp(s_start + 2.0 * c, height),
        wp(s_start + 2.0 * c + flat_top, height),
        wp(s_start + 3.0 * c + flat_top, height - c),
        wp(s_start + 3.0 * c + flat_top, c),
        wp(s_start + span, 0.0),
    ]
    return pts, span


def _solve_single_wave_height(
    dl_target: float,
    max_amp: float,
    chamfer: float,
    *,
    min_vertical_leg: float = 12.0,
) -> tuple[float, float, str]:
    """Invert exact 135° wave formula for target extra length `dl_target` -> `(height, achieved_dl, wave_kind)`.

    Prefers a pure 3-segment 135° trapezoid whenever it fits inside `max_amp`, and only enters
    the 7-segment chamfered-trombone regime when vertical legs stay >= `min_vertical_leg` (12 mil),
    eliminating `< 11 mil` sawtooth micro-segments across all amplitudes.
    """
    dl_trap_max = 2.0 * max_amp * (_SQRT2 - 1.0)
    if dl_target <= dl_trap_max + 1e-6:
        h = min(max_amp, max(0.0, dl_target / (2.0 * (_SQRT2 - 1.0))))
        return h, 2.0 * h * (_SQRT2 - 1.0), "trapezoid"
    min_trom_h = 2.0 * chamfer + min_vertical_leg
    if max_amp >= min_trom_h:
        dl_trom_min = 2.0 * min_trom_h - 4.0 * chamfer * (2.0 - _SQRT2)
        if dl_target >= dl_trom_min - 1e-6:
            h = 0.5 * (dl_target + 4.0 * chamfer * (2.0 - _SQRT2))
            h = min(max_amp, max(min_trom_h, h))
            achieved = 2.0 * h - 4.0 * chamfer * (2.0 - _SQRT2)
            return h, achieved, "trombone"
    return max_amp, dl_trap_max, "trapezoid"


def _insert_unilateral_phase_meander(
    rail_pts: list[tuple[float, float]],
    seg_idx: int,
    delta_mil: float,
    outward_sign: float,
    width_mil: float,
    gap_mil: float,
    amp_mil: float,
    pitch_mil: float,
    warnings: list[str],
    *,
    max_skew_mil: float = 5.0,
) -> tuple[list[tuple[float, float]], float]:
    """Insert compact outward 135° phase-compensation wave(s) on `rail_pts[seg_idx .. seg_idx+1]`."""
    a = rail_pts[seg_idx]
    b = rail_pts[seg_idx + 1]
    tx, ty, seg_len = _unit_vec(a, b)
    nx, ny = -ty, tx

    end_margin = max(12.0, width_mil + gap_mil)
    usable = seg_len - 2.0 * end_margin
    if usable < 20.0:
        warnings.append(
            f"Phase compensation segment {seg_idx} too short ({seg_len:.1f} mil) for 135° meander."
        )
        return rail_pts, 0.0

    # Safe self-clearance between legs and >= 12 mil minimum segment lengths (0 sawtooth micro-segs)
    min_self_gap = max(gap_mil, 8.0) + 2.0
    flat_top = max(12.5, min_self_gap + width_mil * 0.5)
    chamfer = max(8.5, min(amp_mil * 0.30, 12.0))
    if 2.0 * chamfer + flat_top - width_mil < min_self_gap:
        flat_top = min_self_gap + width_mil - 2.0 * chamfer + 1.0
    wave_gap = max(14.0, width_mil + max(gap_mil, 8.0) + 2.0)

    # Max extra length per wave at amplitude `amp_mil`
    _, max_dl_one, _ = _solve_single_wave_height(1e9, amp_mil, chamfer)
    if max_dl_one <= 1e-3:
        return rail_pts, 0.0

    # Estimate wave span along segment
    h_est, dl_est, kind_est = _solve_single_wave_height(delta_mil, amp_mil, chamfer)
    _, est_span_one = _build_135deg_wave_points(
        a, tx, ty, nx, ny, 0.0, max(h_est, 8.5), flat_top, chamfer, outward_sign, wave_kind=kind_est
    )
    max_waves_fit = max(1, int((usable + wave_gap) // (max(est_span_one, 12.0) + wave_gap)))
    n_waves = max(1, int(math.ceil(delta_mil / max_dl_one)))
    if dl_est + 0.5 < delta_mil and n_waves == 1:
        n_waves = 2
    if n_waves > max_waves_fit:
        n_waves = max_waves_fit

    per_wave_dl = delta_mil / n_waves
    h_wave, dl_one, wave_kind = _solve_single_wave_height(per_wave_dl, amp_mil, chamfer)
    # Bump tiny trapezoid heights up to >= 8.5 mil (12.02 mil diagonal) when overshoot stays inside max_skew_mil
    if wave_kind == "trapezoid" and h_wave < 8.5 and amp_mil >= 8.5:
        dl_min_clean = 2.0 * 8.5 * (_SQRT2 - 1.0)
        if abs(dl_min_clean * n_waves - delta_mil) <= max_skew_mil:
            h_wave = 8.5
            dl_one = dl_min_clean
    if h_wave < 2.0:
        return rail_pts, 0.0

    # Check actual exact span for `n_waves`
    _, one_span = _build_135deg_wave_points(
        a, tx, ty, nx, ny, 0.0, h_wave, flat_top, chamfer, outward_sign, wave_kind=wave_kind
    )
    while n_waves > 1 and (n_waves * one_span + (n_waves - 1) * wave_gap) > usable:
        n_waves -= 1
        per_wave_dl = delta_mil / n_waves
        h_wave, dl_one, wave_kind = _solve_single_wave_height(per_wave_dl, amp_mil, chamfer)
        _, one_span = _build_135deg_wave_points(
            a, tx, ty, nx, ny, 0.0, h_wave, flat_top, chamfer, outward_sign, wave_kind=wave_kind
        )

    total_span = n_waves * one_span + (n_waves - 1) * wave_gap
    if total_span > usable + 1e-3:
        # Shrink trapezoid height to fit usable span cleanly
        max_h_fit = max(0.0, 0.5 * (usable - flat_top))
        if max_h_fit < 2.0:
            warnings.append(
                f"Segment {seg_idx} ({seg_len:.1f} mil) cannot fit phase meander (needs {total_span:.1f} mil)."
            )
            return rail_pts, 0.0
        n_waves = 1
        wave_kind = "trapezoid"
        h_wave = min(h_wave, max_h_fit)
        dl_one = 2.0 * h_wave * (_SQRT2 - 1.0)
        _, one_span = _build_135deg_wave_points(
            a, tx, ty, nx, ny, 0.0, h_wave, flat_top, chamfer, outward_sign, wave_kind=wave_kind
        )
        total_span = one_span

    s_cursor = 0.5 * (seg_len - total_span)
    inserted: list[tuple[float, float]] = []
    for _k in range(n_waves):
        wpts, wspan = _build_135deg_wave_points(
            a, tx, ty, nx, ny, s_cursor, h_wave, flat_top, chamfer, outward_sign, wave_kind=wave_kind
        )
        inserted.extend(wpts)
        s_cursor += wspan + wave_gap

    new_rail = _dedup_polyline([*rail_pts[: seg_idx + 1], *inserted, *rail_pts[seg_idx + 1 :]])
    achieved_total = dl_one * n_waves
    if achieved_total + 1.0 < delta_mil:
        warnings.append(
            f"Phase meander on segment {seg_idx} added {achieved_total:.2f} mil of {delta_mil:.2f} mil requested "
            f"(segment length {seg_len:.1f} mil)."
        )
    return new_rail, achieved_total


def _insert_coupled_centerline_serpentine(
    cl_pts: list[tuple[float, float]],
    seg_idx: int,
    extra_mil: float,
    width_mil: float,
    gap_mil: float,
    amp_mil: float,
    pitch_mil: float,
    warnings: list[str],
) -> tuple[list[tuple[float, float]], float, int]:
    """Insert alternating (+N, -N) 135° coupled serpentine waves on `cl_pts[seg_idx .. seg_idx+1]`.

    Because the serpentine is built directly on the centerline with inner-offset-safe chamfer and
    flat-top dimensions, both P and N rails stay 100% tightly coupled at exact `gap_mil` throughout!
    """
    a = cl_pts[seg_idx]
    b = cl_pts[seg_idx + 1]
    tx, ty, seg_len = _unit_vec(a, b)
    nx, ny = -ty, tx
    pair_pitch = width_mil + gap_mil
    half_pitch = 0.5 * pair_pitch

    # Safe inner-rail dimensions so inner offset miter never collapses or violates `gap_mil`:
    # Centerline chamfer >= pair_pitch + 2.0, flat_top >= 2 * pair_pitch + 6.0, wave_gap >= 2 * pair_pitch + 6.0
    c_cl = max(pair_pitch + 2.0, min(amp_mil * 0.32, pair_pitch * 1.5))
    flat_cl = max(2.0 * pair_pitch + 6.0, pitch_mil - 4.0 * c_cl, 16.0)
    wave_gap = max(2.0 * pair_pitch + 6.0, 20.0)
    # Give trombone regime >= 8 mil continuous vertical-leg headroom above min_vertical_leg (12 mil)
    # so consecutive wave-count intervals overlap continuously with zero dead-band gaps.
    eff_amp = max(amp_mil, 2.0 * c_cl + 20.0)

    end_margin = max(2.0 * pair_pitch, half_pitch * 3.0 + 10.0)
    usable = seg_len - 2.0 * end_margin
    if usable < (4.0 * c_cl + flat_cl):
        warnings.append(
            f"Target-length segment {seg_idx} ({seg_len:.1f} mil) too short for coupled serpentine "
            f"(need >= {2 * end_margin + 4 * c_cl + flat_cl:.1f} mil)."
        )
        return cl_pts, 0.0, 0

    _, max_dl_one, _ = _solve_single_wave_height(1e9, eff_amp, c_cl)
    if max_dl_one <= 1e-3:
        return cl_pts, 0.0, 0

    dl_trap_max = 2.0 * eff_amp * (_SQRT2 - 1.0)
    min_n = max(1, int(math.ceil(extra_mil / max_dl_one)))
    # Upper candidate wave count covers both trombone regime and pure-trapezoid regime
    # so `extra_mil / n_waves` never gets stranded in the `(dl_trap_max, dl_trom_min)` dead band.
    max_n_trap = int(math.ceil(extra_mil / max(dl_trap_max, 1.0))) + 2 if dl_trap_max > 1.0 else min_n + 2
    min_possible_span = 2.0 * 10.0 + flat_cl
    hard_cap_waves = max(1, int((usable + wave_gap) // (min_possible_span + wave_gap)))
    cand_hi = min(hard_cap_waves, max(min_n + 2, max_n_trap))

    best_choice: tuple[tuple[float, int, int], int, float, float, str, float] | None = None
    for n_c in range(1, cand_hi + 1):
        h_c, dl_c, kind_c = _solve_single_wave_height(extra_mil / n_c, eff_amp, c_cl)
        if h_c < 2.0:
            continue
        _, span_c = _build_135deg_wave_points(
            a, tx, ty, nx, ny, 0.0, h_c, flat_cl, c_cl, 1.0, wave_kind=kind_c
        )
        tot_span = n_c * span_c + (n_c - 1) * wave_gap
        if tot_span > usable + 1e-3:
            continue
        err = abs(dl_c * n_c - extra_mil)
        # Prefer exact target match (within 0.5 mil quantization), then even parity (+N/-N balanced),
        # then healthy wave height (>= pair_pitch * 0.85), then fewer waves.
        err_bucket = 0.0 if err <= 0.5 else round(err, 3)
        parity_pen = 0 if (n_c % 2 == 0 and h_c >= max(10.0, pair_pitch * 0.85)) else 1
        rank = (err_bucket, parity_pen, n_c)
        if best_choice is None or rank < best_choice[0]:
            best_choice = (rank, n_c, h_c, dl_c, kind_c, span_c)

    if best_choice is None:
        warnings.append(
            f"Target-length coupled serpentine cannot fit usable segment ({usable:.1f} mil)."
        )
        return cl_pts, 0.0, 0

    _, n_waves, h_wave, dl_one, wave_kind, one_span = best_choice
    total_span = n_waves * one_span + (n_waves - 1) * wave_gap

    s_cursor = 0.5 * (seg_len - total_span)
    inserted: list[tuple[float, float]] = []
    for k in range(n_waves):
        side = 1.0 if (k % 2 == 0) else -1.0
        wpts, wspan = _build_135deg_wave_points(
            a, tx, ty, nx, ny, s_cursor, h_wave, flat_cl, c_cl, side, wave_kind=wave_kind
        )
        inserted.extend(wpts)
        s_cursor += wspan + wave_gap

    new_cl = _dedup_polyline([*cl_pts[: seg_idx + 1], *inserted, *cl_pts[seg_idx + 1 :]])
    achieved = dl_one * n_waves
    if achieved + 1.0 < extra_mil:
        warnings.append(
            f"Coupled target-length serpentine added {achieved:.2f} mil of {extra_mil:.2f} mil requested."
        )
    return new_cl, achieved, len(inserted)


def _polylines_min_edge_gap(
    p_pts: Sequence[tuple[float, float]],
    n_pts: Sequence[tuple[float, float]],
    width_mil: float,
) -> float:
    best = math.inf
    for a1, a2 in zip(p_pts, p_pts[1:], strict=False):
        for b1, b2 in zip(n_pts, n_pts[1:], strict=False):
            d = _seg_seg_dist(a1[0], a1[1], a2[0], a2[1], b1[0], b1[1], b2[0], b2[1])
            if d < best:
                best = d
    if not math.isfinite(best):
        return 0.0
    return round(best - width_mil, 3)


def _build_return_vias(
    raw_spec: Any,
    cl_pts: list[tuple[float, float]],
    width_mil: float,
    gap_mil: float,
    pcb: ParsedPcb | None,
    warnings: list[str],
) -> list[dict[str, Any]]:
    """Synthesize symmetric companion return vias along start/end/transition anchors."""
    if not raw_spec:
        return []
    is_6plus = pcb is not None and len(active_copper_layers(pcb)) >= 6
    def_od = 14.0 if is_6plus else 24.2
    def_drill = 8.0 if is_6plus else 12.1
    half_pitch = 0.5 * (width_mil + gap_mil)

    items: list[dict[str, Any]] = []
    if isinstance(raw_spec, Mapping):
        at_list = raw_spec.get("at") or raw_spec.get("positions")
        if at_list is None:
            at_list = []
            if raw_spec.get("at_start", True):
                at_list.append("start")
            if raw_spec.get("at_end", True):
                at_list.append("end")
        if not isinstance(at_list, (list, tuple)):
            at_list = [at_list]
        sides = raw_spec.get("sides", raw_spec.get("side", "both"))
        for at_val in at_list:
            entry = {
                "net": str(raw_spec.get("net") or "GND"),
                "od_mil": float(raw_spec.get("od_mil", def_od)),
                "drill_mil": float(raw_spec.get("drill_mil", def_drill)),
                "side": sides,
            }
            if "offset_mil" in raw_spec and raw_spec["offset_mil"] is not None:
                entry["offset_mil"] = float(raw_spec["offset_mil"])
            if isinstance(at_val, (list, tuple)) and len(at_val) == 2:
                entry["pos_mil"] = [float(at_val[0]), float(at_val[1])]
            else:
                entry["at"] = at_val
            items.append(entry)
    elif isinstance(raw_spec, (list, tuple)):
        for it in raw_spec:
            if not isinstance(it, Mapping):
                raise ValueError(f"return_vias entry must be an object, got {it!r}")
            items.append(dict(it))
    else:
        raise ValueError(f"return_vias must be an object or list of objects, got {raw_spec!r}")

    vias_out: list[dict[str, Any]] = []
    seen: set[tuple[str, float, float]] = set()
    for idx_rv, it in enumerate(items):
        net = str(it.get("net") or "GND").strip()
        od = _pos_float(it.get("od_mil", def_od), f"return_vias[{idx_rv}].od_mil")
        drill = _pos_float(it.get("drill_mil", def_drill), f"return_vias[{idx_rv}].drill_mil")
        if drill >= od:
            raise ValueError(f"return_vias[{idx_rv}]: drill_mil ({drill}) must be < od_mil ({od})")

        if "pos_mil" in it and it["pos_mil"] is not None:
            px, py = _pt2(it["pos_mil"], f"return_vias[{idx_rv}].pos_mil")
            key = (net, px, py)
            if key not in seen:
                seen.add(key)
                vias_out.append({"net": net, "pos_mil": [px, py], "od_mil": round(od, 3), "drill_mil": round(drill, 3)})
            continue

        at = it.get("at", "start")
        if at == "start":
            anchor = cl_pts[0]
            tx, ty, _ = _unit_vec(cl_pts[0], cl_pts[1])
            nx, ny = -ty, tx
        elif at == "end":
            anchor = cl_pts[-1]
            tx, ty, _ = _unit_vec(cl_pts[-2], cl_pts[-1])
            nx, ny = -ty, tx
        elif isinstance(at, int) and 0 <= at < len(cl_pts):
            anchor = cl_pts[at]
            if 0 < at < len(cl_pts) - 1:
                t0x, t0y, _ = _unit_vec(cl_pts[at - 1], cl_pts[at])
                t1x, t1y, _ = _unit_vec(cl_pts[at], cl_pts[at + 1])
                n0x, n0y = -t0y, t0x
                n1x, n1y = -t1y, t1x
                denom = 1.0 + (n0x * n1x + n0y * n1y)
                if denom >= 0.25:
                    # Exact miter normal: guarantees perpendicular distance >= off to BOTH incoming and outgoing legs!
                    nx, ny = (n0x + n1x) / denom, (n0y + n1y) / denom
                else:
                    nx, ny = n1x, n1y
            elif at < len(cl_pts) - 1:
                tx, ty, _ = _unit_vec(cl_pts[at], cl_pts[at + 1])
                nx, ny = -ty, tx
            else:
                tx, ty, _ = _unit_vec(cl_pts[at - 1], cl_pts[at])
                nx, ny = -ty, tx
        else:
            raise ValueError(f"return_vias[{idx_rv}].at must be 'start', 'end', vertex index, or pos_mil; got {at!r}")

        min_safe_off = half_pitch + 0.5 * width_mil + 0.5 * od + 8.0
        if "offset_mil" in it and it["offset_mil"] is not None:
            off = _pos_float(it["offset_mil"], f"return_vias[{idx_rv}].offset_mil")
            if off < min_safe_off - 0.1:
                warnings.append(
                    f"return_vias[{idx_rv}] offset_mil={off:.1f} is tighter than safe P/N clearance "
                    f"({min_safe_off:.1f} mil); verify DRC."
                )
        else:
            off = round(min_safe_off + 4.0, 2)

        raw_side = it.get("side", it.get("sides", "both"))
        if isinstance(raw_side, str):
            s_norm = raw_side.strip().lower()
            side_signs = (1.0, -1.0) if s_norm == "both" else ((1.0,) if s_norm == "left" else (-1.0,))
        elif isinstance(raw_side, (list, tuple)):
            side_signs = tuple(1.0 if str(s).strip().lower() == "left" else -1.0 for s in raw_side)
        else:
            side_signs = (1.0, -1.0)

        for sgn in side_signs:
            vx = round(anchor[0] + sgn * off * nx, 3)
            vy = round(anchor[1] + sgn * off * ny, 3)
            key = (net, vx, vy)
            if key not in seen:
                seen.add(key)
                vias_out.append({"net": net, "pos_mil": [vx, vy], "od_mil": round(od, 3), "drill_mil": round(drill, 3)})
    return vias_out


def _point_to_pad_edge_dist(
    px: float,
    py: float,
    pad_x: float,
    pad_y: float,
    pad_w: float,
    pad_h: float,
    pad_shape: str = "RECT",
) -> float:
    """Exact edge distance from point `(px, py)` to a RECT, circular ELLIPSE, or OVAL pad."""
    shape = (pad_shape or "RECT").strip().upper()
    if shape == "ELLIPSE" and abs(pad_w - pad_h) <= 0.1:
        return max(0.0, math.hypot(px - pad_x, py - pad_y) - 0.5 * pad_w)
    if shape == "OVAL":
        if pad_w >= pad_h:
            r = 0.5 * pad_h
            half_seg = max(0.0, 0.5 * (pad_w - pad_h))
            return max(0.0, _seg_to_point_dist(pad_x - half_seg, pad_y, pad_x + half_seg, pad_y, px, py) - r)
        r = 0.5 * pad_w
        half_seg = max(0.0, 0.5 * (pad_h - pad_w))
        return max(0.0, _seg_to_point_dist(pad_x, pad_y - half_seg, pad_x, pad_y + half_seg, px, py) - r)
    return _point_to_rect_dist(
        px, py, pad_x - 0.5 * pad_w, pad_y - 0.5 * pad_h, pad_x + 0.5 * pad_w, pad_y + 0.5 * pad_h
    )


def _seg_to_pad_edge_dist(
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
    """Exact edge distance from line segment `(ax, ay)-(bx, by)` to a RECT, circular ELLIPSE, or OVAL pad."""
    shape = (pad_shape or "RECT").strip().upper()
    if shape == "ELLIPSE" and abs(pad_w - pad_h) <= 0.1:
        return _seg_to_point_dist(ax, ay, bx, by, pad_x, pad_y) - 0.5 * pad_w
    if shape == "OVAL":
        if pad_w >= pad_h:
            r = 0.5 * pad_h
            half_seg = max(0.0, 0.5 * (pad_w - pad_h))
            return _seg_seg_dist(ax, ay, bx, by, pad_x - half_seg, pad_y, pad_x + half_seg, pad_y) - r
        r = 0.5 * pad_w
        half_seg = max(0.0, 0.5 * (pad_h - pad_w))
        return _seg_seg_dist(ax, ay, bx, by, pad_x, pad_y - half_seg, pad_x, pad_y + half_seg) - r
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


def _check_geometry_collisions(
    pcb: ParsedPcb,
    tracks: Sequence[dict[str, Any]],
    vias: Sequence[dict[str, Any]],
    *,
    clearance_mil: float,
    ignore_nets: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Read-only collision check of generated `tracks` and `vias` against an existing `ParsedPcb`."""
    ign_u = {n.upper() for n in (ignore_nets or ())}
    collisions: list[dict[str, Any]] = []
    all_pads = [(des, p) for des, c in pcb.components.items() for p in c.pads]
    all_existing_vias = [*pcb.vias, *pcb.footprint_vias]

    # Check generated tracks
    for idx_t, tr in enumerate(tracks):
        net = str(tr["net"])
        net_u = net.upper()
        lid = int(tr["layer_id"])
        w = float(tr["width_mil"])
        hw = 0.5 * w
        pts = tr["points_mil"]
        for a, b in zip(pts, pts[1:], strict=False):
            ax, ay, bx, by = float(a[0]), float(a[1]), float(b[0]), float(b[1])
            tx1, ty1 = min(ax, bx) - hw - clearance_mil, min(ay, by) - hw - clearance_mil
            tx2, ty2 = max(ax, bx) + hw + clearance_mil, max(ay, by) + hw + clearance_mil

            for des, p in all_pads:
                pnet_u = (p.net or "").strip().upper()
                if pnet_u == net_u or pnet_u in ign_u:
                    continue
                if p.layer_id not in {lid, 12}:
                    continue
                rx1, ry1 = p.x - 0.5 * p.width, p.y - 0.5 * p.height
                rx2, ry2 = p.x + 0.5 * p.width, p.y + 0.5 * p.height
                if tx2 < rx1 or tx1 > rx2 or ty2 < ry1 or ty1 > ry2:
                    continue
                d_pad = _seg_to_pad_edge_dist(
                    ax, ay, bx, by, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")
                )
                gap = d_pad - hw
                if gap < clearance_mil - 0.05:
                    collisions.append(
                        {
                            "kind": "track_pad",
                            "track_index": idx_t,
                            "net": net,
                            "layer_id": lid,
                            "obstacle": f"{des}.{p.num}({p.net})",
                            "gap_mil": round(gap, 3),
                            "required_mil": round(clearance_mil, 3),
                            "at_mil": [round(p.x, 2), round(p.y, 2)],
                        }
                    )

            for ov in all_existing_vias:
                vnet_u = (ov.net or "").strip().upper()
                if vnet_u == net_u or vnet_u in ign_u:
                    continue
                vr = 0.5 * ov.via_d
                if tx2 < ov.x - vr or tx1 > ov.x + vr or ty2 < ov.y - vr or ty1 > ov.y + vr:
                    continue
                gap = _seg_to_point_dist(ax, ay, bx, by, ov.x, ov.y) - hw - vr
                if gap < clearance_mil - 0.05:
                    collisions.append(
                        {
                            "kind": "track_via",
                            "track_index": idx_t,
                            "net": net,
                            "layer_id": lid,
                            "obstacle": f"VIA({ov.net})@{ov.x:.1f},{ov.y:.1f}",
                            "gap_mil": round(gap, 3),
                            "required_mil": round(clearance_mil, 3),
                            "at_mil": [round(ov.x, 2), round(ov.y, 2)],
                        }
                    )

            for ot in pcb.tracks:
                if ot.layer_id != lid:
                    continue
                onet_u = (ot.net or "").strip().upper()
                if onet_u == net_u or onet_u in ign_u:
                    continue
                ohw = 0.5 * ot.width
                if (
                    tx2 < min(ot.x1, ot.x2) - ohw
                    or tx1 > max(ot.x1, ot.x2) + ohw
                    or ty2 < min(ot.y1, ot.y2) - ohw
                    or ty1 > max(ot.y1, ot.y2) + ohw
                ):
                    continue
                gap = _seg_seg_dist(ax, ay, bx, by, ot.x1, ot.y1, ot.x2, ot.y2) - hw - ohw
                if gap < clearance_mil - 0.05:
                    collisions.append(
                        {
                            "kind": "track_track",
                            "track_index": idx_t,
                            "net": net,
                            "layer_id": lid,
                            "obstacle": f"TRACK({ot.net},id={ot.track_id})",
                            "gap_mil": round(gap, 3),
                            "required_mil": round(clearance_mil, 3),
                            "at_mil": [round(0.5 * (ax + bx), 2), round(0.5 * (ay + by), 2)],
                        }
                    )

            for reg in pcb.regions:
                if reg.layer_id not in {lid, 12}:
                    continue
                if not ({pt.upper() for pt in reg.prohibit_types} & {"TRACK", "ALL"}):
                    continue
                rx1, ry1, rx2, ry2 = reg.bbox
                if tx2 < rx1 or tx1 > rx2 or ty2 < ry1 or ty1 > ry2:
                    continue
                d_r = min(
                    _seg_seg_dist(ax, ay, bx, by, rx1, ry1, rx2, ry1),
                    _seg_seg_dist(ax, ay, bx, by, rx2, ry1, rx2, ry2),
                    _seg_seg_dist(ax, ay, bx, by, rx2, ry2, rx1, ry2),
                    _seg_seg_dist(ax, ay, bx, by, rx1, ry2, rx1, ry1),
                )
                inside_r = (rx1 <= ax <= rx2 and ry1 <= ay <= ry2) or (rx1 <= bx <= rx2 and ry1 <= by <= ry2)
                if inside_r or d_r < hw:
                    collisions.append(
                        {
                            "kind": "track_keepout",
                            "track_index": idx_t,
                            "net": net,
                            "layer_id": lid,
                            "obstacle": f"REGION({reg.name or reg.region_id})",
                            "gap_mil": 0.0 if inside_r else round(d_r - hw, 3),
                            "required_mil": 0.0,
                            "at_mil": [round(0.5 * (ax + bx), 2), round(0.5 * (ay + by), 2)],
                        }
                    )

    # Check generated vias against board obstacles + against each other
    for idx_v, gv in enumerate(vias):
        vnet = str(gv["net"])
        vnet_u = vnet.upper()
        vx, vy = float(gv["pos_mil"][0]), float(gv["pos_mil"][1])
        vr = 0.5 * float(gv["od_mil"])
        hr = 0.5 * float(gv["drill_mil"])

        for des, p in all_pads:
            pnet_u = (p.net or "").strip().upper()
            if pnet_u == vnet_u or pnet_u in ign_u:
                continue
            gap = _point_to_pad_edge_dist(
                vx, vy, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")
            ) - vr
            if gap < clearance_mil - 0.05:
                collisions.append(
                    {
                        "kind": "via_pad",
                        "via_index": idx_v,
                        "net": vnet,
                        "obstacle": f"{des}.{p.num}({p.net})",
                        "gap_mil": round(gap, 3),
                        "required_mil": round(clearance_mil, 3),
                        "at_mil": [round(vx, 2), round(vy, 2)],
                    }
                )

        for ov in all_existing_vias:
            onet_u = (ov.net or "").strip().upper()
            if onet_u == vnet_u or onet_u in ign_u:
                continue
            gap = math.hypot(vx - ov.x, vy - ov.y) - vr - 0.5 * ov.via_d
            if gap < clearance_mil - 0.05:
                collisions.append(
                    {
                        "kind": "via_via",
                        "via_index": idx_v,
                        "net": vnet,
                        "obstacle": f"VIA({ov.net})@{ov.x:.1f},{ov.y:.1f}",
                        "gap_mil": round(gap, 3),
                        "required_mil": round(clearance_mil, 3),
                        "at_mil": [round(vx, 2), round(vy, 2)],
                    }
                )

        for ot in pcb.tracks:
            onet_u = (ot.net or "").strip().upper()
            if onet_u == vnet_u or onet_u in ign_u:
                continue
            gap = _seg_to_point_dist(ot.x1, ot.y1, ot.x2, ot.y2, vx, vy) - vr - 0.5 * ot.width
            if gap < clearance_mil - 0.05:
                collisions.append(
                    {
                        "kind": "via_track",
                        "via_index": idx_v,
                        "net": vnet,
                        "layer_id": ot.layer_id,
                        "obstacle": f"TRACK({ot.net},L{ot.layer_id})",
                        "gap_mil": round(gap, 3),
                        "required_mil": round(clearance_mil, 3),
                        "at_mil": [round(vx, 2), round(vy, 2)],
                    }
                )

        for reg in pcb.regions:
            if not ({pt.upper() for pt in reg.prohibit_types} & {"VIA", "ALL"}):
                continue
            rx1, ry1, rx2, ry2 = reg.bbox
            if (rx1 - vr) <= vx <= (rx2 + vr) and (ry1 - vr) <= vy <= (ry2 + vr):
                collisions.append(
                    {
                        "kind": "via_keepout",
                        "via_index": idx_v,
                        "net": vnet,
                        "obstacle": f"REGION({reg.name or reg.region_id})",
                        "gap_mil": 0.0,
                        "required_mil": 0.0,
                        "at_mil": [round(vx, 2), round(vy, 2)],
                    }
                )

        for cx1, cy1, cx2, cy2 in (*pcb.cutouts, *pcb.footprint_holes):
            gap_c = _point_to_rect_dist(vx, vy, cx1, cy1, cx2, cy2) - vr
            if gap_c < clearance_mil:
                collisions.append(
                    {
                        "kind": "via_cutout",
                        "via_index": idx_v,
                        "net": vnet,
                        "obstacle": f"CUTOUT({cx1:.0f},{cy1:.0f},{cx2:.0f},{cy2:.0f})",
                        "gap_mil": round(gap_c, 3),
                        "required_mil": round(clearance_mil, 3),
                        "at_mil": [round(vx, 2), round(vy, 2)],
                    }
                )

        # Pairwise collision: generated via vs generated tracks of a different net (e.g. GND return via vs P/N rail)
        for idx_t, gt in enumerate(tracks):
            tnet = str(gt["net"])
            if tnet.upper() == vnet_u:
                continue
            thw = 0.5 * float(gt["width_mil"])
            gpts = gt["points_mil"]
            for a, b in zip(gpts, gpts[1:], strict=False):
                gap_gt = _seg_to_point_dist(float(a[0]), float(a[1]), float(b[0]), float(b[1]), vx, vy) - vr - thw
                if gap_gt < clearance_mil - 0.05:
                    collisions.append(
                        {
                            "kind": "generated_via_track",
                            "via_index": idx_v,
                            "track_index": idx_t,
                            "net": vnet,
                            "layer_id": int(gt["layer_id"]),
                            "obstacle": f"GENERATED_TRACK({tnet},L{int(gt['layer_id'])})",
                            "gap_mil": round(gap_gt, 3),
                            "required_mil": round(clearance_mil, 3),
                            "at_mil": [round(vx, 2), round(vy, 2)],
                        }
                    )
                    break

        # Pairwise collision among generated vias themselves
        for jdx_v in range(idx_v + 1, len(vias)):
            gv2 = vias[jdx_v]
            vnet2_u = str(gv2["net"]).upper()
            v2x, v2y = float(gv2["pos_mil"][0]), float(gv2["pos_mil"][1])
            v2r = 0.5 * float(gv2["od_mil"])
            h2r = 0.5 * float(gv2["drill_mil"])
            dist_c = math.hypot(vx - v2x, vy - v2y)
            gap_cu = dist_c - vr - v2r
            gap_wall = dist_c - hr - h2r
            if vnet_u != vnet2_u and (gap_cu < clearance_mil - 0.05 or gap_wall < 8.0 - 0.05):
                collisions.append(
                    {
                        "kind": "generated_via_via",
                        "via_index": idx_v,
                        "other_via_index": jdx_v,
                        "nets": [vnet, str(gv2["net"])],
                        "gap_mil": round(gap_cu, 3),
                        "drill_wall_mil": round(gap_wall, 3),
                        "required_mil": round(clearance_mil, 3),
                        "at_mil": [round(0.5 * (vx + v2x), 2), round(0.5 * (vy + v2y), 2)],
                    }
                )

    return collisions


def compute_diff_pair(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Deterministically generate tightly coupled differential-pair tracks, 135° meanders & return vias."""
    if not isinstance(spec, Mapping):
        raise ValueError("diff_pair spec must be a JSON object")

    raw_cl = spec.get("centerline")
    if not isinstance(raw_cl, (list, tuple)) or len(raw_cl) < 2:
        raise ValueError("diff_pair requires 'centerline' with at least 2 [x, y] points")
    centerline = _dedup_polyline([_pt2(p, f"centerline[{i}]") for i, p in enumerate(raw_cl)])
    if len(centerline) < 2:
        raise ValueError("diff_pair centerline must contain at least 2 distinct points")

    layer_id = spec.get("layer_id")
    if isinstance(layer_id, bool) or not isinstance(layer_id, int) or not is_copper_layer_id(layer_id):
        raise ValueError(f"diff_pair requires valid copper layer_id (1, 2, or 15..46), got {layer_id!r}")

    width_mil = _pos_float(spec.get("width_mil"), "width_mil")
    gap_mil = _pos_float(spec.get("gap_mil"), "gap_mil")
    p_net = str(spec.get("p_net") or "").strip()
    n_net = str(spec.get("n_net") or "").strip()
    if not p_net or not n_net:
        raise ValueError("diff_pair requires non-empty 'p_net' and 'n_net'")
    if p_net == n_net:
        raise ValueError(f"diff_pair requires distinct p_net and n_net, both got {p_net!r}")

    max_skew_mil = _finite_float(spec.get("max_skew_mil", 5.0), "max_skew_mil")
    if max_skew_mil < 0.0:
        raise ValueError("max_skew_mil must be >= 0")

    target_length_mil = (
        _pos_float(spec["target_length_mil"], "target_length_mil")
        if spec.get("target_length_mil") is not None
        else None
    )
    pitch = width_mil + gap_mil
    half_pitch = 0.5 * pitch

    meander_amp = (
        _pos_float(spec["meander_amplitude_mil"], "meander_amplitude_mil")
        if spec.get("meander_amplitude_mil") is not None
        else round(max(20.0, 2.5 * pitch), 2)
    )
    meander_pitch = (
        _pos_float(spec["meander_pitch_mil"], "meander_pitch_mil")
        if spec.get("meander_pitch_mil") is not None
        else round(max(28.0, 3.5 * pitch), 2)
    )
    meander_seg_idx = spec.get("meander_segment_idx")
    if meander_seg_idx is not None:
        if isinstance(meander_seg_idx, bool) or not isinstance(meander_seg_idx, int):
            raise ValueError(f"meander_segment_idx must be an integer, got {meander_seg_idx!r}")
        if not (0 <= meander_seg_idx < len(centerline) - 1):
            raise ValueError(
                f"meander_segment_idx {meander_seg_idx} out of range 0..{len(centerline) - 2}"
            )

    loaded_pcb = _load_pcb_optional(project_path, pcb)

    def _resolve_endpoint(coord_key: str, pad_key: str) -> tuple[float, float] | None:
        has_c = spec.get(coord_key) is not None
        has_p = spec.get(pad_key) is not None
        if has_c and has_p:
            raise ValueError(f"Specify either {coord_key!r} or {pad_key!r}, not both")
        if has_c:
            return _pt2(spec[coord_key], coord_key)
        if has_p:
            if loaded_pcb is None:
                raise ValueError(f"{pad_key!r} requires --path / project_path to resolve pad coordinates")
            return _resolve_pad_xy(loaded_pcb, str(spec[pad_key]), pad_key)
        return None

    p_start = _resolve_endpoint("p_start", "p_start_pad")
    n_start = _resolve_endpoint("n_start", "n_start_pad")
    p_end = _resolve_endpoint("p_end", "p_end_pad")
    n_end = _resolve_endpoint("n_end", "n_end_pad")
    if (p_start is None) != (n_start is None):
        raise ValueError("Specify both p_start/p_start_pad and n_start/n_start_pad (or neither)")
    if (p_end is None) != (n_end is None):
        raise ValueError("Specify both p_end/p_end_pad and n_end/n_end_pad (or neither)")

    warnings: list[str] = []
    chamfer_90 = (
        _finite_float(spec["chamfer_90_mil"], "chamfer_90_mil")
        if spec.get("chamfer_90_mil") is not None
        else round(pitch * 1.25, 3)
    )
    cl_exp, seg_origins = _expand_90deg_chamfers(centerline, chamfer_90)

    # Determine polarity side (`p_sign = +1` -> P on left normal, `-1` -> P on right normal)
    t0x, t0y, _ = _unit_vec(cl_exp[0], cl_exp[1])
    n0x, n0y = -t0y, t0x
    tex, tey, _ = _unit_vec(cl_exp[-2], cl_exp[-1])
    nex, ney = -tey, tex

    pol_mode = str(spec.get("polarity_side") or "auto").strip().lower()
    if pol_mode == "left":
        p_sign = 1.0
    elif pol_mode == "right":
        p_sign = -1.0
    elif pol_mode == "auto":
        vote_start = 0.0
        vote_end = 0.0
        if p_start is not None and n_start is not None:
            vote_start = (p_start[0] - n_start[0]) * n0x + (p_start[1] - n_start[1]) * n0y
        if p_end is not None and n_end is not None:
            vote_end = (p_end[0] - n_end[0]) * nex + (p_end[1] - n_end[1]) * ney
        if vote_start * vote_end < -1.0:
            warnings.append(
                "Endpoint polarity swap detected between start and end pads relative to centerline; "
                "using start-pad side (verify pad orientation or add a swap via)."
            )
        if abs(vote_start) >= 0.1:
            p_sign = 1.0 if vote_start > 0.0 else -1.0
        elif abs(vote_end) >= 0.1:
            p_sign = 1.0 if vote_end > 0.0 else -1.0
        else:
            p_sign = 1.0
    else:
        raise ValueError(f"polarity_side must be 'auto', 'left', or 'right'; got {pol_mode!r}")

    def _assemble_rails(
        cl_cur: list[tuple[float, float]],
        origins_cur: list[int],
        local_warnings: list[str],
    ) -> tuple[list[tuple[float, float]], list[tuple[float, float]], list[int], list[int]]:
        p_trunk = _offset_polyline(cl_cur, p_sign * half_pitch, local_warnings)
        n_trunk = _offset_polyline(cl_cur, -p_sign * half_pitch, local_warnings)

        # Track segment origin index for every segment in p_trunk and n_trunk
        p_seg_orig = list(origins_cur)
        n_seg_orig = list(origins_cur)

        # Start fan-in
        st_tx, st_ty, _ = _unit_vec(cl_cur[0], cl_cur[1])
        st_nx, st_ny = -st_ty, st_tx
        p_lim0 = (p_trunk[1][0] - cl_cur[0][0]) * st_tx + (p_trunk[1][1] - cl_cur[0][1]) * st_ty
        n_lim0 = (n_trunk[1][0] - cl_cur[0][0]) * st_tx + (n_trunk[1][1] - cl_cur[0][1]) * st_ty

        p_prefix: list[tuple[float, float]] = []
        n_prefix: list[tuple[float, float]] = []
        if p_start is not None and n_start is not None:
            p_fan, n_fan, _, _ = _build_fan_connection(
                p_start,
                n_start,
                cl_cur[0],
                st_tx,
                st_ty,
                st_nx,
                st_ny,
                p_sign * half_pitch,
                -p_sign * half_pitch,
                p_lim0,
                n_lim0,
                pitch,
                local_warnings,
                "Start",
            )
            p_prefix = p_fan
            n_prefix = n_fan
            p_body = [p_fan[-1], *p_trunk[1:]]
            n_body = [n_fan[-1], *n_trunk[1:]]
        else:
            p_body = list(p_trunk)
            n_body = list(n_trunk)

        # End fan-out (build in reverse along -T_last from cl_cur[-1])
        en_tx, en_ty, _ = _unit_vec(cl_cur[-1], cl_cur[-2])
        en_nx, en_ny = -en_ty, en_tx
        # Note: reversing travel direction flips left/right normal! So P's signed v in reversed frame is -p_sign * half_pitch
        p_lim_e = (p_body[-2][0] - cl_cur[-1][0]) * en_tx + (p_body[-2][1] - cl_cur[-1][1]) * en_ty
        n_lim_e = (n_body[-2][0] - cl_cur[-1][0]) * en_tx + (n_body[-2][1] - cl_cur[-1][1]) * en_ty

        p_suffix: list[tuple[float, float]] = []
        n_suffix: list[tuple[float, float]] = []
        if p_end is not None and n_end is not None:
            p_efan, n_efan, _, _ = _build_fan_connection(
                p_end,
                n_end,
                cl_cur[-1],
                en_tx,
                en_ty,
                en_nx,
                en_ny,
                -p_sign * half_pitch,
                p_sign * half_pitch,
                p_lim_e,
                n_lim_e,
                pitch,
                local_warnings,
                "End",
            )
            p_body[-1] = p_efan[-1]
            n_body[-1] = n_efan[-1]
            p_suffix = list(reversed(p_efan[:-1]))
            n_suffix = list(reversed(n_efan[:-1]))

        p_full = _dedup_polyline([*(p_prefix[:-1] if p_prefix else []), *p_body, *p_suffix])
        n_full = _dedup_polyline([*(n_prefix[:-1] if n_prefix else []), *n_body, *n_suffix])

        # Build origin tag lists aligned with p_full / n_full segments
        n_pre_p = max(0, len(p_prefix) - 1)
        n_suf_p = len(p_suffix)
        p_tags = ([-2] * n_pre_p) + p_seg_orig + ([-3] * n_suf_p)
        n_pre_n = max(0, len(n_prefix) - 1)
        n_suf_n = len(n_suffix)
        n_tags = ([-2] * n_pre_n) + n_seg_orig + ([-3] * n_suf_n)
        return p_full, n_full, p_tags, n_tags

    p_pts, n_pts, p_tags, n_tags = _assemble_rails(cl_exp, seg_origins, warnings)

    meander_info: dict[str, Any] = {
        "coupled_target_tuning_mil": 0.0,
        "phase_compensation_rail": None,
        "phase_compensation_mil": 0.0,
    }

    # Step 1: Coupled target-length serpentine on centerline if `target_length_mil` is specified
    raw_len_p = _polyline_length(p_pts)
    raw_len_n = _polyline_length(n_pts)
    if target_length_mil is not None:
        max_raw = max(raw_len_p, raw_len_n)
        if target_length_mil > max_raw + 0.5:
            coupled_extra = target_length_mil - max_raw
            # Choose centerline segment for coupled serpentine
            cand_cl_idxs = [
                i for i, orig in enumerate(seg_origins)
                if orig >= 0 and (meander_seg_idx is None or orig == meander_seg_idx)
            ]
            if not cand_cl_idxs:
                cand_cl_idxs = list(range(len(cl_exp) - 1))
            best_cl_idx = max(cand_cl_idxs, key=lambda i: _dist(cl_exp[i], cl_exp[i + 1]))
            new_cl, added_cl, n_ins = _insert_coupled_centerline_serpentine(
                cl_exp,
                best_cl_idx,
                coupled_extra,
                width_mil,
                gap_mil,
                meander_amp,
                meander_pitch,
                warnings,
            )
            if added_cl > 0.1 and n_ins >= 2:
                orig_tag = seg_origins[best_cl_idx]
                cl_exp = new_cl
                # Keep untouched straight segments & flanking straight lead/tail tagged `orig_tag`,
                # while tagging interior serpentine legs `-1` so phase tuning never touches them!
                n_serp_segs = max(0, len(cl_exp) - 1 - (len(seg_origins) - 1) - 2)
                seg_origins = (
                    seg_origins[:best_cl_idx]
                    + [orig_tag]
                    + ([-1] * n_serp_segs)
                    + [orig_tag]
                    + seg_origins[best_cl_idx + 1 :]
                )
                if len(seg_origins) != len(cl_exp) - 1:
                    seg_origins = [0] * (len(cl_exp) - 1)
                p_pts, n_pts, p_tags, n_tags = _assemble_rails(cl_exp, seg_origins, warnings)
                meander_info["coupled_target_tuning_mil"] = round(added_cl, 3)
        elif target_length_mil < min(raw_len_p, raw_len_n) - max_skew_mil:
            warnings.append(
                f"target_length_mil={target_length_mil:.1f} is shorter than minimum natural path "
                f"({min(raw_len_p, raw_len_n):.1f} mil); cannot shorten centerline."
            )

    # Step 2: Intra-pair phase compensation (`skew_mil > max_skew_mil`)
    cur_len_p = _polyline_length(p_pts)
    cur_len_n = _polyline_length(n_pts)
    cur_skew = abs(cur_len_p - cur_len_n)
    phase_tol = min(max_skew_mil, 1.0) if target_length_mil is not None else max_skew_mil
    if cur_skew > phase_tol + 1e-3:
        short_is_p = cur_len_p < cur_len_n
        short_pts = p_pts if short_is_p else n_pts
        short_tags = p_tags if short_is_p else n_tags
        outward_sign = p_sign if short_is_p else -p_sign

        # Choose longest straight coupled trunk segment (preferring `meander_segment_idx` if it has room)
        n_segs = len(short_pts) - 1
        min_phase_seg_len = 2.0 * max(12.0, width_mil + gap_mil) + 20.0
        cand_segs: list[int] = []
        if meander_seg_idx is not None and len(short_tags) == n_segs:
            pref = [
                i
                for i in range(n_segs)
                if short_tags[i] == meander_seg_idx and _dist(short_pts[i], short_pts[i + 1]) >= min_phase_seg_len
            ]
            cand_segs = pref
        if not cand_segs and len(short_tags) == n_segs:
            cand_segs = [i for i in range(n_segs) if short_tags[i] >= 0]
        if not cand_segs:
            cand_segs = list(range(n_segs))
        best_seg = max(cand_segs, key=lambda i: _dist(short_pts[i], short_pts[i + 1]))

        new_short, added_phase = _insert_unilateral_phase_meander(
            short_pts,
            best_seg,
            cur_skew,
            outward_sign,
            width_mil,
            gap_mil,
            meander_amp,
            meander_pitch,
            warnings,
            max_skew_mil=max_skew_mil,
        )
        if short_is_p:
            p_pts = new_short
        else:
            n_pts = new_short
        meander_info["phase_compensation_rail"] = p_net if short_is_p else n_net
        meander_info["phase_compensation_mil"] = round(added_phase, 3)

    p_pts = _collapse_collinear(p_pts)
    n_pts = _collapse_collinear(n_pts)

    # Emit standard draw-pcb tracks & companion return vias
    tracks_out = [
        {
            "net": p_net,
            "layer_id": layer_id,
            "width_mil": round(width_mil, 3),
            "points_mil": [[p[0], p[1]] for p in p_pts],
        },
        {
            "net": n_net,
            "layer_id": layer_id,
            "width_mil": round(width_mil, 3),
            "points_mil": [[p[0], p[1]] for p in n_pts],
        },
    ]
    vias_out = _build_return_vias(spec.get("return_vias"), centerline, width_mil, gap_mil, loaded_pcb, warnings)

    # Quantitative metrics
    p_len = round(_polyline_length(p_pts), 3)
    n_len = round(_polyline_length(n_pts), 3)
    skew = round(abs(p_len - n_len), 3)
    min_pn_gap = _polylines_min_edge_gap(p_pts, n_pts, width_mil)
    if min_pn_gap < gap_mil - 1.0:
        warnings.append(
            f"Minimum P/N copper edge gap is {min_pn_gap:.2f} mil (< target gap_mil={gap_mil:.2f} mil); "
            "check tight pad pitch or centerline bend."
        )

    p_tr_objs = [
        PcbTrack(f"dp_p_{i}", p_net, layer_id, a[0], a[1], b[0], b[1], width_mil)
        for i, (a, b) in enumerate(zip(p_pts, p_pts[1:], strict=False))
    ]
    n_tr_objs = [
        PcbTrack(f"dp_n_{i}", n_net, layer_id, a[0], a[1], b[0], b[1], width_mil)
        for i, (a, b) in enumerate(zip(n_pts, n_pts[1:], strict=False))
    ]
    p_pad_anchors = [
        PcbPad(
            num=f"P{i}",
            elem_id=f"anchor_p_{i}",
            net=p_net,
            layer_id=layer_id,
            x=pt[0],
            y=pt[1],
            width=width_mil,
            height=width_mil,
        )
        for i, pt in enumerate(x for x in (p_start, p_end) if x is not None)
    ]
    n_pad_anchors = [
        PcbPad(
            num=f"N{i}",
            elem_id=f"anchor_n_{i}",
            net=n_net,
            layer_id=layer_id,
            x=pt[0],
            y=pt[1],
            width=width_mil,
            height=width_mil,
        )
        for i, pt in enumerate(x for x in (n_start, n_end) if x is not None)
    ]
    coupling_m = compute_diff_pair_coupling_metrics(
        p_tr_objs,
        n_tr_objs,
        [],
        [],
        p_pad_anchors,
        n_pad_anchors,
        width_mil=width_mil,
        gap_mil=gap_mil,
        max_skew_mil=max_skew_mil,
    )

    collisions: list[dict[str, Any]] = []
    clr_chk = _finite_float(
        spec.get(
            "clearance_mil",
            4.0 if (loaded_pcb is not None and len(active_copper_layers(loaded_pcb)) >= 6) else 5.5,
        ),
        "clearance_mil",
    )
    if loaded_pcb is not None:
        collisions = _check_geometry_collisions(
            loaded_pcb,
            tracks_out,
            vias_out,
            clearance_mil=clr_chk,
            ignore_nets={p_net, n_net},
        )
    else:
        # Standalone self-check: generated return vias vs generated diff-pair tracks & pairwise return vias
        for idx_v, gv in enumerate(vias_out):
            vnet = str(gv["net"])
            vnet_u = vnet.upper()
            vx, vy = float(gv["pos_mil"][0]), float(gv["pos_mil"][1])
            vr = 0.5 * float(gv["od_mil"])
            for idx_t, gt in enumerate(tracks_out):
                tnet = str(gt["net"])
                if tnet.upper() == vnet_u:
                    continue
                thw = 0.5 * float(gt["width_mil"])
                gpts = gt["points_mil"]
                for a, b in zip(gpts, gpts[1:], strict=False):
                    gap_gt = _seg_to_point_dist(float(a[0]), float(a[1]), float(b[0]), float(b[1]), vx, vy) - vr - thw
                    if gap_gt < clr_chk - 0.05:
                        collisions.append(
                            {
                                "kind": "generated_via_track",
                                "via_index": idx_v,
                                "track_index": idx_t,
                                "net": vnet,
                                "layer_id": int(gt["layer_id"]),
                                "obstacle": f"GENERATED_TRACK({tnet},L{int(gt['layer_id'])})",
                                "gap_mil": round(gap_gt, 3),
                                "required_mil": round(clr_chk, 3),
                                "at_mil": [round(vx, 2), round(vy, 2)],
                            }
                        )
                        break

    return {
        "mode": "diff_pair",
        "p_net": p_net,
        "n_net": n_net,
        "layer_id": layer_id,
        "width_mil": round(width_mil, 3),
        "gap_mil": round(gap_mil, 3),
        "pitch_mil": round(pitch, 3),
        "tracks": tracks_out,
        "vias": vias_out,
        "p_len_mil": p_len,
        "n_len_mil": n_len,
        "skew_mil": skew,
        "coupled_ratio_pct": float(coupling_m["coupling_pct"]),
        "min_pn_gap_mil": min_pn_gap,
        "sawtooth_micro_segs": int(coupling_m["sawtooth_micro_segs"]),
        "meander": meander_info,
        "collisions": collisions,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Ruler 2: Deterministic BGA Dogbone / VIPPO Fanout Ruler
# ---------------------------------------------------------------------------


def _estimate_median_pitch(pads: Sequence[tuple[float, float]]) -> float:
    dists: list[float] = []
    for i, a in enumerate(pads):
        best = math.inf
        for j, b in enumerate(pads):
            if i == j:
                continue
            d = _dist(a, b)
            if d > 2.0 and d < best:
                best = d
        if math.isfinite(best):
            dists.append(best)
    if not dists:
        return 0.0
    dists.sort()
    m = len(dists) // 2
    return dists[m] if len(dists) % 2 == 1 else 0.5 * (dists[m - 1] + dists[m])


def _estimate_axis_pitches(pads: Sequence[tuple[float, float]], fallback: float) -> tuple[float, float]:
    """Estimate distinct X-axis and Y-axis ball grid pitches for square & rectangular BGAs (e.g. LPDDR5 0.80×0.50 mm)."""
    x_steps: list[float] = []
    y_steps: list[float] = []
    for i, (ax, ay) in enumerate(pads):
        bx_best = math.inf
        by_best = math.inf
        for j, (bx, by) in enumerate(pads):
            if i == j:
                continue
            dx = abs(bx - ax)
            dy = abs(by - ay)
            if dy <= 1.0 and dx > 2.0 and dx < bx_best:
                bx_best = dx
            if dx <= 1.0 and dy > 2.0 and dy < by_best:
                by_best = dy
        if math.isfinite(bx_best):
            x_steps.append(bx_best)
        if math.isfinite(by_best):
            y_steps.append(by_best)

    def _med(vals: list[float], fb: float) -> float:
        if not vals:
            return fb
        vals.sort()
        m = len(vals) // 2
        return vals[m] if len(vals) % 2 == 1 else 0.5 * (vals[m - 1] + vals[m])

    px = _med(x_steps, fallback)
    py = _med(y_steps, fallback)
    return (px, py)


def compute_bga_fanout(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Deterministically generate BGA dogbone (or VIPPO) fanout tracks, vias, escape points & collision pre-check."""
    if not isinstance(spec, Mapping):
        raise ValueError("bga_fanout spec must be a JSON object")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    ref = str(spec.get("ref") or "").strip()
    raw_pads = spec.get("pads")

    pad_entries: list[dict[str, Any]] = []
    comp_layer = 1
    if raw_pads is not None:
        if not isinstance(raw_pads, (list, tuple)) or not raw_pads:
            raise ValueError("bga_fanout 'pads' must be a non-empty list")
        for i, item in enumerate(raw_pads):
            if not isinstance(item, Mapping):
                raise ValueError(f"pads[{i}] must be an object")
            px = _finite_float(item.get("x_mil", item.get("x")), f"pads[{i}].x_mil")
            py = _finite_float(item.get("y_mil", item.get("y")), f"pads[{i}].y_mil")
            pad_entries.append(
                {
                    "num": str(item.get("num", i + 1)),
                    "net": str(item.get("net") or "").strip(),
                    "x": round(px, 3),
                    "y": round(py, 3),
                    "w": float(item.get("width_mil", item.get("width", 12.0))),
                    "h": float(item.get("height_mil", item.get("height", 12.0))),
                    "layer_id": int(item.get("layer_id", 1)),
                    "shape": str(item.get("pad_shape", item.get("shape", "RECT"))).upper(),
                }
            )
        comp_layer = pad_entries[0]["layer_id"]
    else:
        if not ref:
            raise ValueError("bga_fanout requires either 'ref' (with --path) or explicit 'pads' list")
        if loaded_pcb is None:
            raise ValueError("bga_fanout with 'ref' requires --path / project_path")
        comp = loaded_pcb.components.get(ref)
        if comp is None:
            raise ValueError(f"bga_fanout: unknown component {ref!r} in PCB")
        comp_layer = int(comp.layer_id)
        for p in comp.pads:
            if p.hole_d > 0.1:
                continue
            pad_entries.append(
                {
                    "num": str(p.num),
                    "net": str(p.net or "").strip(),
                    "x": round(float(p.x), 3),
                    "y": round(float(p.y), 3),
                    "w": float(p.width),
                    "h": float(p.height),
                    "layer_id": int(p.layer_id),
                    "shape": str(getattr(p, "pad_shape", "RECT")).upper(),
                }
            )
        if not pad_entries:
            raise ValueError(f"bga_fanout: component {ref!r} has no SMD pads")

    layer_id = int(spec.get("layer_id", comp_layer))
    if layer_id not in (1, 2):
        raise ValueError(f"bga_fanout layer_id must be 1 or 2, got {layer_id!r}")

    is_6plus = loaded_pcb is None or len(active_copper_layers(loaded_pcb)) >= 6
    via_od = _pos_float(spec.get("via_od_mil", 14.0 if is_6plus else 24.2), "via_od_mil")
    via_drill = _pos_float(spec.get("via_drill_mil", 8.0 if is_6plus else 12.1), "via_drill_mil")
    if via_drill >= via_od:
        raise ValueError(f"via_drill_mil ({via_drill}) must be < via_od_mil ({via_od})")
    dogbone_w = _pos_float(spec.get("dogbone_width_mil", 4.0 if is_6plus else 6.0), "dogbone_width_mil")
    clearance_mil = _finite_float(spec.get("clearance_mil", 3.5 if is_6plus else 5.5), "clearance_mil")

    qmode = str(spec.get("quadrant_mode") or "4quad").strip().lower()
    if qmode not in {"4quad", "quadrant", "explicit", "vippo"}:
        raise ValueError(f"quadrant_mode must be '4quad', 'explicit', or 'vippo'; got {qmode!r}")
    if qmode == "quadrant":
        qmode = "4quad"

    explicit_angle = (
        _finite_float(spec["angle_deg"], "angle_deg") % 360.0
        if spec.get("angle_deg") is not None
        else None
    )
    if qmode == "explicit" and explicit_angle is None:
        raise ValueError("quadrant_mode='explicit' requires 'angle_deg'")
    if explicit_angle is not None and spec.get("quadrant_mode") is None:
        qmode = "explicit"

    xs = [p["x"] for p in pad_entries]
    ys = [p["y"] for p in pad_entries]
    cx = 0.5 * (min(xs) + max(xs))
    cy = 0.5 * (min(ys) + max(ys))
    pitch_mil = _estimate_median_pitch([(p["x"], p["y"]) for p in pad_entries])
    if pitch_mil <= 1e-3:
        pitch_mil = 31.5  # fallback 0.8 mm if single-pad call
    pitch_x_mil, pitch_y_mil = _estimate_axis_pitches([(p["x"], p["y"]) for p in pad_entries], pitch_mil)

    raw_offset = spec.get("offset_mil")
    explicit_offset = _finite_float(raw_offset, "offset_mil") if raw_offset is not None else None
    if explicit_offset is not None and explicit_offset < 0.0:
        raise ValueError("offset_mil must be >= 0")

    skip_nets = {str(n).strip().upper() for n in (spec.get("skip_nets") or ())}
    only_nets_raw = spec.get("only_nets")
    only_nets = {str(n).strip().upper() for n in only_nets_raw} if only_nets_raw is not None else None
    include_nc = bool(spec.get("include_nc", False))
    skip_outer_ring = bool(spec.get("skip_outer_ring", False))

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    outer_tol = pitch_mil * 0.35

    tracks_out: list[dict[str, Any]] = []
    vias_out: list[dict[str, Any]] = []
    escape_points: list[dict[str, Any]] = []
    skipped_count = 0

    for pe in pad_entries:
        net = pe["net"]
        net_u = net.upper()
        if (not include_nc and _NC_RE.match(net)) or net_u in skip_nets:
            skipped_count += 1
            continue
        if only_nets is not None and net_u not in only_nets:
            skipped_count += 1
            continue
        if skip_outer_ring and (
            abs(pe["x"] - min_x) <= outer_tol
            or abs(pe["x"] - max_x) <= outer_tol
            or abs(pe["y"] - min_y) <= outer_tol
            or abs(pe["y"] - max_y) <= outer_tol
        ):
            skipped_count += 1
            continue

        px, py = pe["x"], pe["y"]
        q_ns = "N" if py >= cy else "S"
        q_ew = "E" if px >= cx else "W"
        quadrant = f"{q_ns}{q_ew}"

        if qmode == "vippo":
            ang = 0.0
            vx, vy = px, py
        else:
            if qmode == "4quad":
                sx = 1.0 if q_ew == "E" else -1.0
                sy = 1.0 if q_ns == "N" else -1.0
                if explicit_offset is not None:
                    ang = {"NE": 45.0, "NW": 135.0, "SW": 225.0, "SE": 315.0}[quadrant]
                    rad = math.radians(ang)
                    vx = round(px + explicit_offset * math.cos(rad), 3)
                    vy = round(py + explicit_offset * math.sin(rad), 3)
                else:
                    # Exact 4-ball cell centroid (supports both square 0.65×0.65mm & rectangular LPDDR5 0.80×0.50mm BGAs!)
                    dx_off = 0.5 * pitch_x_mil * sx
                    dy_off = 0.5 * pitch_y_mil * sy
                    ang = math.degrees(math.atan2(dy_off, dx_off)) % 360.0
                    vx = round(px + dx_off, 3)
                    vy = round(py + dy_off, 3)
            else:
                assert explicit_angle is not None
                ang = explicit_angle
                rad = math.radians(ang)
                if explicit_offset is not None:
                    dist_r = explicit_offset
                elif round(ang) % 90 == 45:
                    dist_r = pitch_mil / _SQRT2
                else:
                    dist_r = 0.5 * pitch_mil
                vx = round(px + dist_r * math.cos(rad), 3)
                vy = round(py + dist_r * math.sin(rad), 3)

        vias_out.append(
            {
                "net": net,
                "pos_mil": [vx, vy],
                "od_mil": round(via_od, 3),
                "drill_mil": round(via_drill, 3),
            }
        )
        if _dist((px, py), (vx, vy)) > 0.1:
            tracks_out.append(
                {
                    "net": net,
                    "layer_id": layer_id,
                    "width_mil": round(dogbone_w, 3),
                    "points_mil": [[px, py], [vx, vy]],
                }
            )
        escape_points.append(
            {
                "pad": pe["num"],
                "net": net,
                "quadrant": quadrant,
                "angle_deg": round(ang, 2),
                "pad_mil": [px, py],
                "via_mil": [vx, vy],
            }
        )

    # Immediate collision pre-check (never silently moves anything!)
    collisions: list[dict[str, Any]] = []
    if loaded_pcb is not None:
        collisions = _check_geometry_collisions(
            loaded_pcb,
            tracks_out,
            vias_out,
            clearance_mil=clearance_mil,
        )
    else:
        # Standalone pads-list collision check (generated vias vs foreign pads & generated vias vs each other)
        vr = 0.5 * via_od
        for idx_v, gv in enumerate(vias_out):
            vnet = gv["net"]
            vnet_u = vnet.upper()
            vx, vy = float(gv["pos_mil"][0]), float(gv["pos_mil"][1])
            for pe in pad_entries:
                if pe["net"].upper() == vnet_u:
                    continue
                gap = _point_to_pad_edge_dist(
                    vx, vy, pe["x"], pe["y"], pe["w"], pe["h"], pe.get("shape", "RECT")
                ) - vr
                if gap < clearance_mil - 0.05:
                    collisions.append(
                        {
                            "kind": "via_pad",
                            "via_index": idx_v,
                            "net": vnet,
                            "obstacle": f"{ref or 'BGA'}.{pe['num']}({pe['net']})",
                            "gap_mil": round(gap, 3),
                            "required_mil": round(clearance_mil, 3),
                            "at_mil": [round(vx, 2), round(vy, 2)],
                        }
                    )
            for jdx_v in range(idx_v + 1, len(vias_out)):
                gv2 = vias_out[jdx_v]
                if gv2["net"].upper() == vnet_u:
                    continue
                v2x, v2y = float(gv2["pos_mil"][0]), float(gv2["pos_mil"][1])
                dc = math.hypot(vx - v2x, vy - v2y)
                gap_cu = dc - via_od
                gap_wall = dc - via_drill
                if gap_cu < clearance_mil - 0.05 or gap_wall < 8.0 - 0.05:
                    collisions.append(
                        {
                            "kind": "generated_via_via",
                            "via_index": idx_v,
                            "other_via_index": jdx_v,
                            "nets": [vnet, gv2["net"]],
                            "gap_mil": round(gap_cu, 3),
                            "drill_wall_mil": round(gap_wall, 3),
                            "required_mil": round(clearance_mil, 3),
                            "at_mil": [round(0.5 * (vx + v2x), 2), round(0.5 * (vy + v2y), 2)],
                        }
                    )

    return {
        "mode": "bga_fanout",
        "ref": ref or None,
        "quadrant_mode": qmode,
        "layer_id": layer_id,
        "tracks": tracks_out,
        "vias": vias_out,
        "escape_points": escape_points,
        "collisions": collisions,
        "summary": {
            "ref": ref or None,
            "pitch_mil": round(pitch_mil, 3),
            "pitch_mm": round(pitch_mil * 0.0254, 3),
            "pitch_x_mil": round(pitch_x_mil, 3),
            "pitch_y_mil": round(pitch_y_mil, 3),
            "axis_offset_mil": round(0.5 * pitch_mil, 3),
            "center_mil": [round(cx, 3), round(cy, 3)],
            "total_pads": len(pad_entries),
            "fanned_out_count": len(vias_out),
            "skipped_count": skipped_count,
            "collision_count": len(collisions),
            "via_od_mil": round(via_od, 3),
            "via_drill_mil": round(via_drill, 3),
            "dogbone_width_mil": round(dogbone_w, 3),
            "clearance_mil": round(clearance_mil, 3),
        },
    }


# ---------------------------------------------------------------------------
# Ruler 3: Read-Only Local Routing Corridor Clearance & Channel Capacity Query
# ---------------------------------------------------------------------------


def _clip_segment_to_box(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> tuple[float, float, float, float] | None:
    """Liang-Barsky exact line segment clipping against axis-aligned box `[bx1, by1, bx2, by2]`."""
    dx = x2 - x1
    dy = y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x1 - bx1),
        (dx, bx2 - x1),
        (-dy, y1 - by1),
        (dy, by2 - y1),
    ):
        if abs(p) <= 1e-12:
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
    return (x1 + t0 * dx, y1 + t0 * dy, x1 + t1 * dx, y1 + t1 * dy)


def query_corridor(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Read-only corridor obstacle projection & exact routing channel capacity query."""
    if not isinstance(spec, Mapping):
        raise ValueError("corridor spec must be a JSON object")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    if loaded_pcb is None:
        raise ValueError("corridor requires --path / project_path (or ParsedPcb)")

    layer_id = spec.get("layer_id")
    if isinstance(layer_id, bool) or not isinstance(layer_id, int) or not is_copper_layer_id(layer_id):
        raise ValueError(f"corridor requires valid copper layer_id (1, 2, or 15..46), got {layer_id!r}")

    raw_bbox = spec.get("bbox_mil")
    if not isinstance(raw_bbox, (list, tuple)) or len(raw_bbox) != 4:
        raise ValueError("corridor requires bbox_mil: [x1, y1, x2, y2]")
    x1, y1, x2, y2 = (_finite_float(raw_bbox[i], f"bbox_mil[{i}]") for i in range(4))
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"corridor bbox_mil must have x2 > x1 and y2 > y1, got {raw_bbox!r}")

    axis = str(spec.get("axis") or "").strip().lower()
    if axis not in {"x", "y"}:
        raise ValueError(f"corridor axis must be 'x' (horizontal) or 'y' (vertical), got {axis!r}")

    track_w = _pos_float(spec.get("track_width_mil"), "track_width_mil")
    clearance = _pos_float(spec.get("clearance_mil"), "clearance_mil")
    ignore_nets = {str(n).strip().upper() for n in (spec.get("ignore_nets") or ())}
    half_w = 0.5 * track_w
    keep_pad = half_w + clearance
    channel_pitch = track_w + clearance

    # Transverse axis bounds (Y for horizontal 'x' corridor, X for vertical 'y' corridor)
    dom_lo, dom_hi = (y1 + half_w, y2 - half_w) if axis == "x" else (x1 + half_w, x2 - half_w)

    obstacles: list[dict[str, Any]] = []
    blocked: list[tuple[float, float]] = []

    def _record_obstacle(kind: str, oid: str, net: str, ob_box: tuple[float, float, float, float]) -> None:
        ox1, oy1, ox2, oy2 = ob_box
        # Check intersection with corridor expanded by clearance in the transverse direction (and longitudinal clearance)
        if ox2 < x1 - clearance or ox1 > x2 + clearance or oy2 < y1 - clearance or oy1 > y2 + clearance:
            return
        t_lo, t_hi = (oy1, oy2) if axis == "x" else (ox1, ox2)
        obstacles.append(
            {
                "kind": kind,
                "id": oid,
                "net": net,
                "bbox_mil": [round(ox1, 2), round(oy1, 2), round(ox2, 2), round(oy2, 2)],
                "transverse_span_mil": [round(t_lo, 2), round(t_hi, 2)],
            }
        )
        blocked.append((t_lo - keep_pad, t_hi + keep_pad))

    # 1. Pads on this layer (or multi-layer THT layer 12)
    for des, comp in loaded_pcb.components.items():
        for p in comp.pads:
            if p.layer_id not in {layer_id, 12}:
                continue
            pnet = (p.net or "").strip()
            if pnet.upper() in ignore_nets:
                continue
            _record_obstacle(
                "pad",
                f"{des}.{p.num}",
                pnet,
                (p.x - 0.5 * p.width, p.y - 0.5 * p.height, p.x + 0.5 * p.width, p.y + 0.5 * p.height),
            )

    # 2. Through vias (board + footprint vias) pierce all copper layers
    for v in (*loaded_pcb.vias, *loaded_pcb.footprint_vias):
        vnet = (v.net or "").strip()
        if vnet.upper() in ignore_nets:
            continue
        vr = 0.5 * v.via_d
        _record_obstacle("via", v.via_id or f"via@{v.x:.1f},{v.y:.1f}", vnet, (v.x - vr, v.y - vr, v.x + vr, v.y + vr))

    # 3. Tracks on this layer (clipped precisely to corridor bbox)
    for tr in loaded_pcb.tracks:
        if tr.layer_id != layer_id:
            continue
        tnet = (tr.net or "").strip()
        if tnet.upper() in ignore_nets:
            continue
        thw = 0.5 * tr.width
        clipped = _clip_segment_to_box(
            tr.x1,
            tr.y1,
            tr.x2,
            tr.y2,
            x1 - thw - clearance,
            y1 - thw - clearance,
            x2 + thw + clearance,
            y2 + thw + clearance,
        )
        if clipped is None:
            continue
        cx1, cy1, cx2, cy2 = clipped
        _record_obstacle(
            "track",
            tr.track_id,
            tnet,
            (min(cx1, cx2) - thw, min(cy1, cy2) - thw, max(cx1, cx2) + thw, max(cy1, cy2) + thw),
        )

    # 4. Keepout regions prohibiting TRACK/ALL on this layer or multi-layer (12)
    for reg in loaded_pcb.regions:
        if reg.layer_id not in {layer_id, 12}:
            continue
        if not ({pt.upper() for pt in reg.prohibit_types} & {"TRACK", "ALL"}):
            continue
        _record_obstacle("region", reg.name or reg.region_id, "", reg.bbox)

    # 5. Cutouts & footprint holes
    for idx_c, cbox in enumerate((*loaded_pcb.cutouts, *loaded_pcb.footprint_holes)):
        _record_obstacle("cutout", f"cutout_{idx_c}", "", cbox)

    # Merge blocked intervals
    blocked.sort()
    merged: list[tuple[float, float]] = []
    for blo, bhi in blocked:
        if not merged or blo > merged[-1][1]:
            merged.append((blo, bhi))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], bhi))

    # Compute complement free intervals within [dom_lo, dom_hi]
    free_intervals: list[tuple[float, float]] = []
    if dom_hi >= dom_lo:
        cursor = dom_lo
        for blo, bhi in merged:
            if bhi <= dom_lo:
                continue
            if blo >= dom_hi:
                break
            if blo > cursor:
                free_intervals.append((cursor, min(blo, dom_hi)))
            cursor = max(cursor, bhi)
        if cursor <= dom_hi:
            free_intervals.append((cursor, dom_hi))

    # Pack exact centered channels into each free interval
    free_channels: list[float] = []
    margins: list[float] = []
    for fa, fb in free_intervals:
        span = fb - fa
        if span < -1e-6:
            continue
        k = int(math.floor((span + 1e-6) / channel_pitch)) + 1
        packed_span = (k - 1) * channel_pitch
        slack = 0.5 * max(0.0, span - packed_span)
        for j in range(k):
            free_channels.append(round(fa + slack + j * channel_pitch, 3))
        margins.append(clearance + slack)

    min_margin = round(min(margins), 3) if margins else 0.0
    return {
        "mode": "corridor",
        "layer_id": layer_id,
        "axis": axis,
        "bbox_mil": [round(x1, 3), round(y1, 3), round(x2, 3), round(y2, 3)],
        "track_width_mil": round(track_w, 3),
        "clearance_mil": round(clearance, 3),
        "channel_pitch_mil": round(channel_pitch, 3),
        "obstacles": obstacles,
        "free_intervals_mil": [[round(a, 3), round(b, 3)] for a, b in free_intervals],
        "free_channels_mil": free_channels,
        "capacity_tracks": len(free_channels),
        "min_margin_mil": min_margin,
    }


# ---------------------------------------------------------------------------
# Unified Dispatcher (CLI + MCP)
# ---------------------------------------------------------------------------


def run_pcb_ruler(
    mode: str,
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Dispatch `diff_pair`, `bga_fanout`, or `corridor` deterministic PCB geometry ruler."""
    m = str(mode or spec.get("mode") or "").strip().lower().replace("-", "_")
    if m == "diff_pair":
        return compute_diff_pair(spec, project_path=project_path, pcb=pcb)
    if m == "bga_fanout":
        return compute_bga_fanout(spec, project_path=project_path, pcb=pcb)
    if m == "corridor":
        return query_corridor(spec, project_path=project_path, pcb=pcb)
    raise ValueError(f"Unknown pcb_ruler mode {mode!r}; expected 'diff_pair', 'bga_fanout', or 'corridor'")
