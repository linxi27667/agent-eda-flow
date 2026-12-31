"""Pure Deterministic Mathematical PCB Drafting Rulers (Zero Black-Box Solvers).

Charter compliance (`docs/PLUGIN_AND_BASE_CHARTER.md` Iron Rule 1):
  - NO auto-placement, NO auto-routing, NO heapq / A* / maze pathfinder, NO hidden geometry moves.
  - The AI Agent makes 100% of architectural & routing decisions (topology, layer, backbone
    waypoints, net order, widths/gaps, match bays, pin compass directions, fence paths).
  - These rulers perform exact analytical 45°/135° CAD geometry expansion + exact real-board
    obstacle collision verification (round CIRCLE/ELLIPSE pads, vias, same-layer tracks, keepout
    regions, native 11.8 mil Slot Regions / footprint_holes / cutouts, rounded board outline)
    and emit `draw-pcb`-ready JSON fragments plus exact quantitative reports.

Supported deterministic modes:
  1. `diff_pair`      — Single tightly coupled differential pair + 135° phase/length meanders + return vias.
  2. `bga_fanout`     — Deterministic BGA dogbone / VIPPO fanout + immediate collision pre-check.
  3. `corridor`       — Read-only local routing corridor obstacle projection & channel capacity.
  4. `bus_river`      — Multi-line parallel 45° bus ribbon with symmetric fan-in/out & private-channel 135° match bay.
  5. `diff_bundle`    — Multi-pair tightly coupled differential highway (2-12+ pairs) with 3W isolation & return vias.
  6. `power_fanout`   — Deterministic short compass fanout for decoupling / power / GND pads (zero maze search).
  7. `via_fence`      — Coplanar / along-trace / perimeter shielding ground via fence.
  8. `gloss`          — Pure geometric 45° smoothing & sub-10mil staircase cleanup (zero rerouting).
  9. `bundle_inspect` — Read-only multi-net bus planning eye + natural non-crossing order + 200-mil grid HD PNG.
 10. `place_array`    — Explicit IPC-7351 component array & zero-collision silkscreen ruler + real-board/M3 keepout checks.
"""

from __future__ import annotations

import collections
import math
import re
import time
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
    point_in_polygon,
)
from .pcb_metrics import (
    DEFAULT_MOUNTING_HOLE_KEEPOUT_MIL,
    NATIVE_SLOT_CLEARANCE_MIL,
    MountingHoleGeom,
    SlotHoleGeom,
    _is_octilinear_seg,
    _seg_seg_dist,
    _seg_to_point_dist,
    collect_pcb_slot_holes,
    component_pad_bbox,
    compute_diff_pair_coupling_metrics,
    detect_pcb_mounting_holes,
    discover_crystal_clusters,
    estimate_silk_text_bbox,
    is_exempt_structural_component,
    point_to_hole_edge_dist,
    point_to_pad_edge_dist,
    seg_to_hole_edge_dist,
    seg_to_pad_edge_dist,
)

SCHEMA = "agent-eda-flow/pcb-ruler/v1"
_NC_RE = re.compile(r"^(?:|NC|N/C|DNC\d*|NO_CONNECT)$", re.IGNORECASE)
_TWO_PIN_PASSIVE_REF_RE = re.compile(r"^(?:R|C|LED|D)\d+$", re.IGNORECASE)
_GND_NET_P4_RE = re.compile(
    r"^(?:GND|AGND|PGND|DGND|VSS|VSSA|AVSS|DVSS|GND(?:I\d*|[_-]?ISO\w*)?|ISO\w*[_-]?GND)$",
    re.IGNORECASE,
)
_POWER_OR_GND_NET_RE = re.compile(
    r"^(?:GND\w*|AGND\w*|PGND\w*|DGND\w*|VSS\w*|VCC\w*|VDD\w*|VBUS\w*|VSYS\w*|VBAT\w*|VIN\w*|VOUT\w*|AVDD\w*|DVDD\w*|PVDD\w*|IOVDD\w*|\+?3V3\w*|\+?5V0?\w*|\+?1V8\w*|\+?1V2\w*|\+?1V05\w*|\+?2V8\w*|\+?12V\w*|\+?24V\w*)$",
    re.IGNORECASE,
)
_NON_HS_DIFF_RE = re.compile(
    r"(?:^|_)(?:XTAL|OSC|XIN|XOUT|CLK32K|MIC\d*|SPK\d*|LOUT|ROUT|AOUT)(?:$|_|[PN\d])",
    re.IGNORECASE,
)
_QFN_EPAD_FP_RE = re.compile(r"(?:QFN|DFN|SON|WSON|MLF|[-_]EP\b|[-_]EP\d)", re.IGNORECASE)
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
    s_window: tuple[float, float] | None = None,
) -> tuple[list[tuple[float, float]], float]:
    """Insert compact outward 135° phase-compensation wave(s) on `rail_pts[seg_idx .. seg_idx+1]`."""
    a = rail_pts[seg_idx]
    b = rail_pts[seg_idx + 1]
    tx, ty, seg_len = _unit_vec(a, b)
    nx, ny = -ty, tx

    end_margin = max(12.0, width_mil + gap_mil)
    win_lo = max(end_margin, float(s_window[0])) if s_window is not None else end_margin
    win_hi = min(seg_len - end_margin, float(s_window[1])) if s_window is not None else (seg_len - end_margin)
    usable = win_hi - win_lo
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

    s_cursor = win_lo + 0.5 * (usable - total_span)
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

    s_cursor = end_margin + 0.5 * (usable - total_span)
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
    """Exact edge distance from point `(px, py)` to a round CIRCLE/ELLIPSE pad or conservative RECT."""
    return point_to_pad_edge_dist(px, py, pad_x, pad_y, pad_w, pad_h, pad_shape)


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
    """Exact edge distance from segment `(ax, ay)-(bx, by)` to a round CIRCLE/ELLIPSE pad or conservative RECT."""
    return seg_to_pad_edge_dist(ax, ay, bx, by, pad_x, pad_y, pad_w, pad_h, pad_shape)


class _BoardObstacleIndex:
    """Fast deterministic spatial grid over a `ParsedPcb` for millisecond-scale obstacle verification.

    Checks: round CIRCLE/ELLIPSE vs RECT pads, board + footprint vias, same-layer tracks, keepout
    regions, native 11.8 mil board cutouts & footprint_holes (exact circle/polygon distance), and
    rounded board outline edge clearance. Strictly read-only (zero mutation, zero search).
    """

    def __init__(self, pcb: ParsedPcb, cell_mil: float = 100.0) -> None:
        self.pcb = pcb
        self.cell = max(25.0, float(cell_mil))
        self.is_6plus = len(active_copper_layers(pcb)) >= 6
        self.pads_grid: dict[tuple[int, int], list[tuple[str, PcbPad]]] = {}
        self.vias_grid: dict[tuple[int, int], list[Any]] = {}
        self.tracks_grid: dict[tuple[int, int, int], list[PcbTrack]] = {}
        self.slot_holes: list[SlotHoleGeom] = collect_pcb_slot_holes(pcb)
        self.mounting_holes: list[MountingHoleGeom] = detect_pcb_mounting_holes(pcb)
        self.comp_bboxes_by_side: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {1: [], 2: []}
        self.comp_body_bboxes_by_side: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {1: [], 2: []}
        self.comp_silk_bboxes_by_side: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {1: [], 2: []}
        self.silks_by_layer: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {3: [], 4: []}
        self.outline_pts: list[tuple[float, float]] = list(pcb.board_outline) if len(pcb.board_outline) >= 3 else []
        self.outline_edges: list[tuple[float, float, float, float]] = (
            [
                (
                    self.outline_pts[i][0],
                    self.outline_pts[i][1],
                    self.outline_pts[(i + 1) % len(self.outline_pts)][0],
                    self.outline_pts[(i + 1) % len(self.outline_pts)][1],
                )
                for i in range(len(self.outline_pts))
            ]
            if len(self.outline_pts) >= 3
            else []
        )

        from .pcb_metrics import component_body_bbox, component_silk_bbox

        for des, comp in pcb.components.items():
            if comp.layer_id in {1, 2} and not is_exempt_structural_component(comp):
                self.comp_bboxes_by_side[comp.layer_id].append((des, component_pad_bbox(comp)))
                self.comp_body_bboxes_by_side[comp.layer_id].append((des, component_body_bbox(comp)))
                self.comp_silk_bboxes_by_side[comp.layer_id].append((des, component_silk_bbox(comp)))
            for p in comp.pads:
                hw, hh = 0.5 * p.width, 0.5 * p.height
                for cell in self._cells(p.x - hw, p.y - hh, p.x + hw, p.y + hh):
                    self.pads_grid.setdefault(cell, []).append((des, p))

        for s in pcb.silk_texts:
            s_des = s.text.strip()
            if s_des in pcb.components and s.layer_id in {3, 4}:
                stb = estimate_silk_text_bbox(
                    s.x,
                    s.y,
                    s_des,
                    float(s.font_size or 40.0),
                    float(s.angle),
                    str(getattr(s, "origin", "CENTER_MIDDLE") or "CENTER_MIDDLE"),
                    mirror=bool(s.mirror),
                )
                self.silks_by_layer[int(s.layer_id)].append((s_des, stb))

        for v in (*pcb.vias, *pcb.footprint_vias):
            vr = 0.5 * v.via_d
            for cell in self._cells(v.x - vr, v.y - vr, v.x + vr, v.y + vr):
                self.vias_grid.setdefault(cell, []).append(v)

        for tr in pcb.tracks:
            hw = 0.5 * tr.width
            for cell in self._cells(
                min(tr.x1, tr.x2) - hw,
                min(tr.y1, tr.y2) - hw,
                max(tr.x1, tr.x2) + hw,
                max(tr.y1, tr.y2) + hw,
            ):
                self.tracks_grid.setdefault((int(tr.layer_id), cell[0], cell[1]), []).append(tr)

    def _cells(self, x1: float, y1: float, x2: float, y2: float) -> list[tuple[int, int]]:
        c = self.cell
        ix0, ix1 = int(math.floor(x1 / c)), int(math.floor(x2 / c))
        iy0, iy1 = int(math.floor(y1 / c)), int(math.floor(y2 / c))
        return [(ix, iy) for ix in range(ix0, ix1 + 1) for iy in range(iy0, iy1 + 1)]

    def _default_edge_clr(self, edge_clearance_mil: float | None) -> float:
        if edge_clearance_mil is not None:
            return max(0.0, float(edge_clearance_mil))
        return 8.0 if self.is_6plus else 12.0

    def _seg_outline_gap(self, ax: float, ay: float, bx: float, by: float) -> float:
        if not self.outline_edges:
            return 999999.0
        if not point_in_polygon(ax, ay, self.outline_pts, eps=0.05) or not point_in_polygon(
            bx, by, self.outline_pts, eps=0.05
        ):
            return 0.0
        return min(_seg_seg_dist(ax, ay, bx, by, ex1, ey1, ex2, ey2) for ex1, ey1, ex2, ey2 in self.outline_edges)

    def _pt_outline_gap(self, px: float, py: float) -> float:
        if not self.outline_edges:
            return 999999.0
        if not point_in_polygon(px, py, self.outline_pts, eps=0.05):
            return 0.0
        return min(_seg_to_point_dist(ex1, ey1, ex2, ey2, px, py) for ex1, ey1, ex2, ey2 in self.outline_edges)

    def check_segment(
        self,
        net: str,
        layer_id: int,
        ax: float,
        ay: float,
        bx: float,
        by: float,
        width_mil: float,
        *,
        clearance_mil: float,
        slot_clearance_mil: float = NATIVE_SLOT_CLEARANCE_MIL,
        edge_clearance_mil: float | None = None,
        ignore_nets: set[str] | None = None,
        ignore_track_ids: set[str] | None = None,
        track_index: int | None = None,
        stop_on_first: bool = False,
    ) -> list[dict[str, Any]]:
        """Return exact obstacle collisions for a single track segment."""
        net_u = (net or "").strip().upper()
        ign_u = {n.upper() for n in (ignore_nets or ())}
        ign_tids = ignore_track_ids or set()
        hw = 0.5 * float(width_mil)
        lid = int(layer_id)
        clr = float(clearance_mil)
        slot_clr = max(clr, float(slot_clearance_mil)) if slot_clearance_mil > 0 else 0.0
        edge_clr = self._default_edge_clr(edge_clearance_mil)
        tx1, ty1 = min(ax, bx) - hw - clr, min(ay, by) - hw - clr
        tx2, ty2 = max(ax, bx) + hw + clr, max(ay, by) + hw + clr
        out: list[dict[str, Any]] = []

        def _hit(rec: dict[str, Any]) -> bool:
            if track_index is not None:
                rec["track_index"] = track_index
            out.append(rec)
            return stop_on_first

        # 1. Pads
        seen_pads: set[int] = set()
        for cell in self._cells(tx1, ty1, tx2, ty2):
            for des, p in self.pads_grid.get(cell, ()):
                pid = id(p)
                if pid in seen_pads:
                    continue
                seen_pads.add(pid)
                pnet_u = (p.net or "").strip().upper()
                if pnet_u == net_u or pnet_u in ign_u:
                    continue
                if p.layer_id not in {lid, 12}:
                    continue
                if tx2 < p.x - 0.5 * p.width or tx1 > p.x + 0.5 * p.width or ty2 < p.y - 0.5 * p.height or ty1 > p.y + 0.5 * p.height:
                    continue
                gap = seg_to_pad_edge_dist(ax, ay, bx, by, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")) - hw
                if gap < clr - 0.05:
                    if _hit(
                        {
                            "kind": "track_pad",
                            "net": net,
                            "layer_id": lid,
                            "obstacle": f"{des}.{p.num}({p.net})",
                            "gap_mil": round(gap, 3),
                            "required_mil": round(clr, 3),
                            "at_mil": [round(p.x, 2), round(p.y, 2)],
                        }
                    ):
                        return out

        # 2. Vias (board + footprint)
        seen_vias: set[int] = set()
        for cell in self._cells(tx1, ty1, tx2, ty2):
            for ov in self.vias_grid.get(cell, ()):
                vid = id(ov)
                if vid in seen_vias:
                    continue
                seen_vias.add(vid)
                vnet_u = (ov.net or "").strip().upper()
                if vnet_u == net_u or vnet_u in ign_u:
                    continue
                vr = 0.5 * ov.via_d
                if tx2 < ov.x - vr or tx1 > ov.x + vr or ty2 < ov.y - vr or ty1 > ov.y + vr:
                    continue
                gap = _seg_to_point_dist(ax, ay, bx, by, ov.x, ov.y) - hw - vr
                if gap < clr - 0.05:
                    if _hit(
                        {
                            "kind": "track_via",
                            "net": net,
                            "layer_id": lid,
                            "obstacle": f"VIA({ov.net})@{ov.x:.1f},{ov.y:.1f}",
                            "gap_mil": round(gap, 3),
                            "required_mil": round(clr, 3),
                            "at_mil": [round(ov.x, 2), round(ov.y, 2)],
                        }
                    ):
                        return out

        # 3. Same-layer tracks
        seen_trks: set[int] = set()
        for cell in self._cells(tx1, ty1, tx2, ty2):
            for ot in self.tracks_grid.get((lid, cell[0], cell[1]), ()):
                tid_obj = id(ot)
                if tid_obj in seen_trks:
                    continue
                seen_trks.add(tid_obj)
                if ot.track_id in ign_tids:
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
                if gap < clr - 0.05:
                    if _hit(
                        {
                            "kind": "track_track",
                            "net": net,
                            "layer_id": lid,
                            "obstacle": f"TRACK({ot.net},id={ot.track_id})",
                            "gap_mil": round(gap, 3),
                            "required_mil": round(clr, 3),
                            "at_mil": [round(0.5 * (ax + bx), 2), round(0.5 * (ay + by), 2)],
                        }
                    ):
                        return out

        # 4. Keepout regions
        for reg in self.pcb.regions:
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
                if _hit(
                    {
                        "kind": "track_keepout",
                        "net": net,
                        "layer_id": lid,
                        "obstacle": f"REGION({reg.name or reg.region_id})",
                        "gap_mil": 0.0 if inside_r else round(d_r - hw, 3),
                        "required_mil": 0.0,
                        "at_mil": [round(0.5 * (ax + bx), 2), round(0.5 * (ay + by), 2)],
                    }
                ):
                    return out

        # 5. Board cutouts & footprint slots/holes (native 11.8 mil EasyEDA Pro V4 rule!)
        if slot_clr > 0.0 and self.slot_holes:
            sx1, sy1 = min(ax, bx) - hw - slot_clr, min(ay, by) - hw - slot_clr
            sx2, sy2 = max(ax, bx) + hw + slot_clr, max(ay, by) + hw + slot_clr
            for hole in self.slot_holes:
                hx1, hy1, hx2, hy2 = hole.bbox
                if sx2 < hx1 or sx1 > hx2 or sy2 < hy1 or sy1 > hy2:
                    continue
                gap_h = seg_to_hole_edge_dist(ax, ay, bx, by, hole) - hw
                if gap_h < slot_clr - 0.05:
                    if _hit(
                        {
                            "kind": "track_slot_cutout",
                            "net": net,
                            "layer_id": lid,
                            "obstacle": hole.hole_id,
                            "gap_mil": round(gap_h, 3),
                            "required_mil": round(slot_clr, 3),
                            "at_mil": [round(0.5 * (hx1 + hx2), 2), round(0.5 * (hy1 + hy2), 2)],
                        }
                    ):
                        return out

        # 6. Rounded board outline edge clearance
        if edge_clr > 0.0 and self.outline_edges:
            gap_e = self._seg_outline_gap(ax, ay, bx, by) - hw
            if gap_e < edge_clr - 0.05:
                _hit(
                    {
                        "kind": "track_board_edge",
                        "net": net,
                        "layer_id": lid,
                        "obstacle": "BOARD_OUTLINE",
                        "gap_mil": round(gap_e, 3),
                        "required_mil": round(edge_clr, 3),
                        "at_mil": [round(0.5 * (ax + bx), 2), round(0.5 * (ay + by), 2)],
                    }
                )

        return out

    def check_via(
        self,
        net: str,
        vx: float,
        vy: float,
        od_mil: float,
        drill_mil: float,
        *,
        clearance_mil: float,
        slot_clearance_mil: float = NATIVE_SLOT_CLEARANCE_MIL,
        edge_clearance_mil: float | None = None,
        ignore_nets: set[str] | None = None,
        ignore_track_ids: set[str] | None = None,
        min_hole_gap_mil: float = 8.0,
        enforce_p4_dam: bool = False,
        p4_passive_dam_mil: float = 5.8,
        p4_smd_dam_mil: float = 3.8,
        via_index: int | None = None,
        stop_on_first: bool = False,
    ) -> list[dict[str, Any]]:
        """Return exact obstacle collisions for a single through via (including optional P4 solder-mask dam guard)."""
        net_u = (net or "").strip().upper()
        ign_u = {n.upper() for n in (ignore_nets or ())}
        ign_tids = ignore_track_ids or set()
        vr = 0.5 * float(od_mil)
        hr = 0.5 * float(drill_mil)
        clr = float(clearance_mil)
        slot_clr = max(clr, float(slot_clearance_mil)) if slot_clearance_mil > 0 else 0.0
        edge_clr = self._default_edge_clr(edge_clearance_mil)
        p4_pad_q = max(float(p4_passive_dam_mil), float(p4_smd_dam_mil)) if enforce_p4_dam else 0.0
        pad_q = vr + max(clr, min_hole_gap_mil, p4_pad_q)
        vx1, vy1, vx2, vy2 = vx - pad_q, vy - pad_q, vx + pad_q, vy + pad_q
        out: list[dict[str, Any]] = []

        def _hit(rec: dict[str, Any]) -> bool:
            if via_index is not None:
                rec["via_index"] = via_index
            out.append(rec)
            return stop_on_first

        seen_pads: set[int] = set()
        for cell in self._cells(vx1, vy1, vx2, vy2):
            for des, p in self.pads_grid.get(cell, ()):
                pid = id(p)
                if pid in seen_pads:
                    continue
                seen_pads.add(pid)
                pnet_u = (p.net or "").strip().upper()
                if pnet_u in ign_u:
                    continue
                if net_u and pnet_u == net_u:
                    if not enforce_p4_dam or p.hole_d > 0.0 or p.layer_id not in (1, 2):
                        continue
                    comp_p = self.pcb.components.get(des)
                    if comp_p is None:
                        continue
                    fp_u = (comp_p.footprint_name or "").upper()
                    is_epad = (
                        min(p.width, p.height) >= 75.0
                        or max(p.width, p.height) > 95.0
                        or (
                            des.upper().startswith("U")
                            and bool(_GND_NET_P4_RE.match(pnet_u))
                            and min(p.width, p.height) >= 30.0
                            and max(p.width, p.height) >= 55.0
                            and math.hypot(p.x - comp_p.x, p.y - comp_p.y) <= 15.0
                            and (
                                str(p.num).upper() in {"EP", "EPAD", "PAD", "THERMAL"}
                                or bool(_QFN_EPAD_FP_RE.search(fp_u))
                            )
                        )
                    )
                    if is_epad:
                        continue
                    is_2p = bool(_TWO_PIN_PASSIVE_REF_RE.match(des)) and len(comp_p.pads) == 2
                    req_dam = float(p4_passive_dam_mil) if is_2p else float(p4_smd_dam_mil)
                    dam_gap = (
                        point_to_pad_edge_dist(vx, vy, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT"))
                        - vr
                    )
                    if dam_gap < req_dam - 0.05:
                        if _hit(
                            {
                                "kind": "via_p4_solder_mask_dam",
                                "net": net,
                                "obstacle": f"{des}.{p.num}({p.net})",
                                "gap_mil": round(dam_gap, 3),
                                "required_mil": round(req_dam, 3),
                                "at_mil": [round(vx, 2), round(vy, 2)],
                            }
                        ):
                            return out
                    continue
                gap = point_to_pad_edge_dist(vx, vy, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")) - vr
                if gap < clr - 0.05:
                    if _hit(
                        {
                            "kind": "via_pad",
                            "net": net,
                            "obstacle": f"{des}.{p.num}({p.net})",
                            "gap_mil": round(gap, 3),
                            "required_mil": round(clr, 3),
                            "at_mil": [round(vx, 2), round(vy, 2)],
                        }
                    ):
                        return out

        seen_vias: set[int] = set()
        for cell in self._cells(vx1, vy1, vx2, vy2):
            for ov in self.vias_grid.get(cell, ()):
                vid = id(ov)
                if vid in seen_vias:
                    continue
                seen_vias.add(vid)
                onet_u = (ov.net or "").strip().upper()
                if onet_u in ign_u:
                    continue
                dc = math.hypot(vx - ov.x, vy - ov.y)
                gap = dc - vr - 0.5 * ov.via_d
                wall = dc - hr - 0.5 * ov.hole_d
                if onet_u == net_u:
                    if wall < min_hole_gap_mil - 0.05:
                        if _hit(
                            {
                                "kind": "via_drill_wall",
                                "net": net,
                                "obstacle": f"VIA({ov.net})@{ov.x:.1f},{ov.y:.1f}",
                                "gap_mil": round(wall, 3),
                                "required_mil": round(min_hole_gap_mil, 3),
                                "at_mil": [round(vx, 2), round(vy, 2)],
                            }
                        ):
                            return out
                elif gap < clr - 0.05 or wall < min_hole_gap_mil - 0.05:
                    if _hit(
                        {
                            "kind": "via_via",
                            "net": net,
                            "obstacle": f"VIA({ov.net})@{ov.x:.1f},{ov.y:.1f}",
                            "gap_mil": round(gap, 3),
                            "drill_wall_mil": round(wall, 3),
                            "required_mil": round(clr, 3),
                            "at_mil": [round(vx, 2), round(vy, 2)],
                        }
                    ):
                        return out

        seen_trks: set[int] = set()
        cu_layers = active_copper_layers(self.pcb)
        for lid in cu_layers:
            for cell in self._cells(vx1, vy1, vx2, vy2):
                for ot in self.tracks_grid.get((lid, cell[0], cell[1]), ()):
                    tid_obj = id(ot)
                    if tid_obj in seen_trks:
                        continue
                    seen_trks.add(tid_obj)
                    if ot.track_id in ign_tids:
                        continue
                    onet_u = (ot.net or "").strip().upper()
                    if onet_u == net_u or onet_u in ign_u:
                        continue
                    gap = _seg_to_point_dist(ot.x1, ot.y1, ot.x2, ot.y2, vx, vy) - vr - 0.5 * ot.width
                    if gap < clr - 0.05:
                        if _hit(
                            {
                                "kind": "via_track",
                                "net": net,
                                "layer_id": ot.layer_id,
                                "obstacle": f"TRACK({ot.net},L{ot.layer_id})",
                                "gap_mil": round(gap, 3),
                                "required_mil": round(clr, 3),
                                "at_mil": [round(vx, 2), round(vy, 2)],
                            }
                        ):
                            return out

        for reg in self.pcb.regions:
            if not ({pt.upper() for pt in reg.prohibit_types} & {"VIA", "ALL"}):
                continue
            rx1, ry1, rx2, ry2 = reg.bbox
            if (rx1 - vr) <= vx <= (rx2 + vr) and (ry1 - vr) <= vy <= (ry2 + vr):
                if _hit(
                    {
                        "kind": "via_keepout",
                        "net": net,
                        "obstacle": f"REGION({reg.name or reg.region_id})",
                        "gap_mil": 0.0,
                        "required_mil": 0.0,
                        "at_mil": [round(vx, 2), round(vy, 2)],
                    }
                ):
                    return out

        if slot_clr > 0.0 and self.slot_holes:
            for hole in self.slot_holes:
                hx1, hy1, hx2, hy2 = hole.bbox
                if vx + vr + slot_clr < hx1 or vx - vr - slot_clr > hx2 or vy + vr + slot_clr < hy1 or vy - vr - slot_clr > hy2:
                    continue
                gap_c = point_to_hole_edge_dist(vx, vy, hole) - vr
                if gap_c < slot_clr - 0.05:
                    if _hit(
                        {
                            "kind": "via_cutout",
                            "net": net,
                            "obstacle": hole.hole_id,
                            "gap_mil": round(gap_c, 3),
                            "required_mil": round(slot_clr, 3),
                            "at_mil": [round(vx, 2), round(vy, 2)],
                        }
                    ):
                        return out

        if edge_clr > 0.0 and self.outline_edges:
            gap_e = self._pt_outline_gap(vx, vy) - vr
            if gap_e < edge_clr - 0.05:
                _hit(
                    {
                        "kind": "via_board_edge",
                        "net": net,
                        "obstacle": "BOARD_OUTLINE",
                        "gap_mil": round(gap_e, 3),
                        "required_mil": round(edge_clr, 3),
                        "at_mil": [round(vx, 2), round(vy, 2)],
                    }
                )

        return out

    def _rect_signed_gap(
        self, a: tuple[float, float, float, float], b: tuple[float, float, float, float]
    ) -> float:
        dx = max(0.0, a[0] - b[2], b[0] - a[2])
        dy = max(0.0, a[1] - b[3], b[1] - a[3])
        if dx == 0.0 and dy == 0.0:
            ox = min(a[2], b[2]) - max(a[0], b[0])
            oy = min(a[3], b[3]) - max(a[1], b[1])
            return -min(ox, oy)
        return math.hypot(dx, dy) if (dx > 0.0 and dy > 0.0) else max(dx, dy)

    def _rect_outline_gap(self, bb: tuple[float, float, float, float]) -> float:
        if not self.outline_edges:
            return 999999.0
        x1, y1, x2, y2 = bb
        corners = ((x1, y1), (x2, y1), (x2, y2), (x1, y2))
        if any(not point_in_polygon(px, py, self.outline_pts, eps=0.05) for px, py in corners):
            return -1.0
        edges = (
            (x1, y1, x2, y1),
            (x2, y1, x2, y2),
            (x2, y2, x1, y2),
            (x1, y2, x1, y1),
        )
        return min(
            _seg_seg_dist(ax, ay, bx, by, ex1, ey1, ex2, ey2)
            for ax, ay, bx, by in edges
            for ex1, ey1, ex2, ey2 in self.outline_edges
        )

    def _rect_hole_gap(self, bb: tuple[float, float, float, float], hole: SlotHoleGeom) -> float:
        x1, y1, x2, y2 = bb
        if hole.circle is not None:
            cx, cy, r = hole.circle
            dx = max(x1 - cx, 0.0, cx - x2)
            dy = max(y1 - cy, 0.0, cy - y2)
            return math.hypot(dx, dy) - r
        if len(hole.polygon) >= 3:
            poly = list(hole.polygon)
            corners = ((x1, y1), (x2, y1), (x2, y2), (x1, y2), (0.5 * (x1 + x2), 0.5 * (y1 + y2)))
            if any(point_in_polygon(px, py, poly, eps=0.0) for px, py in corners) or any(
                x1 <= vx <= x2 and y1 <= vy <= y2 for vx, vy in poly
            ):
                return 0.0
            edges = (
                (x1, y1, x2, y1),
                (x2, y1, x2, y2),
                (x2, y2, x1, y2),
                (x1, y2, x1, y1),
            )
            return min(seg_to_hole_edge_dist(ax, ay, bx, by, hole) for ax, ay, bx, by in edges)
        return max(0.0, self._rect_signed_gap(bb, hole.bbox))

    def check_component_placement(
        self,
        ref: str,
        side_layer_id: int,
        bbox: tuple[float, float, float, float],
        *,
        clearance_mil: float = 12.0,
        slot_clearance_mil: float = NATIVE_SLOT_CLEARANCE_MIL,
        edge_clearance_mil: float | None = None,
        mounting_hole_keepout_mil: float = DEFAULT_MOUNTING_HOLE_KEEPOUT_MIL,
        ignore_refs: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Check a proposed component placement bbox against real board components, outline, slots, M3 holes & keepouts."""
        ign = set(ignore_refs or ())
        ign.add(ref)
        lid = int(side_layer_id)
        clr = float(clearance_mil)
        slot_clr = float(slot_clearance_mil) if slot_clearance_mil > 0 else 0.0
        edge_clr = self._default_edge_clr(edge_clearance_mil)
        mh_clr = float(mounting_hole_keepout_mil) if mounting_hole_keepout_mil > 0 else 0.0
        cx, cy = 0.5 * (bbox[0] + bbox[2]), 0.5 * (bbox[1] + bbox[3])
        out: list[dict[str, Any]] = []

        # 1. Existing non-exempt same-side components (3-layer check: body/pad clearance + silk courtyard 2 mil gap without +12 mil inflation!)
        for odes, obb in self.comp_bboxes_by_side.get(lid, ()):
            if odes in ign:
                continue
            if (
                bbox[2] + clr < obb[0]
                or obb[2] + clr < bbox[0]
                or bbox[3] + clr < obb[1]
                or obb[3] + clr < bbox[1]
            ):
                continue
            gap = self._rect_signed_gap(bbox, obb)
            if gap < clr - 0.05:
                out.append(
                    {
                        "kind": "component_clearance",
                        "ref": ref,
                        "layer_id": lid,
                        "obstacle": odes,
                        "gap_mil": round(gap, 3),
                        "required_mil": round(clr, 3),
                        "at_mil": [round(0.5 * (obb[0] + obb[2]), 2), round(0.5 * (obb[1] + obb[3]), 2)],
                    }
                )
        already_hit_refs = {h["obstacle"] for h in out if h["kind"] == "component_clearance"}
        for odes, obb in self.comp_body_bboxes_by_side.get(lid, ()):
            if odes in ign or odes in already_hit_refs:
                continue
            gap_b = self._rect_signed_gap(bbox, obb)
            if gap_b < 0.0 - 0.05:
                out.append(
                    {
                        "kind": "component_body_collision",
                        "ref": ref,
                        "layer_id": lid,
                        "obstacle": odes,
                        "gap_mil": round(gap_b, 3),
                        "required_mil": 0.0,
                        "at_mil": [round(0.5 * (obb[0] + obb[2]), 2), round(0.5 * (obb[1] + obb[3]), 2)],
                    }
                )
        already_hit_refs |= {h["obstacle"] for h in out if h["kind"] == "component_body_collision"}
        for odes, osb in self.comp_silk_bboxes_by_side.get(lid, ()):
            if odes in ign or odes in already_hit_refs:
                continue
            gap_s = self._rect_signed_gap(bbox, osb)
            if gap_s < -2.0 - 0.05:
                out.append(
                    {
                        "kind": "component_silk_courtyard_overlap",
                        "ref": ref,
                        "layer_id": lid,
                        "obstacle": odes,
                        "gap_mil": round(gap_s, 3),
                        "required_mil": -2.0,
                        "at_mil": [round(0.5 * (osb[0] + osb[2]), 2), round(0.5 * (osb[1] + osb[3]), 2)],
                    }
                )

        # 2. Rounded board outline edge clearance
        if edge_clr > 0.0 and self.outline_edges:
            gap_e = self._rect_outline_gap(bbox)
            if gap_e < edge_clr - 0.05:
                out.append(
                    {
                        "kind": "component_board_edge",
                        "ref": ref,
                        "layer_id": lid,
                        "obstacle": "BOARD_OUTLINE",
                        "gap_mil": round(gap_e, 3),
                        "required_mil": round(edge_clr, 3),
                        "at_mil": [round(cx, 2), round(cy, 2)],
                    }
                )

        # 3. Board cutouts & footprint slot/holes (native 11.8 mil rule)
        if slot_clr > 0.0 and self.slot_holes:
            for hole in self.slot_holes:
                if hole.owner and hole.owner in ign:
                    continue
                hx1, hy1, hx2, hy2 = hole.bbox
                if (
                    bbox[2] + slot_clr < hx1
                    or bbox[0] - slot_clr > hx2
                    or bbox[3] + slot_clr < hy1
                    or bbox[1] - slot_clr > hy2
                ):
                    continue
                gap_h = self._rect_hole_gap(bbox, hole)
                if gap_h < slot_clr - 0.05:
                    out.append(
                        {
                            "kind": "component_slot_cutout",
                            "ref": ref,
                            "layer_id": lid,
                            "obstacle": hole.hole_id,
                            "gap_mil": round(gap_h, 3),
                            "required_mil": round(slot_clr, 3),
                            "at_mil": [round(0.5 * (hx1 + hx2), 2), round(0.5 * (hy1 + hy2), 2)],
                        }
                    )

        # 4. M2/M2.5/M3/M4+ mounting hole screw-head mechanical keepout (+50 mil outside outer ring, BOTH faces!)
        if mh_clr > 0.0 and self.mounting_holes:
            for mh in self.mounting_holes:
                if mh.owner and mh.owner in ign:
                    continue
                reach = mh.outer_ring_r_mil + mh_clr
                if (
                    bbox[2] + reach < mh.cx
                    or bbox[0] - reach > mh.cx
                    or bbox[3] + reach < mh.cy
                    or bbox[1] - reach > mh.cy
                ):
                    continue
                dx = max(bbox[0] - mh.cx, 0.0, mh.cx - bbox[2])
                dy = max(bbox[1] - mh.cy, 0.0, mh.cy - bbox[3])
                gap_ring = math.hypot(dx, dy) - mh.outer_ring_r_mil
                if gap_ring < mh_clr - 0.05:
                    out.append(
                        {
                            "kind": "component_mounting_hole_keepout",
                            "ref": ref,
                            "layer_id": lid,
                            "obstacle": mh.hole_id,
                            "hole_owner": mh.owner,
                            "gap_mil": round(gap_ring, 3),
                            "required_mil": round(mh_clr, 3),
                            "at_mil": [round(mh.cx, 2), round(mh.cy, 2)],
                        }
                    )

        # 5. Component keepout regions (`COMPONENT` or `ALL`)
        for reg in self.pcb.regions:
            if reg.layer_id not in {lid, 12}:
                continue
            if not ({pt.upper() for pt in reg.prohibit_types} & {"COMPONENT", "ALL"}):
                continue
            gap_r = self._rect_signed_gap(bbox, reg.bbox)
            if gap_r < 0.0:
                out.append(
                    {
                        "kind": "component_keepout",
                        "ref": ref,
                        "layer_id": lid,
                        "obstacle": f"REGION({reg.name or reg.region_id})",
                        "gap_mil": round(gap_r, 3),
                        "required_mil": 0.0,
                        "at_mil": [round(cx, 2), round(cy, 2)],
                    }
                )

        return out

    def check_silk_bbox(
        self,
        ref: str,
        silk_layer_id: int,
        tb: tuple[float, float, float, float],
        *,
        ignore_refs: set[str] | None = None,
        board_margin_mil: float = 12.0,
        pad_clearance_mil: float = 4.0,
        via_clearance_mil: float = 3.0,
        silk_gap_mil: float = 2.0,
    ) -> list[dict[str, Any]]:
        """Check a proposed silkscreen text bbox against board outline, existing pads, vias, bodies & silks."""
        ign = set(ignore_refs or ())
        ign.add(ref)
        slid = int(silk_layer_id)
        copper_lid = 1 if slid == 3 else 2
        cx, cy = 0.5 * (tb[0] + tb[2]), 0.5 * (tb[1] + tb[3])
        hits: list[dict[str, Any]] = []

        if self.outline_edges:
            if self._rect_outline_gap(tb) < board_margin_mil - 0.05:
                hits.append({"kind": "silk_off_board", "ref": ref, "obstacle": "BOARD_OUTLINE", "at_mil": [round(cx, 2), round(cy, 2)]})
        else:
            bx1, by1, bx2, by2 = self.pcb.board_bbox
            if (
                tb[0] < bx1 + board_margin_mil
                or tb[2] > bx2 - board_margin_mil
                or tb[1] < by1 + board_margin_mil
                or tb[3] > by2 - board_margin_mil
            ):
                hits.append({"kind": "silk_off_board", "ref": ref, "obstacle": "BOARD_BBOX", "at_mil": [round(cx, 2), round(cy, 2)]})

        seen_p: set[int] = set()
        for cell in self._cells(tb[0] - pad_clearance_mil, tb[1] - pad_clearance_mil, tb[2] + pad_clearance_mil, tb[3] + pad_clearance_mil):
            for des, p in self.pads_grid.get(cell, ()):
                pid = id(p)
                if pid in seen_p or des in ign or p.layer_id not in {copper_lid, 12}:
                    continue
                seen_p.add(pid)
                pbb = (p.x - 0.5 * p.width, p.y - 0.5 * p.height, p.x + 0.5 * p.width, p.y + 0.5 * p.height)
                if self._rect_signed_gap(tb, pbb) < pad_clearance_mil - 0.05:
                    hits.append({"kind": "silk_over_pad", "ref": ref, "obstacle": f"{des}.{p.num}", "at_mil": [round(cx, 2), round(cy, 2)]})
                    return hits

        seen_v: set[int] = set()
        for cell in self._cells(tb[0] - 25.0, tb[1] - 25.0, tb[2] + 25.0, tb[3] + 25.0):
            for ov in self.vias_grid.get(cell, ()):
                vid = id(ov)
                if vid in seen_v:
                    continue
                seen_v.add(vid)
                near_x = min(max(ov.x, tb[0]), tb[2])
                near_y = min(max(ov.y, tb[1]), tb[3])
                if math.hypot(ov.x - near_x, ov.y - near_y) < 0.5 * ov.via_d + via_clearance_mil:
                    hits.append({"kind": "silk_over_via", "ref": ref, "obstacle": f"VIA({ov.net})", "at_mil": [round(ov.x, 2), round(ov.y, 2)]})
                    return hits

        seen_body_hit: set[str] = set()
        for odes, obb in self.comp_bboxes_by_side.get(copper_lid, ()):
            if odes in ign:
                continue
            if self._rect_signed_gap(tb, obb) < -0.05:
                hits.append({"kind": "silk_over_body", "ref": ref, "obstacle": odes, "at_mil": [round(cx, 2), round(cy, 2)]})
                return hits
        for odes, obb in self.comp_body_bboxes_by_side.get(copper_lid, ()):
            if odes in ign or odes in seen_body_hit:
                continue
            if self._rect_signed_gap(tb, obb) < -0.05:
                seen_body_hit.add(odes)
                hits.append({"kind": "silk_over_body", "ref": ref, "obstacle": odes, "at_mil": [round(cx, 2), round(cy, 2)]})
                return hits
        for odes, osb in self.comp_silk_bboxes_by_side.get(copper_lid, ()):
            if odes in ign or odes in seen_body_hit:
                continue
            if self._rect_signed_gap(tb, osb) < -0.05:
                hits.append({"kind": "silk_over_body", "ref": ref, "obstacle": odes, "at_mil": [round(cx, 2), round(cy, 2)]})
                return hits

        for odes, otb in self.silks_by_layer.get(slid, ()):
            if odes in ign:
                continue
            if self._rect_signed_gap(tb, otb) < silk_gap_mil - 0.05:
                hits.append({"kind": "silk_over_silk", "ref": ref, "obstacle": odes, "at_mil": [round(cx, 2), round(cy, 2)]})
                return hits

        return hits

    def min_segment_clearance(
        self,
        net: str,
        layer_id: int,
        ax: float,
        ay: float,
        bx: float,
        by: float,
        width_mil: float,
        *,
        search_radius_mil: float = 40.0,
        ignore_nets: set[str] | None = None,
        ignore_track_ids: set[str] | None = None,
    ) -> float:
        """Compute minimum copper/slot clearance from a segment to foreign board objects within `search_radius_mil`."""
        net_u = (net or "").strip().upper()
        ign_u = {n.upper() for n in (ignore_nets or ())}
        ign_tids = ignore_track_ids or set()
        hw = 0.5 * float(width_mil)
        lid = int(layer_id)
        pad_q = hw + search_radius_mil
        tx1, ty1 = min(ax, bx) - pad_q, min(ay, by) - pad_q
        tx2, ty2 = max(ax, bx) + pad_q, max(ay, by) + pad_q
        best = float(search_radius_mil)

        seen_p: set[int] = set()
        for cell in self._cells(tx1, ty1, tx2, ty2):
            for _des, p in self.pads_grid.get(cell, ()):
                pid = id(p)
                if pid in seen_p or p.layer_id not in {lid, 12}:
                    continue
                seen_p.add(pid)
                pnet_u = (p.net or "").strip().upper()
                if pnet_u == net_u or pnet_u in ign_u:
                    continue
                g = seg_to_pad_edge_dist(ax, ay, bx, by, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")) - hw
                if g < best:
                    best = g

        seen_v: set[int] = set()
        for cell in self._cells(tx1, ty1, tx2, ty2):
            for ov in self.vias_grid.get(cell, ()):
                vid = id(ov)
                if vid in seen_v:
                    continue
                seen_v.add(vid)
                vnet_u = (ov.net or "").strip().upper()
                if vnet_u == net_u or vnet_u in ign_u:
                    continue
                g = _seg_to_point_dist(ax, ay, bx, by, ov.x, ov.y) - hw - 0.5 * ov.via_d
                if g < best:
                    best = g

        seen_t: set[int] = set()
        for cell in self._cells(tx1, ty1, tx2, ty2):
            for ot in self.tracks_grid.get((lid, cell[0], cell[1]), ()):
                tid = id(ot)
                if tid in seen_t or ot.track_id in ign_tids:
                    continue
                seen_t.add(tid)
                onet_u = (ot.net or "").strip().upper()
                if onet_u == net_u or onet_u in ign_u:
                    continue
                g = _seg_seg_dist(ax, ay, bx, by, ot.x1, ot.y1, ot.x2, ot.y2) - hw - 0.5 * ot.width
                if g < best:
                    best = g

        for hole in self.slot_holes:
            hx1, hy1, hx2, hy2 = hole.bbox
            if tx2 < hx1 or tx1 > hx2 or ty2 < hy1 or ty1 > hy2:
                continue
            g = seg_to_hole_edge_dist(ax, ay, bx, by, hole) - hw
            if g < best:
                best = g

        return round(best, 3)


def _check_geometry_collisions(
    pcb: ParsedPcb,
    tracks: Sequence[dict[str, Any]],
    vias: Sequence[dict[str, Any]],
    *,
    clearance_mil: float,
    slot_clearance_mil: float = NATIVE_SLOT_CLEARANCE_MIL,
    edge_clearance_mil: float | None = None,
    ignore_nets: set[str] | None = None,
    ignore_track_ids: set[str] | None = None,
    check_self_tracks: bool = False,
    obs_index: _BoardObstacleIndex | None = None,
) -> list[dict[str, Any]]:
    """Read-only collision check of generated `tracks` and `vias` against an existing `ParsedPcb`."""
    idx = obs_index or _BoardObstacleIndex(pcb)
    collisions: list[dict[str, Any]] = []

    for idx_t, tr in enumerate(tracks):
        net = str(tr["net"])
        lid = int(tr["layer_id"])
        w = float(tr["width_mil"])
        pts = tr["points_mil"]
        for a, b in zip(pts, pts[1:], strict=False):
            collisions.extend(
                idx.check_segment(
                    net,
                    lid,
                    float(a[0]),
                    float(a[1]),
                    float(b[0]),
                    float(b[1]),
                    w,
                    clearance_mil=clearance_mil,
                    slot_clearance_mil=slot_clearance_mil,
                    edge_clearance_mil=edge_clearance_mil,
                    ignore_nets=ignore_nets,
                    ignore_track_ids=ignore_track_ids,
                    track_index=idx_t,
                )
            )

    if check_self_tracks and len(tracks) > 1:
        for i in range(len(tracks)):
            ti = tracks[i]
            ni_u = str(ti["net"]).upper()
            li = int(ti["layer_id"])
            hwi = 0.5 * float(ti["width_mil"])
            ptsi = ti["points_mil"]
            for j in range(i + 1, len(tracks)):
                tj = tracks[j]
                nj_u = str(tj["net"]).upper()
                if ni_u == nj_u or int(tj["layer_id"]) != li:
                    continue
                hwj = 0.5 * float(tj["width_mil"])
                ptsj = tj["points_mil"]
                hit_pair = False
                for a1, a2 in zip(ptsi, ptsi[1:], strict=False):
                    for b1, b2 in zip(ptsj, ptsj[1:], strict=False):
                        gap_s = _seg_seg_dist(
                            float(a1[0]), float(a1[1]), float(a2[0]), float(a2[1]),
                            float(b1[0]), float(b1[1]), float(b2[0]), float(b2[1]),
                        ) - hwi - hwj
                        if gap_s < clearance_mil - 0.05:
                            collisions.append(
                                {
                                    "kind": "generated_track_track",
                                    "track_index": i,
                                    "other_track_index": j,
                                    "nets": [str(ti["net"]), str(tj["net"])],
                                    "layer_id": li,
                                    "obstacle": f"GENERATED_TRACK({tj['net']},L{li})",
                                    "gap_mil": round(gap_s, 3),
                                    "required_mil": round(clearance_mil, 3),
                                    "at_mil": [
                                        round(0.25 * (float(a1[0]) + float(a2[0]) + float(b1[0]) + float(b2[0])), 2),
                                        round(0.25 * (float(a1[1]) + float(a2[1]) + float(b1[1]) + float(b2[1])), 2),
                                    ],
                                }
                            )
                            hit_pair = True
                            break
                    if hit_pair:
                        break

    for idx_v, gv in enumerate(vias):
        vnet = str(gv["net"])
        vnet_u = vnet.upper()
        vx, vy = float(gv["pos_mil"][0]), float(gv["pos_mil"][1])
        od = float(gv["od_mil"])
        drill = float(gv["drill_mil"])
        vr = 0.5 * od
        hr = 0.5 * drill

        collisions.extend(
            idx.check_via(
                vnet,
                vx,
                vy,
                od,
                drill,
                clearance_mil=clearance_mil,
                slot_clearance_mil=slot_clearance_mil,
                edge_clearance_mil=edge_clearance_mil,
                ignore_nets=ignore_nets,
                ignore_track_ids=ignore_track_ids,
                via_index=idx_v,
            )
        )

        # Pairwise collision: generated via vs generated tracks of a different net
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

    # 5. Cutouts & footprint holes (native 11.8 mil EasyEDA Pro Slot Region guardrail)
    slot_clr = max(clearance, _finite_float(spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL), "slot_clearance_mil"))
    slot_pad = half_w + slot_clr
    for hole in collect_pcb_slot_holes(loaded_pcb):
        ox1, oy1, ox2, oy2 = hole.bbox
        if ox2 < x1 - slot_clr or ox1 > x2 + slot_clr or oy2 < y1 - slot_clr or oy1 > y2 + slot_clr:
            continue
        t_lo, t_hi = (oy1, oy2) if axis == "x" else (ox1, ox2)
        obstacles.append(
            {
                "kind": "cutout",
                "id": hole.hole_id,
                "net": "",
                "bbox_mil": [round(ox1, 2), round(oy1, 2), round(ox2, 2), round(oy2, 2)],
                "transverse_span_mil": [round(t_lo, 2), round(t_hi, 2)],
                "required_clearance_mil": round(slot_clr, 2),
            }
        )
        blocked.append((t_lo - slot_pad, t_hi + slot_pad))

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
# Shared Multi-Lane 45° Fan-In/Out & 135° Match-Bay Helpers (Rulers 4 & 5)
# ---------------------------------------------------------------------------


def _resolve_endpoint_ref_or_xy(
    raw_val: Any,
    loaded_pcb: ParsedPcb | None,
    label: str,
) -> tuple[float, float]:
    """Resolve either `'REF.PIN'` (via `loaded_pcb`) or `[x_mil, y_mil]` into `(x, y)`."""
    if isinstance(raw_val, str):
        if loaded_pcb is None:
            raise ValueError(f"{label} ({raw_val!r}) requires --path / project_path to resolve pad coordinates")
        return _resolve_pad_xy(loaded_pcb, raw_val, label)
    return _pt2(raw_val, label)


def _resolve_layer_id(spec: Mapping[str, Any], label: str) -> int:
    raw = spec.get("layer_id") if spec.get("layer_id") is not None else spec.get("layer")
    if isinstance(raw, bool) or not isinstance(raw, int) or not is_copper_layer_id(raw):
        raise ValueError(f"{label} requires valid copper layer / layer_id (1, 2, or 15..46), got {raw!r}")
    return int(raw)


def _resolve_waypoints(spec: Mapping[str, Any], label: str) -> list[tuple[float, float]]:
    raw = spec.get("waypoints") if spec.get("waypoints") is not None else spec.get("centerline")
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        raise ValueError(f"{label} requires 'waypoints' (or 'centerline') with at least 2 [x, y] points")
    pts = _dedup_polyline([_pt2(p, f"{label}.waypoints[{i}]") for i, p in enumerate(raw)])
    if len(pts) < 2:
        raise ValueError(f"{label} waypoints must contain at least 2 distinct points")
    return pts


def _is_polyline_octilinear(pts: Sequence[tuple[float, float]], tol_deg: float = 2.0) -> bool:
    for a, b in zip(pts, pts[1:], strict=False):
        if _dist(a, b) > 12.0 and not _is_octilinear_seg(a, b, tol_deg=tol_deg):
            return False
    return True


def _build_multi_lane_fan(
    pad_pts: Sequence[tuple[float, float]],
    rail_vs: Sequence[float],
    origin: tuple[float, float],
    tx: float,
    ty: float,
    nx: float,
    ny: float,
    limit_us: Sequence[float],
    warnings: list[str],
    side_label: str,
) -> tuple[list[list[tuple[float, float]]], list[float]]:
    """Deterministic monotone 45° symmetric multi-lane fan-in from arbitrary pad coords into parallel rails.

    Preserves exact perpendicular separation `v_rail[i+1] - v_rail[i]` across parallel 45° diagonal ramps
    via the exact analytical miter stagger `delta_u = (sqrt(2) - 1) * (v_hi - v_lo)`. Zero maze search.
    """
    n_lanes = len(pad_pts)
    if n_lanes == 0:
        return [], []

    def to_local(pt: tuple[float, float]) -> tuple[float, float]:
        dx, dy = pt[0] - origin[0], pt[1] - origin[1]
        return (dx * tx + dy * ty, dx * nx + dy * ny)

    def to_world(u: float, v: float) -> tuple[float, float]:
        return (round(origin[0] + u * tx + v * nx, 3), round(origin[1] + u * ty + v * ny, 3))

    u_pads: list[float] = []
    v_pads: list[float] = []
    dvs: list[float] = []
    u_joins: list[float] = []
    for k in range(n_lanes):
        uk, vk = to_local(pad_pts[k])
        dv = rail_vs[k] - vk
        u_pads.append(uk)
        v_pads.append(vk)
        dvs.append(dv)
        u_joins.append(uk + abs(dv))

    # Order lanes strictly by ascending target rail coordinate `v`
    order = sorted(range(n_lanes), key=lambda k: rail_vs[k])

    # Downward pass (high v -> low v): when adjacent lanes shift UP (+N, dv > 0), lower-v lane bends later
    for pos in range(n_lanes - 2, -1, -1):
        lo = order[pos]
        hi = order[pos + 1]
        sep = max(0.0, rail_vs[hi] - rail_vs[lo])
        stagger = (_SQRT2 - 1.0) * sep
        if dvs[lo] > 0.25 and dvs[hi] > 0.25:
            u_joins[lo] = max(u_joins[lo], u_joins[hi] + stagger)
        elif dvs[lo] > 0.25 and dvs[hi] <= 0.25 and u_pads[hi] < u_joins[lo]:
            # Ensure lo's +45 ramp finishes before encroaching if hi already sits near its rail
            u_joins[lo] = max(u_joins[lo], u_pads[lo] + abs(dvs[lo]))

    # Upward pass (low v -> high v): when adjacent lanes shift DOWN (-N, dv < 0), higher-v lane bends later
    for pos in range(n_lanes - 1):
        lo = order[pos]
        hi = order[pos + 1]
        sep = max(0.0, rail_vs[hi] - rail_vs[lo])
        stagger = (_SQRT2 - 1.0) * sep
        if dvs[lo] < -0.25 and dvs[hi] < -0.25:
            u_joins[hi] = max(u_joins[hi], u_joins[lo] + stagger)

    # Clamp to available straight segment length (report warning if tight)
    for k in range(n_lanes):
        lim = limit_us[k] - 1.0
        if u_joins[k] > lim:
            warnings.append(
                f"{side_label} lane {k} fan-in join ({u_joins[k]:.1f} mil) exceeds straight segment "
                f"limit ({limit_us[k]:.1f} mil); clamping to segment limit."
            )
            u_joins[k] = lim

    fans: list[list[tuple[float, float]]] = []
    for k in range(n_lanes):
        u0, v0 = u_pads[k], v_pads[k]
        vt = rail_vs[k]
        uj = u_joins[k]
        dv = vt - v0
        pts_l: list[tuple[float, float]] = [(u0, v0)]
        if abs(dv) <= 0.05:
            if abs(uj - u0) > 0.05:
                pts_l.append((uj, vt))
        else:
            u_bend = uj - abs(dv)
            if u_bend > u0 + 0.05:
                pts_l.append((u_bend, v0))
                pts_l.append((uj, vt))
            else:
                pts_l.append((uj, vt))
        fans.append(_dedup_polyline([to_world(u, v) for u, v in pts_l]))
    return fans, u_joins


def _plan_135deg_waves_for_lane(
    dl_target: float,
    usable_span: float,
    max_amp: float,
    width_mil: float,
    gap_mil: float,
) -> tuple[int, float, str, float, float, float, float]:
    """Solve deterministic 135° wave parameters `(n_waves, h_wave, kind, achieved_dl, flat_top, chamfer, wave_gap)`.

    All segments stay >= 12.0 mil (zero sawtooth micro-segments) and strictly 0°/45°/90°/135°.
    """
    if dl_target <= 0.25 or usable_span < 24.0 or max_amp < 4.0:
        return (0, 0.0, "trapezoid", 0.0, 12.5, 8.5, 14.0)

    min_self_gap = max(gap_mil, 8.0) + 2.0
    flat_top = max(12.5, min_self_gap + width_mil * 0.5)
    chamfer = max(8.5, min(max_amp * 0.30, 12.0))
    if 2.0 * chamfer + flat_top - width_mil < min_self_gap:
        flat_top = min_self_gap + width_mil - 2.0 * chamfer + 1.0
    wave_gap = max(14.0, width_mil + max(gap_mil, 8.0) + 2.0)

    _, max_dl_one, _ = _solve_single_wave_height(1e9, max_amp, chamfer)
    if max_dl_one <= 1e-3:
        return (0, 0.0, "trapezoid", 0.0, flat_top, chamfer, wave_gap)

    min_span_one = 2.0 * 4.0 + flat_top
    hard_cap = max(1, int((usable_span + wave_gap) // (min_span_one + wave_gap)))
    cand_hi = min(hard_cap, max(12, int(math.ceil(dl_target / max(max_dl_one, 1.0))) + 4))

    best: tuple[tuple[float, float, int], int, float, str, float] | None = None
    for n_c in range(1, cand_hi + 1):
        h_c, dl_c, kind_c = _solve_single_wave_height(dl_target / n_c, max_amp, chamfer)
        if h_c < 2.0:
            continue
        _, span_c = _build_135deg_wave_points(
            (0.0, 0.0), 1.0, 0.0, 0.0, 1.0, 0.0, h_c, flat_top, chamfer, 1.0, wave_kind=kind_c
        )
        tot_span = n_c * span_c + (n_c - 1) * wave_gap
        if tot_span > usable_span + 1e-3:
            continue
        err = abs(dl_c * n_c - dl_target)
        err_bucket = 0.0 if err <= 0.5 else round(err, 3)
        # Prefer exact match, then smaller height (keeps multi-lane bay compact!), then fewer waves
        rank = (err_bucket, round(h_c, 2), n_c)
        if best is None or rank < best[0]:
            best = (rank, n_c, h_c, kind_c, dl_c * n_c)

    if best is None:
        # Fallback: single trapezoid clamped to fit `usable_span`
        h_fit = min(max_amp, max(0.0, 0.5 * (usable_span - flat_top)))
        if h_fit < 2.0:
            return (0, 0.0, "trapezoid", 0.0, flat_top, chamfer, wave_gap)
        dl_fit = 2.0 * h_fit * (_SQRT2 - 1.0)
        return (1, h_fit, "trapezoid", dl_fit, flat_top, chamfer, wave_gap)

    _, n_w, h_w, kind_w, ach_dl = best
    return (n_w, h_w, kind_w, ach_dl, flat_top, chamfer, wave_gap)


# ---------------------------------------------------------------------------
# Ruler 4: Multi-Line Parallel Bus Ribbon (`bus_river`)
# ---------------------------------------------------------------------------


def compute_bus_river(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Deterministically generate a multi-line parallel 45° bus ribbon with fan-in/out & 135° match bay."""
    if not isinstance(spec, Mapping):
        raise ValueError("bus_river spec must be a JSON object")

    waypoints = _resolve_waypoints(spec, "bus_river")
    layer_id = _resolve_layer_id(spec, "bus_river")
    track_mil = _pos_float(
        spec.get("track_mil") if spec.get("track_mil") is not None else spec.get("width_mil"),
        "track_mil",
    )
    gap_mil = _pos_float(spec.get("gap_mil"), "gap_mil")
    raw_nets = spec.get("nets")
    if not isinstance(raw_nets, (list, tuple)) or not raw_nets:
        raise ValueError("bus_river requires non-empty ordered 'nets' list")
    nets = [str(n).strip() for n in raw_nets]
    if any(not n for n in nets) or len(set(nets)) != len(nets):
        raise ValueError("bus_river 'nets' must contain unique non-empty net names")

    n_lanes = len(nets)
    lane_pitch = track_mil + gap_mil
    loaded_pcb = _load_pcb_optional(project_path, pcb)

    def _parse_endpoint_map(key: str) -> list[tuple[float, float]] | None:
        raw_ep = spec.get(key)
        if raw_ep is None:
            return None
        if isinstance(raw_ep, Mapping):
            out_pts: list[tuple[float, float]] = []
            for n in nets:
                if n not in raw_ep:
                    raise ValueError(f"bus_river '{key}' mapping missing net {n!r}")
                out_pts.append(_resolve_endpoint_ref_or_xy(raw_ep[n], loaded_pcb, f"{key}[{n!r}]"))
            return out_pts
        if isinstance(raw_ep, (list, tuple)):
            if len(raw_ep) != n_lanes:
                raise ValueError(f"bus_river '{key}' list length ({len(raw_ep)}) must match nets ({n_lanes})")
            return [_resolve_endpoint_ref_or_xy(v, loaded_pcb, f"{key}[{i}]") for i, v in enumerate(raw_ep)]
        raise ValueError(f"bus_river '{key}' must be a list aligned with nets or a {{net: ref.pin|[x,y]}} dict")

    starts = _parse_endpoint_map("starts")
    ends = _parse_endpoint_map("ends")
    warnings: list[str] = []

    # Concentric 45° corner chamfer sized for full bus ribbon width so innermost lane stays >= 14 mil
    w_bus = (n_lanes - 1) * lane_pitch
    min_concentric_ch = (w_bus * (_SQRT2 - 1.0) + max(14.0, lane_pitch * 1.5)) / _SQRT2
    chamfer_90 = (
        _finite_float(spec["chamfer_90_mil"], "chamfer_90_mil")
        if spec.get("chamfer_90_mil") is not None
        else round(max(lane_pitch * 1.5, min_concentric_ch), 3)
    )
    cl_exp, seg_origins = _expand_90deg_chamfers(waypoints, chamfer_90)

    # Determine natural lane order orientation along initial normal so lane 0..N-1 match pad side with 0 crossings
    t0x, t0y, _ = _unit_vec(cl_exp[0], cl_exp[1])
    n0x, n0y = -t0y, t0x
    order_mode = str(spec.get("lane_order_side") or "auto").strip().lower()
    if order_mode == "left_to_right":
        dir_sign = -1.0  # lane 0 on +N (left), lane N-1 on -N (right)
    elif order_mode == "right_to_left":
        dir_sign = 1.0  # lane 0 on -N (right), lane N-1 on +N (left)
    elif order_mode == "auto":
        dir_sign = 1.0
        if n_lanes >= 2:
            mid_i = 0.5 * (n_lanes - 1)
            corr = 0.0
            if starts is not None:
                corr = sum(
                    (i - mid_i) * ((starts[i][0] - cl_exp[0][0]) * n0x + (starts[i][1] - cl_exp[0][1]) * n0y)
                    for i in range(n_lanes)
                )
            elif ends is not None:
                tex, tey, _ = _unit_vec(cl_exp[-2], cl_exp[-1])
                nex, ney = -tey, tex
                corr = sum(
                    (i - mid_i) * ((ends[i][0] - cl_exp[-1][0]) * nex + (ends[i][1] - cl_exp[-1][1]) * ney)
                    for i in range(n_lanes)
                )
            dir_sign = -1.0 if corr < 0.0 else 1.0
    else:
        raise ValueError(f"lane_order_side must be 'auto', 'left_to_right', or 'right_to_left'; got {order_mode!r}")

    lane_offsets = [round(dir_sign * (k - 0.5 * (n_lanes - 1)) * lane_pitch, 4) for k in range(n_lanes)]

    # Build offset trunks for every lane
    trunks: list[list[tuple[float, float]]] = [
        _offset_polyline(cl_exp, lane_offsets[k], warnings) for k in range(n_lanes)
    ]

    # Symmetric monotone 45° fan-in at start
    prefixes: list[list[tuple[float, float]]] = [[] for _ in range(n_lanes)]
    if starts is not None:
        st_lims = [
            (trunks[k][1][0] - cl_exp[0][0]) * t0x + (trunks[k][1][1] - cl_exp[0][1]) * t0y
            for k in range(n_lanes)
        ]
        s_fans, _ = _build_multi_lane_fan(
            starts, lane_offsets, cl_exp[0], t0x, t0y, n0x, n0y, st_lims, warnings, "Start"
        )
        for k in range(n_lanes):
            prefixes[k] = s_fans[k]
            trunks[k] = [s_fans[k][-1], *trunks[k][1:]]

    # Symmetric monotone 45° fan-out at end (in reversed local frame along -T_end)
    suffixes: list[list[tuple[float, float]]] = [[] for _ in range(n_lanes)]
    if ends is not None:
        en_tx, en_ty, _ = _unit_vec(cl_exp[-1], cl_exp[-2])
        en_nx, en_ny = -en_ty, en_tx
        # Reversing travel flips normal sign -> rail_v_rev = -lane_offsets[k]
        rev_offsets = [-v for v in lane_offsets]
        en_lims = [
            (trunks[k][-2][0] - cl_exp[-1][0]) * en_tx + (trunks[k][-2][1] - cl_exp[-1][1]) * en_ty
            for k in range(n_lanes)
        ]
        e_fans, _ = _build_multi_lane_fan(
            ends, rev_offsets, cl_exp[-1], en_tx, en_ty, en_nx, en_ny, en_lims, warnings, "End"
        )
        for k in range(n_lanes):
            trunks[k][-1] = e_fans[k][-1]
            suffixes[k] = list(reversed(e_fans[k][:-1]))

    def _assemble_lane(k: int, trunk_pts: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
        return _collapse_collinear([*(prefixes[k][:-1] if prefixes[k] else []), *trunk_pts, *suffixes[k]])

    lane_polylines = [_assemble_lane(k, trunks[k]) for k in range(n_lanes)]
    meander_added = [0.0] * n_lanes
    target_length_resolved: float | None = None

    # Optional unified 135° Length-Matching Bay (`match_bay`) with non-overlapping private lane channels
    match_bay = spec.get("match_bay")
    if isinstance(match_bay, Mapping):
        max_amp = _pos_float(
            match_bay.get("max_amp_mil", max(35.0, 4.0 * lane_pitch)),
            "match_bay.max_amp_mil",
        )
        tol_mil = _finite_float(match_bay.get("tolerance_mil", 2.0), "match_bay.tolerance_mil")
        raw_tgt = match_bay.get("target_length_mil", "match_longest")

        # Identify target straight backbone segment `seg_idx` & local bay span `[s_lo, s_hi]`
        seg_lens = [_dist(cl_exp[i], cl_exp[i + 1]) for i in range(len(cl_exp) - 1)]
        cum_d = [0.0]
        for sl in seg_lens:
            cum_d.append(cum_d[-1] + sl)

        bay_seg_idx: int
        if match_bay.get("segment_idx") is not None:
            orig_want = int(match_bay["segment_idx"])
            cands = [i for i, o in enumerate(seg_origins) if o == orig_want]
            bay_seg_idx = max(cands, key=lambda i: seg_lens[i]) if cands else max(range(len(seg_lens)), key=lambda i: seg_lens[i])
        elif match_bay.get("start_dist_mil") is not None and match_bay.get("end_dist_mil") is not None:
            sd = _finite_float(match_bay["start_dist_mil"], "match_bay.start_dist_mil")
            ed = _finite_float(match_bay["end_dist_mil"], "match_bay.end_dist_mil")
            mid_d = 0.5 * (sd + ed)
            bay_seg_idx = max(
                range(len(seg_lens)),
                key=lambda i: max(0.0, min(cum_d[i + 1], ed) - max(cum_d[i], sd))
                - (0.001 * abs(0.5 * (cum_d[i] + cum_d[i + 1]) - mid_d)),
            )
        else:
            straight_cands = [i for i, o in enumerate(seg_origins) if o >= 0] or list(range(len(seg_lens)))
            bay_seg_idx = max(straight_cands, key=lambda i: seg_lens[i])

        # Local frame along `bay_seg_idx`
        b_a, b_b = cl_exp[bay_seg_idx], cl_exp[bay_seg_idx + 1]
        btx, bty, b_len = _unit_vec(b_a, b_b)
        bnx, bny = -bty, btx

        # Compute available longitudinal bounds on EVERY lane's trunk segment `bay_seg_idx`
        lane_s_lo = max(
            (trunks[k][bay_seg_idx][0] - b_a[0]) * btx + (trunks[k][bay_seg_idx][1] - b_a[1]) * bty
            for k in range(n_lanes)
        )
        lane_s_hi = min(
            (trunks[k][bay_seg_idx + 1][0] - b_a[0]) * btx + (trunks[k][bay_seg_idx + 1][1] - b_a[1]) * bty
            for k in range(n_lanes)
        )
        end_pad = max(12.0, lane_pitch)
        s_lo = lane_s_lo + end_pad
        s_hi = lane_s_hi - end_pad
        if match_bay.get("start_dist_mil") is not None:
            s_lo = max(s_lo, _finite_float(match_bay["start_dist_mil"], "match_bay.start_dist_mil") - cum_d[bay_seg_idx])
        if match_bay.get("end_dist_mil") is not None:
            s_hi = min(s_hi, _finite_float(match_bay["end_dist_mil"], "match_bay.end_dist_mil") - cum_d[bay_seg_idx])

        base_lens = [_polyline_length(lp) for lp in lane_polylines]
        if isinstance(raw_tgt, str) and raw_tgt.strip().lower() == "match_longest":
            tgt_len = max(base_lens)
        else:
            tgt_len = _pos_float(raw_tgt, "match_bay.target_length_mil")
        target_length_resolved = round(tgt_len, 3)

        if s_hi - s_lo < 40.0:
            warnings.append(
                f"match_bay usable length on segment {bay_seg_idx} is only {s_hi - s_lo:.1f} mil (< 40 mil); skipping length tuning."
            )
        elif any(tgt_len - bl > tol_mil for bl in base_lens):
            # Order lanes by ascending transverse offset `lane_offsets[k]` along `bn`
            ord_asc = sorted(range(n_lanes), key=lambda k: lane_offsets[k])
            v_orig_asc = [lane_offsets[k] for k in ord_asc]
            v_center = 0.5 * (v_orig_asc[0] + v_orig_asc[-1])

            # Fixed-point analytical solve (4 iterations) accounting for exact 45° bay-expansion ramp lengths!
            wave_h_asc = [0.0] * n_lanes
            v_bay_asc = list(v_orig_asc)
            wave_plans: list[tuple[int, float, str, float, float, float, float]] = [
                (0, 0.0, "trapezoid", 0.0, 12.5, 8.5, 14.0) for _ in range(n_lanes)
            ]
            # Check if ONLY outer-most lane(s) need waves -> zero ribbon expansion required!
            interior_needs = any(
                (tgt_len - base_lens[ord_asc[pos]]) > tol_mil
                for pos in range(1, n_lanes - 1)
            )
            outer_only = (n_lanes <= 2) or (not interior_needs)

            for _it in range(4):
                if outer_only:
                    v_bay_asc = list(v_orig_asc)
                    max_dv = 0.0
                else:
                    # Stack non-overlapping private lane channels `[v_bay[pos], v_bay[pos] + wave_h[pos]]`
                    vb = [0.0] * n_lanes
                    for pos in range(1, n_lanes):
                        prev_h = wave_h_asc[pos - 1]
                        extra_guard = (prev_h + 1.0) if prev_h > 0.1 else 0.0
                        vb[pos] = vb[pos - 1] + lane_pitch + extra_guard
                    shift = v_center - 0.5 * (vb[0] + vb[-1])
                    v_bay_asc = [round(v + shift, 3) for v in vb]
                    max_dv = max(abs(v_bay_asc[pos] - v_orig_asc[pos]) for pos in range(n_lanes))

                # Staggered 45° ramp room needed at entry + exit
                ramp_each = max_dv + (_SQRT2 - 1.0) * w_bus + 8.0 if max_dv > 0.25 else 0.0
                s_wave_lo = s_lo + ramp_each
                s_wave_hi = s_hi - ramp_each
                usable_w = s_wave_hi - s_wave_lo
                if usable_w < 24.0:
                    warnings.append(
                        f"match_bay wave window ({usable_w:.1f} mil after 45° bay opening) is tight; "
                        "increase match_bay length or reduce target_length_mil."
                    )
                    break

                # Effective target accounting for ramp length increases (when matching longest)
                ramp_deltas = [2.0 * (_SQRT2 - 1.0) * abs(v_bay_asc[pos] - v_orig_asc[pos]) for pos in range(n_lanes)]
                if isinstance(raw_tgt, str) and raw_tgt.strip().lower() == "match_longest":
                    eff_tgt = max(base_lens[ord_asc[pos]] + ramp_deltas[pos] for pos in range(n_lanes))
                else:
                    eff_tgt = tgt_len
                target_length_resolved = round(eff_tgt, 3)

                new_plans = []
                new_hs = []
                for pos in range(n_lanes):
                    k = ord_asc[pos]
                    dl_req = max(0.0, eff_tgt - (base_lens[k] + ramp_deltas[pos]))
                    plan = _plan_135deg_waves_for_lane(dl_req, usable_w, max_amp, track_mil, gap_mil)
                    new_plans.append(plan)
                    new_hs.append(plan[1] if plan[0] > 0 else 0.0)
                wave_plans = new_plans
                wave_h_asc = new_hs

            # Construct exact 45° bay opening + private 135° waves + 45° bay closing on `bay_seg_idx`
            max_dv_final = max(abs(v_bay_asc[pos] - v_orig_asc[pos]) for pos in range(n_lanes))
            ramp_each = max_dv_final + (_SQRT2 - 1.0) * w_bus + 8.0 if max_dv_final > 0.25 else 0.0
            s_wave_lo = s_lo + ramp_each
            s_wave_hi = s_hi - ramp_each
            if s_wave_hi - s_wave_lo >= 24.0:
                def _bw(s_val: float, v_val: float) -> tuple[float, float]:
                    return (round(b_a[0] + s_val * btx + v_val * bnx, 3), round(b_a[1] + s_val * bty + v_val * bny, 3))

                # Entry ramps (from v_orig_asc at s_lo -> v_bay_asc at <= s_wave_lo) using exact monotone stagger
                entry_pts_by_pos: list[list[tuple[float, float]]] = []
                exit_pts_by_pos: list[list[tuple[float, float]]] = []
                if max_dv_final > 0.25:
                    ent_starts = [_bw(s_lo, v_orig_asc[pos]) for pos in range(n_lanes)]
                    ent_lims = [s_wave_lo - s_lo + 4.0] * n_lanes
                    ent_fans, _ = _build_multi_lane_fan(
                        ent_starts, v_bay_asc, _bw(s_lo, 0.0), btx, bty, bnx, bny, ent_lims, warnings, "MatchBay-Entry"
                    )
                    ext_ends = [_bw(s_hi, v_orig_asc[pos]) for pos in range(n_lanes)]
                    ext_lims = [s_hi - s_wave_hi + 4.0] * n_lanes
                    # Build exit in reversed frame from s_hi back toward s_wave_hi
                    ext_fans, _ = _build_multi_lane_fan(
                        ext_ends,
                        [-v for v in v_bay_asc],
                        _bw(s_hi, 0.0),
                        -btx,
                        -bty,
                        -bnx,
                        -bny,
                        ext_lims,
                        warnings,
                        "MatchBay-Exit",
                    )
                    entry_pts_by_pos = ent_fans
                    exit_pts_by_pos = [list(reversed(ef)) for ef in ext_fans]
                else:
                    entry_pts_by_pos = [[_bw(s_lo, v_orig_asc[pos])] for pos in range(n_lanes)]
                    exit_pts_by_pos = [[_bw(s_hi, v_orig_asc[pos])] for pos in range(n_lanes)]

                for pos in range(n_lanes):
                    k = ord_asc[pos]
                    n_w, h_w, kind_w, _ach, flat_top, chamfer, w_gap = wave_plans[pos]
                    # For outer-only tuning, lane 0 meanders outward (-N) and lane N-1 outward (+N);
                    # for multi-lane private bay, all lanes meander +N into their own private slot [v_bay, v_bay+h_w]
                    w_side = -1.0 if (outer_only and pos == 0 and n_lanes > 1) else 1.0
                    inserted_bay: list[tuple[float, float]] = list(entry_pts_by_pos[pos])
                    if n_w > 0 and h_w >= 2.0:
                        _, one_span = _build_135deg_wave_points(
                            (0.0, 0.0), 1.0, 0.0, 0.0, 1.0, 0.0, h_w, flat_top, chamfer, w_side, wave_kind=kind_w
                        )
                        tot_w_span = n_w * one_span + (n_w - 1) * w_gap
                        s_cur = 0.5 * (s_wave_lo + s_wave_hi - tot_w_span)
                        p0_lane = _bw(0.0, v_bay_asc[pos])
                        for _w in range(n_w):
                            wpts, wspan = _build_135deg_wave_points(
                                p0_lane, btx, bty, bnx, bny, s_cur, h_w, flat_top, chamfer, w_side, wave_kind=kind_w
                            )
                            inserted_bay.extend(wpts)
                            s_cur += wspan + w_gap
                    inserted_bay.extend(exit_pts_by_pos[pos])
                    old_tr = trunks[k]
                    new_tr = _dedup_polyline([*old_tr[: bay_seg_idx + 1], *inserted_bay, *old_tr[bay_seg_idx + 1 :]])
                    new_lp = _assemble_lane(k, new_tr)
                    meander_added[k] = round(_polyline_length(new_lp) - base_lens[k], 3)
                    lane_polylines[k] = new_lp

    tracks_out = [
        {
            "net": nets[k],
            "layer_id": layer_id,
            "width_mil": round(track_mil, 3),
            "points_mil": [[p[0], p[1]] for p in lane_polylines[k]],
        }
        for k in range(n_lanes)
    ]

    lengths = [round(_polyline_length(lp), 3) for lp in lane_polylines]
    max_len = max(lengths) if lengths else 0.0
    min_len = min(lengths) if lengths else 0.0
    skew_bus = round(max_len - min_len, 3)

    # Measure minimum actual lane-to-lane copper edge gap across all generated tracks
    min_lane_gap = math.inf
    for i in range(n_lanes):
        for j in range(i + 1, n_lanes):
            g_ij = _polylines_min_edge_gap(lane_polylines[i], lane_polylines[j], track_mil)
            if g_ij < min_lane_gap:
                min_lane_gap = g_ij
    min_lane_gap_out = round(min_lane_gap, 3) if math.isfinite(min_lane_gap) else round(gap_mil, 3)

    clr_chk = _finite_float(
        spec.get(
            "clearance_mil",
            4.0 if (loaded_pcb is not None and len(active_copper_layers(loaded_pcb)) >= 6) else 5.5,
        ),
        "clearance_mil",
    )
    slot_clr = _finite_float(spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL), "slot_clearance_mil")
    edge_clr = _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil") if spec.get("edge_clearance_mil") is not None else None

    collisions: list[dict[str, Any]] = []
    if loaded_pcb is not None:
        collisions = _check_geometry_collisions(
            loaded_pcb,
            tracks_out,
            [],
            clearance_mil=clr_chk,
            slot_clearance_mil=slot_clr,
            edge_clearance_mil=edge_clr,
            ignore_nets=set(nets),
            check_self_tracks=True,
        )
    else:
        # Standalone pairwise lane clearance check
        for i in range(n_lanes):
            for j in range(i + 1, n_lanes):
                g_ij = _polylines_min_edge_gap(lane_polylines[i], lane_polylines[j], track_mil)
                if g_ij < min(gap_mil, clr_chk) - 0.1:
                    collisions.append(
                        {
                            "kind": "generated_track_track",
                            "nets": [nets[i], nets[j]],
                            "layer_id": layer_id,
                            "gap_mil": g_ij,
                            "required_mil": round(min(gap_mil, clr_chk), 3),
                        }
                    )

    net_metrics = [
        {
            "net": nets[k],
            "length_mil": lengths[k],
            "delta_from_longest_mil": round(lengths[k] - max_len, 3),
            "delta_from_target_mil": round(lengths[k] - target_length_resolved, 3)
            if target_length_resolved is not None
            else 0.0,
            "meander_added_mil": meander_added[k],
            "segment_count": max(0, len(lane_polylines[k]) - 1),
            "all_45deg": _is_polyline_octilinear(lane_polylines[k]),
        }
        for k in range(n_lanes)
    ]

    return {
        "mode": "bus_river",
        "layer_id": layer_id,
        "track_mil": round(track_mil, 3),
        "gap_mil": round(gap_mil, 3),
        "pitch_mil": round(lane_pitch, 3),
        "nets": nets,
        "tracks": tracks_out,
        "vias": [],
        "draw_pcb_patch": {"tracks": tracks_out},
        "net_metrics": net_metrics,
        "summary": {
            "net_count": n_lanes,
            "min_length_mil": min_len,
            "max_length_mil": max_len,
            "max_skew_mil": skew_bus,
            "target_length_mil": target_length_resolved,
            "min_lane_gap_mil": min_lane_gap_out,
            "collision_count": len(collisions),
            "all_45deg": all(m["all_45deg"] for m in net_metrics),
        },
        "collisions": collisions,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Ruler 5: Multi-Pair Tightly Coupled Differential Highway (`diff_bundle`)
# ---------------------------------------------------------------------------


def compute_diff_bundle(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Deterministically generate 2-12+ parallel tightly coupled differential pairs along a 45° highway."""
    if not isinstance(spec, Mapping):
        raise ValueError("diff_bundle spec must be a JSON object")

    waypoints = _resolve_waypoints(spec, "diff_bundle")
    layer_id = _resolve_layer_id(spec, "diff_bundle")
    track_mil = _pos_float(
        spec.get("track_mil") if spec.get("track_mil") is not None else spec.get("width_mil"),
        "track_mil",
    )
    pair_gap_mil = _pos_float(
        spec.get("pair_gap_mil") if spec.get("pair_gap_mil") is not None else spec.get("gap_mil"),
        "pair_gap_mil",
    )
    bundle_gap_mil = _pos_float(
        spec.get("bundle_gap_mil", max(3.0 * track_mil, pair_gap_mil * 2.5)),
        "bundle_gap_mil",
    )

    raw_pairs = spec.get("pairs")
    if not isinstance(raw_pairs, (list, tuple)) or not raw_pairs:
        raise ValueError("diff_bundle requires non-empty ordered 'pairs' list (e.g. [['P0','N0'], ['P1','N1']])")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    pairs: list[tuple[str, str]] = []
    inline_starts: list[tuple[tuple[float, float], tuple[float, float]] | None] = []
    inline_ends: list[tuple[tuple[float, float], tuple[float, float]] | None] = []
    seen_nets: set[str] = set()

    for idx_p, item in enumerate(raw_pairs):
        if isinstance(item, Mapping):
            pn = str(item.get("p_net") or item.get("pos") or item.get("p") or "").strip()
            nn = str(item.get("n_net") or item.get("neg") or item.get("n") or "").strip()
            sp = (
                _resolve_endpoint_ref_or_xy(item["p_start"], loaded_pcb, f"pairs[{idx_p}].p_start")
                if item.get("p_start") is not None
                else None
            )
            sn = (
                _resolve_endpoint_ref_or_xy(item["n_start"], loaded_pcb, f"pairs[{idx_p}].n_start")
                if item.get("n_start") is not None
                else None
            )
            ep = (
                _resolve_endpoint_ref_or_xy(item["p_end"], loaded_pcb, f"pairs[{idx_p}].p_end")
                if item.get("p_end") is not None
                else None
            )
            en = (
                _resolve_endpoint_ref_or_xy(item["n_end"], loaded_pcb, f"pairs[{idx_p}].n_end")
                if item.get("n_end") is not None
                else None
            )
            inline_starts.append((sp, sn) if (sp is not None and sn is not None) else None)
            inline_ends.append((ep, en) if (ep is not None and en is not None) else None)
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            pn, nn = str(item[0]).strip(), str(item[1]).strip()
            inline_starts.append(None)
            inline_ends.append(None)
        else:
            raise ValueError(f"pairs[{idx_p}] must be [p_net, n_net] or object, got {item!r}")
        if not pn or not nn or pn == nn:
            raise ValueError(f"pairs[{idx_p}] requires two distinct non-empty net names, got {[pn, nn]!r}")
        if pn in seen_nets or nn in seen_nets:
            raise ValueError(f"Duplicate net in diff_bundle pairs: {pn!r}/{nn!r}")
        seen_nets.add(pn)
        seen_nets.add(nn)
        pairs.append((pn, nn))

    m_pairs = len(pairs)

    def _resolve_pair_endpoints(
        key: str,
        inline_list: list[tuple[tuple[float, float], tuple[float, float]] | None],
    ) -> list[tuple[tuple[float, float], tuple[float, float]]] | None:
        raw_ep = spec.get(key)
        if raw_ep is None:
            if all(x is not None for x in inline_list):
                return [x for x in inline_list if x is not None]
            return None
        out_p: list[tuple[tuple[float, float], tuple[float, float]]] = []
        if isinstance(raw_ep, Mapping):
            for pn, nn in pairs:
                if pn not in raw_ep or nn not in raw_ep:
                    raise ValueError(f"diff_bundle '{key}' dict missing {pn!r} or {nn!r}")
                out_p.append(
                    (
                        _resolve_endpoint_ref_or_xy(raw_ep[pn], loaded_pcb, f"{key}[{pn!r}]"),
                        _resolve_endpoint_ref_or_xy(raw_ep[nn], loaded_pcb, f"{key}[{nn!r}]"),
                    )
                )
            return out_p
        if isinstance(raw_ep, (list, tuple)):
            if len(raw_ep) != m_pairs:
                raise ValueError(f"diff_bundle '{key}' length ({len(raw_ep)}) must match pairs ({m_pairs})")
            for idx_k, pair_ep in enumerate(raw_ep):
                if not isinstance(pair_ep, (list, tuple)) or len(pair_ep) != 2:
                    raise ValueError(f"diff_bundle '{key}[{idx_k}]' must be [p_endpoint, n_endpoint]")
                out_p.append(
                    (
                        _resolve_endpoint_ref_or_xy(pair_ep[0], loaded_pcb, f"{key}[{idx_k}][0]"),
                        _resolve_endpoint_ref_or_xy(pair_ep[1], loaded_pcb, f"{key}[{idx_k}][1]"),
                    )
                )
            return out_p
        raise ValueError(f"diff_bundle '{key}' must be list of [p, n] endpoints or {{net: endpoint}} dict")

    starts_pairs = _resolve_pair_endpoints("starts", inline_starts)
    ends_pairs = _resolve_pair_endpoints("ends", inline_ends)
    warnings: list[str] = []

    pair_pitch = track_mil + pair_gap_mil
    half_pair_pitch = 0.5 * pair_pitch
    bundle_pitch = 2.0 * track_mil + pair_gap_mil + bundle_gap_mil
    w_highway = (m_pairs - 1) * bundle_pitch + pair_pitch
    min_ch = (w_highway * (_SQRT2 - 1.0) + max(14.0, pair_pitch * 1.5)) / _SQRT2
    chamfer_90 = (
        _finite_float(spec["chamfer_90_mil"], "chamfer_90_mil")
        if spec.get("chamfer_90_mil") is not None
        else round(max(pair_pitch * 1.5, min_ch), 3)
    )
    cl_exp, seg_origins = _expand_90deg_chamfers(waypoints, chamfer_90)

    t0x, t0y, _ = _unit_vec(cl_exp[0], cl_exp[1])
    n0x, n0y = -t0y, t0x
    tex, tey, _ = _unit_vec(cl_exp[-2], cl_exp[-1])
    nex, ney = -tey, tex

    # Orient bundle order along initial normal to avoid pair crossings
    dir_sign = 1.0
    if m_pairs >= 2:
        mid_m = 0.5 * (m_pairs - 1)
        if starts_pairs is not None:
            corr = sum(
                (k - mid_m)
                * ((0.5 * (starts_pairs[k][0][0] + starts_pairs[k][1][0]) - cl_exp[0][0]) * n0x
                   + (0.5 * (starts_pairs[k][0][1] + starts_pairs[k][1][1]) - cl_exp[0][1]) * n0y)
                for k in range(m_pairs)
            )
            dir_sign = -1.0 if corr < 0.0 else 1.0
        elif ends_pairs is not None:
            corr = sum(
                (k - mid_m)
                * ((0.5 * (ends_pairs[k][0][0] + ends_pairs[k][1][0]) - cl_exp[-1][0]) * nex
                   + (0.5 * (ends_pairs[k][0][1] + ends_pairs[k][1][1]) - cl_exp[-1][1]) * ney)
                for k in range(m_pairs)
            )
            dir_sign = -1.0 if corr < 0.0 else 1.0

    # Per-pair center offset and per-pair P/N polarity sign aligned with physical endpoints
    pair_center_vs: list[float] = []
    p_signs: list[float] = []
    rail_nets: list[str] = []
    rail_vs: list[float] = []
    rail_starts: list[tuple[float, float]] = []
    rail_ends: list[tuple[float, float]] = []

    for k, (pn, nn) in enumerate(pairs):
        v_c = round(dir_sign * (k - 0.5 * (m_pairs - 1)) * bundle_pitch, 4)
        pair_center_vs.append(v_c)
        vote_s = 0.0
        vote_e = 0.0
        if starts_pairs is not None:
            ps, ns = starts_pairs[k]
            vote_s = (ps[0] - ns[0]) * n0x + (ps[1] - ns[1]) * n0y
        if ends_pairs is not None:
            pe, ne = ends_pairs[k]
            vote_e = (pe[0] - ne[0]) * nex + (pe[1] - ne[1]) * ney
        if vote_s * vote_e < -1.0:
            warnings.append(f"Pair {pn}/{nn}: endpoint polarity inversion detected between start and end.")
        p_sgn = (1.0 if vote_s > 0.0 else -1.0) if abs(vote_s) >= 0.1 else ((1.0 if vote_e > 0.0 else -1.0) if abs(vote_e) >= 0.1 else 1.0)
        p_signs.append(p_sgn)
        rail_nets.extend([pn, nn])
        rail_vs.extend([round(v_c + p_sgn * half_pair_pitch, 4), round(v_c - p_sgn * half_pair_pitch, 4)])
        if starts_pairs is not None:
            rail_starts.extend([starts_pairs[k][0], starts_pairs[k][1]])
        if ends_pairs is not None:
            rail_ends.extend([ends_pairs[k][0], ends_pairs[k][1]])

    n_rails = len(rail_nets)
    trunks = [_offset_polyline(cl_exp, rail_vs[r], warnings) for r in range(n_rails)]

    prefixes: list[list[tuple[float, float]]] = [[] for _ in range(n_rails)]
    if starts_pairs is not None:
        st_lims = [
            (trunks[r][1][0] - cl_exp[0][0]) * t0x + (trunks[r][1][1] - cl_exp[0][1]) * t0y
            for r in range(n_rails)
        ]
        s_fans, _ = _build_multi_lane_fan(
            rail_starts, rail_vs, cl_exp[0], t0x, t0y, n0x, n0y, st_lims, warnings, "BundleStart"
        )
        for r in range(n_rails):
            prefixes[r] = s_fans[r]
            trunks[r] = [s_fans[r][-1], *trunks[r][1:]]

    suffixes: list[list[tuple[float, float]]] = [[] for _ in range(n_rails)]
    if ends_pairs is not None:
        en_tx, en_ty, _ = _unit_vec(cl_exp[-1], cl_exp[-2])
        en_nx, en_ny = -en_ty, en_tx
        en_lims = [
            (trunks[r][-2][0] - cl_exp[-1][0]) * en_tx + (trunks[r][-2][1] - cl_exp[-1][1]) * en_ty
            for r in range(n_rails)
        ]
        e_fans, _ = _build_multi_lane_fan(
            rail_ends, [-v for v in rail_vs], cl_exp[-1], en_tx, en_ty, en_nx, en_ny, en_lims, warnings, "BundleEnd"
        )
        for r in range(n_rails):
            trunks[r][-1] = e_fans[r][-1]
            suffixes[r] = list(reversed(e_fans[r][:-1]))

    rail_polylines: list[list[tuple[float, float]]] = []
    rail_tags: list[list[int]] = []
    for r in range(n_rails):
        pre = prefixes[r][:-1] if prefixes[r] else []
        suf = suffixes[r]
        full = _dedup_polyline([*pre, *trunks[r], *suf])
        tags = ([-2] * len(pre)) + list(seg_origins) + ([-3] * len(suf))
        rail_polylines.append(full)
        rail_tags.append(tags)

    # Optional intra-pair phase compensation (`phase_comp`), strictly staying inside inter-pair budget!
    raw_pc = spec.get("phase_comp", True)
    pc_enabled = bool(raw_pc) if not isinstance(raw_pc, Mapping) else bool(raw_pc.get("enabled", True))
    max_skew_mil = _finite_float(
        raw_pc.get("max_skew_mil", spec.get("max_skew_mil", 5.0)) if isinstance(raw_pc, Mapping) else spec.get("max_skew_mil", 5.0),
        "max_skew_mil",
    )
    clr_chk = _finite_float(
        spec.get(
            "clearance_mil",
            4.0 if (loaded_pcb is not None and len(active_copper_layers(loaded_pcb)) >= 6) else 5.5,
        ),
        "clearance_mil",
    )
    min_v_all = min(rail_vs)
    max_v_all = max(rail_vs)
    phase_comp_added = [0.0] * m_pairs

    if pc_enabled:
        for k in range(m_pairs):
            rp_idx, rn_idx = 2 * k, 2 * k + 1
            lp_k = _polyline_length(rail_polylines[rp_idx])
            ln_k = _polyline_length(rail_polylines[rn_idx])
            skew_k = abs(lp_k - ln_k)
            if skew_k <= max_skew_mil + 1e-3:
                continue
            short_r = rp_idx if lp_k < ln_k else rn_idx
            outward_sgn = p_signs[k] if short_r == rp_idx else -p_signs[k]
            v_short = rail_vs[short_r]
            is_outer_boundary = (outward_sgn > 0 and v_short >= max_v_all - 0.1) or (
                outward_sgn < 0 and v_short <= min_v_all + 0.1
            )
            if is_outer_boundary:
                safe_amp = _pos_float(
                    raw_pc.get("meander_amplitude_mil", max(20.0, 2.5 * pair_pitch))
                    if isinstance(raw_pc, Mapping)
                    else max(20.0, 2.5 * pair_pitch),
                    "phase_comp.meander_amplitude_mil",
                )
            else:
                # Strictly stay inside inter-pair isolation corridor so adjacent pairs never collide!
                safe_amp = max(0.0, bundle_gap_mil - max(clr_chk, pair_gap_mil) - 1.0)
            if safe_amp < 2.5:
                warnings.append(
                    f"Pair {pairs[k][0]}/{pairs[k][1]} needs {skew_k:.1f} mil phase comp but interior "
                    f"bundle_gap_mil ({bundle_gap_mil:.1f}) leaves only {safe_amp:.1f} mil safe amplitude."
                )
                continue
            pts_s = rail_polylines[short_r]
            tags_s = rail_tags[short_r]
            n_segs = len(pts_s) - 1
            cands = [i for i in range(n_segs) if i < len(tags_s) and tags_s[i] >= 0] or list(range(n_segs))
            best_seg = max(cands, key=lambda i: _dist(pts_s[i], pts_s[i + 1]))
            seg_len_b = _dist(pts_s[best_seg], pts_s[best_seg + 1])
            # Stagger opposing interior waves into disjoint longitudinal halves of the shared inter-pair corridor!
            s_win: tuple[float, float] | None = None
            if not is_outer_boundary and seg_len_b >= 120.0:
                gap_mid = max(16.0, track_mil + clr_chk + 4.0)
                if outward_sgn > 0.0:
                    s_win = (max(12.0, track_mil + pair_gap_mil), 0.5 * seg_len_b - 0.5 * gap_mid)
                else:
                    s_win = (0.5 * seg_len_b + 0.5 * gap_mid, seg_len_b - max(12.0, track_mil + pair_gap_mil))
            new_pts, added_p = _insert_unilateral_phase_meander(
                pts_s,
                best_seg,
                skew_k,
                outward_sgn,
                track_mil,
                pair_gap_mil,
                safe_amp,
                max(28.0, 3.5 * pair_pitch),
                warnings,
                max_skew_mil=max_skew_mil,
                s_window=s_win,
            )
            rail_polylines[short_r] = new_pts
            phase_comp_added[k] = round(added_p, 3)

    rail_polylines = [_collapse_collinear(rp) for rp in rail_polylines]

    tracks_out = [
        {
            "net": rail_nets[r],
            "layer_id": layer_id,
            "width_mil": round(track_mil, 3),
            "points_mil": [[p[0], p[1]] for p in rail_polylines[r]],
        }
        for r in range(n_rails)
    ]

    # Companion GND return vias flanking full highway (+ optional inter-pair vias if space permits)
    vias_out: list[dict[str, Any]] = []
    rv_raw = spec.get("return_vias")
    if rv_raw:
        rv_cfg = dict(rv_raw) if isinstance(rv_raw, Mapping) else {"at": ["start", "end"], "sides": "both"}
        is_6plus = loaded_pcb is not None and len(active_copper_layers(loaded_pcb)) >= 6
        rv_od = _pos_float(rv_cfg.get("od_mil", 14.0 if is_6plus else 24.2), "return_vias.od_mil")
        rv_drill = _pos_float(rv_cfg.get("drill_mil", 8.0 if is_6plus else 12.1), "return_vias.drill_mil")
        half_hw = 0.5 * w_highway
        default_off = round(half_hw + 0.5 * track_mil + 0.5 * rv_od + max(clr_chk, 6.0) + 2.0, 2)
        rv_cfg.setdefault("offset_mil", default_off)
        # Anchor start/end return vias cleanly past any fan-in / fan-out flare onto the parallel trunk neck
        rv_cl = list(cl_exp)
        if starts_pairs is not None and len(rv_cl) >= 2:
            seg0_len = math.hypot(rv_cl[1][0] - rv_cl[0][0], rv_cl[1][1] - rv_cl[0][1])
            start_merge_s = max(
                0.0,
                max(
                    (trunks[r][0][0] - cl_exp[0][0]) * t0x + (trunks[r][0][1] - cl_exp[0][1]) * t0y
                    for r in range(n_rails)
                ),
            )
            s_shift = min(start_merge_s + 0.5 * rv_od + clr_chk + 6.0, 0.4 * seg0_len)
            if s_shift > 0.5:
                rv_cl[0] = (round(cl_exp[0][0] + s_shift * t0x, 3), round(cl_exp[0][1] + s_shift * t0y, 3))
        if ends_pairs is not None and len(rv_cl) >= 2:
            sege_len = math.hypot(rv_cl[-1][0] - rv_cl[-2][0], rv_cl[-1][1] - rv_cl[-2][1])
            end_merge_s = max(
                0.0,
                max(
                    (cl_exp[-1][0] - trunks[r][-1][0]) * tex + (cl_exp[-1][1] - trunks[r][-1][1]) * tey
                    for r in range(n_rails)
                ),
            )
            e_shift = min(end_merge_s + 0.5 * rv_od + clr_chk + 6.0, 0.4 * sege_len)
            if e_shift > 0.5:
                rv_cl[-1] = (round(cl_exp[-1][0] - e_shift * tex, 3), round(cl_exp[-1][1] - e_shift * tey, 3))
        vias_out = _build_return_vias(rv_cfg, rv_cl, track_mil, pair_gap_mil, loaded_pcb, warnings)
        if rv_cfg.get("between_pairs") and m_pairs >= 2:
            if bundle_gap_mil >= rv_od + 2.0 * clr_chk + 1.0:
                rv_net = str(rv_cfg.get("net") or "GND").strip()
                at_list = rv_cfg.get("at") or ["start", "end"]
                if not isinstance(at_list, (list, tuple)):
                    at_list = [at_list]
                seen_rv = {(v["net"], v["pos_mil"][0], v["pos_mil"][1]) for v in vias_out}
                for at_v in at_list:
                    if at_v == "start":
                        anc = rv_cl[0]
                        ax_n, ay_n = n0x, n0y
                    elif at_v == "end":
                        anc = rv_cl[-1]
                        ax_n, ay_n = nex, ney
                    else:
                        continue
                    for k in range(m_pairs - 1):
                        v_mid = 0.5 * (pair_center_vs[k] + pair_center_vs[k + 1])
                        vx = round(anc[0] + v_mid * ax_n, 3)
                        vy = round(anc[1] + v_mid * ay_n, 3)
                        key = (rv_net, vx, vy)
                        if key not in seen_rv:
                            seen_rv.add(key)
                            vias_out.append(
                                {"net": rv_net, "pos_mil": [vx, vy], "od_mil": round(rv_od, 3), "drill_mil": round(rv_drill, 3)}
                            )
            else:
                warnings.append(
                    f"return_vias.between_pairs skipped: bundle_gap_mil ({bundle_gap_mil:.1f}) < "
                    f"via_od + 2*clearance ({rv_od + 2.0 * clr_chk:.1f} mil)."
                )

    # Quantitative per-pair coupling, intra-pair skew, inter-pair skew & inter-pair minimum gap
    pair_metrics: list[dict[str, Any]] = []
    pair_avg_lens: list[float] = []
    for k, (pn, nn) in enumerate(pairs):
        p_pts = rail_polylines[2 * k]
        n_pts = rail_polylines[2 * k + 1]
        p_len = round(_polyline_length(p_pts), 3)
        n_len = round(_polyline_length(n_pts), 3)
        intra_skew = round(abs(p_len - n_len), 3)
        min_pn = _polylines_min_edge_gap(p_pts, n_pts, track_mil)
        p_objs = [
            PcbTrack(f"db_{k}_p_{i}", pn, layer_id, a[0], a[1], b[0], b[1], track_mil)
            for i, (a, b) in enumerate(zip(p_pts, p_pts[1:], strict=False))
        ]
        n_objs = [
            PcbTrack(f"db_{k}_n_{i}", nn, layer_id, a[0], a[1], b[0], b[1], track_mil)
            for i, (a, b) in enumerate(zip(n_pts, n_pts[1:], strict=False))
        ]
        p_anc = [
            PcbPad(f"P{i}", f"ap_{k}_{i}", pn, layer_id, pt[0], pt[1], track_mil, track_mil)
            for i, pt in enumerate([p_pts[0], p_pts[-1]])
        ]
        n_anc = [
            PcbPad(f"N{i}", f"an_{k}_{i}", nn, layer_id, pt[0], pt[1], track_mil, track_mil)
            for i, pt in enumerate([n_pts[0], n_pts[-1]])
        ]
        cm = compute_diff_pair_coupling_metrics(
            p_objs, n_objs, [], [], p_anc, n_anc, width_mil=track_mil, gap_mil=pair_gap_mil, max_skew_mil=max_skew_mil
        )
        pair_avg_lens.append(0.5 * (p_len + n_len))
        pair_metrics.append(
            {
                "pair": [pn, nn],
                "p_len_mil": p_len,
                "n_len_mil": n_len,
                "intra_skew_mil": intra_skew,
                "coupled_ratio_pct": float(cm["coupling_pct"]),
                "min_pn_gap_mil": min_pn,
                "sawtooth_micro_segs": int(cm["sawtooth_micro_segs"]),
                "phase_comp_mil": phase_comp_added[k],
            }
        )

    min_inter_gap = math.inf
    for i in range(m_pairs):
        for j in range(i + 1, m_pairs):
            for ri in (2 * i, 2 * i + 1):
                for rj in (2 * j, 2 * j + 1):
                    g = _polylines_min_edge_gap(rail_polylines[ri], rail_polylines[rj], track_mil)
                    if g < min_inter_gap:
                        min_inter_gap = g
    min_inter_gap_out = round(min_inter_gap, 3) if math.isfinite(min_inter_gap) else round(bundle_gap_mil, 3)

    slot_clr = _finite_float(spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL), "slot_clearance_mil")
    edge_clr = _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil") if spec.get("edge_clearance_mil") is not None else None
    collisions: list[dict[str, Any]] = []
    if loaded_pcb is not None:
        collisions = _check_geometry_collisions(
            loaded_pcb,
            tracks_out,
            vias_out,
            clearance_mil=clr_chk,
            slot_clearance_mil=slot_clr,
            edge_clearance_mil=edge_clr,
            ignore_nets=seen_nets,
            check_self_tracks=True,
        )
    else:
        for i in range(n_rails):
            for j in range(i + 1, n_rails):
                req_g = pair_gap_mil if (i // 2 == j // 2) else min(bundle_gap_mil, clr_chk)
                g_ij = _polylines_min_edge_gap(rail_polylines[i], rail_polylines[j], track_mil)
                if g_ij < req_g - 0.15:
                    collisions.append(
                        {
                            "kind": "generated_track_track",
                            "nets": [rail_nets[i], rail_nets[j]],
                            "layer_id": layer_id,
                            "gap_mil": g_ij,
                            "required_mil": round(req_g, 3),
                        }
                    )

    avg_c = round(sum(pm["coupled_ratio_pct"] for pm in pair_metrics) / m_pairs, 1)
    min_c = round(min(pm["coupled_ratio_pct"] for pm in pair_metrics), 1)
    max_intra = round(max(pm["intra_skew_mil"] for pm in pair_metrics), 3)
    inter_skew = round(max(pair_avg_lens) - min(pair_avg_lens), 3) if pair_avg_lens else 0.0

    return {
        "mode": "diff_bundle",
        "layer_id": layer_id,
        "track_mil": round(track_mil, 3),
        "pair_gap_mil": round(pair_gap_mil, 3),
        "bundle_gap_mil": round(bundle_gap_mil, 3),
        "pairs": [list(p) for p in pairs],
        "tracks": tracks_out,
        "vias": vias_out,
        "draw_pcb_patch": {"tracks": tracks_out, "vias": vias_out},
        "pair_metrics": pair_metrics,
        "summary": {
            "pair_count": m_pairs,
            "avg_coupling_pct": avg_c,
            "min_coupling_pct": min_c,
            "max_intra_skew_mil": max_intra,
            "inter_pair_skew_mil": inter_skew,
            "min_inter_pair_gap_mil": min_inter_gap_out,
            "collision_count": len(collisions),
        },
        "collisions": collisions,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Ruler 6a: Deterministic Compass Power / Decoupling Fanout (`power_fanout`)
# ---------------------------------------------------------------------------

_COMPASS_VECTORS: dict[str, tuple[float, float]] = {
    "N": (0.0, 1.0),
    "S": (0.0, -1.0),
    "E": (1.0, 0.0),
    "W": (-1.0, 0.0),
    "NE": (1.0 / _SQRT2, 1.0 / _SQRT2),
    "NW": (-1.0 / _SQRT2, 1.0 / _SQRT2),
    "SE": (1.0 / _SQRT2, -1.0 / _SQRT2),
    "SW": (-1.0 / _SQRT2, -1.0 / _SQRT2),
}
_COMPASS_ORDER: tuple[str, ...] = ("N", "S", "E", "W", "NE", "NW", "SE", "SW")


def compute_power_fanout(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Deterministic short compass fanout for decoupling / power / GND pads (ZERO maze search)."""
    if not isinstance(spec, Mapping):
        raise ValueError("power_fanout spec must be a JSON object")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    if loaded_pcb is None:
        raise ValueError("power_fanout requires --path / project_path (or ParsedPcb)")

    raw_pins = spec.get("pins")
    if not isinstance(raw_pins, (list, tuple)) or not raw_pins:
        raise ValueError("power_fanout requires non-empty 'pins' list")

    is_6plus = len(active_copper_layers(loaded_pcb)) >= 6
    def_od = _pos_float(spec.get("via_od_mil", 14.0 if is_6plus else 24.2), "via_od_mil")
    def_drill = _pos_float(spec.get("via_drill_mil", 8.0 if is_6plus else 12.1), "via_drill_mil")
    if def_drill >= def_od:
        raise ValueError(f"via_drill_mil ({def_drill}) must be < via_od_mil ({def_od})")
    def_stub_w = _pos_float(spec.get("stub_width_mil", 8.0 if is_6plus else 12.0), "stub_width_mil")
    def_offset = (
        _pos_float(spec["offset_mil"], "offset_mil")
        if spec.get("offset_mil") is not None
        else None
    )
    clr = _finite_float(spec.get("clearance_mil", 4.0 if is_6plus else 5.5), "clearance_mil")
    slot_clr = _finite_float(spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL), "slot_clearance_mil")
    edge_clr = _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil") if spec.get("edge_clearance_mil") is not None else None
    min_hole_gap = _finite_float(spec.get("min_hole_gap_mil", 8.0), "min_hole_gap_mil")
    enforce_p4_dam = bool(spec.get("enforce_p4_dam", True))
    p4_passive_dam = _finite_float(spec.get("p4_passive_dam_mil", 5.8), "p4_passive_dam_mil")
    p4_smd_dam = _finite_float(spec.get("p4_smd_dam_mil", 3.8), "p4_smd_dam_mil")

    obs_index = _BoardObstacleIndex(loaded_pcb)
    tracks_out: list[dict[str, Any]] = []
    vias_out: list[dict[str, Any]] = []
    placed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    warnings: list[str] = []

    def _batch_conflicts(
        net: str,
        lid: int,
        px: float,
        py: float,
        vx: float,
        vy: float,
        od: float,
        drill: float,
        stub_w: float,
    ) -> list[dict[str, Any]]:
        net_u = net.upper()
        vr, hr, hw = 0.5 * od, 0.5 * drill, 0.5 * stub_w
        hits: list[dict[str, Any]] = []
        for pv in vias_out:
            pnet_u = str(pv["net"]).upper()
            pvx, pvy = float(pv["pos_mil"][0]), float(pv["pos_mil"][1])
            pvr, phr = 0.5 * float(pv["od_mil"]), 0.5 * float(pv["drill_mil"])
            dc = math.hypot(vx - pvx, vy - pvy)
            wall = dc - hr - phr
            cu = dc - vr - pvr
            if wall < min_hole_gap - 0.05 or (pnet_u != net_u and cu < clr - 0.05):
                hits.append(
                    {
                        "kind": "batch_via_via",
                        "obstacle": f"BATCH_VIA({pv['net']})@{pvx:.1f},{pvy:.1f}",
                        "gap_mil": round(min(cu, wall), 3),
                    }
                )
            if pnet_u != net_u:
                g_st = _seg_to_point_dist(px, py, vx, vy, pvx, pvy) - hw - pvr
                if g_st < clr - 0.05:
                    hits.append(
                        {
                            "kind": "batch_stub_via",
                            "obstacle": f"BATCH_VIA({pv['net']})@{pvx:.1f},{pvy:.1f}",
                            "gap_mil": round(g_st, 3),
                        }
                    )
        for pt in tracks_out:
            tnet_u = str(pt["net"]).upper()
            if tnet_u == net_u:
                continue
            thw = 0.5 * float(pt["width_mil"])
            a, b = pt["points_mil"][0], pt["points_mil"][1]
            g_vt = _seg_to_point_dist(float(a[0]), float(a[1]), float(b[0]), float(b[1]), vx, vy) - vr - thw
            if g_vt < clr - 0.05:
                hits.append({"kind": "batch_via_stub", "obstacle": f"BATCH_STUB({pt['net']})", "gap_mil": round(g_vt, 3)})
            if int(pt["layer_id"]) == lid:
                g_tt = _seg_seg_dist(px, py, vx, vy, float(a[0]), float(a[1]), float(b[0]), float(b[1])) - hw - thw
                if g_tt < clr - 0.05:
                    hits.append({"kind": "batch_stub_stub", "obstacle": f"BATCH_STUB({pt['net']})", "gap_mil": round(g_tt, 3)})
        return hits

    for idx_pin, item in enumerate(raw_pins):
        if not isinstance(item, Mapping):
            raise ValueError(f"power_fanout pins[{idx_pin}] must be an object")
        ref = str(item.get("ref") or "").strip()
        pin = str(item.get("pin") or "").strip()
        if not ref or not pin:
            raise ValueError(f"power_fanout pins[{idx_pin}] requires 'ref' and 'pin'")
        comp = loaded_pcb.components.get(ref)
        if comp is None:
            raise ValueError(f"power_fanout pins[{idx_pin}]: unknown component {ref!r}")
        pad_matches = [p for p in comp.pads if str(p.num) == pin]
        if not pad_matches:
            raise ValueError(f"power_fanout pins[{idx_pin}]: unknown pin {pin!r} on {ref!r}")
        pad = pad_matches[0]
        pad_net = (pad.net or "").strip()
        req_net = str(item.get("net") or pad_net).strip()
        if not req_net:
            raise ValueError(f"power_fanout pins[{idx_pin}] ({ref}.{pin}) has no net")
        if pad_net and req_net.upper() != pad_net.upper():
            raise ValueError(
                f"power_fanout pins[{idx_pin}] ({ref}.{pin}): requested net {req_net!r} mismatches PCB pad net {pad_net!r}"
            )
        eff_net = pad_net or req_net
        lid = int(item.get("layer_id", pad.layer_id if pad.layer_id in (1, 2) else comp.layer_id))
        od = _pos_float(item.get("via_od_mil", def_od), f"pins[{idx_pin}].via_od_mil")
        drill = _pos_float(item.get("via_drill_mil", def_drill), f"pins[{idx_pin}].via_drill_mil")
        if drill >= od:
            raise ValueError(f"pins[{idx_pin}]: via_drill_mil ({drill}) must be < via_od_mil ({od})")
        stub_w = _pos_float(item.get("stub_width_mil", def_stub_w), f"pins[{idx_pin}].stub_width_mil")

        if item.get("offset_mil") is not None:
            off_mil = _pos_float(item["offset_mil"], f"pins[{idx_pin}].offset_mil")
        elif def_offset is not None:
            off_mil = def_offset
        else:
            min_dam_auto = max(clr, p4_passive_dam + 0.4) if enforce_p4_dam else max(clr, 5.0)
            off_mil = round(max(24.0, 0.5 * max(pad.width, pad.height) + 0.5 * od + min_dam_auto), 2)

        raw_dir = str(item.get("dir") or "auto_clear").strip().upper()
        if raw_dir == "AUTO_CLEAR":
            try_dirs = list(_COMPASS_ORDER)
        elif raw_dir in _COMPASS_VECTORS:
            try_dirs = [raw_dir]
        else:
            raise ValueError(
                f"pins[{idx_pin}].dir must be 'auto_clear' or one of {list(_COMPASS_ORDER)}, got {raw_dir!r}"
            )

        px, py = round(float(pad.x), 3), round(float(pad.y), 3)
        chosen: tuple[str, float, float, float] | None = None
        reasons: list[dict[str, Any]] = []

        for dname in try_dirs:
            ux, uy = _COMPASS_VECTORS[dname]
            vx = round(px + ux * off_mil, 3)
            vy = round(py + uy * off_mil, 3)
            hits_v = obs_index.check_via(
                eff_net,
                vx,
                vy,
                od,
                drill,
                clearance_mil=clr,
                slot_clearance_mil=slot_clr,
                edge_clearance_mil=edge_clr,
                min_hole_gap_mil=min_hole_gap,
                enforce_p4_dam=enforce_p4_dam,
                p4_passive_dam_mil=p4_passive_dam,
                p4_smd_dam_mil=p4_smd_dam,
                stop_on_first=True,
            )
            hits_t = (
                []
                if hits_v
                else obs_index.check_segment(
                    eff_net,
                    lid,
                    px,
                    py,
                    vx,
                    vy,
                    stub_w,
                    clearance_mil=clr,
                    slot_clearance_mil=slot_clr,
                    edge_clearance_mil=edge_clr,
                    stop_on_first=True,
                )
            )
            hits_b = [] if (hits_v or hits_t) else _batch_conflicts(eff_net, lid, px, py, vx, vy, od, drill, stub_w)
            all_h = hits_v or hits_t or hits_b
            if not all_h:
                # Deterministic preference: cardinal directions beat diagonals, break ties by clearance margin
                clr_margin = obs_index.min_segment_clearance(eff_net, lid, px, py, vx, vy, stub_w, search_radius_mil=30.0)
                is_card = 1 if dname in {"N", "S", "E", "W"} else 0
                score = (is_card, clr_margin)
                if chosen is None or score > (1 if chosen[0] in {"N", "S", "E", "W"} else 0, chosen[3]):
                    chosen = (dname, vx, vy, clr_margin)
                if raw_dir != "AUTO_CLEAR":
                    break
            else:
                h0 = all_h[0]
                reasons.append(
                    {
                        "dir": dname,
                        "candidate_via_mil": [vx, vy],
                        "kind": h0.get("kind"),
                        "obstacle": h0.get("obstacle"),
                        "gap_mil": h0.get("gap_mil"),
                    }
                )

        if chosen is not None:
            dname, vx, vy, _m = chosen
            vias_out.append({"net": eff_net, "pos_mil": [vx, vy], "od_mil": round(od, 3), "drill_mil": round(drill, 3)})
            tracks_out.append(
                {
                    "net": eff_net,
                    "layer_id": lid,
                    "width_mil": round(stub_w, 3),
                    "points_mil": [[px, py], [vx, vy]],
                }
            )
            placed.append(
                {
                    "ref": ref,
                    "pin": pin,
                    "net": eff_net,
                    "dir": dname,
                    "layer_id": lid,
                    "pad_mil": [px, py],
                    "via_mil": [vx, vy],
                    "stub_len_mil": round(_dist((px, py), (vx, vy)), 3),
                }
            )
        else:
            blocked.append(
                {
                    "ref": ref,
                    "pin": pin,
                    "net": eff_net,
                    "requested_dir": raw_dir,
                    "offset_mil": round(off_mil, 3),
                    "pad_mil": [px, py],
                    "reasons": reasons,
                }
            )

    return {
        "mode": "power_fanout",
        "tracks": tracks_out,
        "vias": vias_out,
        "draw_pcb_patch": {"tracks": tracks_out, "vias": vias_out},
        "placed": placed,
        "blocked": blocked,
        "summary": {
            "requested_count": len(raw_pins),
            "placed_count": len(placed),
            "blocked_count": len(blocked),
            "collision_count": 0,
        },
        "collisions": [],
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Ruler 6b: Deterministic Shielding Ground Via Fence (`via_fence`)
# ---------------------------------------------------------------------------


def _sample_polyline_at_pitch(
    pts: Sequence[tuple[float, float]],
    pitch_mil: float,
    *,
    closed: bool = False,
) -> list[tuple[float, float]]:
    """Deterministically sample points at arc-length intervals `pitch_mil` along a polyline or closed polygon."""
    if len(pts) < 2:
        return list(pts)
    work = [*pts, pts[0]] if (closed and _dist(pts[0], pts[-1]) > 0.1) else list(pts)
    out: list[tuple[float, float]] = [work[0]]
    carry = 0.0
    for a, b in zip(work, work[1:], strict=False):
        ux, uy, seg_len = _unit_vec(a, b)
        if seg_len <= 1e-6:
            continue
        pos = pitch_mil - carry
        while pos <= seg_len + 1e-6:
            cand = (round(a[0] + ux * pos, 3), round(a[1] + uy * pos, 3))
            if not (closed and _dist(cand, work[0]) < 0.75 * pitch_mil):
                out.append(cand)
            pos += pitch_mil
        carry = seg_len - (pos - pitch_mil)
    return out


def compute_via_fence(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Deterministically generate a coplanar / along-trace / perimeter shielding via fence."""
    if not isinstance(spec, Mapping):
        raise ValueError("via_fence spec must be a JSON object")

    raw_poly = spec.get("polygon")
    raw_path = spec.get("path") if spec.get("path") is not None else (spec.get("waypoints") or spec.get("polyline"))
    if raw_poly is not None and raw_path is not None:
        raise ValueError("via_fence: specify either 'path'/'waypoints' or 'polygon', not both")
    if raw_poly is not None:
        if not isinstance(raw_poly, (list, tuple)) or len(raw_poly) < 3:
            raise ValueError("via_fence 'polygon' requires at least 3 [x, y] vertices")
        base_pts = _dedup_polyline([_pt2(p, f"polygon[{i}]") for i, p in enumerate(raw_poly)])
        closed = True
    elif raw_path is not None:
        if not isinstance(raw_path, (list, tuple)) or len(raw_path) < 2:
            raise ValueError("via_fence 'path' requires at least 2 [x, y] vertices")
        base_pts = _dedup_polyline([_pt2(p, f"path[{i}]") for i, p in enumerate(raw_path)])
        closed = False
    else:
        raise ValueError("via_fence requires 'path'/'waypoints' or 'polygon'")

    net = str(spec.get("net") or "GND").strip()
    if not net:
        raise ValueError("via_fence requires non-empty 'net'")
    pitch_mil = _pos_float(spec.get("pitch_mil"), "pitch_mil")
    offset_mil = _finite_float(spec.get("offset_mil", 0.0), "offset_mil")
    if offset_mil < 0.0:
        raise ValueError("via_fence offset_mil must be >= 0")

    raw_side = str(spec.get("side") or ("both" if offset_mil > 0.0 else "center")).strip().lower()
    if raw_side not in {"left", "right", "both", "center"}:
        raise ValueError(f"via_fence side must be 'left', 'right', 'both', or 'center'; got {raw_side!r}")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    is_6plus = loaded_pcb is not None and len(active_copper_layers(loaded_pcb)) >= 6
    od = _pos_float(spec.get("via_od_mil", 14.0 if is_6plus else 24.2), "via_od_mil")
    drill = _pos_float(spec.get("via_drill_mil", 8.0 if is_6plus else 12.1), "via_drill_mil")
    if drill >= od:
        raise ValueError(f"via_fence drill_mil ({drill}) must be < via_od_mil ({od})")
    clr = _finite_float(spec.get("clearance_mil", 4.0 if is_6plus else 5.5), "clearance_mil")
    slot_clr = _finite_float(spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL), "slot_clearance_mil")
    edge_clr = _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil") if spec.get("edge_clearance_mil") is not None else None
    enforce_p4_dam = bool(spec.get("enforce_p4_dam", True))
    p4_passive_dam = _finite_float(spec.get("p4_passive_dam_mil", 5.8), "p4_passive_dam_mil")
    p4_smd_dam = _finite_float(spec.get("p4_smd_dam_mil", 3.8), "p4_smd_dam_mil")
    min_same_sep = _pos_float(
        spec.get("min_same_net_pitch_mil", max(od + 4.0, drill + 8.5, min(pitch_mil * 0.75, od + 6.0))),
        "min_same_net_pitch_mil",
    )

    warnings: list[str] = []
    side_specs: list[tuple[str, float]] = []
    if raw_side == "center" or offset_mil <= 1e-6:
        side_specs = [("center", 0.0)]
    elif raw_side == "left":
        side_specs = [("left", offset_mil)]
    elif raw_side == "right":
        side_specs = [("right", -offset_mil)]
    else:
        side_specs = [("left", offset_mil), ("right", -offset_mil)]

    obs_index = _BoardObstacleIndex(loaded_pcb) if loaded_pcb is not None else None
    vias_out: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    candidates_total = 0

    for s_label, s_off in side_specs:
        if abs(s_off) <= 1e-6:
            rail_pts = base_pts
        elif closed:
            ring_closed = [*base_pts, base_pts[0], base_pts[1]]
            off_ring = _offset_polyline(ring_closed, s_off, warnings)
            rail_pts = off_ring[1:-1] if len(off_ring) >= 4 else base_pts
        else:
            rail_pts = _offset_polyline(base_pts, s_off, warnings)

        samples = _sample_polyline_at_pitch(rail_pts, pitch_mil, closed=closed)
        for vx, vy in samples:
            candidates_total += 1
            # Check spacing vs already placed fence vias
            too_close = next(
                (pv for pv in vias_out if math.hypot(vx - pv["pos_mil"][0], vy - pv["pos_mil"][1]) < min_same_sep - 0.05),
                None,
            )
            if too_close is not None:
                skipped.append(
                    {
                        "pos_mil": [vx, vy],
                        "side": s_label,
                        "reason": "too_close_to_fence_via",
                        "obstacle": f"FENCE_VIA@{too_close['pos_mil'][0]:.1f},{too_close['pos_mil'][1]:.1f}",
                        "gap_mil": round(math.hypot(vx - too_close["pos_mil"][0], vy - too_close["pos_mil"][1]) - od, 3),
                    }
                )
                continue

            if obs_index is not None:
                hits = obs_index.check_via(
                    net,
                    vx,
                    vy,
                    od,
                    drill,
                    clearance_mil=clr,
                    slot_clearance_mil=slot_clr,
                    edge_clearance_mil=edge_clr,
                    enforce_p4_dam=enforce_p4_dam,
                    p4_passive_dam_mil=p4_passive_dam,
                    p4_smd_dam_mil=p4_smd_dam,
                    stop_on_first=True,
                )
                if hits:
                    h0 = hits[0]
                    skipped.append(
                        {
                            "pos_mil": [vx, vy],
                            "side": s_label,
                            "reason": h0.get("kind"),
                            "obstacle": h0.get("obstacle"),
                            "gap_mil": h0.get("gap_mil"),
                        }
                    )
                    continue

            vias_out.append({"net": net, "pos_mil": [vx, vy], "od_mil": round(od, 3), "drill_mil": round(drill, 3)})

    return {
        "mode": "via_fence",
        "net": net,
        "pitch_mil": round(pitch_mil, 3),
        "offset_mil": round(offset_mil, 3),
        "side": raw_side,
        "closed_polygon": closed,
        "tracks": [],
        "vias": vias_out,
        "draw_pcb_patch": {"vias": vias_out},
        "skipped": skipped,
        "summary": {
            "candidates_count": candidates_total,
            "placed_count": len(vias_out),
            "skipped_count": len(skipped),
            "collision_count": 0,
        },
        "collisions": [],
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Ruler 7: Pure Geometric 45° Smoothing & De-Staircasing (`gloss` — ZERO Rerouting!)
# ---------------------------------------------------------------------------


def _octilinear_chord_candidates(
    a: tuple[float, float],
    b: tuple[float, float],
) -> list[list[tuple[float, float]]]:
    """Return 1 or 2 canonical exact 0°/45°/90° chords connecting `a` to `b` with 135° bend."""
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    adx, ady = abs(dx), abs(dy)
    if adx <= 0.05 or ady <= 0.05 or abs(adx - ady) <= 0.05:
        return [[a, b]]
    d = min(adx, ady)
    sx = 1.0 if dx > 0.0 else -1.0
    sy = 1.0 if dy > 0.0 else -1.0
    m1 = (round(a[0] + sx * d, 3), round(a[1] + sy * d, 3))
    m2 = (round(b[0] - sx * d, 3), round(b[1] - sy * d, 3))
    return [[a, m1, b], [a, m2, b]]


def _chain_has_self_hit(
    pts: Sequence[tuple[float, float]],
    width_mil: float,
) -> bool:
    """Return True if non-adjacent segments of `pts` intersect or fold back onto each other."""
    n = len(pts) - 1
    for i in range(n):
        a1, a2 = pts[i], pts[i + 1]
        for j in range(i + 2, n):
            b1, b2 = pts[j], pts[j + 1]
            if _seg_seg_dist(a1[0], a1[1], a2[0], a2[1], b1[0], b1[1], b2[0], b2[1]) < width_mil * 0.5:
                return True
    return False


def compute_gloss(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Pure geometric 45° smoothing & sub-10mil staircase cleanup (ZERO rerouting, ZERO topology change)."""
    if not isinstance(spec, Mapping):
        raise ValueError("gloss spec must be a JSON object")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    if loaded_pcb is None:
        raise ValueError("gloss requires --path / project_path (or ParsedPcb)")

    raw_nets = spec.get("nets")
    all_sig = bool(spec.get("all_signal", False))
    if raw_nets is not None:
        if not isinstance(raw_nets, (list, tuple)) or not raw_nets:
            raise ValueError("gloss 'nets' must be a non-empty list of net names")
        target_nets_u = {str(n).strip().upper() for n in raw_nets if str(n).strip()}
    elif all_sig:
        pwr_re = re.compile(r"^(?:GND|AGND|PGND|DGND|VSS|VDD|VCC|VBUS|VSYS|VBAT|PWR)", re.IGNORECASE)
        target_nets_u = {t.net.upper() for t in loaded_pcb.tracks if t.net and not pwr_re.match(t.net)}
    else:
        raise ValueError("gloss requires explicit 'nets' list (or all_signal=true)")

    raw_layers = spec.get("layers")
    target_layers: set[int] | None = None
    if raw_layers is not None:
        if isinstance(raw_layers, int):
            target_layers = {int(raw_layers)}
        elif isinstance(raw_layers, (list, tuple)):
            target_layers = {int(x) for x in raw_layers}
        else:
            raise ValueError("gloss 'layers' must be a list of copper layer IDs")

    is_6plus = len(active_copper_layers(loaded_pcb)) >= 6
    clr = _finite_float(spec.get("clearance_mil", 4.0 if is_6plus else 5.5), "clearance_mil")
    slot_clr = _finite_float(spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL), "slot_clearance_mil")
    edge_clr = _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil") if spec.get("edge_clearance_mil") is not None else None
    stair_max = _pos_float(spec.get("staircase_max_seg_mil", 10.0), "staircase_max_seg_mil")

    obs_index = _BoardObstacleIndex(loaded_pcb)

    # Pin anchor vertices (pads, vias) so topology & pad/via entry points NEVER move
    def _vkey(x: float, y: float) -> tuple[int, int]:
        return (int(round(x * 10.0)), int(round(y * 10.0)))

    # Group unlocked tracks by (net_u, layer_id)
    groups: dict[tuple[str, int], list[PcbTrack]] = {}
    display_net: dict[str, str] = {}
    for tr in loaded_pcb.tracks:
        nu = (tr.net or "").strip().upper()
        if nu not in target_nets_u:
            continue
        lid = int(tr.layer_id)
        if target_layers is not None and lid not in target_layers:
            continue
        if tr.locked:
            continue
        groups.setdefault((nu, lid), []).append(tr)
        display_net.setdefault(nu, tr.net)

    # Pre-index pads & vias per net for anchor locking
    pads_by_net: dict[str, list[PcbPad]] = {}
    for comp in loaded_pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net.setdefault(p.net.upper(), []).append(p)
    vias_by_net: dict[str, list[Any]] = {}
    for v in (*loaded_pcb.vias, *loaded_pcb.footprint_vias):
        if v.net:
            vias_by_net.setdefault(v.net.upper(), []).append(v)

    remove_track_ids: list[str] = []
    new_tracks_out: list[dict[str, Any]] = []
    segs_before = 0
    segs_after = 0
    oct_before = 0
    oct_after = 0
    len_before = 0.0
    len_after = 0.0
    min_clr_before = math.inf
    min_clr_after = math.inf
    per_net_summary: list[dict[str, Any]] = []

    for (nu, lid), tlist in sorted(groups.items()):
        net_name = display_net[nu]
        npads = [p for p in pads_by_net.get(nu, ()) if p.layer_id in {lid, 12}]
        nvias = vias_by_net.get(nu, ())

        # Build vertex adjacency
        adj: dict[tuple[int, int], list[int]] = {}
        vcoords: dict[tuple[int, int], tuple[float, float]] = {}
        for ti, tr in enumerate(tlist):
            k1, k2 = _vkey(tr.x1, tr.y1), _vkey(tr.x2, tr.y2)
            vcoords[k1] = (round(tr.x1, 3), round(tr.y1, 3))
            vcoords[k2] = (round(tr.x2, 3), round(tr.y2, 3))
            adj.setdefault(k1, []).append(ti)
            adj.setdefault(k2, []).append(ti)

        def _is_pinned(
            vk: tuple[int, int],
            _adj: dict[tuple[int, int], list[int]] = adj,
            _tlist: list[PcbTrack] = tlist,
            _vcoords: dict[tuple[int, int], tuple[float, float]] = vcoords,
            _npads: list[PcbPad] = npads,
            _nvias: list[Any] = nvias,
        ) -> bool:
            inc = _adj.get(vk, ())
            if len(inc) != 2:
                return True
            if abs(_tlist[inc[0]].width - _tlist[inc[1]].width) > 0.05:
                return True
            px, py = _vcoords[vk]
            for p in _npads:
                if abs(px - p.x) <= 0.5 * p.width + 1.5 and abs(py - p.y) <= 0.5 * p.height + 1.5:
                    return True
            for v in _nvias:
                if math.hypot(px - v.x, py - v.y) <= 0.5 * v.via_d + 1.5:
                    return True
            return False

        pinned = {vk for vk in adj if _is_pinned(vk)}
        visited_t: set[int] = set()
        chains: list[tuple[list[tuple[float, float]], list[str], float]] = []

        # Trace chains starting from pinned vertices, then any remaining simple loops
        for start_vk in sorted(pinned):
            for first_ti in adj[start_vk]:
                if first_ti in visited_t:
                    continue
                chain_pts = [vcoords[start_vk]]
                chain_tids: list[str] = []
                cur_vk = start_vk
                cur_ti = first_ti
                w_chain = float(tlist[first_ti].width)
                while True:
                    visited_t.add(cur_ti)
                    tr = tlist[cur_ti]
                    chain_tids.append(tr.track_id)
                    k1, k2 = _vkey(tr.x1, tr.y1), _vkey(tr.x2, tr.y2)
                    nxt_vk = k2 if cur_vk == k1 else k1
                    chain_pts.append(vcoords[nxt_vk])
                    if nxt_vk in pinned:
                        break
                    nxt_cands = [ti for ti in adj[nxt_vk] if ti not in visited_t]
                    if not nxt_cands:
                        break
                    cur_vk = nxt_vk
                    cur_ti = nxt_cands[0]
                chains.append((chain_pts, chain_tids, w_chain))

        net_sb = 0
        net_sa = 0
        net_changed = False

        for orig_pts, orig_tids, w_mil in chains:
            ign_tids = set(orig_tids)
            n_orig = max(0, len(orig_pts) - 1)
            segs_before += n_orig
            net_sb += n_orig
            for a, b in zip(orig_pts, orig_pts[1:], strict=False):
                len_before += _dist(a, b)
                if _dist(a, b) <= 12.0 or _is_octilinear_seg(a, b, tol_deg=2.0):
                    oct_before += 1
                mc = obs_index.min_segment_clearance(
                    net_name, lid, a[0], a[1], b[0], b[1], w_mil, ignore_track_ids=ign_tids
                )
                if mc < min_clr_before:
                    min_clr_before = mc

            # Helper: verify replacement chord `cand` has zero real-board obstacle hits & no self-hit
            def _best_valid_chord(
                pts_cur: Sequence[tuple[float, float]],
                i_start: int,
                j_end: int,
                _w: float = w_mil,
                _ign: set[str] = ign_tids,
                _net: str = net_name,
                _lid: int = lid,
            ) -> list[tuple[float, float]] | None:
                cands = _octilinear_chord_candidates(pts_cur[i_start], pts_cur[j_end])
                best_cand: tuple[tuple[int, float], list[tuple[float, float]]] | None = None
                for ch in cands:
                    ok = True
                    min_c = 999.0
                    for ca, cb in zip(ch, ch[1:], strict=False):
                        if _dist(ca, cb) < 0.1:
                            continue
                        if obs_index.check_segment(
                            _net,
                            _lid,
                            ca[0],
                            ca[1],
                            cb[0],
                            cb[1],
                            _w,
                            clearance_mil=clr,
                            slot_clearance_mil=slot_clr,
                            edge_clearance_mil=edge_clr,
                            ignore_track_ids=_ign,
                            stop_on_first=True,
                        ):
                            ok = False
                            break
                        c_val = obs_index.min_segment_clearance(
                            _net, _lid, ca[0], ca[1], cb[0], cb[1], _w, ignore_track_ids=_ign
                        )
                        if c_val < min_c:
                            min_c = c_val
                    if not ok:
                        continue
                    trial = _collapse_collinear([*pts_cur[:i_start], *ch, *pts_cur[j_end + 1 :]])
                    if _chain_has_self_hit(trial, _w):
                        continue
                    # Prefer fewer chord segments, then larger minimum obstacle clearance
                    rank = (-len(ch), min_c)
                    if best_cand is None or rank > best_cand[0]:
                        best_cand = (rank, ch)
                return best_cand[1] if best_cand is not None else None

            # Pass 1: Merge collinear fragments
            pts_work = _collapse_collinear(orig_pts)

            # Pass 2: Collapse sub-`stair_max` staircase runs (and short alternating zigzag runs up to 1.5*stair_max)
            changed_pass = True
            guard_it = 0
            while changed_pass and guard_it < 16:
                changed_pass = False
                guard_it += 1
                m = len(pts_work)
                if m <= 2:
                    break
                slens = [_dist(pts_work[k], pts_work[k + 1]) for k in range(m - 1)]
                i = 0
                while i < m - 2:
                    # Start of a short staircase or micro-jog run
                    if slens[i] < stair_max or (slens[i] < stair_max * 1.5 and slens[i + 1] < stair_max * 1.5):
                        j_lim = i + 2
                        while j_lim < m - 1 and (slens[j_lim - 1] < stair_max * 1.5 or slens[j_lim] < stair_max):
                            j_lim += 1
                        # Greedily try longest span j down to i+2
                        replaced = False
                        for j in range(min(j_lim, m - 1), i + 1, -1):
                            if j - i < 2:
                                break
                            ch = _best_valid_chord(pts_work, i, j)
                            if ch is not None and len(ch) - 1 < (j - i):
                                pts_work = _collapse_collinear([*pts_work[:i], *ch, *pts_work[j + 1 :]])
                                changed_pass = True
                                replaced = True
                                break
                        if replaced:
                            break
                    i += 1

            # Pass 3: Remove acute corners (< 90°) and tiny jitter vertices (< 6.0 mil)
            guard_it2 = 0
            while guard_it2 < 12 and len(pts_work) >= 3:
                guard_it2 += 1
                improved = False
                for k in range(1, len(pts_work) - 1):
                    a, b, c = pts_work[k - 1], pts_work[k], pts_work[k + 1]
                    l1, l2 = _dist(a, b), _dist(b, c)
                    v1x, v1y = a[0] - b[0], a[1] - b[1]
                    v2x, v2y = c[0] - b[0], c[1] - b[1]
                    ang = 180.0
                    if l1 > 1e-6 and l2 > 1e-6:
                        ang = math.degrees(math.acos(max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))))
                    is_bad_angle = ang < 89.0
                    is_jitter = min(l1, l2) < 6.0
                    is_off45_pair = (
                        (l1 > 12.0 and not _is_octilinear_seg(a, b, tol_deg=2.0))
                        or (l2 > 12.0 and not _is_octilinear_seg(b, c, tol_deg=2.0))
                    )
                    if is_bad_angle or is_jitter or is_off45_pair:
                        ch = _best_valid_chord(pts_work, k - 1, k + 1)
                        if ch is not None:
                            trial = _collapse_collinear([*pts_work[: k - 1], *ch, *pts_work[k + 2 :]])
                            if trial != pts_work and (len(trial) < len(pts_work) or is_bad_angle or is_off45_pair):
                                pts_work = trial
                                improved = True
                                break
                if not improved:
                    break

            n_new = max(0, len(pts_work) - 1)
            segs_after += n_new
            net_sa += n_new
            for a, b in zip(pts_work, pts_work[1:], strict=False):
                len_after += _dist(a, b)
                if _dist(a, b) <= 12.0 or _is_octilinear_seg(a, b, tol_deg=2.0):
                    oct_after += 1
                mc = obs_index.min_segment_clearance(
                    net_name, lid, a[0], a[1], b[0], b[1], w_mil, ignore_track_ids=ign_tids
                )
                if mc < min_clr_after:
                    min_clr_after = mc

            if pts_work != orig_pts:
                net_changed = True
                remove_track_ids.extend(orig_tids)
                new_tracks_out.append(
                    {
                        "net": net_name,
                        "layer_id": lid,
                        "width_mil": round(w_mil, 3),
                        "points_mil": [[p[0], p[1]] for p in pts_work],
                    }
                )

        per_net_summary.append(
            {
                "net": net_name,
                "layer_id": lid,
                "segments_before": net_sb,
                "segments_after": net_sa,
                "modified": net_changed,
            }
        )

    replace_patch = {"remove_track_ids": remove_track_ids, "tracks": new_tracks_out}
    oct_pct_before = round(100.0 * oct_before / max(1, segs_before), 1)
    oct_pct_after = round(100.0 * oct_after / max(1, segs_after), 1)
    return {
        "mode": "gloss",
        "remove_track_ids": remove_track_ids,
        "tracks": new_tracks_out,
        "replace_nets": replace_patch,
        "draw_pcb_patch": replace_patch,
        "per_net": per_net_summary,
        "summary": {
            "groups_checked": len(groups),
            "chains_modified": len(new_tracks_out),
            "segments_before": segs_before,
            "segments_after": segs_after,
            "segments_reduced": segs_before - segs_after,
            "octilinear_pct_before": oct_pct_before,
            "octilinear_pct_after": oct_pct_after,
            "length_before_mil": round(len_before, 2),
            "length_after_mil": round(len_after, 2),
            "min_clearance_before_mil": round(min_clr_before, 3) if math.isfinite(min_clr_before) else None,
            "min_clearance_after_mil": round(min_clr_after, 3) if math.isfinite(min_clr_after) else None,
        },
        "collisions": [],
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# Ruler 8: Read-Only Multi-Net Bus Planning Eye + 200-mil Grid HD PNG (`bundle_inspect`)
# ---------------------------------------------------------------------------


def _count_inversions(seq: Sequence[int]) -> int:
    inv = 0
    n = len(seq)
    for i in range(n):
        for j in range(i + 1, n):
            if seq[i] > seq[j]:
                inv += 1
    return inv


def inspect_bundle(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Read-only multi-net bus planning eye: natural non-crossing pin order, board obstacles & 200-mil grid PNG."""
    if not isinstance(spec, Mapping):
        raise ValueError("bundle_inspect spec must be a JSON object")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    if loaded_pcb is None:
        raise ValueError("bundle_inspect requires --path / project_path (or ParsedPcb)")

    raw_pairs = spec.get("pairs")
    raw_nets = spec.get("nets")
    pairs_norm: list[tuple[str, str]] = []
    target_nets: list[str] = []

    if raw_pairs is not None:
        if not isinstance(raw_pairs, (list, tuple)) or not raw_pairs:
            raise ValueError("bundle_inspect 'pairs' must be a non-empty list of [p_net, n_net]")
        for item in raw_pairs:
            if isinstance(item, Mapping):
                pn = str(item.get("p_net") or item.get("pos") or "").strip()
                nn = str(item.get("n_net") or item.get("neg") or "").strip()
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                pn, nn = str(item[0]).strip(), str(item[1]).strip()
            else:
                raise ValueError(f"bundle_inspect pair must be [p_net, n_net], got {item!r}")
            if pn and nn:
                pairs_norm.append((pn, nn))
                target_nets.extend([pn, nn])
    if raw_nets is not None:
        if not isinstance(raw_nets, (list, tuple)) or not raw_nets:
            raise ValueError("bundle_inspect 'nets' must be a non-empty list of net names")
        for n in raw_nets:
            ns = str(n).strip()
            if ns and ns not in target_nets:
                target_nets.append(ns)
    if not target_nets:
        raise ValueError("bundle_inspect requires 'nets' or 'pairs'")

    raw_lyr = spec.get("layer_id") if spec.get("layer_id") is not None else spec.get("layer")
    layer_id: int | None = None
    if raw_lyr is not None:
        if isinstance(raw_lyr, bool) or not isinstance(raw_lyr, int) or not is_copper_layer_id(raw_lyr):
            raise ValueError(f"bundle_inspect layer must be a valid copper layer ID, got {raw_lyr!r}")
        layer_id = int(raw_lyr)

    # Collect all physical pads for target nets
    pads_by_net: dict[str, list[dict[str, Any]]] = {n: [] for n in target_nets}
    upper_to_req = {n.upper(): n for n in target_nets}
    all_target_pts: list[tuple[float, float]] = []
    for des, comp in loaded_pcb.components.items():
        for p in comp.pads:
            nu = (p.net or "").strip().upper()
            if nu in upper_to_req:
                req_n = upper_to_req[nu]
                pads_by_net[req_n].append(
                    {
                        "ref": des,
                        "pin": str(p.num),
                        "ref_pin": f"{des}.{p.num}",
                        "x_mil": round(float(p.x), 3),
                        "y_mil": round(float(p.y), 3),
                        "layer_id": int(p.layer_id),
                        "shape": str(getattr(p, "pad_shape", "RECT")).upper(),
                    }
                )
                all_target_pts.append((float(p.x), float(p.y)))

    # Resolve inspection bbox (explicit or auto endpoints + 300 mil margin)
    raw_bbox = spec.get("bbox_mil") if spec.get("bbox_mil") is not None else spec.get("bbox")
    if raw_bbox is not None:
        if not isinstance(raw_bbox, (list, tuple)) or len(raw_bbox) != 4:
            raise ValueError("bundle_inspect bbox must be [x1, y1, x2, y2]")
        bx1, by1, bx2, by2 = (_finite_float(raw_bbox[i], f"bbox[{i}]") for i in range(4))
        if bx2 <= bx1 or by2 <= by1:
            raise ValueError(f"bundle_inspect bbox must have x2 > x1 and y2 > y1, got {raw_bbox!r}")
    elif all_target_pts:
        margin = _pos_float(spec.get("margin_mil", 300.0), "margin_mil")
        xs = [p[0] for p in all_target_pts]
        ys = [p[1] for p in all_target_pts]
        bx1, by1, bx2, by2 = min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin
    else:
        bx1, by1, bx2, by2 = loaded_pcb.board_bbox

    bbox_t = (round(bx1, 2), round(by1, 2), round(bx2, 2), round(by2, 2))

    # Source / Destination edge partition & natural non-crossing pin-order analysis
    # Choose dominant component pair if >= 2 refs hold most endpoints; else split by dominant X/Y axis
    ref_counts: collections.Counter[str] = collections.Counter()
    for n in target_nets:
        for ep in pads_by_net[n]:
            ref_counts[ep["ref"]] += 1
    top_refs = [r for r, _c in ref_counts.most_common(2)]
    src_eps: dict[str, dict[str, Any]] = {}
    dst_eps: dict[str, dict[str, Any]] = {}

    if len(top_refs) == 2:
        r_a, r_b = top_refs[0], top_refs[1]
        # Canonical order: west-most (or south-most) ref is source
        ca, cb = loaded_pcb.components[r_a], loaded_pcb.components[r_b]
        if (cb.x, cb.y) < (ca.x, ca.y):
            r_a, r_b = r_b, r_a
        for n in target_nets:
            pa = next((e for e in pads_by_net[n] if e["ref"] == r_a), None)
            pb = next((e for e in pads_by_net[n] if e["ref"] == r_b), None)
            if pa and pb:
                src_eps[n] = pa
                dst_eps[n] = pb

    # Fill any remaining 2+-pad nets by dominant travel axis
    dom_x = (bx2 - bx1) >= (by2 - by1)
    for n in target_nets:
        if n in src_eps and n in dst_eps:
            continue
        eps = pads_by_net[n]
        if len(eps) >= 2:
            key_fn = (lambda e: (e["x_mil"], e["y_mil"])) if dom_x else (lambda e: (e["y_mil"], e["x_mil"]))
            s_eps = sorted(eps, key=key_fn)
            src_eps[n] = s_eps[0]
            dst_eps[n] = s_eps[-1]

    common_nets = [n for n in target_nets if n in src_eps and n in dst_eps]
    # Edge sort axis is perpendicular to dominant travel vector between source centroid & dest centroid
    if common_nets:
        scx = sum(src_eps[n]["x_mil"] for n in common_nets) / len(common_nets)
        scy = sum(src_eps[n]["y_mil"] for n in common_nets) / len(common_nets)
        dcx = sum(dst_eps[n]["x_mil"] for n in common_nets) / len(common_nets)
        dcy = sum(dst_eps[n]["y_mil"] for n in common_nets) / len(common_nets)
        travel_horiz = abs(dcx - scx) >= abs(dcy - scy)
        edge_key = (lambda e: (e["y_mil"], e["x_mil"])) if travel_horiz else (lambda e: (e["x_mil"], e["y_mil"]))
        src_sorted = sorted(common_nets, key=lambda n: edge_key(src_eps[n]))
        dst_sorted = sorted(common_nets, key=lambda n: edge_key(dst_eps[n]))
        dst_rank = {n: idx for idx, n in enumerate(dst_sorted)}
        natural_crossings = _count_inversions([dst_rank[n] for n in src_sorted])
        input_crossings = _count_inversions([dst_rank[n] for n in common_nets])
    else:
        src_sorted = list(target_nets)
        dst_sorted = list(target_nets)
        natural_crossings = 0
        input_crossings = 0

    recommended_pairs: list[dict[str, Any]] = []
    if pairs_norm:
        pair_pos = {
            (pn, nn): 0.5 * (
                (src_eps[pn]["y_mil"] + src_eps[nn]["y_mil"])
                if (pn in src_eps and nn in src_eps and abs(dcx - scx) >= abs(dcy - scy))
                else ((src_eps[pn]["x_mil"] + src_eps[nn]["x_mil"]) if (pn in src_eps and nn in src_eps) else 0.0)
            )
            for pn, nn in pairs_norm
        }
        ordered_pairs = sorted(pairs_norm, key=lambda pr: pair_pos[pr])
        for pn, nn in ordered_pairs:
            pol_aligned = True
            if pn in src_eps and nn in src_eps and pn in dst_eps and nn in dst_eps:
                if abs(dcx - scx) >= abs(dcy - scy):
                    pol_aligned = (src_eps[pn]["y_mil"] - src_eps[nn]["y_mil"]) * (dst_eps[pn]["y_mil"] - dst_eps[nn]["y_mil"]) >= 0
                else:
                    pol_aligned = (src_eps[pn]["x_mil"] - src_eps[nn]["x_mil"]) * (dst_eps[pn]["x_mil"] - dst_eps[nn]["x_mil"]) >= 0
            recommended_pairs.append({"pair": [pn, nn], "polarity_aligned": pol_aligned})

    # Obstacles inside bbox: pads, vias, same-layer tracks, keepout regions, 11.8 mil slot holes, inner power splits
    target_u = {n.upper() for n in target_nets}
    pads_in_box = 0
    for comp in loaded_pcb.components.values():
        for p in comp.pads:
            if (p.net or "").upper() in target_u:
                continue
            if layer_id is not None and p.layer_id not in {layer_id, 12}:
                continue
            if bx1 <= p.x <= bx2 and by1 <= p.y <= by2:
                pads_in_box += 1

    vias_in_box = sum(
        1
        for v in (*loaded_pcb.vias, *loaded_pcb.footprint_vias)
        if (v.net or "").upper() not in target_u and bx1 <= v.x <= bx2 and by1 <= v.y <= by2
    )
    tracks_in_box = sum(
        1
        for tr in loaded_pcb.tracks
        if (layer_id is None or tr.layer_id == layer_id)
        and (tr.net or "").upper() not in target_u
        and not (max(tr.x1, tr.x2) < bx1 or min(tr.x1, tr.x2) > bx2 or max(tr.y1, tr.y2) < by1 or min(tr.y1, tr.y2) > by2)
    )

    keepouts_in_box: list[dict[str, Any]] = []
    for reg in loaded_pcb.regions:
        if layer_id is not None and reg.layer_id not in {layer_id, 12}:
            continue
        rx1, ry1, rx2, ry2 = reg.bbox
        if rx2 < bx1 or rx1 > bx2 or ry2 < by1 or ry1 > by2:
            continue
        keepouts_in_box.append(
            {
                "name": reg.name or reg.region_id,
                "layer_id": int(reg.layer_id),
                "prohibit_types": list(reg.prohibit_types),
                "bbox_mil": [round(rx1, 2), round(ry1, 2), round(rx2, 2), round(ry2, 2)],
            }
        )

    all_holes = collect_pcb_slot_holes(loaded_pcb)
    holes_in_box: list[SlotHoleGeom] = []
    holes_summary: list[dict[str, Any]] = []
    for h in all_holes:
        hx1, hy1, hx2, hy2 = h.bbox
        if hx2 < bx1 - NATIVE_SLOT_CLEARANCE_MIL or hx1 > bx2 + NATIVE_SLOT_CLEARANCE_MIL:
            continue
        if hy2 < by1 - NATIVE_SLOT_CLEARANCE_MIL or hy1 > by2 + NATIVE_SLOT_CLEARANCE_MIL:
            continue
        holes_in_box.append(h)
        holes_summary.append(
            {
                "id": h.hole_id,
                "kind": h.kind,
                "owner": h.owner,
                "bbox_mil": [round(hx1, 2), round(hy1, 2), round(hx2, 2), round(hy2, 2)],
                "center_mil": [round(0.5 * (hx1 + hx2), 2), round(0.5 * (hy1 + hy2), 2)],
                "required_clearance_mil": NATIVE_SLOT_CLEARANCE_MIL,
            }
        )

    # Extract interior inner power-plane split edges inside bbox (warn Agent where NOT to cross!)
    bb_x1, bb_y1, bb_x2, bb_y2 = loaded_pcb.board_bbox
    split_edges_raw: list[tuple[float, float, float, float, str, int]] = []
    split_edges_out: list[dict[str, Any]] = []
    for pr in loaded_pcb.pours:
        if not (15 <= int(pr.layer_id) <= 46) or len(pr.polygon) < 3:
            continue
        poly = pr.polygon
        n_p = len(poly)
        for i in range(n_p):
            ax, ay = poly[i]
            bx_p, by_p = poly[(i + 1) % n_p]
            # Skip outer board perimeter edges
            if (
                (abs(ax - bb_x1) <= 45.0 and abs(bx_p - bb_x1) <= 45.0)
                or (abs(ax - bb_x2) <= 45.0 and abs(bx_p - bb_x2) <= 45.0)
                or (abs(ay - bb_y1) <= 45.0 and abs(by_p - bb_y1) <= 45.0)
                or (abs(ay - bb_y2) <= 45.0 and abs(by_p - bb_y2) <= 45.0)
            ):
                continue
            clipped = _clip_segment_to_box(ax, ay, bx_p, by_p, bx1, by1, bx2, by2)
            if clipped is None:
                continue
            cx1, cy1, cx2, cy2 = clipped
            if _dist((cx1, cy1), (cx2, cy2)) < 5.0:
                continue
            split_edges_raw.append((cx1, cy1, cx2, cy2, pr.net, int(pr.layer_id)))
            split_edges_out.append(
                {
                    "layer_id": int(pr.layer_id),
                    "pour_net": pr.net,
                    "p1_mil": [round(cx1, 2), round(cy1, 2)],
                    "p2_mil": [round(cx2, 2), round(cy2, 2)],
                }
            )

    render_png_out: str | None = None
    img_size: list[int] | None = None
    raw_png = spec.get("render_png")
    if raw_png:
        from .pcb_ruler_render import render_bundle_inspect_png

        png_path = Path(str(raw_png))
        w_px, h_px = render_bundle_inspect_png(
            loaded_pcb,
            bbox_mil=bbox_t,
            target_nets=target_nets,
            layer_id=layer_id,
            slot_holes=holes_in_box,
            power_split_edges=split_edges_raw,
            crossing_count=natural_crossings,
            out_path=png_path,
            grid_step_mil=_pos_float(spec.get("grid_step_mil", 200.0), "grid_step_mil"),
        )
        render_png_out = str(png_path.resolve())
        img_size = [w_px, h_px]

    return {
        "mode": "bundle_inspect",
        "layer_id": layer_id,
        "bbox_mil": list(bbox_t),
        "nets": target_nets,
        "endpoints": [{"net": n, "pads": pads_by_net[n]} for n in target_nets],
        "ordering_analysis": {
            "source_edge_order": [
                {"net": n, **src_eps[n]} for n in src_sorted if n in src_eps
            ],
            "dest_edge_order": [
                {"net": n, **dst_eps[n]} for n in dst_sorted if n in dst_eps
            ],
            "current_input_order_crossings": input_crossings,
            "natural_crossing_count": natural_crossings,
            "recommended_net_order": src_sorted,
            "recommended_pair_order": recommended_pairs,
        },
        "obstacles_summary": {
            "pads_count": pads_in_box,
            "vias_count": vias_in_box,
            "same_layer_tracks_count": tracks_in_box,
            "keepout_regions_count": len(keepouts_in_box),
            "slot_holes_count": len(holes_summary),
            "power_split_edges_count": len(split_edges_out),
            "slot_holes": holes_summary,
            "power_split_lines": split_edges_out[:40],
            "keepout_regions": keepouts_in_box[:40],
        },
        "render_png": render_png_out,
        "image_size_px": img_size,
    }


# ---------------------------------------------------------------------------
# Ruler 10: Explicit IPC-7351 Component Array & Silkscreen Ruler (`place_array`)
# ---------------------------------------------------------------------------

_IPC_FOOTPRINT_DIMS_MIL: tuple[tuple[re.Pattern[str], tuple[float, float]], ...] = (
    (re.compile(r"(?:^|[RCFL_\-])01005(?:\b|_)", re.IGNORECASE), (20.0, 9.0)),
    (re.compile(r"(?:^|[RCFL_\-])0201(?:\b|_)", re.IGNORECASE), (31.0, 13.0)),
    (re.compile(r"(?:^|[RCFL_\-])0402(?:\b|_)", re.IGNORECASE), (56.5, 22.0)),
    (re.compile(r"(?:^|[RCFL_\-])0603(?:\b|_)", re.IGNORECASE), (92.0, 36.0)),
    (re.compile(r"(?:^|[RCFL_\-])0805(?:\b|_)", re.IGNORECASE), (114.0, 56.0)),
    (re.compile(r"(?:^|[RCFL_\-])1206(?:\b|_)", re.IGNORECASE), (156.0, 68.0)),
    (re.compile(r"(?:^|[RCFL_\-])1210(?:\b|_)", re.IGNORECASE), (156.0, 106.0)),
    (re.compile(r"DFN1006", re.IGNORECASE), (44.0, 26.0)),
    (re.compile(r"SOD-?323", re.IGNORECASE), (102.0, 52.0)),
    (re.compile(r"SOD-?123", re.IGNORECASE), (146.0, 68.0)),
    (re.compile(r"SOT-?323", re.IGNORECASE), (88.0, 84.0)),
    (re.compile(r"SOT-?23-?5", re.IGNORECASE), (118.0, 114.0)),
    (re.compile(r"SOT-?23-?6", re.IGNORECASE), (118.0, 114.0)),
    (re.compile(r"SOT-?23", re.IGNORECASE), (116.0, 96.0)),
)


def _lookup_footprint_dims_mil(footprint: str) -> tuple[float, float] | None:
    fp = (footprint or "").strip()
    if not fp:
        return None
    for pat, dims in _IPC_FOOTPRINT_DIMS_MIL:
        if pat.search(fp):
            return dims
    return None


def _rotated_component_local_bbox(
    comp: Any,
    target_side_layer: int,
    target_angle_deg: float,
) -> tuple[float, float, float, float]:
    """Derotate existing PCB component's pads back to native 0° local frame, then apply target side/rotation.

    Returns `(min_x, min_y, max_x, max_y)` relative to component origin `(0, 0)`.
    """
    if not comp.pads:
        bw = max(20.0, comp.bbox[2] - comp.bbox[0])
        bh = max(20.0, comp.bbox[3] - comp.bbox[1])
        rad = math.radians(target_angle_deg % 360.0)
        ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
        ew, eh = bw * ca + bh * sa, bw * sa + bh * ca
        return (-0.5 * ew, -0.5 * eh, 0.5 * ew, 0.5 * eh)

    old_rad = math.radians(float(comp.angle) % 360.0)
    cos_o, sin_o = math.cos(-old_rad), math.sin(-old_rad)
    old_bot = int(comp.layer_id) == 2

    new_rad = math.radians(float(target_angle_deg) % 360.0)
    cos_n, sin_n = math.cos(new_rad), math.sin(new_rad)
    new_bot = int(target_side_layer) == 2

    delta_ang = (float(target_angle_deg) - float(comp.angle)) % 180.0
    swap_pad_wh = 45.0 <= delta_ang <= 135.0

    xs: list[float] = []
    ys: list[float] = []
    for p in comp.pads:
        # World -> unrotated board-side local -> native top-side local
        dx, dy = p.x - comp.x, p.y - comp.y
        ux = dx * cos_o - dy * sin_o
        uy = dx * sin_o + dy * cos_o
        if old_bot:
            uy = -uy
        # Native top-side local -> target side & rotation
        ty_pre = -uy if new_bot else uy
        nx = ux * cos_n - ty_pre * sin_n
        ny = ux * sin_n + ty_pre * cos_n
        pw, ph = (p.height, p.width) if swap_pad_wh else (p.width, p.height)
        xs.extend((nx - 0.5 * pw, nx + 0.5 * pw))
        ys.extend((ny - 0.5 * ph, ny + 0.5 * ph))
    return (min(xs), min(ys), max(xs), max(ys))


def _rotated_box_extents(w: float, h: float, angle_deg: float) -> tuple[float, float]:
    rad = math.radians(float(angle_deg) % 360.0)
    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
    return (w * ca + h * sa, w * sa + h * ca)


def _rect_signed_gap_pure(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    dx = max(0.0, a[0] - b[2], b[0] - a[2])
    dy = max(0.0, a[1] - b[3], b[1] - a[3])
    if dx == 0.0 and dy == 0.0:
        ox = min(a[2], b[2]) - max(a[0], b[0])
        oy = min(a[3], b[3]) - max(a[1], b[1])
        return -min(ox, oy)
    return math.hypot(dx, dy) if (dx > 0.0 and dy > 0.0) else max(dx, dy)


def compute_place_array(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Deterministic IPC-7351 explicit component array & zero-collision silkscreen ruler (zero auto-placement!).

    The Agent explicitly specifies `refs`, `origin_mil`, `side`, `rotation_deg`, `cols`, `body_gap_mil`
    (default 14.0, hard floor >= 10.0), `row_gap_mil` (default 28.0 for 14/8 mil via streets), and
    `silk_side` (`N|S|E|W|auto_clear`). The ruler expands exact coordinates and checks real-board
    obstacles (>= 12 mil component clearance, rounded board edge, 11.8 mil slots, and +50 mil M3
    mounting hole screw-head keepout rings) — reporting conflicts honestly without ever auto-moving!
    """
    loaded_pcb = _load_pcb_optional(project_path, pcb)
    warnings: list[str] = []

    raw_refs = spec.get("refs")
    if not isinstance(raw_refs, (list, tuple)) or not raw_refs:
        raise ValueError("place_array requires a non-empty 'refs' list")

    origin_x, origin_y = _pt2(spec.get("origin_mil"), "origin_mil")

    raw_side = spec.get("side")
    raw_lid = spec.get("layer_id")
    if raw_side is not None:
        side = str(raw_side).strip().lower()
        if side not in {"top", "bottom"}:
            raise ValueError(f"side must be 'top' or 'bottom', got {raw_side!r}")
        layer_id = 1 if side == "top" else 2
        if raw_lid is not None and int(raw_lid) != layer_id:
            raise ValueError(f"Conflicting side={side!r} and layer_id={raw_lid!r}")
    elif raw_lid is not None:
        layer_id = int(raw_lid)
        if layer_id not in {1, 2}:
            raise ValueError(f"layer_id must be 1 or 2, got {raw_lid!r}")
        side = "top" if layer_id == 1 else "bottom"
    else:
        side = "top"
        layer_id = 1

    raw_rot = spec.get("rotation_deg", spec.get("angle_deg", spec.get("angle", 0.0)))
    rot_default = round(_finite_float(raw_rot, "rotation_deg") % 360.0, 2)

    raw_cols = spec.get("cols")
    if raw_cols is None:
        cols = len(raw_refs)
    else:
        if isinstance(raw_cols, bool) or not isinstance(raw_cols, int) or raw_cols < 1:
            raise ValueError(f"cols must be an integer >= 1, got {raw_cols!r}")
        cols = int(raw_cols)

    body_gap = _finite_float(spec.get("body_gap_mil", 14.0), "body_gap_mil")
    if body_gap < 10.0 - 1e-9:
        raise ValueError(
            f"body_gap_mil ({body_gap:.2f} mil) violates IPC-7351 hard floor >= 10.0 mil "
            "(recommended >= 14.0 mil to prevent brick-wall solder-bridge & rework defects)"
        )

    row_gap = _finite_float(spec.get("row_gap_mil", 28.0), "row_gap_mil")
    if row_gap < 10.0 - 1e-9:
        raise ValueError(
            f"row_gap_mil ({row_gap:.2f} mil) violates IPC-7351 hard floor >= 10.0 mil "
            "(recommended >= 28.0 mil to reserve a 14/8 mil via & routing street)"
        )

    raw_silk_side = str(spec.get("silk_side", "auto_clear") or "auto_clear").strip()
    silk_side_norm = "auto_clear" if raw_silk_side.lower() == "auto_clear" else raw_silk_side.upper()
    if silk_side_norm not in {"N", "S", "E", "W", "auto_clear"}:
        raise ValueError(f"silk_side must be 'N', 'S', 'E', 'W', or 'auto_clear', got {raw_silk_side!r}")

    silk_font_size = _pos_float(spec.get("silk_font_size_mil", 22.0), "silk_font_size_mil")
    if silk_font_size < 16.0:
        warnings.append(f"silk_font_size_mil={silk_font_size:.1f} is below readable 18 mil SMT silkscreen floor.")

    col_dir = str(spec.get("col_dir", "+x") or "+x").strip().lower()
    row_dir = str(spec.get("row_dir", "+y") or "+y").strip().lower()
    if col_dir not in {"+x", "-x"}:
        raise ValueError(f"col_dir must be '+x' or '-x', got {col_dir!r}")
    if row_dir not in {"+y", "-y"}:
        raise ValueError(f"row_dir must be '+y' or '-y', got {row_dir!r}")
    col_sign = 1.0 if col_dir == "+x" else -1.0
    row_sign = 1.0 if row_dir == "+y" else -1.0

    clearance_mil = _finite_float(spec.get("clearance_mil", 12.0), "clearance_mil")
    mh_keepout_mil = _finite_float(
        spec.get("mounting_hole_keepout_mil", DEFAULT_MOUNTING_HOLE_KEEPOUT_MIL),
        "mounting_hole_keepout_mil",
    )
    slot_clearance_mil = _finite_float(
        spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL),
        "slot_clearance_mil",
    )
    edge_clearance_mil = (
        _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil")
        if spec.get("edge_clearance_mil") is not None
        else None
    )
    default_fp = str(spec.get("footprint") or "").strip()

    # Resolve per-item geometry deterministically
    resolved_items: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    for idx, entry in enumerate(raw_refs):
        if isinstance(entry, str):
            ref = entry.strip()
            item_fp = default_fp
            item_bw = None
            item_bh = None
            item_rot = rot_default
        elif isinstance(entry, Mapping):
            ref = str(entry.get("ref") or entry.get("designator") or "").strip()
            item_fp = str(entry.get("footprint") or default_fp).strip()
            item_bw = entry.get("body_w", entry.get("body_w_mil"))
            item_bh = entry.get("body_h", entry.get("body_h_mil"))
            item_rot = round(
                _finite_float(entry.get("rotation_deg", entry.get("angle", rot_default)), f"refs[{idx}].rotation_deg")
                % 360.0,
                2,
            )
        else:
            raise ValueError(f"refs[{idx}] must be a designator string or object, got {entry!r}")
        if not ref:
            raise ValueError(f"refs[{idx}] has empty designator")
        if ref in seen_refs:
            raise ValueError(f"Duplicate designator {ref!r} in refs")
        seen_refs.add(ref)

        if item_bw is not None or item_bh is not None:
            if item_bw is None or item_bh is None:
                raise ValueError(f"refs[{idx}] ({ref}): specify both body_w and body_h")
            bw0 = _pos_float(item_bw, f"refs[{idx}].body_w")
            bh0 = _pos_float(item_bh, f"refs[{idx}].body_h")
            eff_w, eff_h = _rotated_box_extents(bw0, bh0, item_rot)
            local_bb = (-0.5 * eff_w, -0.5 * eff_h, 0.5 * eff_w, 0.5 * eff_h)
            size_source = "explicit_dims"
        elif loaded_pcb is not None and ref in loaded_pcb.components:
            comp = loaded_pcb.components[ref]
            local_bb = _rotated_component_local_bbox(comp, layer_id, item_rot)
            eff_w = local_bb[2] - local_bb[0]
            eff_h = local_bb[3] - local_bb[1]
            item_fp = item_fp or comp.footprint_name
            size_source = "pcb_component"
        else:
            dims_lu = _lookup_footprint_dims_mil(item_fp)
            if dims_lu is None:
                raise ValueError(
                    f"refs[{idx}] ({ref}): cannot determine component size — provide project_path with {ref}, "
                    f"explicit body_w/body_h, or a recognized footprint (got {item_fp!r})"
                )
            eff_w, eff_h = _rotated_box_extents(dims_lu[0], dims_lu[1], item_rot)
            local_bb = (-0.5 * eff_w, -0.5 * eff_h, 0.5 * eff_w, 0.5 * eff_h)
            size_source = "ipc_footprint_table"

        off_x = 0.5 * (local_bb[0] + local_bb[2])
        off_y = 0.5 * (local_bb[1] + local_bb[3])
        resolved_items.append(
            {
                "ref": ref,
                "row": idx // cols,
                "col": idx % cols,
                "footprint": item_fp,
                "rot_deg": item_rot,
                "eff_w": eff_w,
                "eff_h": eff_h,
                "off_x": off_x,
                "off_y": off_y,
                "size_source": size_source,
            }
        )

    rows = (len(resolved_items) + cols - 1) // cols
    if rows > 1 and row_gap < 24.0 - 1e-6:
        warnings.append(
            f"row_gap_mil={row_gap:.1f} is < 24.0 mil across {rows} rows (tight for 14/8 mil via + dual solder-mask dams; recommended >= 28.0 mil)."
        )

    col_widths = [0.0] * cols
    row_heights = [0.0] * rows
    for it in resolved_items:
        col_widths[it["col"]] = max(col_widths[it["col"]], it["eff_w"])
        row_heights[it["row"]] = max(row_heights[it["row"]], it["eff_h"])

    col_centers: list[float] = [origin_x]
    for c in range(1, cols):
        col_centers.append(col_centers[-1] + col_sign * (0.5 * col_widths[c - 1] + body_gap + 0.5 * col_widths[c]))

    row_centers: list[float] = [origin_y]
    for r in range(1, rows):
        row_centers.append(row_centers[-1] + row_sign * (0.5 * row_heights[r - 1] + row_gap + 0.5 * row_heights[r]))

    # Compute exact placed bboxes first so silkscreen placement sees EVERY array member!
    array_bboxes: list[tuple[str, tuple[float, float, float, float]]] = []
    for it in resolved_items:
        bcx = col_centers[it["col"]]
        bcy = row_centers[it["row"]]
        px = round(bcx - it["off_x"], 3)
        py = round(bcy - it["off_y"], 3)
        bb = (
            round(bcx - 0.5 * it["eff_w"], 3),
            round(bcy - 0.5 * it["eff_h"], 3),
            round(bcx + 0.5 * it["eff_w"], 3),
            round(bcy + 0.5 * it["eff_h"], 3),
        )
        it["pos_mil"] = [px, py]
        it["placed_bbox"] = bb
        array_bboxes.append((it["ref"], bb))

    obs_index = _BoardObstacleIndex(loaded_pcb) if loaded_pcb is not None else None
    collisions: list[dict[str, Any]] = []

    # Real-board obstacle verification (NEVER auto-moves any component!)
    if obs_index is not None:
        for it in resolved_items:
            hits = obs_index.check_component_placement(
                it["ref"],
                layer_id,
                it["placed_bbox"],
                clearance_mil=clearance_mil,
                slot_clearance_mil=slot_clearance_mil,
                edge_clearance_mil=edge_clearance_mil,
                mounting_hole_keepout_mil=mh_keepout_mil,
                ignore_refs=seen_refs,
            )
            collisions.extend(hits)

    # Deterministic zero-collision silkscreen placement
    silk_layer_id = 4 if layer_id == 2 else 3
    silk_mirror = layer_id == 2
    placed_silks: list[tuple[str, tuple[float, float, float, float]]] = []

    def _make_silk_candidate(
        ref_s: str,
        bb: tuple[float, float, float, float],
        s_tag: str,
        s_ang: float,
        standoff: float,
    ) -> tuple[dict[str, Any], tuple[float, float, float, float]]:
        zero_tb = estimate_silk_text_bbox(0.0, 0.0, ref_s, silk_font_size, s_ang, "CENTER_MIDDLE", mirror=silk_mirror)
        hw = 0.5 * (zero_tb[2] - zero_tb[0])
        hh = 0.5 * (zero_tb[3] - zero_tb[1])
        bcx, bcy = 0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3])
        if s_tag == "N":
            sx, sy = bcx, bb[3] + standoff + hh
        elif s_tag == "S":
            sx, sy = bcx, bb[1] - standoff - hh
        elif s_tag == "E":
            sx, sy = bb[2] + standoff + hw, bcy
        else:  # "W"
            sx, sy = bb[0] - standoff - hw, bcy
        sx, sy = round(sx, 3), round(sy, 3)
        tb = estimate_silk_text_bbox(sx, sy, ref_s, silk_font_size, s_ang, "CENTER_MIDDLE", mirror=silk_mirror)
        silk_obj = {
            "x": sx,
            "y": sy,
            "angle": round(s_ang, 2),
            "mirror": silk_mirror,
            "visible": True,
            "font_size": round(silk_font_size, 1),
            "origin": "CENTER_MIDDLE",
        }
        return silk_obj, tb

    def _silk_is_clean(ref_s: str, tb: tuple[float, float, float, float]) -> list[dict[str, Any]]:
        shits: list[dict[str, Any]] = []
        for oref, obb in array_bboxes:
            req_g = 4.2 if oref == ref_s else 1.0
            if _rect_signed_gap_pure(tb, obb) < req_g - 0.05:
                shits.append({"kind": "silk_over_body", "ref": ref_s, "obstacle": oref, "at_mil": [round(0.5 * (tb[0] + tb[2]), 2), round(0.5 * (tb[1] + tb[3]), 2)]})
                return shits
        for oref, otb in placed_silks:
            if _rect_signed_gap_pure(tb, otb) < 2.5 - 0.05:
                shits.append({"kind": "silk_over_silk", "ref": ref_s, "obstacle": oref, "at_mil": [round(0.5 * (tb[0] + tb[2]), 2), round(0.5 * (tb[1] + tb[3]), 2)]})
                return shits
        if obs_index is not None:
            shits.extend(obs_index.check_silk_bbox(ref_s, silk_layer_id, tb, ignore_refs=seen_refs))
        return shits

    placements_patch: dict[str, dict[str, Any]] = {}
    items_out: list[dict[str, Any]] = []
    for it in resolved_items:
        ref_s = it["ref"]
        bb = it["placed_bbox"]
        r_idx = it["row"]
        if silk_side_norm == "auto_clear":
            if rows == 1:
                side_order = ["N", "S", "E", "W"]
            elif (r_idx == 0 and row_sign > 0) or (r_idx == rows - 1 and row_sign < 0):
                side_order = ["S", "N", "W", "E"]
            elif (r_idx == rows - 1 and row_sign > 0) or (r_idx == 0 and row_sign < 0):
                side_order = ["N", "S", "E", "W"]
            else:
                side_order = ["N", "S", "E", "W"]
            candidates = [
                (s_t, ang_c, st_c)
                for st_c in (4.5, 6.5)
                for s_t in side_order
                for ang_c in (0.0, 90.0)
            ]
        else:
            candidates = [
                (silk_side_norm, 0.0, 4.5),
                (silk_side_norm, 90.0, 4.5),
                (silk_side_norm, 0.0, 7.5),
                (silk_side_norm, 90.0, 7.5),
            ]

        chosen_silk: dict[str, Any] | None = None
        chosen_tb: tuple[float, float, float, float] | None = None
        chosen_side = candidates[0][0]
        fallback_hits: list[dict[str, Any]] = []
        for c_idx, (s_t, ang_c, st_c) in enumerate(candidates):
            s_obj, s_tb = _make_silk_candidate(ref_s, bb, s_t, ang_c, st_c)
            shits = _silk_is_clean(ref_s, s_tb)
            if c_idx == 0:
                chosen_silk, chosen_tb, chosen_side, fallback_hits = s_obj, s_tb, s_t, shits
            if not shits:
                chosen_silk, chosen_tb, chosen_side, fallback_hits = s_obj, s_tb, s_t, []
                break

        assert chosen_silk is not None and chosen_tb is not None
        placed_silks.append((ref_s, chosen_tb))
        if fallback_hits:
            collisions.extend(fallback_hits)

        placements_patch[ref_s] = {
            "pos_mil": it["pos_mil"],
            "angle": it["rot_deg"],
            "layer_id": layer_id,
            "silk": chosen_silk,
        }
        items_out.append(
            {
                "ref": ref_s,
                "row": it["row"],
                "col": it["col"],
                "footprint": it["footprint"],
                "size_source": it["size_source"],
                "pos_mil": it["pos_mil"],
                "rot_deg": it["rot_deg"],
                "angle": it["rot_deg"],
                "side": side,
                "layer_id": layer_id,
                "body_w_mil": round(it["eff_w"], 2),
                "body_h_mil": round(it["eff_h"], 2),
                "placed_bbox_mil": list(bb),
                "silk_side_chosen": chosen_side,
                "silk": chosen_silk,
            }
        )

    arr_x1 = min(it["placed_bbox"][0] for it in resolved_items)
    arr_y1 = min(it["placed_bbox"][1] for it in resolved_items)
    arr_x2 = max(it["placed_bbox"][2] for it in resolved_items)
    arr_y2 = max(it["placed_bbox"][3] for it in resolved_items)

    return {
        "schema": SCHEMA,
        "mode": "place_array",
        "side": side,
        "layer_id": layer_id,
        "origin_mil": [origin_x, origin_y],
        "rotation_deg": rot_default,
        "cols": cols,
        "rows": rows,
        "body_gap_mil": round(body_gap, 2),
        "row_gap_mil": round(row_gap, 2),
        "silk_side": silk_side_norm,
        "summary": {
            "count": len(items_out),
            "rows": rows,
            "cols": cols,
            "array_bbox_mil": [round(arr_x1, 2), round(arr_y1, 2), round(arr_x2, 2), round(arr_y2, 2)],
            "min_col_gap_mil": round(body_gap, 2) if cols > 1 else None,
            "min_row_gap_mil": round(row_gap, 2) if rows > 1 else None,
            "board_checked": obs_index is not None,
            "collision_count": len(collisions),
            "component_collision_count": sum(1 for c in collisions if c["kind"] == "component_clearance"),
            "mounting_hole_collision_count": sum(1 for c in collisions if c["kind"] == "component_mounting_hole_keepout"),
            "slot_collision_count": sum(1 for c in collisions if c["kind"] == "component_slot_cutout"),
            "board_edge_collision_count": sum(1 for c in collisions if c["kind"] == "component_board_edge"),
            "silk_collision_count": sum(1 for c in collisions if str(c["kind"]).startswith("silk_")),
        },
        "placements": placements_patch,
        "items": items_out,
        "collisions": collisions,
        "warnings": warnings,
        "draw_pcb_patch": {"units": "mil", "placements": placements_patch},
    }


# ---------------------------------------------------------------------------
# Unified Dispatcher (CLI + MCP)
# ---------------------------------------------------------------------------

def _rotated_envelope_local_bbox(
    comp: Any,
    target_side_layer: int,
    target_angle_deg: float,
    measure_layer: str = "body",
) -> tuple[float, float, float, float]:
    """Return local `(min_x, min_y, max_x, max_y)` for `body` (L48/L50), `silk` (L3/L4), or `pad` rotated to target side/angle."""
    if measure_layer == "pad":
        return _rotated_component_local_bbox(comp, target_side_layer, target_angle_deg)
    raw_local = getattr(comp, "body_bbox_local" if measure_layer == "body" else "silk_bbox_local", None)
    if raw_local and raw_local != (0.0, 0.0, 0.0, 0.0):
        # Note: `*_bbox_local` is stored in unrotated native top-side local frame.
        new_rad = math.radians(float(target_angle_deg) % 360.0)
        cos_n, sin_n = math.cos(new_rad), math.sin(new_rad)
        new_bot = int(target_side_layer) == 2
        xs: list[float] = []
        ys: list[float] = []
        for lx, ly in (
            (raw_local[0], raw_local[1]),
            (raw_local[2], raw_local[1]),
            (raw_local[2], raw_local[3]),
            (raw_local[0], raw_local[3]),
        ):
            ly_s = -ly if new_bot else ly
            xs.append(lx * cos_n - ly_s * sin_n)
            ys.append(lx * sin_n + ly_s * cos_n)
        return (min(xs), min(ys), max(xs), max(ys))
    return _rotated_component_local_bbox(comp, target_side_layer, target_angle_deg)


def compute_place_relative(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Deterministic relative assembly ruler (zero auto-placement!).

    Stacks Agent-specified `refs` next to an explicit `anchor_ref` (or `anchor_bbox_mil`) along
    `side` (`N|S|E|W`) with `align` (`start|center|end`), `rotation_deg`, and exact `spacing_mil`
    measured between real rotated OBB body (`L48`) or silk (`L3/L4`) or pad envelopes. Validates
    every resulting placement through `_BoardObstacleIndex` and reports collisions honestly without
    ever moving any component automatically.
    """
    from .pcb_metrics import component_obb_corners

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    warnings: list[str] = []

    raw_refs = spec.get("refs")
    if not isinstance(raw_refs, (list, tuple)) or not raw_refs:
        raise ValueError("place_relative requires a non-empty 'refs' list")

    measure_layer = str(spec.get("measure_layer", "body") or "body").strip().lower()
    if measure_layer not in {"body", "silk", "pad"}:
        raise ValueError(f"measure_layer must be 'body', 'silk', or 'pad', got {measure_layer!r}")

    attach_side = str(spec.get("side", "E") or "E").strip().upper()
    if attach_side not in {"N", "S", "E", "W"}:
        raise ValueError(f"side must be 'N', 'S', 'E', or 'W', got {attach_side!r}")

    align = str(spec.get("align", "center") or "center").strip().lower()
    if align not in {"start", "center", "end"}:
        raise ValueError(f"align must be 'start', 'center', or 'end', got {align!r}")

    spacing_mil = _finite_float(spec.get("spacing_mil", 12.0), "spacing_mil")
    if spacing_mil < 0.0:
        raise ValueError(f"spacing_mil must be >= 0, got {spacing_mil!r}")
    chain_gap_mil = (
        _finite_float(spec["chain_gap_mil"], "chain_gap_mil")
        if spec.get("chain_gap_mil") is not None
        else spacing_mil
    )
    if chain_gap_mil < 0.0:
        raise ValueError(f"chain_gap_mil must be >= 0, got {chain_gap_mil!r}")

    rot_default = round(
        _finite_float(spec.get("rotation_deg", spec.get("angle_deg", spec.get("angle", 0.0))), "rotation_deg") % 360.0,
        2,
    )
    clearance_mil = _finite_float(spec.get("clearance_mil", 12.0), "clearance_mil")
    mh_keepout_mil = _finite_float(
        spec.get("mounting_hole_keepout_mil", DEFAULT_MOUNTING_HOLE_KEEPOUT_MIL),
        "mounting_hole_keepout_mil",
    )
    slot_clearance_mil = _finite_float(
        spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL),
        "slot_clearance_mil",
    )
    edge_clearance_mil = (
        _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil")
        if spec.get("edge_clearance_mil") is not None
        else None
    )

    anchor_ref = str(spec.get("anchor_ref") or "").strip()
    anchor_bbox_raw = spec.get("anchor_bbox_mil")
    anchor_layer_id = 1
    if anchor_ref:
        if loaded_pcb is None or anchor_ref not in loaded_pcb.components:
            raise ValueError(f"anchor_ref {anchor_ref!r} not found in loaded PCB")
        acomp = loaded_pcb.components[anchor_ref]
        anchor_layer_id = int(acomp.layer_id) if int(acomp.layer_id) in {1, 2} else 1
        a_corners = component_obb_corners(acomp, measure_layer)
        anchor_bb = (
            min(p[0] for p in a_corners),
            min(p[1] for p in a_corners),
            max(p[0] for p in a_corners),
            max(p[1] for p in a_corners),
        )
    elif isinstance(anchor_bbox_raw, (list, tuple)) and len(anchor_bbox_raw) == 4:
        ax1, ay1, ax2, ay2 = (_finite_float(v, "anchor_bbox_mil") for v in anchor_bbox_raw)
        if ax2 <= ax1 or ay2 <= ay1:
            raise ValueError(f"Invalid anchor_bbox_mil {anchor_bbox_raw!r}")
        anchor_bb = (ax1, ay1, ax2, ay2)
    else:
        raise ValueError("place_relative requires 'anchor_ref' (with loaded PCB) or 'anchor_bbox_mil'")

    raw_bside = spec.get("board_side")
    raw_lid = spec.get("layer_id")
    if raw_bside is not None:
        bs_norm = str(raw_bside).strip().lower()
        if bs_norm not in {"top", "bottom"}:
            raise ValueError(f"board_side must be 'top' or 'bottom', got {raw_bside!r}")
        layer_id = 1 if bs_norm == "top" else 2
        if raw_lid is not None and int(raw_lid) != layer_id:
            raise ValueError(f"Conflicting board_side={bs_norm!r} and layer_id={raw_lid!r}")
    elif raw_lid is not None:
        layer_id = int(raw_lid)
        if layer_id not in {1, 2}:
            raise ValueError(f"layer_id must be 1 or 2, got {raw_lid!r}")
    else:
        layer_id = anchor_layer_id
    board_side = "top" if layer_id == 1 else "bottom"

    default_fp = str(spec.get("footprint") or "").strip()
    seen_refs: set[str] = set()
    if anchor_ref:
        seen_refs.add(anchor_ref)
    target_refs: set[str] = set()
    resolved_items: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_refs):
        if isinstance(entry, str):
            ref = entry.strip()
            item_fp = default_fp
            item_bw = item_bh = None
            item_rot = rot_default
        elif isinstance(entry, Mapping):
            ref = str(entry.get("ref") or entry.get("designator") or "").strip()
            item_fp = str(entry.get("footprint") or default_fp).strip()
            item_bw = entry.get("body_w", entry.get("body_w_mil"))
            item_bh = entry.get("body_h", entry.get("body_h_mil"))
            item_rot = round(
                _finite_float(entry.get("rotation_deg", entry.get("angle", rot_default)), f"refs[{idx}].rotation_deg") % 360.0,
                2,
            )
        else:
            raise ValueError(f"refs[{idx}] must be a designator string or object, got {entry!r}")
        if not ref:
            raise ValueError(f"refs[{idx}] has empty designator")
        if ref in seen_refs:
            raise ValueError(f"Duplicate or anchor-conflicting designator {ref!r} in refs")
        seen_refs.add(ref)
        target_refs.add(ref)

        if item_bw is not None or item_bh is not None:
            if item_bw is None or item_bh is None:
                raise ValueError(f"refs[{idx}] ({ref}): specify both body_w and body_h")
            bw0 = _pos_float(item_bw, f"refs[{idx}].body_w")
            bh0 = _pos_float(item_bh, f"refs[{idx}].body_h")
            ew, eh = _rotated_box_extents(bw0, bh0, item_rot)
            local_bb = (-0.5 * ew, -0.5 * eh, 0.5 * ew, 0.5 * eh)
            size_source = "explicit_dims"
        elif loaded_pcb is not None and ref in loaded_pcb.components:
            comp = loaded_pcb.components[ref]
            local_bb = _rotated_envelope_local_bbox(comp, layer_id, item_rot, measure_layer=measure_layer)
            ew = local_bb[2] - local_bb[0]
            eh = local_bb[3] - local_bb[1]
            item_fp = item_fp or comp.footprint_name
            size_source = f"pcb_{measure_layer}_obb"
        else:
            dims_lu = _lookup_footprint_dims_mil(item_fp)
            if dims_lu is None:
                raise ValueError(
                    f"refs[{idx}] ({ref}): cannot determine component size — provide project_path, "
                    f"explicit body_w/body_h, or recognized footprint (got {item_fp!r})"
                )
            ew, eh = _rotated_box_extents(dims_lu[0], dims_lu[1], item_rot)
            local_bb = (-0.5 * ew, -0.5 * eh, 0.5 * ew, 0.5 * eh)
            size_source = "ipc_footprint_table"
        resolved_items.append(
            {
                "ref": ref,
                "footprint": item_fp,
                "rot_deg": item_rot,
                "eff_w": ew,
                "eff_h": eh,
                "off_x": 0.5 * (local_bb[0] + local_bb[2]),
                "off_y": 0.5 * (local_bb[1] + local_bb[3]),
                "size_source": size_source,
            }
        )

    # Compute exact stacked coordinates relative to anchor envelope
    ax1, ay1, ax2, ay2 = anchor_bb
    acx, acy = 0.5 * (ax1 + ax2), 0.5 * (ay1 + ay2)
    cursor = ax2 if attach_side == "E" else (ax1 if attach_side == "W" else (ay2 if attach_side == "N" else ay1))
    obs_index = _BoardObstacleIndex(loaded_pcb) if loaded_pcb is not None else None
    collisions: list[dict[str, Any]] = []
    placements_patch: dict[str, dict[str, Any]] = {}
    items_out: list[dict[str, Any]] = []

    for idx, it in enumerate(resolved_items):
        gap_here = spacing_mil if idx == 0 else chain_gap_mil
        ew, eh = it["eff_w"], it["eff_h"]
        if attach_side == "E":
            bx1 = cursor + gap_here
            bx2 = bx1 + ew
            cursor = bx2
            if align == "start":
                by1, by2 = ay1, ay1 + eh
            elif align == "end":
                by1, by2 = ay2 - eh, ay2
            else:
                by1, by2 = acy - 0.5 * eh, acy + 0.5 * eh
        elif attach_side == "W":
            bx2 = cursor - gap_here
            bx1 = bx2 - ew
            cursor = bx1
            if align == "start":
                by1, by2 = ay1, ay1 + eh
            elif align == "end":
                by1, by2 = ay2 - eh, ay2
            else:
                by1, by2 = acy - 0.5 * eh, acy + 0.5 * eh
        elif attach_side == "N":
            by1 = cursor + gap_here
            by2 = by1 + eh
            cursor = by2
            if align == "start":
                bx1, bx2 = ax1, ax1 + ew
            elif align == "end":
                bx1, bx2 = ax2 - ew, ax2
            else:
                bx1, bx2 = acx - 0.5 * ew, acx + 0.5 * ew
        else:  # "S"
            by2 = cursor - gap_here
            by1 = by2 - eh
            cursor = by1
            if align == "start":
                bx1, bx2 = ax1, ax1 + ew
            elif align == "end":
                bx1, bx2 = ax2 - ew, ax2
            else:
                bx1, bx2 = acx - 0.5 * ew, acx + 0.5 * ew

        bcx, bcy = 0.5 * (bx1 + bx2), 0.5 * (by1 + by2)
        px = round(bcx - it["off_x"], 3)
        py = round(bcy - it["off_y"], 3)
        bb = (round(bx1, 3), round(by1, 3), round(bx2, 3), round(by2, 3))

        if obs_index is not None:
            collisions.extend(
                obs_index.check_component_placement(
                    it["ref"],
                    layer_id,
                    bb,
                    clearance_mil=clearance_mil,
                    slot_clearance_mil=slot_clearance_mil,
                    edge_clearance_mil=edge_clearance_mil,
                    mounting_hole_keepout_mil=mh_keepout_mil,
                    ignore_refs=target_refs,
                )
            )

        placements_patch[it["ref"]] = {
            "pos_mil": [px, py],
            "angle": it["rot_deg"],
            "layer_id": layer_id,
        }
        items_out.append(
            {
                "ref": it["ref"],
                "footprint": it["footprint"],
                "size_source": it["size_source"],
                "pos_mil": [px, py],
                "angle": it["rot_deg"],
                "side": board_side,
                "layer_id": layer_id,
                "placed_bbox_mil": list(bb),
                "gap_from_prev_mil": round(gap_here, 2),
            }
        )

    return {
        "schema": SCHEMA,
        "mode": "place_relative",
        "anchor_ref": anchor_ref or None,
        "anchor_bbox_mil": [round(v, 3) for v in anchor_bb],
        "attach_side": attach_side,
        "align": align,
        "measure_layer": measure_layer,
        "spacing_mil": round(spacing_mil, 2),
        "chain_gap_mil": round(chain_gap_mil, 2),
        "board_side": board_side,
        "layer_id": layer_id,
        "summary": {
            "count": len(items_out),
            "board_checked": obs_index is not None,
            "collision_count": len(collisions),
        },
        "placements": placements_patch,
        "items": items_out,
        "collisions": collisions,
        "warnings": warnings,
        "draw_pcb_patch": {"units": "mil", "placements": placements_patch},
    }


# ---------------------------------------------------------------------------
# Ruler 12: Deterministic Via Pocket Spatial Scanner (`via_pockets` — ZERO Pathfinding)
# ---------------------------------------------------------------------------


def compute_via_pockets(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Pure deterministic spatial scan returning open single-via and paired diff-via pockets.

    ZERO pathfinding, ZERO heapq, ZERO A* — scans a regular deterministic stride lattice inside
    `bbox_mil` (fast conservative bitmap pre-filter + exact `_BoardObstacleIndex.check_via`
    verification on every returned pocket) respecting exact copper clearance, `11.8 mil` slot
    holes, board outline, keepout regions, optional P4 solder-mask dam, and optional polygon
    containment (e.g. an inner power plane island).
    """
    if not isinstance(spec, Mapping):
        raise ValueError("via_pockets spec must be a JSON object")

    t0 = time.monotonic()
    loaded_pcb = _load_pcb_optional(project_path, pcb)
    if loaded_pcb is None:
        raise ValueError("via_pockets requires --path / project_path (or ParsedPcb)")

    cu_layers = active_copper_layers(loaded_pcb)
    is_6plus = len(cu_layers) >= 6
    od = _pos_float(spec.get("via_od_mil", 14.0 if is_6plus else 24.2), "via_od_mil")
    drill = _pos_float(spec.get("via_drill_mil", 8.0 if is_6plus else 12.1), "via_drill_mil")
    if drill >= od:
        raise ValueError(f"via_drill_mil ({drill}) must be < via_od_mil ({od})")
    clr = _finite_float(spec.get("clearance_mil", 4.0 if is_6plus else 5.5), "clearance_mil")
    if clr < 0.0:
        raise ValueError(f"clearance_mil must be >= 0, got {clr}")
    slot_clr = _finite_float(spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL), "slot_clearance_mil")
    edge_clr = (
        _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil")
        if spec.get("edge_clearance_mil") is not None
        else None
    )
    min_hole_gap = _finite_float(spec.get("min_hole_gap_mil", 8.0), "min_hole_gap_mil")
    stride = _pos_float(spec.get("stride_mil", 8.0 if is_6plus else 12.0), "stride_mil")
    if stride < 1.0 or stride > 200.0:
        raise ValueError(f"stride_mil must be in [1.0, 200.0], got {stride}")

    net = str(spec.get("net") or "").strip()
    enforce_p4_dam = bool(spec.get("enforce_p4_dam", True))
    p4_passive_dam = _finite_float(spec.get("p4_passive_dam_mil", 5.8), "p4_passive_dam_mil")
    p4_smd_dam = _finite_float(spec.get("p4_smd_dam_mil", 3.8), "p4_smd_dam_mil")

    raw_layers = spec.get("layers")
    if raw_layers is not None:
        if not isinstance(raw_layers, (list, tuple)) or not raw_layers:
            raise ValueError("via_pockets layers must be a non-empty list of copper layer IDs")
        req_layers = [int(lid) for lid in raw_layers]
        for lid in req_layers:
            if lid not in cu_layers:
                raise ValueError(f"via_pockets layer {lid} is not active; active layers: {sorted(cu_layers)}")
    else:
        req_layers = list(cu_layers)

    bx1, by1, bx2, by2 = loaded_pcb.board_bbox
    if spec.get("bbox_mil") is not None:
        rb = spec["bbox_mil"]
        if not isinstance(rb, (list, tuple)) or len(rb) != 4:
            raise ValueError("bbox_mil must be [x1, y1, x2, y2]")
        x1, y1, x2, y2 = (_finite_float(rb[i], f"bbox_mil[{i}]") for i in range(4))
        if x1 > x2:
            x1, x2 = x2, x1
        if y1 > y2:
            y1, y2 = y2, y1
    else:
        inset = max(12.0, (edge_clr if edge_clr is not None else 12.0) + 0.5 * od)
        x1, y1, x2, y2 = bx1 + inset, by1 + inset, bx2 - inset, by2 - inset
        if x1 >= x2 or y1 >= y2:
            x1, y1, x2, y2 = bx1, by1, bx2, by2

    inside_poly: list[tuple[float, float]] | None = None
    poly_margin = _finite_float(spec.get("polygon_margin_mil", 0.0), "polygon_margin_mil")
    if spec.get("inside_polygon") is not None:
        rp = spec["inside_polygon"]
        if not isinstance(rp, (list, tuple)) or len(rp) < 3:
            raise ValueError("inside_polygon requires at least 3 [x, y] vertices")
        inside_poly = [_pt2(p, f"inside_polygon[{i}]") for i, p in enumerate(rp)]
        pxs = [p[0] for p in inside_poly]
        pys = [p[1] for p in inside_poly]
        x1 = max(x1, min(pxs))
        y1 = max(y1, min(pys))
        x2 = min(x2, max(pxs))
        y2 = min(y2, max(pys))

    near_pt = _pt2(spec["near_mil"], "near_mil") if spec.get("near_mil") is not None else None
    max_results = max(1, min(2000, int(spec.get("max_results", 200))))
    find_pairs = bool(spec.get("find_pairs", False))
    min_pair_legal = max(od + clr + 0.05, drill + min_hole_gap + 0.05)
    pair_min_pitch = _pos_float(spec.get("pair_min_pitch_mil", round(min_pair_legal, 3)), "pair_min_pitch_mil")
    pair_max_pitch = _pos_float(
        spec.get("pair_max_pitch_mil", 26.0 if is_6plus else 42.0), "pair_max_pitch_mil"
    )
    if pair_max_pitch < pair_min_pitch:
        raise ValueError(f"pair_max_pitch_mil ({pair_max_pitch}) must be >= pair_min_pitch_mil ({pair_min_pitch})")
    pair_orient = str(spec.get("pair_orientation") or "any").strip().lower()
    if pair_orient not in {"any", "horizontal", "vertical"}:
        raise ValueError(f"pair_orientation must be 'any', 'horizontal', or 'vertical', got {pair_orient!r}")
    max_pairs = max(1, min(1000, int(spec.get("max_pairs", 100))))

    obs_index = _BoardObstacleIndex(loaded_pcb)
    net_u = net.upper()

    # Build fast conservative occupancy bitmap at `stride` grid to reject obvious hits in O(1)
    nx = max(1, int(math.floor((x2 - x1) / stride)) + 1)
    ny = max(1, int(math.floor((y2 - y1) / stride)) + 1)
    if nx * ny > 1_500_000:
        raise ValueError(
            f"via_pockets lattice too large ({nx}x{ny} = {nx * ny:,} points); narrow bbox_mil or increase stride_mil"
        )
    blocked = [bytearray(nx) for _ in range(ny)]
    vr = 0.5 * od
    hr = 0.5 * drill

    def _mark_box(ax: float, ay: float, bx: float, by: float) -> None:
        ax_s, ay_s, bx_s, by_s = ax + 0.25, ay + 0.25, bx - 0.25, by - 0.25
        if bx_s < ax_s or by_s < ay_s:
            return
        i1 = max(0, int(math.ceil((ax_s - x1) / stride)))
        i2 = min(nx - 1, int(math.floor((bx_s - x1) / stride)))
        j1 = max(0, int(math.ceil((ay_s - y1) / stride)))
        j2 = min(ny - 1, int(math.floor((by_s - y1) / stride)))
        if i1 > i2 or j1 > j2:
            return
        fill = b"\x01" * (i2 - i1 + 1)
        for iy in range(j1, j2 + 1):
            blocked[iy][i1 : i2 + 1] = fill

    pad_r = vr + clr
    for comp in loaded_pcb.components.values():
        for p in comp.pads:
            if net_u and (p.net or "").strip().upper() == net_u:
                continue
            hw, hh = 0.5 * p.width, 0.5 * p.height
            r_in = pad_r * (0.707 if getattr(p, "pad_shape", "RECT") in {"CIRCLE", "ELLIPSE", "OVAL"} else 1.0)
            _mark_box(p.x - hw - r_in, p.y - hh - r_in, p.x + hw + r_in, p.y + hh + r_in)

    for ov in (*loaded_pcb.vias, *loaded_pcb.footprint_vias):
        onet_u = (ov.net or "").strip().upper()
        rad_exc = (
            hr + 0.5 * ov.hole_d + min_hole_gap
            if (net_u and onet_u == net_u)
            else max(vr + 0.5 * ov.via_d + clr, hr + 0.5 * ov.hole_d + min_hole_gap)
        )
        sq = rad_exc * 0.707
        _mark_box(ov.x - sq, ov.y - sq, ov.x + sq, ov.y + sq)

    for tr in loaded_pcb.tracks:
        if tr.layer_id not in cu_layers:
            continue
        if net_u and (tr.net or "").strip().upper() == net_u:
            continue
        r_tr = (vr + 0.5 * tr.width + clr) * 0.707
        if abs(tr.x1 - tr.x2) < 0.25 or abs(tr.y1 - tr.y2) < 0.25:
            _mark_box(
                min(tr.x1, tr.x2) - r_tr,
                min(tr.y1, tr.y2) - r_tr,
                max(tr.x1, tr.x2) + r_tr,
                max(tr.y1, tr.y2) + r_tr,
            )

    for reg in loaded_pcb.regions:
        if {pt.upper() for pt in reg.prohibit_types} & {"VIA", "ALL"}:
            rx1, ry1, rx2, ry2 = reg.bbox
            _mark_box(rx1 - vr, ry1 - vr, rx2 + vr, ry2 + vr)

    poly_edges: list[tuple[float, float, float, float]] = []
    if inside_poly is not None:
        poly_edges = [
            (inside_poly[k][0], inside_poly[k][1], inside_poly[(k + 1) % len(inside_poly)][0], inside_poly[(k + 1) % len(inside_poly)][1])
            for k in range(len(inside_poly))
        ]

    verified_pts: list[tuple[float, float]] = []
    scanned_points = nx * ny
    for iy in range(ny):
        vy = round(y1 + iy * stride, 3)
        row = blocked[iy]
        for ix in range(nx):
            if row[ix]:
                continue
            vx = round(x1 + ix * stride, 3)
            if inside_poly is not None:
                if not point_in_polygon(vx, vy, inside_poly, eps=0.05):
                    continue
                if poly_margin > 0.0:
                    md = min(_seg_to_point_dist(ax, ay, bx, by, vx, vy) for ax, ay, bx, by in poly_edges)
                    if md < poly_margin - 0.05:
                        continue
            hits = obs_index.check_via(
                net,
                vx,
                vy,
                od,
                drill,
                clearance_mil=clr,
                slot_clearance_mil=slot_clr,
                edge_clearance_mil=edge_clr,
                min_hole_gap_mil=min_hole_gap,
                enforce_p4_dam=enforce_p4_dam,
                p4_passive_dam_mil=p4_passive_dam,
                p4_smd_dam_mil=p4_smd_dam,
                stop_on_first=True,
            )
            if not hits:
                verified_pts.append((vx, vy))

    if near_pt is not None:
        verified_pts.sort(key=lambda pt: (math.hypot(pt[0] - near_pt[0], pt[1] - near_pt[1]), pt[1], pt[0]))

    paired_out: list[dict[str, Any]] = []
    if find_pairs and len(verified_pts) >= 2:
        cell_sz = max(pair_max_pitch, 10.0)
        buckets: dict[tuple[int, int], list[tuple[float, float]]] = collections.defaultdict(list)
        for vx, vy in verified_pts:
            buckets[(int(math.floor(vx / cell_sz)), int(math.floor(vy / cell_sz)))].append((vx, vy))
        seen_centers: set[tuple[int, int]] = set()
        raw_pairs: list[tuple[float, dict[str, Any]]] = []
        eff_pair_min = max(pair_min_pitch, min_pair_legal)
        for vx, vy in verified_pts:
            gx, gy = int(math.floor(vx / cell_sz)), int(math.floor(vy / cell_sz))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for ux, uy in buckets.get((gx + dx, gy + dy), ()):
                        if (ux, uy) <= (vx, vy):
                            continue
                        d = math.hypot(ux - vx, uy - vy)
                        if d < eff_pair_min - 0.05 or d > pair_max_pitch + 0.05:
                            continue
                        ang = math.degrees(math.atan2(uy - vy, ux - vx)) % 180.0
                        if pair_orient == "horizontal" and not (ang <= 22.5 or ang >= 157.5):
                            continue
                        if pair_orient == "vertical" and not (67.5 <= ang <= 112.5):
                            continue
                        cx, cy = round(0.5 * (vx + ux), 3), round(0.5 * (vy + uy), 3)
                        ck = (int(round(cx / max(stride, 6.0))), int(round(cy / max(stride, 6.0))))
                        if ck in seen_centers:
                            continue
                        seen_centers.add(ck)
                        sort_key = (
                            math.hypot(cx - near_pt[0], cy - near_pt[1])
                            if near_pt is not None
                            else d
                        )
                        rec_p: dict[str, Any] = {
                            "center_mil": [cx, cy],
                            "via_a_mil": [vx, vy],
                            "via_b_mil": [ux, uy],
                            "pitch_mil": round(d, 3),
                            "angle_deg": round(ang, 2),
                        }
                        if near_pt is not None:
                            rec_p["dist_to_near_mil"] = round(sort_key, 3)
                        raw_pairs.append((sort_key, rec_p))
        raw_pairs.sort(key=lambda item: (item[0], item[1]["pitch_mil"], item[1]["center_mil"][1], item[1]["center_mil"][0]))
        paired_out = [rec for _k, rec in raw_pairs[:max_pairs]]

    single_out: list[dict[str, Any]] = []
    for vx, vy in verified_pts[:max_results]:
        item_s: dict[str, Any] = {"pos_mil": [vx, vy]}
        if near_pt is not None:
            item_s["dist_to_near_mil"] = round(math.hypot(vx - near_pt[0], vy - near_pt[1]), 3)
        single_out.append(item_s)

    return {
        "schema": SCHEMA,
        "mode": "via_pockets",
        "net": net or None,
        "bbox_mil": [round(x1, 3), round(y1, 3), round(x2, 3), round(y2, 3)],
        "layers": req_layers,
        "rules": {
            "via_od_mil": round(od, 3),
            "via_drill_mil": round(drill, 3),
            "clearance_mil": round(clr, 3),
            "slot_clearance_mil": round(slot_clr, 3),
            "min_hole_gap_mil": round(min_hole_gap, 3),
            "stride_mil": round(stride, 3),
            "enforce_p4_dam": enforce_p4_dam,
        },
        "single_pockets": single_out,
        "paired_pockets": paired_out,
        "summary": {
            "total_open_single": len(verified_pts),
            "returned_single": len(single_out),
            "returned_pairs": len(paired_out),
            "scanned_points": scanned_points,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        },
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# Ruler 13: Topological Zero-Loss Redundant Track & Via Pruner (`prune_redundant`)
# ---------------------------------------------------------------------------


def _detect_board_diff_nets(pcb: ParsedPcb) -> set[str]:
    """Identify differential pair net names from native NET attrs and standard P/N naming."""
    diff_nets: set[str] = set()
    for net_name, attrs in (getattr(pcb, "net_attrs", None) or {}).items():
        if isinstance(attrs, Mapping) and str(attrs.get("differentialName") or "").strip():
            diff_nets.add(str(net_name))
    all_nets = {p.net for c in pcb.components.values() for p in c.pads if p.net} | {
        t.net for t in pcb.tracks if t.net
    }
    by_upper = {n.upper(): n for n in all_nets}
    suffix_pairs = (("_P", "_N"), ("_DP", "_DN"), ("_DP", "_DM"), ("P", "N"), ("+", "-"))
    for n in all_nets:
        if _NON_HS_DIFF_RE.search(n):
            continue
        nu = n.upper()
        for sp, sn in suffix_pairs:
            if nu.endswith(sp) and len(n) > len(sp):
                mate = by_upper.get(nu[: len(nu) - len(sp)] + sn)
                if mate and mate != n and not _NON_HS_DIFF_RE.search(mate):
                    diff_nets.add(n)
                    diff_nets.add(mate)
    return diff_nets


def _detect_board_crystal_nets(pcb: ParsedPcb) -> set[str]:
    """Identify passive crystal oscillation nets via `discover_crystal_clusters`."""
    xtal_nets: set[str] = set()
    for cl in discover_crystal_clusters(pcb):
        for k in ("net_a", "net_b", "ic_net_a", "ic_net_b"):
            val = str(cl.get(k) or "").strip()
            if val:
                xtal_nets.add(val)
    return xtal_nets


def _net_connectivity_partition(
    n_pads: int,
    n_nodes: int,
    static_edges: Sequence[tuple[int, int]],
    track_edges: Mapping[int, Sequence[tuple[int, int]]],
    via_edges: Mapping[int, Sequence[tuple[int, int]]],
    active_tracks: set[int],
    active_vias: set[int],
) -> tuple[frozenset[int], ...]:
    """Exact Union-Find pad equivalence partition under `active_tracks` & `active_vias`."""
    parent = list(range(n_nodes))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for u, v in static_edges:
        union(u, v)
    for ti in active_tracks:
        for u, v in track_edges.get(ti, ()):
            union(u, v)
    for vi in active_vias:
        for u, v in via_edges.get(vi, ()):
            union(u, v)

    groups: dict[int, set[int]] = collections.defaultdict(set)
    for pi in range(n_pads):
        groups[find(pi)].add(pi)
    return tuple(sorted((frozenset(g) for g in groups.values()), key=lambda s: min(s)))


def compute_prune_redundant(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Pure topological Union-Find zero-loss redundant track/spur/via pruner.

    Tests candidate removals (longest tracks first, then vias) and accepts a removal ONLY when
    the exact pad-to-pad Union-Find equivalence partition is 100% invariant (and no copper pour
    loses its last anchor via). Automatically protects differential pairs, passive crystal nets,
    power/GND stitching nets (unless explicitly targeted), and locked objects.
    """
    if not isinstance(spec, Mapping):
        raise ValueError("prune_redundant spec must be a JSON object")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    if loaded_pcb is None:
        raise ValueError("prune_redundant requires --path / project_path (or ParsedPcb)")

    raw_nets = spec.get("nets")
    explicit_nets: list[str] | None = None
    if raw_nets is not None:
        if not isinstance(raw_nets, (list, tuple)) or not all(isinstance(n, str) and n.strip() for n in raw_nets):
            raise ValueError("prune_redundant 'nets' must be a list of non-empty net names")
        explicit_nets = [n.strip() for n in raw_nets]

    exclude_nets = {str(n).strip() for n in (spec.get("exclude_nets") or ()) if str(n).strip()}
    protect_diff = bool(spec.get("protect_diff_pairs", True))
    protect_xtal = bool(spec.get("protect_crystals", True))
    protect_pwr = bool(spec.get("protect_power_gnd", True))
    protect_locked = bool(spec.get("protect_locked", True))
    prune_tracks = bool(spec.get("prune_tracks", True))
    prune_vias = bool(spec.get("prune_vias", True))
    only_complete_nets = bool(spec.get("only_complete_nets", explicit_nets is None))
    min_track_len = _finite_float(spec.get("min_track_len_mil", 0.0), "min_track_len_mil")

    diff_nets = _detect_board_diff_nets(loaded_pcb) if protect_diff else set()
    xtal_nets = _detect_board_crystal_nets(loaded_pcb) if protect_xtal else set()

    pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for comp in loaded_pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net[p.net].append(p)
    tracks_by_net: dict[str, list[PcbTrack]] = collections.defaultdict(list)
    for t in loaded_pcb.tracks:
        if t.net:
            tracks_by_net[t.net].append(t)
    vias_by_net: dict[str, list[Any]] = collections.defaultdict(list)
    for v in loaded_pcb.vias:
        if v.net:
            vias_by_net[v.net].append(v)
    fp_vias_by_net: dict[str, list[Any]] = collections.defaultdict(list)
    for fv in loaded_pcb.footprint_vias:
        if fv.net:
            fp_vias_by_net[fv.net].append(fv)
    pours_by_net: dict[str, list[Any]] = collections.defaultdict(list)
    for pr in loaded_pcb.pours:
        if pr.net:
            pours_by_net[pr.net].append(pr)

    all_routed_nets = sorted(set(tracks_by_net) | set(vias_by_net))
    candidate_nets = list(dict.fromkeys(explicit_nets)) if explicit_nets is not None else all_routed_nets

    protected_pwr_list: list[str] = []
    protected_diff_list: list[str] = []
    protected_xtal_list: list[str] = []
    remove_track_ids: list[str] = []
    remove_via_ids: list[str] = []
    per_net_out: list[dict[str, Any]] = []
    total_saved_len = 0.0
    nets_inspected = 0
    skipped_unrouted_nets = 0

    for net in candidate_nets:
        if net in exclude_nets:
            continue
        if protect_diff and net in diff_nets:
            protected_diff_list.append(net)
            continue
        if protect_xtal and net in xtal_nets:
            protected_xtal_list.append(net)
            continue
        if protect_pwr and explicit_nets is None and _POWER_OR_GND_NET_RE.match(net):
            protected_pwr_list.append(net)
            continue

        pads = pads_by_net.get(net, [])
        tracks = tracks_by_net.get(net, [])
        vias = vias_by_net.get(net, [])
        fp_vias = fp_vias_by_net.get(net, [])
        pours = pours_by_net.get(net, [])
        if len(pads) < 2 or (not tracks and not vias):
            continue

        nets_inspected += 1
        n_p = len(pads)
        n_t = len(tracks)
        n_v = len(vias)
        n_fv = len(fp_vias)
        n_pr = len(pours)
        off_t = n_p
        off_v = off_t + n_t
        off_fv = off_v + n_v
        off_pr = off_fv + n_fv
        n_nodes = off_pr + n_pr

        static_edges: list[tuple[int, int]] = []
        for i in range(n_p):
            pi = pads[i]
            for j in range(i + 1, n_p):
                pj = pads[j]
                if pi.layer_id == pj.layer_id or pi.layer_id == 12 or pj.layer_id == 12:
                    if (
                        abs(pi.x - pj.x) <= 0.5 * (pi.width + pj.width) + 0.5
                        and abs(pi.y - pj.y) <= 0.5 * (pi.height + pj.height) + 0.5
                    ):
                        static_edges.append((i, j))
        for k, fv in enumerate(fp_vias):
            f_node = off_fv + k
            fv_core = max(0.5 * fv.hole_d, 2.0)
            for i, p in enumerate(pads):
                if point_to_pad_edge_dist(fv.x, fv.y, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")) <= fv_core:
                    static_edges.append((f_node, i))
            for m, pr in enumerate(pours):
                if len(pr.polygon) < 3 or point_in_polygon(fv.x, fv.y, pr.polygon, eps=0.5):
                    static_edges.append((f_node, off_pr + m))
        for i, p in enumerate(pads):
            for m, pr in enumerate(pours):
                if p.layer_id in (pr.layer_id, 12):
                    if len(pr.polygon) < 3 or point_in_polygon(p.x, p.y, pr.polygon, eps=0.5):
                        static_edges.append((i, off_pr + m))

        t_to_pad_or_static: dict[int, list[tuple[int, int]]] = collections.defaultdict(list)
        t_to_t: dict[int, list[int]] = collections.defaultdict(list)
        t_to_v: dict[int, list[int]] = collections.defaultdict(list)
        v_to_pad_or_static: dict[int, list[tuple[int, int]]] = collections.defaultdict(list)
        v_to_v: dict[int, list[int]] = collections.defaultdict(list)
        v_pour_indices: dict[int, list[int]] = collections.defaultdict(list)

        # Strict centerline topology: prevents round-cap/annulus grazing from ever deleting
        # 45-deg chamfer segments, via-entry necks, or pad-center entry stubs.
        for ti, tr in enumerate(tracks):
            t_node = off_t + ti
            for i, p in enumerate(pads):
                if p.layer_id not in (tr.layer_id, 12):
                    continue
                if seg_to_pad_edge_dist(tr.x1, tr.y1, tr.x2, tr.y2, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")) <= 0.15:
                    t_to_pad_or_static[ti].append((t_node, i))
            for k, fv in enumerate(fp_vias):
                if _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, fv.x, fv.y) <= max(0.5 * fv.hole_d, 2.0):
                    t_to_pad_or_static[ti].append((t_node, off_fv + k))
            for m, pr in enumerate(pours):
                if pr.layer_id == tr.layer_id:
                    if len(pr.polygon) < 3 or point_in_polygon(tr.x1, tr.y1, pr.polygon, eps=0.5) or point_in_polygon(tr.x2, tr.y2, pr.polygon, eps=0.5):
                        t_to_pad_or_static[ti].append((t_node, off_pr + m))
            for tj in range(ti + 1, n_t):
                tr2 = tracks[tj]
                if tr2.layer_id != tr.layer_id:
                    continue
                # Endpoint-to-segment centerline contact only (never rely on interior X-crossings)
                ep_dist = min(
                    _seg_to_point_dist(tr2.x1, tr2.y1, tr2.x2, tr2.y2, tr.x1, tr.y1),
                    _seg_to_point_dist(tr2.x1, tr2.y1, tr2.x2, tr2.y2, tr.x2, tr.y2),
                    _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, tr2.x1, tr2.y1),
                    _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, tr2.x2, tr2.y2),
                )
                if ep_dist <= 0.25:
                    t_to_t[ti].append(tj)
                    t_to_t[tj].append(ti)

        for vi, v in enumerate(vias):
            v_node = off_v + vi
            v_core = max(0.5 * v.hole_d, 2.0)
            for i, p in enumerate(pads):
                if point_to_pad_edge_dist(v.x, v.y, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")) <= v_core:
                    v_to_pad_or_static[vi].append((v_node, i))
            for k, fv in enumerate(fp_vias):
                if math.hypot(v.x - fv.x, v.y - fv.y) <= v_core + max(0.5 * fv.hole_d, 2.0):
                    v_to_pad_or_static[vi].append((v_node, off_fv + k))
            for m, pr in enumerate(pours):
                if len(pr.polygon) < 3 or point_in_polygon(v.x, v.y, pr.polygon, eps=0.5):
                    v_to_pad_or_static[vi].append((v_node, off_pr + m))
                    v_pour_indices[vi].append(m)
            for ti, tr in enumerate(tracks):
                if _seg_to_point_dist(tr.x1, tr.y1, tr.x2, tr.y2, v.x, v.y) <= v_core:
                    t_to_v[ti].append(vi)
            for vj in range(vi + 1, n_v):
                v2 = vias[vj]
                if math.hypot(v.x - v2.x, v.y - v2.y) <= v_core + max(0.5 * v2.hole_d, 2.0):
                    v_to_v[vi].append(vj)
                    v_to_v[vj].append(vi)

        def _eval_part(
            act_t: set[int],
            act_v: set[int],
            *,
            _n_p: int = n_p,
            _n_nodes: int = n_nodes,
            _off_t: int = off_t,
            _off_v: int = off_v,
            _static_edges: list[tuple[int, int]] = static_edges,
            _t_pad: dict[int, list[tuple[int, int]]] = t_to_pad_or_static,
            _t_t: dict[int, list[int]] = t_to_t,
            _t_v: dict[int, list[int]] = t_to_v,
            _v_pad: dict[int, list[tuple[int, int]]] = v_to_pad_or_static,
            _v_v: dict[int, list[int]] = v_to_v,
        ) -> tuple[frozenset[int], ...]:
            t_edges_dyn: dict[int, list[tuple[int, int]]] = {}
            for ti in act_t:
                el = list(_t_pad.get(ti, ()))
                for tj in _t_t.get(ti, ()):
                    if tj > ti and tj in act_t:
                        el.append((_off_t + ti, _off_t + tj))
                for vi in _t_v.get(ti, ()):
                    if vi in act_v:
                        el.append((_off_t + ti, _off_v + vi))
                t_edges_dyn[ti] = el
            v_edges_dyn: dict[int, list[tuple[int, int]]] = {}
            for vi in act_v:
                el = list(_v_pad.get(vi, ()))
                for vj in _v_v.get(vi, ()):
                    if vj > vi and vj in act_v:
                        el.append((_off_v + vi, _off_v + vj))
                v_edges_dyn[vi] = el
            return _net_connectivity_partition(_n_p, _n_nodes, _static_edges, t_edges_dyn, v_edges_dyn, act_t, act_v)

        act_t = set(range(n_t))
        act_v = set(range(n_v))
        baseline_sig = _eval_part(act_t, act_v)
        if only_complete_nets and len(baseline_sig) > 1:
            skipped_unrouted_nets += 1
            continue
        net_rm_t: list[str] = []
        net_rm_v: list[str] = []
        net_saved_len = 0.0

        pour_via_counts = [0] * n_pr
        for vi in act_v:
            for m in v_pour_indices.get(vi, ()):
                pour_via_counts[m] += 1

        if prune_tracks:
            # Pass 1: Group tracks connected across pure degree-2 bend vertices (same layer,
            # no pad/via/footprint-via at that vertex, exactly 2 incident unlocked tracks) into
            # maximal unbranched chains, then test removing the LONGEST detour chains first!
            track_lens = [math.hypot(tracks[ti].x2 - tracks[ti].x1, tracks[ti].y2 - tracks[ti].y1) for ti in range(n_t)]
            vtx_tracks: dict[tuple[int, int, int], list[int]] = collections.defaultdict(list)
            for ti, tr in enumerate(tracks):
                if protect_locked and bool(getattr(tr, "locked", False)):
                    continue
                k1 = (tr.layer_id, int(round(tr.x1 * 2.0)), int(round(tr.y1 * 2.0)))
                k2 = (tr.layer_id, int(round(tr.x2 * 2.0)), int(round(tr.y2 * 2.0)))
                vtx_tracks[k1].append(ti)
                if k2 != k1:
                    vtx_tracks[k2].append(ti)

            def _vtx_is_pure_bend(
                lid_b: int,
                vx_b: float,
                vy_b: float,
                *,
                _pads: list[PcbPad] = pads,
                _vias: list[Any] = vias,
                _fp_vias: list[Any] = fp_vias,
            ) -> bool:
                for p in _pads:
                    if p.layer_id in (lid_b, 12) and point_to_pad_edge_dist(vx_b, vy_b, p.x, p.y, p.width, p.height, getattr(p, "pad_shape", "RECT")) <= 2.0:
                        return False
                for v in _vias:
                    if math.hypot(vx_b - v.x, vy_b - v.y) <= 0.5 * v.via_d + 2.0:
                        return False
                for fv in _fp_vias:
                    if math.hypot(vx_b - fv.x, vy_b - fv.y) <= 0.5 * fv.via_d + 2.0:
                        return False
                return True

            ch_parent = list(range(n_t))

            def _ch_find(a: int, _p: list[int] = ch_parent) -> int:
                while _p[a] != a:
                    _p[a] = _p[_p[a]]
                    a = _p[a]
                return a

            for (lid_v, rx_v, ry_v), tids_v in vtx_tracks.items():
                if len(tids_v) == 2 and _vtx_is_pure_bend(lid_v, rx_v * 0.5, ry_v * 0.5):
                    ra, rb = _ch_find(tids_v[0]), _ch_find(tids_v[1])
                    if ra != rb:
                        ch_parent[rb] = ra

            chain_groups: dict[int, list[int]] = collections.defaultdict(list)
            for ti in range(n_t):
                if protect_locked and bool(getattr(tracks[ti], "locked", False)):
                    continue
                chain_groups[_ch_find(ti)].append(ti)

            chains = [ch for ch in chain_groups.values() if len(ch) >= 2]
            chains.sort(key=lambda ch: (sum(track_lens[i] for i in ch), len(ch)), reverse=True)
            for ch in chains:
                if not all(i in act_t for i in ch):
                    continue
                if min_track_len > 0.0 and any(track_lens[i] < min_track_len for i in ch):
                    continue
                for i in ch:
                    act_t.remove(i)
                if _eval_part(act_t, act_v) == baseline_sig:
                    for i in ch:
                        net_rm_t.append(tracks[i].track_id)
                        net_saved_len += track_lens[i]
                else:
                    for i in ch:
                        act_t.add(i)

            # Pass 2: Individual remaining tracks (longest first) to prune dead spurs & single-segment loops
            track_order = sorted(
                list(act_t),
                key=lambda ti: (track_lens[ti], tracks[ti].track_id),
                reverse=True,
            )
            for ti in track_order:
                tr = tracks[ti]
                if protect_locked and bool(getattr(tr, "locked", False)):
                    continue
                tlen = track_lens[ti]
                if tlen < min_track_len:
                    continue
                act_t.remove(ti)
                if _eval_part(act_t, act_v) == baseline_sig:
                    net_rm_t.append(tr.track_id)
                    net_saved_len += tlen
                else:
                    act_t.add(ti)

        if prune_vias:
            for vi in range(n_v):
                v = vias[vi]
                if protect_locked and bool(getattr(v, "locked", False)):
                    continue
                if any(pour_via_counts[m] <= 1 for m in v_pour_indices.get(vi, ())):
                    continue
                act_v.remove(vi)
                if _eval_part(act_t, act_v) == baseline_sig:
                    net_rm_v.append(v.via_id)
                    for m in v_pour_indices.get(vi, ()):
                        pour_via_counts[m] -= 1
                else:
                    act_v.add(vi)

        assert _eval_part(act_t, act_v) == baseline_sig
        if net_rm_t or net_rm_v:
            remove_track_ids.extend(net_rm_t)
            remove_via_ids.extend(net_rm_v)
            total_saved_len += net_saved_len
            per_net_out.append(
                {
                    "net": net,
                    "pad_clusters": len(baseline_sig),
                    "removed_tracks": len(net_rm_t),
                    "removed_vias": len(net_rm_v),
                    "saved_track_length_mil": round(net_saved_len, 2),
                    "remove_track_ids": net_rm_t,
                    "remove_via_ids": net_rm_v,
                }
            )

    per_net_out.sort(key=lambda r: (-float(r["saved_track_length_mil"]), -int(r["removed_vias"]), str(r["net"])))

    return {
        "schema": SCHEMA,
        "mode": "prune_redundant",
        "remove_track_ids": remove_track_ids,
        "remove_via_ids": remove_via_ids,
        "draw_pcb_patch": {
            "remove_track_ids": remove_track_ids,
            "remove_via_ids": remove_via_ids,
        },
        "per_net": per_net_out,
        "protected_nets": {
            "diff_pairs": sorted(protected_diff_list),
            "crystals": sorted(protected_xtal_list),
            "power_gnd": sorted(protected_pwr_list),
        },
        "summary": {
            "nets_inspected": nets_inspected,
            "nets_pruned": len(per_net_out),
            "skipped_unrouted_nets": skipped_unrouted_nets,
            "removed_tracks": len(remove_track_ids),
            "removed_vias": len(remove_via_ids),
            "saved_track_length_mil": round(total_saved_len, 2),
            "connectivity_invariant_verified": True,
        },
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# Ruler 14: Deterministic QFN/LQFP Odd/Even Two-Row Staggered Escape (`qfn_escape`)
# ---------------------------------------------------------------------------


def compute_qfn_escape(
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Pure deterministic IPC-7351 QFN/LQFP odd/even two-row staggered outward escape ruler.

    Partitions perimeter SMD pads by edge (N/S/E/W), sorts linearly along each edge, and assigns
    even pins to the near row (`even_offset_mil`) and odd pins to the far row (`odd_offset_mil`)
    with straight axial necks and optional 45° outward radial splay — verified against real board
    obstacles, `11.8 mil` slots, P4 solder-mask dam, and intra-batch clearances (ZERO pathfinding).
    """
    if not isinstance(spec, Mapping):
        raise ValueError("qfn_escape spec must be a JSON object")

    loaded_pcb = _load_pcb_optional(project_path, pcb)
    if loaded_pcb is None:
        raise ValueError("qfn_escape requires --path / project_path (or ParsedPcb)")

    raw_refs = spec.get("refs")
    if raw_refs is None and spec.get("ref"):
        raw_refs = [spec["ref"]]
    if not isinstance(raw_refs, (list, tuple)) or not raw_refs:
        raise ValueError("qfn_escape requires 'ref' or non-empty 'refs' list")
    refs = [str(r).strip() for r in raw_refs if str(r).strip()]
    for r in refs:
        if r not in loaded_pcb.components:
            raise ValueError(f"qfn_escape unknown component {r!r}")

    is_6plus = len(active_copper_layers(loaded_pcb)) >= 6
    track_w = _pos_float(spec.get("track_width_mil", spec.get("width_mil", 3.5 if is_6plus else 6.0)), "track_width_mil")
    od = _pos_float(spec.get("via_od_mil", 14.0 if is_6plus else 24.2), "via_od_mil")
    drill = _pos_float(spec.get("via_drill_mil", 8.0 if is_6plus else 12.1), "via_drill_mil")
    if drill >= od:
        raise ValueError(f"via_drill_mil ({drill}) must be < via_od_mil ({od})")
    clr = _finite_float(spec.get("clearance_mil", 4.0 if is_6plus else 5.5), "clearance_mil")
    slot_clr = _finite_float(spec.get("slot_clearance_mil", NATIVE_SLOT_CLEARANCE_MIL), "slot_clearance_mil")
    edge_clr = (
        _finite_float(spec["edge_clearance_mil"], "edge_clearance_mil")
        if spec.get("edge_clearance_mil") is not None
        else None
    )
    min_hole_gap = _finite_float(spec.get("min_hole_gap_mil", 8.0), "min_hole_gap_mil")
    enforce_p4_dam = bool(spec.get("enforce_p4_dam", True))
    p4_passive_dam = _finite_float(spec.get("p4_passive_dam_mil", 5.8), "p4_passive_dam_mil")
    p4_smd_dam = _finite_float(spec.get("p4_smd_dam_mil", 3.8), "p4_smd_dam_mil")

    even_off = _pos_float(spec.get("even_offset_mil", 26.0 if is_6plus else 38.0), "even_offset_mil")
    odd_off = _pos_float(spec.get("odd_offset_mil", 46.0 if is_6plus else 66.0), "odd_offset_mil")
    raw_even_ladder = spec.get("even_offsets_mil")
    raw_odd_ladder = spec.get("odd_offsets_mil")
    even_ladder = (
        [_pos_float(x, "even_offsets_mil[]") for x in raw_even_ladder]
        if isinstance(raw_even_ladder, (list, tuple)) and raw_even_ladder
        else [even_off, even_off + 6.0, even_off + 12.0, odd_off, odd_off + 10.0, odd_off + 20.0]
    )
    odd_ladder = (
        [_pos_float(x, "odd_offsets_mil[]") for x in raw_odd_ladder]
        if isinstance(raw_odd_ladder, (list, tuple)) and raw_odd_ladder
        else [odd_off, odd_off + 6.0, odd_off + 12.0, even_off, odd_off + 22.0, odd_off + 34.0]
    )
    allow_45_splay = bool(spec.get("allow_45_splay", True))
    splay_necks = (
        [_pos_float(x, "splay_necks_mil[]") for x in spec["splay_necks_mil"]]
        if isinstance(spec.get("splay_necks_mil"), (list, tuple)) and spec["splay_necks_mil"]
        else [18.0, 28.0, 40.0] if is_6plus else [24.0, 38.0, 52.0]
    )
    splay_laterals = (
        [_finite_float(x, "splay_lateral_mil[]") for x in spec["splay_lateral_mil"]]
        if isinstance(spec.get("splay_lateral_mil"), (list, tuple)) and spec["splay_lateral_mil"]
        else [12.0, -12.0, 22.0, -22.0, 32.0, -32.0]
    )

    target_nets = {str(n).strip() for n in spec["nets"]} if spec.get("nets") is not None else None
    exclude_nets = {str(n).strip() for n in (spec.get("exclude_nets") or ())}
    exclude_pins = {str(p).strip() for p in (spec.get("exclude_pins") or ())}
    allowed_edges = (
        {str(e).strip().upper() for e in spec["edges"]}
        if spec.get("edges") is not None
        else {"N", "S", "E", "W"}
    )
    if not allowed_edges <= {"N", "S", "E", "W"}:
        raise ValueError(f"qfn_escape edges must be subset of N/S/E/W, got {sorted(allowed_edges)}")
    skip_epads = bool(spec.get("skip_epads", True))
    skip_already_fanned = bool(spec.get("skip_already_fanned", True))

    obs_index = _BoardObstacleIndex(loaded_pcb)
    vias_by_net_existing: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for ov in (*loaded_pcb.vias, *loaded_pcb.footprint_vias):
        if ov.net:
            vias_by_net_existing[ov.net].append((ov.x, ov.y))

    tracks_out: list[dict[str, Any]] = []
    vias_out: list[dict[str, Any]] = []
    placed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    requested_pads = 0

    def _batch_ok(net: str, lid: int, segs: Sequence[tuple[tuple[float, float], tuple[float, float]]], vx: float, vy: float) -> dict[str, Any] | None:
        net_u = net.upper()
        vr, hr, hw = 0.5 * od, 0.5 * drill, 0.5 * track_w
        for pv in vias_out:
            pnet_u = str(pv["net"]).upper()
            pvx, pvy = float(pv["pos_mil"][0]), float(pv["pos_mil"][1])
            pvr, phr = 0.5 * float(pv["od_mil"]), 0.5 * float(pv["drill_mil"])
            dc = math.hypot(vx - pvx, vy - pvy)
            wall = dc - hr - phr
            cu = dc - vr - pvr
            if wall < min_hole_gap - 0.05 or (pnet_u != net_u and cu < clr - 0.05):
                return {"kind": "batch_via_via", "obstacle": f"BATCH_VIA({pv['net']})@{pvx:.1f},{pvy:.1f}", "gap_mil": round(min(cu, wall), 3)}
            if pnet_u != net_u:
                for a, b in segs:
                    g_st = _seg_to_point_dist(a[0], a[1], b[0], b[1], pvx, pvy) - hw - pvr
                    if g_st < clr - 0.05:
                        return {"kind": "batch_seg_via", "obstacle": f"BATCH_VIA({pv['net']})@{pvx:.1f},{pvy:.1f}", "gap_mil": round(g_st, 3)}
        for pt in tracks_out:
            tnet_u = str(pt["net"]).upper()
            if tnet_u == net_u:
                continue
            thw = 0.5 * float(pt["width_mil"])
            tpts = pt["points_mil"]
            for ta, tb in zip(tpts, tpts[1:], strict=False):
                g_vt = _seg_to_point_dist(float(ta[0]), float(ta[1]), float(tb[0]), float(tb[1]), vx, vy) - vr - thw
                if g_vt < clr - 0.05:
                    return {"kind": "batch_via_track", "obstacle": f"BATCH_TRACK({pt['net']})", "gap_mil": round(g_vt, 3)}
                if int(pt["layer_id"]) == lid:
                    for a, b in segs:
                        g_tt = _seg_seg_dist(a[0], a[1], b[0], b[1], float(ta[0]), float(ta[1]), float(tb[0]), float(tb[1])) - hw - thw
                        if g_tt < clr - 0.05:
                            return {"kind": "batch_track_track", "obstacle": f"BATCH_TRACK({pt['net']})", "gap_mil": round(g_tt, 3)}
        return None

    def _try_candidate(net: str, lid: int, pts: list[tuple[float, float]]) -> tuple[bool, dict[str, Any] | None]:
        vx, vy = pts[-1]
        hv = obs_index.check_via(
            net,
            vx,
            vy,
            od,
            drill,
            clearance_mil=clr,
            slot_clearance_mil=slot_clr,
            edge_clearance_mil=edge_clr,
            min_hole_gap_mil=min_hole_gap,
            enforce_p4_dam=enforce_p4_dam,
            p4_passive_dam_mil=p4_passive_dam,
            p4_smd_dam_mil=p4_smd_dam,
            stop_on_first=True,
        )
        if hv:
            return False, hv[0]
        segs = list(zip(pts, pts[1:], strict=False))
        for a, b in segs:
            ht = obs_index.check_segment(
                net,
                lid,
                a[0],
                a[1],
                b[0],
                b[1],
                track_w,
                clearance_mil=clr,
                slot_clearance_mil=slot_clr,
                edge_clearance_mil=edge_clr,
                stop_on_first=True,
            )
            if ht:
                return False, ht[0]
        hb = _batch_ok(net, lid, segs, vx, vy)
        if hb is not None:
            return False, hb
        return True, None

    edge_vecs = {
        "E": ((1.0, 0.0), (0.0, 1.0)),
        "W": ((-1.0, 0.0), (0.0, 1.0)),
        "N": ((0.0, 1.0), (1.0, 0.0)),
        "S": ((0.0, -1.0), (1.0, 0.0)),
    }

    for ref in refs:
        comp = loaded_pcb.components[ref]
        smd_pads = [p for p in comp.pads if p.layer_id in (1, 2) and p.hole_d <= 0.0]
        if not smd_pads:
            continue
        perim_pads = [
            p
            for p in smd_pads
            if not (
                min(p.width, p.height) >= 45.0
                and math.hypot(p.x - comp.x, p.y - comp.y) <= 25.0
            )
        ] or smd_pads
        xs = [p.x for p in perim_pads]
        ys = [p.y for p in perim_pads]
        cx, cy = 0.5 * (min(xs) + max(xs)), 0.5 * (min(ys) + max(ys))

        edges_map: dict[str, list[PcbPad]] = collections.defaultdict(list)
        for p in smd_pads:
            pnet = (p.net or "").strip()
            if not pnet or _NC_RE.fullmatch(pnet):
                continue
            if target_nets is not None and pnet not in target_nets:
                continue
            if pnet in exclude_nets or str(p.num) in exclude_pins or f"{ref}.{p.num}" in exclude_pins:
                continue
            is_ep = (
                str(p.num).upper() in {"EP", "EPAD", "PAD", "THERMAL"}
                or (min(p.width, p.height) >= 45.0 and math.hypot(p.x - cx, p.y - cy) <= 25.0)
            )
            if skip_epads and is_ep:
                skipped.append({"ref": ref, "pin": str(p.num), "net": pnet, "reason": "thermal_epad"})
                continue
            dx, dy = p.x - cx, p.y - cy
            ek = ("E" if dx >= 0.0 else "W") if abs(dx) >= abs(dy) else ("N" if dy >= 0.0 else "S")
            if ek not in allowed_edges:
                continue
            edges_map[ek].append(p)

        for ek in ("N", "S", "E", "W"):
            plist = edges_map.get(ek, [])
            if not plist:
                continue
            plist.sort(key=(lambda p: (p.y, str(p.num))) if ek in ("E", "W") else (lambda p: (p.x, str(p.num))))
            (ux, uy), (tx, ty) = edge_vecs[ek]

            for idx_p, pad in enumerate(plist):
                pnet = (pad.net or "").strip()
                lid = int(pad.layer_id)
                px, py = round(float(pad.x), 3), round(float(pad.y), 3)
                if skip_already_fanned:
                    near_v = any(
                        math.hypot(px - vx_e, py - vy_e) <= max(odd_off + 20.0, 65.0)
                        for vx_e, vy_e in vias_by_net_existing.get(pnet, ())
                    )
                    if near_v:
                        skipped.append({"ref": ref, "pin": str(pad.num), "net": pnet, "edge": ek, "reason": "already_fanned"})
                        continue

                requested_pads += 1
                half_along = 0.5 * (pad.width if abs(ux) > 0.5 else pad.height)
                min_d = half_along + 0.5 * od + (p4_smd_dam + 0.2 if enforce_p4_dam else clr)
                row_tag = "even_inner" if (idx_p % 2 == 0) else "odd_outer"
                d_order = even_ladder if (idx_p % 2 == 0) else odd_ladder

                chosen_pts: list[tuple[float, float]] | None = None
                chosen_style = "axial"
                last_reason: dict[str, Any] | None = None

                for d_raw in d_order:
                    d_eff = round(max(min_d, d_raw), 3)
                    vx = round(px + ux * d_eff, 3)
                    vy = round(py + uy * d_eff, 3)
                    ok, hit = _try_candidate(pnet, lid, [(px, py), (vx, vy)])
                    if ok:
                        chosen_pts = [(px, py), (vx, vy)]
                        chosen_style = "axial"
                        break
                    if last_reason is None:
                        last_reason = hit

                if chosen_pts is None and allow_45_splay:
                    for neck_raw in splay_necks:
                        neck = round(max(half_along + 2.0, neck_raw), 3)
                        p1 = (round(px + ux * neck, 3), round(py + uy * neck, 3))
                        for lat in splay_laterals:
                            alat = abs(lat)
                            p2 = (
                                round(p1[0] + ux * alat + tx * lat, 3),
                                round(p1[1] + uy * alat + ty * lat, 3),
                            )
                            ok, hit = _try_candidate(pnet, lid, [(px, py), p1, p2])
                            if ok:
                                chosen_pts = [(px, py), p1, p2]
                                chosen_style = "45deg_splay"
                                break
                            if last_reason is None:
                                last_reason = hit
                        if chosen_pts is not None:
                            break

                if chosen_pts is not None:
                    vx, vy = chosen_pts[-1]
                    vias_out.append(
                        {"net": pnet, "pos_mil": [vx, vy], "od_mil": round(od, 3), "drill_mil": round(drill, 3)}
                    )
                    tracks_out.append(
                        {
                            "net": pnet,
                            "layer_id": lid,
                            "width_mil": round(track_w, 3),
                            "points_mil": [[pt[0], pt[1]] for pt in chosen_pts],
                        }
                    )
                    placed.append(
                        {
                            "ref": ref,
                            "pin": str(pad.num),
                            "net": pnet,
                            "edge": ek,
                            "row": row_tag,
                            "style": chosen_style,
                            "layer_id": lid,
                            "pad_mil": [px, py],
                            "via_mil": [vx, vy],
                            "escape_len_mil": round(_polyline_length(chosen_pts), 3),
                        }
                    )
                else:
                    blocked.append(
                        {
                            "ref": ref,
                            "pin": str(pad.num),
                            "net": pnet,
                            "edge": ek,
                            "row": row_tag,
                            "pad_mil": [px, py],
                            "reason": last_reason,
                        }
                    )

    return {
        "schema": SCHEMA,
        "mode": "qfn_escape",
        "refs": refs,
        "tracks": tracks_out,
        "vias": vias_out,
        "draw_pcb_patch": {"tracks": tracks_out, "vias": vias_out},
        "placed": placed,
        "blocked": blocked,
        "skipped": skipped,
        "summary": {
            "requested_pads": requested_pads,
            "placed_count": len(placed),
            "blocked_count": len(blocked),
            "skipped_count": len(skipped),
            "collision_count": 0,
        },
        "collisions": [],
        "warnings": [],
    }


SUPPORTED_RULER_MODES: tuple[str, ...] = (
    "diff_pair",
    "bga_fanout",
    "corridor",
    "bus_river",
    "diff_bundle",
    "power_fanout",
    "via_fence",
    "gloss",
    "bundle_inspect",
    "place_array",
    "place_relative",
    "via_pockets",
    "prune_redundant",
    "qfn_escape",
    "rounded45_pair",
    "round_tune",
    "check_channels",
    "near_fanout",
    "return_stitch",
)


def _load_ruler_pcb(project_path: Path | None, pcb: ParsedPcb | None, mode_name: str) -> ParsedPcb:
    loaded = _load_pcb_optional(project_path, pcb)
    if loaded is None:
        raise ValueError(f"{mode_name} requires --path / project_path (or ParsedPcb)")
    return loaded


def run_pcb_ruler(
    mode: str,
    spec: Mapping[str, Any],
    *,
    project_path: Path | None = None,
    pcb: ParsedPcb | None = None,
) -> dict[str, Any]:
    """Dispatch deterministic Master CAD Drafting PCB geometry rulers (zero black-box solvers)."""
    m = str(mode or spec.get("mode") or "").strip().lower().replace("-", "_")
    if m == "diff_pair":
        return compute_diff_pair(spec, project_path=project_path, pcb=pcb)
    if m == "bga_fanout":
        return compute_bga_fanout(spec, project_path=project_path, pcb=pcb)
    if m == "corridor":
        return query_corridor(spec, project_path=project_path, pcb=pcb)
    if m == "bus_river":
        return compute_bus_river(spec, project_path=project_path, pcb=pcb)
    if m == "diff_bundle":
        return compute_diff_bundle(spec, project_path=project_path, pcb=pcb)
    if m == "power_fanout":
        return compute_power_fanout(spec, project_path=project_path, pcb=pcb)
    if m == "via_fence":
        return compute_via_fence(spec, project_path=project_path, pcb=pcb)
    if m == "gloss":
        return compute_gloss(spec, project_path=project_path, pcb=pcb)
    if m == "bundle_inspect":
        return inspect_bundle(spec, project_path=project_path, pcb=pcb)
    if m == "place_array":
        return compute_place_array(spec, project_path=project_path, pcb=pcb)
    if m == "place_relative":
        return compute_place_relative(spec, project_path=project_path, pcb=pcb)
    if m == "via_pockets":
        return compute_via_pockets(spec, project_path=project_path, pcb=pcb)
    if m == "prune_redundant":
        return compute_prune_redundant(spec, project_path=project_path, pcb=pcb)
    if m == "qfn_escape":
        return compute_qfn_escape(spec, project_path=project_path, pcb=pcb)
    if m == "rounded45_pair":
        from .hs_diff_geometry import make_rounded45_pair

        return make_rounded45_pair(
            spine=spec["spine"],
            width_mil=float(spec["width_mil"]),
            gap_mil=float(spec["gap_mil"]),
            radius_mil=float(spec["radius_mil"]),
            min_straight_mil=float(spec.get("min_straight_mil", 0.4)),
            max_diagonal_mil=float(spec["max_diagonal_mil"]) if spec.get("max_diagonal_mil") is not None else None,
            layer_id=int(spec.get("layer_id", 1)),
            pos_net=str(spec.get("pos_net", "DIFF_P")),
            neg_net=str(spec.get("neg_net", "DIFF_N")),
        )
    if m == "round_tune":
        from .hs_diff_geometry import fit_round_tune, plan_bus_tune

        if "items" in spec and "lanes" not in spec:
            cands = fit_round_tune(
                spec["items"],
                target_extra_mil=float(spec["target_extra_mil"]) if spec.get("target_extra_mil") is not None else None,
                pitches_mil=spec.get("pitches_mil"),
                radii_mil=spec.get("radii_mil"),
                clearance_mil=float(spec.get("clearance_mil", 4.0)),
                min_leg_gap_mil=float(spec.get("min_leg_gap_mil", 12.0)),
                max_amplitude_mil=float(spec.get("max_amplitude_mil", 50.0)),
                max_units=int(spec.get("max_units", 12)),
            )
            return {"mode": "round_tune", "ok": bool(cands), "candidates": cands}
        res = plan_bus_tune(spec)
        return {"mode": "round_tune", **res}
    if m == "check_channels":
        from .fanout_channel_gate import measure_channel_capacity

        board = _load_ruler_pcb(project_path, pcb, "check_channels")
        return {"mode": "check_channels", **measure_channel_capacity(board, spec.get("channels") or [])}
    if m == "near_fanout":
        from .fanout_channel_gate import audit_fanout_gate, propose_near_fanout

        board = _load_ruler_pcb(project_path, pcb, "near_fanout")
        cfg = spec.get("cfg") or spec.get("fanout") or {}
        req_ch = spec.get("required_channels") or spec.get("channels")
        if bool(spec.get("audit")) or not spec.get("pin_ref"):
            return {"mode": "near_fanout", **audit_fanout_gate(board, cfg, required_channels=req_ch)}
        return {
            "mode": "near_fanout",
            **propose_near_fanout(
                board,
                pin_ref=str(spec["pin_ref"]),
                width_mil=float(spec.get("width_mil", 4.0)),
                drill_mil=float(spec.get("drill_mil", 8.0)),
                diam_mil=float(spec.get("diam_mil", 16.0)),
                cfg=cfg,
                required_channels=req_ch,
                bends=bool(spec.get("bends", True)),
            ),
        }
    if m == "return_stitch":
        from .fanout_channel_gate import propose_return_vias

        board = _load_ruler_pcb(project_path, pcb, "return_stitch")
        return {
            "mode": "return_stitch",
            **propose_return_vias(
                board,
                signal_nets=spec.get("signal_nets") or (),
                ground_net=str(spec.get("ground_net", "GND")),
                diam_mil=float(spec.get("diam_mil", 16.0)),
                drill_mil=float(spec.get("drill_mil", 8.0)),
                gap_mil=float(spec.get("gap_mil", 6.3)),
                max_dist_mil=float(spec.get("max_dist_mil", 26.0)),
                search_radius_mil=float(spec.get("search_radius_mil", 63.0)),
                step_mil=float(spec.get("step_mil", 2.0)),
            ),
        }
    raise ValueError(
        f"Unknown pcb_ruler mode {mode!r}; expected one of {', '.join(SUPPORTED_RULER_MODES)}"
    )
