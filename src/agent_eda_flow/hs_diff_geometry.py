"""First-principles high-speed & differential geometry engine (mil-native, zero black-box routers).

Provides analytical CAD construction and verification helpers for EasyEDA Pro V4 PCBs:
  1. Unit conversion (`MIL_PER_MM`, `mm_to_mil`, `mil_to_mm`);
  2. Rounded octilinear (0°/45°/90°) single-ended spines and concentric differential pairs
     sharing exact arc centers at every bend (`make_rounded45_spine`, `make_rounded45_pair`);
  3. True round-crest tangent-arc serpentine tuning (`fit_round_tune`) enforcing strict
     `pitch_mil == 2.0 * radius_mil` (zero flat tops);
  4. Joint parallel-lane corridor length-matching allocator (`plan_bus_tune`) respecting
     passive neighbor lanes and edge-to-edge clearance via Shapely;
  5. Audits for flat-top meanders (`audit_round_tune`), bidirectional differential coupling
     windows + via stagger vs cumulative station delta (`sample_pair_windows`), matched-layer
     transitions & USB Type-C dual-row A6/B6 & A7/B7 bridges (`audit_same_layer_and_typec`),
     and acute tangent acid traps (`audit_acute_tangent_angles`).

Clean-room deterministic geometry only: no maze search, no A*, no Dijkstra, no BFS, no heapq.
"""

from __future__ import annotations

import collections
import math
from collections.abc import Mapping, Sequence
from typing import Any

from shapely.geometry import LineString, Point
from shapely.ops import nearest_points

from .eprj3_parser import ParsedPcb, PcbPad, PcbTrack, PcbVia, is_copper_layer_id

# ---------------------------------------------------------------------------
# Constants & Unit Helpers
# ---------------------------------------------------------------------------

MIL_PER_MM: float = 1.0 / 0.0254
_EPS = 1e-6
_RADIUS_GUARD_EPS = 1e-4
_ARC_STEP_DEG = 5.0
_MIN_ARC_STEPS = 4


def mm_to_mil(v: float) -> float:
    """Convert millimeters to mils."""
    return float(v) * MIL_PER_MM


def mil_to_mm(v: float) -> float:
    """Convert mils to millimeters."""
    return float(v) / MIL_PER_MM


# ---------------------------------------------------------------------------
# Low-level Vector & Validation Helpers
# ---------------------------------------------------------------------------


def _finite(val: Any, label: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError(f"{label} must be a finite number, got {val!r}")
    return float(val)


def _pos(val: Any, label: str) -> float:
    out = _finite(val, label)
    if out <= 0.0:
        raise ValueError(f"{label} must be > 0, got {val!r}")
    return out


def _pt2(val: Any, label: str) -> tuple[float, float]:
    if not isinstance(val, (list, tuple)) or len(val) != 2:
        raise ValueError(f"{label} must be a 2-element (x, y) coordinate, got {val!r}")
    return (_finite(val[0], f"{label}[0]"), _finite(val[1], f"{label}[1]"))


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _unit(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length <= 1e-12:
        return (0.0, 0.0, 0.0)
    return (dx / length, dy / length, length)


def _cross(ax: float, ay: float, bx: float, by: float) -> float:
    return ax * by - ay * bx


def _dot(ax: float, ay: float, bx: float, by: float) -> float:
    return ax * bx + ay * by


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _r4(v: float) -> float:
    val = round(float(v), 4)
    return 0.0 if val == 0.0 else val


def _r4_pt(p: tuple[float, float]) -> list[float]:
    return [_r4(p[0]), _r4(p[1])]


def _is_octilinear_dir(dx: float, dy: float, tol_deg: float = 0.5) -> bool:
    if math.hypot(dx, dy) <= 1e-9:
        return False
    ang = math.degrees(math.atan2(dy, dx)) % 45.0
    rem = min(ang, 45.0 - ang)
    return rem <= tol_deg


def _is_diagonal_dir(dx: float, dy: float, tol_deg: float = 1.0) -> bool:
    if math.hypot(dx, dy) <= 1e-9:
        return False
    ang = math.degrees(math.atan2(abs(dy), abs(dx)))
    return abs(ang - 45.0) <= tol_deg


def _sample_arc(
    center: tuple[float, float],
    radius: float,
    start_pt: tuple[float, float],
    sweep_rad: float,
    *,
    step_deg: float = _ARC_STEP_DEG,
) -> list[list[float]]:
    """Sample a circular arc centered at `center` from `start_pt` by signed `sweep_rad`."""
    a0 = math.atan2(start_pt[1] - center[1], start_pt[0] - center[0])
    sweep_deg = abs(math.degrees(sweep_rad))
    n_steps = max(_MIN_ARC_STEPS, int(math.ceil(sweep_deg / max(0.5, step_deg))))
    cx, cy = center
    pts: list[list[float]] = []
    for k in range(n_steps + 1):
        ak = a0 + sweep_rad * (k / n_steps)
        pts.append([_r4(cx + radius * math.cos(ak)), _r4(cy + radius * math.sin(ak))])
    return pts


def _append_unique_pt(poly: list[list[float]], pt: list[float], eps: float = 1e-4) -> None:
    if not poly or math.hypot(pt[0] - poly[-1][0], pt[1] - poly[-1][1]) > eps:
        poly.append(pt)


def _validate_radius_guard(radius_mil: float, offset_mil: float, width_mil: float) -> None:
    min_req = abs(offset_mil) + 0.5 * width_mil + _RADIUS_GUARD_EPS
    if radius_mil <= min_req:
        raise ValueError(
            f"radius_mil={radius_mil:.4f} violates inside-radius collapse guard; "
            f"require radius_mil > abs(offset_mil) + width_mil / 2.0 + 1e-4 ({min_req:.4f} mil)"
        )


def _clean_spine(spine: Sequence[Sequence[float]]) -> list[tuple[float, float]]:
    if not isinstance(spine, Sequence) or isinstance(spine, (str, bytes)):
        raise ValueError("spine must be a sequence of (x, y) points")
    raw = [_pt2(p, f"spine[{i}]") for i, p in enumerate(spine)]
    dedup: list[tuple[float, float]] = []
    for p in raw:
        if not dedup or _dist(dedup[-1], p) > _EPS:
            dedup.append(p)
    if len(dedup) < 2:
        raise ValueError("spine must contain at least 2 distinct points")

    # Collapse strictly collinear same-direction interior points; reject reversals.
    collapsed: list[tuple[float, float]] = [dedup[0]]
    for i in range(1, len(dedup) - 1):
        u1x, u1y, l1 = _unit(collapsed[-1], dedup[i])
        u2x, u2y, l2 = _unit(dedup[i], dedup[i + 1])
        if l1 <= _EPS or l2 <= _EPS:
            continue
        dp = _clamp(_dot(u1x, u1y, u2x, u2y), -1.0, 1.0)
        cr = abs(_cross(u1x, u1y, u2x, u2y))
        if dp <= -1.0 + 1e-6:
            raise ValueError(f"spine reverses 180° at vertex {i} ({dedup[i]})")
        if cr <= 1e-6 and dp > 0.999999:
            continue
        collapsed.append(dedup[i])
    collapsed.append(dedup[-1])

    if len(collapsed) >= 3 and not LineString(collapsed).is_simple:
        raise ValueError("spine must be a simple open polyline (no self-intersections)")

    for i in range(len(collapsed) - 1):
        dx = collapsed[i + 1][0] - collapsed[i][0]
        dy = collapsed[i + 1][1] - collapsed[i][1]
        if not _is_octilinear_dir(dx, dy):
            ang = math.degrees(math.atan2(dy, dx))
            raise ValueError(
                f"spine segment {i} ({collapsed[i]} -> {collapsed[i + 1]}) is not octilinear "
                f"(0°/45°/90°); angle={ang:.3f}°"
            )
    return collapsed


# ---------------------------------------------------------------------------
# 1. Rounded Octilinear Spines & Shared-Center Differential Pairs
# ---------------------------------------------------------------------------


def make_rounded45_spine(
    spine: Sequence[Sequence[float]],
    width_mil: float,
    radius_mil: float,
    offset_mil: float = 0.0,
    min_straight_mil: float = 0.4,
    max_diagonal_mil: float | None = None,
) -> dict[str, Any]:
    """Round an octilinear simple open polyline with exact tangent circular arcs.

    Positive `offset_mil` shifts the copper path to the left of travel; negative shifts right.
    Concentric arcs always keep the un-offset centerline's exact arc center so differential
    pairs (`+offset`, `-offset`) share identical arc centers at every bend.
    """
    w = _pos(width_mil, "width_mil")
    r = _pos(radius_mil, "radius_mil")
    off = _finite(offset_mil, "offset_mil")
    min_str = _finite(min_straight_mil, "min_straight_mil")
    if min_str < 0.0:
        raise ValueError(f"min_straight_mil must be >= 0, got {min_straight_mil!r}")
    max_diag = None if max_diagonal_mil is None else _pos(max_diagonal_mil, "max_diagonal_mil")

    _validate_radius_guard(r, off, w)
    pts = _clean_spine(spine)
    n = len(pts)

    # Precompute segment tangents, left normals, and lengths.
    seg_u: list[tuple[float, float]] = []
    seg_n: list[tuple[float, float]] = []
    seg_len: list[float] = []
    for i in range(n - 1):
        ux, uy, ln = _unit(pts[i], pts[i + 1])
        seg_u.append((ux, uy))
        seg_n.append((-uy, ux))
        seg_len.append(ln)

    # Precompute corner tangent pullback distances on the centerline.
    corners: list[dict[str, Any]] = []
    t_pull: list[float] = [0.0] * n
    for i in range(1, n - 1):
        u1x, u1y = seg_u[i - 1]
        u2x, u2y = seg_u[i]
        n1x, n1y = seg_n[i - 1]
        n2x, n2y = seg_n[i]
        cr = _cross(u1x, u1y, u2x, u2y)
        dp = _clamp(_dot(u1x, u1y, u2x, u2y), -1.0, 1.0)
        theta = math.atan2(abs(cr), dp)
        if theta <= 1e-6:
            raise ValueError(f"degenerate corner at vertex {i}")
        if theta >= math.pi - 1e-4:
            raise ValueError(f"hairpin 180° corner at vertex {i} ({pts[i]})")
        sign = 1.0 if cr > 0.0 else -1.0
        t_dist = r * math.tan(0.5 * theta)
        t_pull[i] = t_dist

        t1_c = (pts[i][0] - u1x * t_dist, pts[i][1] - u1y * t_dist)
        t2_c = (pts[i][0] + u2x * t_dist, pts[i][1] + u2y * t_dist)
        cx = t1_c[0] + sign * r * n1x
        cy = t1_c[1] + sign * r * n1y
        r_eff = r - sign * off
        if r_eff <= 0.5 * w + _RADIUS_GUARD_EPS:
            raise ValueError(
                f"inside-radius collapse at corner {i}: effective radius {r_eff:.4f} <= "
                f"{0.5 * w + _RADIUS_GUARD_EPS:.4f} mil"
            )
        t1_off = (t1_c[0] + off * n1x, t1_c[1] + off * n1y)
        t2_off = (t2_c[0] + off * n2x, t2_c[1] + off * n2y)
        corners.append(
            {
                "index": i,
                "sign": sign,
                "theta": theta,
                "sweep_rad": sign * theta,
                "center": (cx, cy),
                "radius_eff": r_eff,
                "t1": t1_off,
                "t2": t2_off,
            }
        )

    # Validate remaining straight lengths on every centerline segment.
    for i in range(n - 1):
        rem = seg_len[i] - t_pull[i] - t_pull[i + 1]
        if rem < min_str - _EPS:
            raise ValueError(
                f"spine segment {i} length {seg_len[i]:.4f} mil leaves only {rem:.4f} mil straight "
                f"after tangent pullback ({t_pull[i]:.4f} + {t_pull[i + 1]:.4f}); "
                f"require >= {min_str:.4f} mil"
            )

    legs: list[dict[str, Any]] = []
    polyline: list[list[float]] = []
    total_len = 0.0
    diag_total = 0.0
    arc_count = 0

    cur = (pts[0][0] + off * seg_n[0][0], pts[0][1] + off * seg_n[0][1])

    def _emit_straight(start_pt: tuple[float, float], end_pt: tuple[float, float]) -> None:
        nonlocal total_len, diag_total
        ln = _dist(start_pt, end_pt)
        if ln <= _EPS:
            return
        dx, dy = end_pt[0] - start_pt[0], end_pt[1] - start_pt[1]
        is_diag = _is_diagonal_dir(dx, dy)
        s_r = _r4_pt(start_pt)
        e_r = _r4_pt(end_pt)
        legs.append(
            {
                "start": s_r,
                "end": e_r,
                "sweep_deg": 0.0,
                "arc_points": [],
                "length_mil": _r4(ln),
                "kind": "straight",
                "is_diagonal": is_diag,
                "arc_center": None,
                "radius_mil": None,
            }
        )
        _append_unique_pt(polyline, s_r)
        _append_unique_pt(polyline, e_r)
        total_len += ln
        if is_diag:
            diag_total += ln

    for cinfo in corners:
        _emit_straight(cur, cinfo["t1"])
        arc_pts = _sample_arc(
            cinfo["center"],
            cinfo["radius_eff"],
            cinfo["t1"],
            cinfo["sweep_rad"],
        )
        arc_len = cinfo["radius_eff"] * cinfo["theta"]
        legs.append(
            {
                "start": _r4_pt(cinfo["t1"]),
                "end": _r4_pt(cinfo["t2"]),
                "sweep_deg": _r4(math.degrees(cinfo["sweep_rad"])),
                "arc_points": arc_pts,
                "length_mil": _r4(arc_len),
                "kind": "arc",
                "is_diagonal": False,
                "arc_center": _r4_pt(cinfo["center"]),
                "radius_mil": _r4(cinfo["radius_eff"]),
            }
        )
        for ap in arc_pts:
            _append_unique_pt(polyline, ap)
        total_len += arc_len
        arc_count += 1
        cur = cinfo["t2"]

    end_pt = (pts[-1][0] + off * seg_n[-1][0], pts[-1][1] + off * seg_n[-1][1])
    _emit_straight(cur, end_pt)

    if max_diag is not None and diag_total > max_diag + _EPS:
        raise ValueError(
            f"diagonal_total_mil={diag_total:.4f} exceeds max_diagonal_mil={max_diag:.4f}"
        )

    return {
        "legs": legs,
        "polyline": polyline,
        "length_mil": _r4(total_len),
        "arc_count": arc_count,
        "diagonal_total_mil": _r4(diag_total),
        "offset_mil": _r4(off),
        "radius_mil": _r4(r),
        "width_mil": _r4(w),
    }


def make_rounded45_pair(
    spine: Sequence[Sequence[float]],
    width_mil: float,
    gap_mil: float,
    radius_mil: float,
    min_straight_mil: float = 0.4,
    max_diagonal_mil: float | None = None,
    layer_id: int = 1,
    pos_net: str = "DIFF_P",
    neg_net: str = "DIFF_N",
) -> dict[str, Any]:
    """Generate a concentric rounded octilinear differential pair sharing exact arc centers."""
    w = _pos(width_mil, "width_mil")
    g = _pos(gap_mil, "gap_mil")
    r = _pos(radius_mil, "radius_mil")
    offset = 0.5 * (w + g)
    pitch = 2.0 * offset

    pos = make_rounded45_spine(
        spine,
        w,
        r,
        offset_mil=offset,
        min_straight_mil=min_straight_mil,
        max_diagonal_mil=max_diagonal_mil,
    )
    neg = make_rounded45_spine(
        spine,
        w,
        r,
        offset_mil=-offset,
        min_straight_mil=min_straight_mil,
        max_diagonal_mil=max_diagonal_mil,
    )

    pos_arcs = [leg for leg in pos["legs"] if leg["kind"] == "arc"]
    neg_arcs = [leg for leg in neg["legs"] if leg["kind"] == "arc"]
    if len(pos_arcs) != len(neg_arcs):
        raise ValueError("internal error: mismatched P/N arc count")
    for idx, (pa, na) in enumerate(zip(pos_arcs, neg_arcs, strict=True)):
        cdist = math.hypot(
            pa["arc_center"][0] - na["arc_center"][0],
            pa["arc_center"][1] - na["arc_center"][1],
        )
        if cdist > 1e-3:
            raise ValueError(f"arc center mismatch at bend {idx}: {cdist:.6f} mil")
        r_diff = abs(abs(pa["radius_mil"] - na["radius_mil"]) - pitch)
        if r_diff > 1e-3:
            raise ValueError(f"concentric pitch mismatch at bend {idx}: {r_diff:.6f} mil")

    pair_skew = abs(pos["length_mil"] - neg["length_mil"])
    lid = int(layer_id)
    tracks = [
        {
            "net": str(pos_net),
            "layer_id": lid,
            "width_mil": _r4(w),
            "points_mil": pos["polyline"],
        },
        {
            "net": str(neg_net),
            "layer_id": lid,
            "width_mil": _r4(w),
            "points_mil": neg["polyline"],
        },
    ]
    return {
        "pos": pos,
        "neg": neg,
        "pos_net": str(pos_net),
        "neg_net": str(neg_net),
        "layer_id": lid,
        "width_mil": _r4(w),
        "gap_mil": _r4(g),
        "pitch_mil": _r4(pitch),
        "offset_mil": _r4(offset),
        "radius_mil": _r4(r),
        "pair_skew_mil": _r4(pair_skew),
        "arc_centers": [leg["arc_center"] for leg in pos_arcs],
        "tracks": tracks,
    }


# ---------------------------------------------------------------------------
# 2. Exact Round-Crest Tangent-Arc Serpentine Geometry & Tuning
# ---------------------------------------------------------------------------


def _assert_round_pitch_radius(pitch_mil: float, radius_mil: float, label: str = "") -> None:
    if abs(pitch_mil - 2.0 * radius_mil) > _EPS:
        prefix = f"{label}: " if label else ""
        raise ValueError(
            f"{prefix}flat-top meander forbidden: require pitch_mil == 2.0 * radius_mil "
            f"(got pitch_mil={pitch_mil}, radius_mil={radius_mil}, flat_top={pitch_mil - 2.0 * radius_mil:.6f})"
        )


def _solve_shallow_alpha(target_ratio: float) -> float:
    """Solve `alpha - sin(alpha) = target_ratio` on `(0, pi/2)` via bisection."""
    max_ratio = 0.5 * math.pi - 1.0
    if target_ratio <= 0.0:
        return 0.0
    if target_ratio >= max_ratio:
        return 0.5 * math.pi
    lo, hi = 0.0, 0.5 * math.pi
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        if (mid - math.sin(mid)) < target_ratio:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _build_round_wave_local(
    *,
    radius_mil: float,
    units: int,
    amplitude_mil: float,
    side_sign: float = 1.0,
    u_start: float = 0.0,
    v_base: float = 0.0,
    offset_v: float = 0.0,
    width_mil: float = 0.0,
) -> dict[str, Any]:
    """Build exact G1 tangent-arc single-sided round-crest serpentine in local `(u, v)`.

    When `amplitude_mil >= 2 * radius_mil`, every crest and trough is an exact 180° semicircle
    with vertical straight legs of length `amplitude_mil - 2 * radius_mil` (pitch = 2 * radius).
    When `0 < amplitude_mil < 2 * radius_mil`, uses shallow tangent circular arcs of radius
    `radius_mil` and half-sweep `alpha` (`amplitude = 2 * R * (1 - cos(alpha))`).
    """
    r = float(radius_mil)
    n_u = int(units)
    h = float(amplitude_mil)
    s = 1.0 if side_sign >= 0.0 else -1.0
    knee = 2.0 * r

    if n_u < 1:
        raise ValueError(f"units must be >= 1, got {units!r}")
    if h <= 1e-6:
        raise ValueError(f"amplitude_mil must be > 0, got {amplitude_mil!r}")

    # Effective offset relative to wave left normal: if side_sign < 0, wave flips v so
    # world track offset `offset_v` translates to local left-side shift `s * offset_v`.
    # Check inside-radius collapse whenever offset_v is non-zero.
    if abs(offset_v) > 0.0 or width_mil > 0.0:
        _validate_radius_guard(r, offset_v, max(width_mil, 1e-6))

    # Build centerline arc/line primitives in unflipped (s=+1) frame relative to (u_start, v_base).
    prims: list[dict[str, Any]] = []
    if h >= knee - _EPS:
        leg_len = max(0.0, h - knee)
        # Entry quarter circle: (0, 0) -> (r, r), center (0, r), CCW +pi/2
        prims.append({"kind": "arc", "c": (0.0, r), "r": r, "a0": -0.5 * math.pi, "sweep": 0.5 * math.pi})
        u_cur = r
        for k in range(n_u):
            if leg_len > _EPS:
                prims.append({"kind": "line", "p1": (u_cur, r), "p2": (u_cur, r + leg_len), "n": (-1.0, 0.0)})
            # Crest semicircle: center (u_cur + r, r + leg_len), CW -pi
            prims.append(
                {"kind": "arc", "c": (u_cur + r, r + leg_len), "r": r, "a0": math.pi, "sweep": -math.pi}
            )
            u_cur += 2.0 * r
            if leg_len > _EPS:
                prims.append({"kind": "line", "p1": (u_cur, r + leg_len), "p2": (u_cur, r), "n": (1.0, 0.0)})
            if k < n_u - 1:
                # Trough semicircle: center (u_cur + r, r), CCW +pi
                prims.append({"kind": "arc", "c": (u_cur + r, r), "r": r, "a0": math.pi, "sweep": math.pi})
                u_cur += 2.0 * r
        # Exit quarter circle: (u_cur, r) -> (u_cur + r, 0), center (u_cur + r, r), CCW +pi/2
        prims.append({"kind": "arc", "c": (u_cur + r, r), "r": r, "a0": math.pi, "sweep": 0.5 * math.pi})
        span_u = u_cur + r
        actual_len = 2.0 * n_u * (h + (math.pi - 2.0) * r)
        style = "round_crest"
    else:
        cos_a = _clamp(1.0 - h / (2.0 * r), 0.0, 1.0)
        alpha = math.acos(cos_a)
        sa = math.sin(alpha)
        ca = math.cos(alpha)
        # Entry arc CCW +alpha: center (0, r)
        prims.append({"kind": "arc", "c": (0.0, r), "r": r, "a0": -0.5 * math.pi, "sweep": alpha})
        u_c = r * sa
        y_inf = r * (1.0 - ca)
        for k in range(n_u):
            # Crest arc CW -2*alpha: center (u_c + r*sa, y_inf - r*ca)
            prims.append(
                {
                    "kind": "arc",
                    "c": (u_c + r * sa, y_inf - r * ca),
                    "r": r,
                    "a0": 0.5 * math.pi + alpha,
                    "sweep": -2.0 * alpha,
                }
            )
            u_c += 2.0 * r * sa
            if k < n_u - 1:
                # Trough arc CCW +2*alpha: center (u_c + r*sa, y_inf + r*ca)
                prims.append(
                    {
                        "kind": "arc",
                        "c": (u_c + r * sa, y_inf + r * ca),
                        "r": r,
                        "a0": -0.5 * math.pi - alpha,
                        "sweep": 2.0 * alpha,
                    }
                )
                u_c += 2.0 * r * sa
        # Exit arc CCW +alpha: center (u_c + r*sa, r)
        prims.append(
            {
                "kind": "arc",
                "c": (u_c + r * sa, r),
                "r": r,
                "a0": -0.5 * math.pi - alpha,
                "sweep": alpha,
            }
        )
        span_u = 4.0 * n_u * r * sa
        actual_len = 4.0 * n_u * r * alpha
        style = "round_shallow"

    added = actual_len - span_u

    # Transform primitives into local (u, v) applying side_sign and concentric track offset.
    segments: list[dict[str, Any]] = []
    polyline: list[list[float]] = []
    arc_count = 0
    local_len = 0.0
    # When side_sign == +1, left normal of CCW arc points inward (-r). When flipped (s == -1),
    # orientation reverses (sweep becomes -sweep), keeping left normal of travel pointing toward -offset_v!
    for pr in prims:
        if pr["kind"] == "line":
            p1u, p1v = pr["p1"]
            p2u, p2v = pr["p2"]
            nx_u, ny_u = pr["n"]
            # Flipped frame: v -> s * v, left normal of flipped travel is (s * nx_u, ny_u)
            fnx, fny = s * nx_u, ny_u
            q1 = (u_start + p1u + offset_v * fnx, v_base + s * p1v + offset_v * fny)
            q2 = (u_start + p2u + offset_v * fnx, v_base + s * p2v + offset_v * fny)
            ln = _dist(q1, q2)
            local_len += ln
            segments.append(
                {
                    "start": _r4_pt(q1),
                    "end": _r4_pt(q2),
                    "sweep_deg": 0.0,
                    "arc_points": [],
                    "length_mil": _r4(ln),
                    "kind": "straight",
                    "arc_center": None,
                    "radius_mil": None,
                }
            )
            _append_unique_pt(polyline, _r4_pt(q1))
            _append_unique_pt(polyline, _r4_pt(q2))
        else:
            cu, cv = pr["c"]
            a0 = pr["a0"]
            sweep = pr["sweep"]
            turn_sign = 1.0 if sweep > 0.0 else -1.0
            eff_turn_sign = turn_sign * s
            r_eff = r - eff_turn_sign * offset_v
            if s > 0.0:
                wc = (u_start + cu, v_base + cv)
                wa0 = a0
                wsweep = sweep
            else:
                wc = (u_start + cu, v_base - cv)
                wa0 = -a0
                wsweep = -sweep
            ws = (wc[0] + r_eff * math.cos(wa0), wc[1] + r_eff * math.sin(wa0))
            we = (wc[0] + r_eff * math.cos(wa0 + wsweep), wc[1] + r_eff * math.sin(wa0 + wsweep))
            apts = _sample_arc(wc, r_eff, ws, wsweep)
            alen = r_eff * abs(wsweep)
            local_len += alen
            arc_count += 1
            segments.append(
                {
                    "start": _r4_pt(ws),
                    "end": _r4_pt(we),
                    "sweep_deg": _r4(math.degrees(wsweep)),
                    "arc_points": apts,
                    "length_mil": _r4(alen),
                    "kind": "arc",
                    "arc_center": _r4_pt(wc),
                    "radius_mil": _r4(r_eff),
                }
            )
            for ap in apts:
                _append_unique_pt(polyline, ap)

    return {
        "style": style,
        "segments": segments,
        "polyline": polyline,
        "span_used_mil": span_u,
        "length_mil": local_len,
        "added_mil": added,
        "arc_count": arc_count,
    }


def _solve_amplitude_for_target(
    target_extra_mil: float,
    radius_mil: float,
    units: int,
    max_amplitude_mil: float,
) -> float:
    """Return exact wave amplitude matching `target_extra_mil` (clamped to `[0, max_amplitude_mil]`)."""
    r = float(radius_mil)
    n_u = int(units)
    e_knee = 2.0 * n_u * (math.pi - 2.0) * r
    if target_extra_mil >= e_knee:
        h = target_extra_mil / (2.0 * n_u) + (4.0 - math.pi) * r
        return min(h, max_amplitude_mil)
    ratio = target_extra_mil / (4.0 * n_u * r)
    alpha = _solve_shallow_alpha(ratio)
    h = 2.0 * r * (1.0 - math.cos(alpha))
    return min(h, max_amplitude_mil)


def _wave_added_mil(radius_mil: float, units: int, amplitude_mil: float) -> float:
    r = float(radius_mil)
    n_u = int(units)
    h = float(amplitude_mil)
    if h >= 2.0 * r - _EPS:
        return 2.0 * n_u * (h + (math.pi - 4.0) * r)
    cos_a = _clamp(1.0 - h / (2.0 * r), 0.0, 1.0)
    alpha = math.acos(cos_a)
    return 4.0 * n_u * r * (alpha - math.sin(alpha))


def _wave_span_mil(radius_mil: float, units: int, amplitude_mil: float) -> float:
    r = float(radius_mil)
    n_u = int(units)
    h = float(amplitude_mil)
    if h >= 2.0 * r - _EPS:
        return 4.0 * n_u * r
    cos_a = _clamp(1.0 - h / (2.0 * r), 0.0, 1.0)
    alpha = math.acos(cos_a)
    return 4.0 * n_u * r * math.sin(alpha)


def fit_round_tune(
    items: Sequence[Mapping[str, Any]],
    *,
    target_extra_mil: float | None = None,
    pitches_mil: Sequence[float] | None = None,
    radii_mil: Sequence[float] | None = None,
    clearance_mil: float = 4.0,
    min_leg_gap_mil: float = 12.0,
    max_amplitude_mil: float = 50.0,
    max_units: int = 12,
) -> list[dict[str, Any]]:
    """Fit true round-crest tangent-arc serpentine tuning candidates.

    Strictly enforces `pitch_mil == 2.0 * radius_mil` (raises `ValueError` on flat-top
    meander parameters or non-zero `flat_top_mil`). Returns candidates sorted by
    `(abs(achieved_extra - target_extra), compactness)`.
    """
    clr = _finite(clearance_mil, "clearance_mil")
    leg_gap_req = _finite(min_leg_gap_mil, "min_leg_gap_mil")
    max_amp = _pos(max_amplitude_mil, "max_amplitude_mil")
    if max_units < 1:
        raise ValueError(f"max_units must be >= 1, got {max_units!r}")
    if clr < 0.0 or leg_gap_req < 0.0:
        raise ValueError("clearance_mil and min_leg_gap_mil must be >= 0")

    # Validate global pitch/radius arrays strictly upfront.
    global_pairs: list[tuple[float, float]] | None = None
    if pitches_mil is not None and radii_mil is not None:
        if len(pitches_mil) != len(radii_mil):
            raise ValueError(
                "pitches_mil and radii_mil must have matching lengths with pitch_mil == 2.0 * radius_mil"
            )
        global_pairs = []
        for idx, (pm, rm) in enumerate(zip(pitches_mil, radii_mil, strict=True)):
            pf = _pos(pm, f"pitches_mil[{idx}]")
            rf = _pos(rm, f"radii_mil[{idx}]")
            _assert_round_pitch_radius(pf, rf, f"pair[{idx}]")
            global_pairs.append((pf, rf))
    elif pitches_mil is not None:
        global_pairs = [(_pos(pm, f"pitches_mil[{i}]"), _pos(pm, f"pitches_mil[{i}]") / 2.0) for i, pm in enumerate(pitches_mil)]
    elif radii_mil is not None:
        global_pairs = [(2.0 * _pos(rm, f"radii_mil[{i}]"), _pos(rm, f"radii_mil[{i}]")) for i, rm in enumerate(radii_mil)]

    if not items:
        return []

    candidates: list[dict[str, Any]] = []
    for item_idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ValueError(f"items[{item_idx}] must be a mapping")
        if "flat_top_mil" in item and item["flat_top_mil"] is not None:
            ft = _finite(item["flat_top_mil"], f"items[{item_idx}].flat_top_mil")
            if abs(ft) > _EPS:
                raise ValueError(
                    f"items[{item_idx}]: flat-top meander forbidden (flat_top_mil={ft})"
                )

        width = _pos(item.get("width_mil", 5.0), f"items[{item_idx}].width_mil")
        gap = _finite(item.get("gap_mil", 0.0), f"items[{item_idx}].gap_mil")
        if gap < 0.0:
            raise ValueError(f"items[{item_idx}].gap_mil must be >= 0")
        is_diff = gap > 0.0
        pair_off = 0.5 * (width + gap) if is_diff else 0.0
        bundle_w = (2.0 * width + gap) if is_diff else width
        span_lim = None if item.get("span_mil") is None else _pos(item["span_mil"], f"items[{item_idx}].span_mil")
        item_max_amp = _pos(item.get("max_amplitude_mil", max_amp), f"items[{item_idx}].max_amplitude_mil")
        item_max_units = int(item.get("max_units", max_units))
        if item_max_units < 1:
            raise ValueError(f"items[{item_idx}].max_units must be >= 1")

        # Determine target extra length.
        raw_target = target_extra_mil if target_extra_mil is not None else item.get("target_extra_mil", item.get("extra_mil"))
        if raw_target is None:
            raise ValueError(f"items[{item_idx}]: target_extra_mil or item['extra_mil'] is required")
        tgt = _pos(raw_target, f"items[{item_idx}].target_extra_mil")

        # Determine item-level pitch/radius pairs with strict pitch == 2 * radius enforcement.
        has_ip = item.get("pitch_mil") is not None
        has_ir = item.get("radius_mil") is not None
        if has_ip and has_ir:
            ip = _pos(item["pitch_mil"], f"items[{item_idx}].pitch_mil")
            ir = _pos(item["radius_mil"], f"items[{item_idx}].radius_mil")
            _assert_round_pitch_radius(ip, ir, f"items[{item_idx}]")
            pr_list = [(ip, ir)]
        elif has_ip:
            ip = _pos(item["pitch_mil"], f"items[{item_idx}].pitch_mil")
            pr_list = [(ip, 0.5 * ip)]
        elif has_ir:
            ir = _pos(item["radius_mil"], f"items[{item_idx}].radius_mil")
            pr_list = [(2.0 * ir, ir)]
        elif global_pairs is not None:
            pr_list = list(global_pairs)
        else:
            min_r_gap = 0.5 * (bundle_w + max(clr, leg_gap_req))
            min_r_inside = pair_off + 0.5 * width + 0.25
            r_lo = max(min_r_gap, min_r_inside)
            r_hi = max(r_lo, min(0.5 * item_max_amp, (span_lim / 4.0) if span_lim else 0.5 * item_max_amp))
            # Deterministic grid of radii (pure rounding-free steps).
            vals: list[float] = []
            cur_r = math.ceil(r_lo * 2.0) / 2.0
            while cur_r <= r_hi + _EPS and len(vals) < 16:
                vals.append(cur_r)
                cur_r += max(1.0, (r_hi - r_lo) / 8.0)
            if not vals:
                vals = [r_lo]
            pr_list = [(2.0 * rv, rv) for rv in vals]

        unit_range = [int(item["units"])] if item.get("units") is not None else list(range(1, item_max_units + 1))

        for pitch, rad in pr_list:
            # Strict inside-radius guard & edge-to-edge leg gap check.
            if rad <= pair_off + 0.5 * width + _RADIUS_GUARD_EPS:
                continue
            leg_gap = pitch - bundle_w
            if leg_gap < max(clr, leg_gap_req) - _EPS:
                continue
            for n_u in unit_range:
                if n_u < 1 or n_u > item_max_units:
                    continue
                if item.get("amplitude_mil") is not None:
                    amp = _pos(item["amplitude_mil"], f"items[{item_idx}].amplitude_mil")
                    if amp > item_max_amp + _EPS:
                        continue
                else:
                    amp = _solve_amplitude_for_target(tgt, rad, n_u, item_max_amp)
                if amp <= 1e-4:
                    continue
                span_used = _wave_span_mil(rad, n_u, amp)
                if span_lim is not None and span_used > span_lim + _EPS:
                    continue
                wave = _build_round_wave_local(
                    radius_mil=rad,
                    units=n_u,
                    amplitude_mil=amp,
                    side_sign=1.0,
                    u_start=0.0,
                    v_base=0.0,
                    offset_v=0.0,
                    width_mil=width,
                )
                added = wave["added_mil"]
                err = added - tgt
                compactness = span_used + 2.0 * amp
                candidates.append(
                    {
                        "item_index": item_idx,
                        "name": str(item.get("name", f"item_{item_idx}")),
                        "style": wave["style"],
                        "pitch_mil": _r4(pitch),
                        "radius_mil": _r4(rad),
                        "flat_top_mil": 0.0,
                        "units": n_u,
                        "amplitude_mil": _r4(amp),
                        "span_used_mil": _r4(span_used),
                        "added_mil": _r4(added),
                        "target_extra_mil": _r4(tgt),
                        "residual_mil": _r4(err),
                        "abs_error_mil": _r4(abs(err)),
                        "leg_gap_mil": _r4(leg_gap),
                        "compactness": _r4(compactness),
                        "arc_count": wave["arc_count"],
                        "segments": wave["segments"],
                        "polyline": wave["polyline"],
                    }
                )

    candidates.sort(
        key=lambda c: (
            round(c["abs_error_mil"], 6),
            round(c["compactness"], 6),
            c["units"],
            c["radius_mil"],
            c["item_index"],
        )
    )
    return candidates


# ---------------------------------------------------------------------------
# 3. Joint Parallel-Lane Length-Matching Allocator (`plan_bus_tune`)
# ---------------------------------------------------------------------------


_AXIS_BASIS: dict[str, tuple[tuple[float, float], tuple[float, float]]] = {
    "+X": ((1.0, 0.0), (0.0, 1.0)),
    "-X": ((-1.0, 0.0), (0.0, -1.0)),
    "+Y": ((0.0, 1.0), (-1.0, 0.0)),
    "-Y": ((0.0, -1.0), (1.0, 0.0)),
}


def _local_to_world_pt(
    origin: tuple[float, float],
    t_vec: tuple[float, float],
    n_vec: tuple[float, float],
    u: float,
    v: float,
) -> list[float]:
    return [
        _r4(origin[0] + u * t_vec[0] + v * n_vec[0]),
        _r4(origin[1] + u * t_vec[1] + v * n_vec[1]),
    ]


def _transform_wave_to_world(
    origin: tuple[float, float],
    t_vec: tuple[float, float],
    n_vec: tuple[float, float],
    wave: dict[str, Any],
    span_mil: float,
    u_start: float,
    v_base: float,
    offset_v: float,
    s_flip: float,
) -> tuple[list[list[float]], list[dict[str, Any]]]:
    """Wrap a local wave inside `[0, span_mil]` straights and map to world coordinates."""
    w_start_v = v_base + offset_v
    poly_l: list[list[float]] = []
    segs_l: list[dict[str, Any]] = []

    def _add_straight_local(u0: float, v0: float, u1: float, v1: float) -> None:
        ln = math.hypot(u1 - u0, v1 - v0)
        if ln <= _EPS:
            return
        p0 = _local_to_world_pt(origin, t_vec, n_vec, u0, v0)
        p1 = _local_to_world_pt(origin, t_vec, n_vec, u1, v1)
        segs_l.append(
            {
                "start": p0,
                "end": p1,
                "sweep_deg": 0.0,
                "arc_points": [],
                "length_mil": _r4(ln),
                "kind": "straight",
                "arc_center": None,
                "radius_mil": None,
            }
        )
        _append_unique_pt(poly_l, p0)
        _append_unique_pt(poly_l, p1)

    _add_straight_local(0.0, w_start_v, u_start, w_start_v)
    for seg in wave["segments"]:
        s_w = _local_to_world_pt(origin, t_vec, n_vec, seg["start"][0], seg["start"][1])
        e_w = _local_to_world_pt(origin, t_vec, n_vec, seg["end"][0], seg["end"][1])
        if seg["kind"] == "arc":
            c_w = _local_to_world_pt(origin, t_vec, n_vec, seg["arc_center"][0], seg["arc_center"][1])
            ap_w = [_local_to_world_pt(origin, t_vec, n_vec, p[0], p[1]) for p in seg["arc_points"]]
            segs_l.append(
                {
                    "start": s_w,
                    "end": e_w,
                    "sweep_deg": seg["sweep_deg"],
                    "arc_points": ap_w,
                    "length_mil": seg["length_mil"],
                    "kind": "arc",
                    "arc_center": c_w,
                    "radius_mil": seg["radius_mil"],
                }
            )
            for ap in ap_w:
                _append_unique_pt(poly_l, ap)
        else:
            segs_l.append(
                {
                    "start": s_w,
                    "end": e_w,
                    "sweep_deg": 0.0,
                    "arc_points": [],
                    "length_mil": seg["length_mil"],
                    "kind": "straight",
                    "arc_center": None,
                    "radius_mil": None,
                }
            )
            _append_unique_pt(poly_l, s_w)
            _append_unique_pt(poly_l, e_w)

    u_end = u_start + wave["span_used_mil"]
    _add_straight_local(u_end, w_start_v, span_mil, w_start_v)
    return poly_l, segs_l


def _build_lane_tracks(
    *,
    origin: tuple[float, float],
    t_vec: tuple[float, float],
    n_vec: tuple[float, float],
    span_mil: float,
    layer_id: int,
    width_mil: float,
    gap_mil: float,
    pos_net: str,
    neg_net: str | None,
    v_base: float,
    wave_params: tuple[float, int, float, float, float] | None,
) -> tuple[list[list[float]], list[dict[str, Any]], list[dict[str, Any]], float]:
    """Emit `(spine, segments, tracks, added_mil)` for a straight or round-meander lane."""
    is_diff = neg_net is not None and gap_mil > 0.0
    pair_off = 0.5 * (width_mil + gap_mil) if is_diff else 0.0

    if wave_params is None:
        p0 = _local_to_world_pt(origin, t_vec, n_vec, 0.0, v_base)
        p1 = _local_to_world_pt(origin, t_vec, n_vec, span_mil, v_base)
        spine = [p0, p1]
        segs = [
            {
                "start": p0,
                "end": p1,
                "sweep_deg": 0.0,
                "arc_points": [],
                "length_mil": _r4(span_mil),
                "kind": "straight",
                "arc_center": None,
                "radius_mil": None,
            }
        ]
        if is_diff:
            tracks = [
                {
                    "net": pos_net,
                    "layer_id": layer_id,
                    "width_mil": _r4(width_mil),
                    "points_mil": [
                        _local_to_world_pt(origin, t_vec, n_vec, 0.0, v_base + pair_off),
                        _local_to_world_pt(origin, t_vec, n_vec, span_mil, v_base + pair_off),
                    ],
                },
                {
                    "net": str(neg_net),
                    "layer_id": layer_id,
                    "width_mil": _r4(width_mil),
                    "points_mil": [
                        _local_to_world_pt(origin, t_vec, n_vec, 0.0, v_base - pair_off),
                        _local_to_world_pt(origin, t_vec, n_vec, span_mil, v_base - pair_off),
                    ],
                },
            ]
        else:
            tracks = [
                {
                    "net": pos_net,
                    "layer_id": layer_id,
                    "width_mil": _r4(width_mil),
                    "points_mil": spine,
                }
            ]
        return spine, segs, tracks, 0.0

    rad, n_u, amp, u_start, s_flip = wave_params
    c_wave = _build_round_wave_local(
        radius_mil=rad,
        units=n_u,
        amplitude_mil=amp,
        side_sign=s_flip,
        u_start=u_start,
        v_base=v_base,
        offset_v=0.0,
        width_mil=width_mil,
    )
    spine, segs = _transform_wave_to_world(
        origin, t_vec, n_vec, c_wave, span_mil, u_start, v_base, 0.0, s_flip
    )
    if is_diff:
        p_wave = _build_round_wave_local(
            radius_mil=rad,
            units=n_u,
            amplitude_mil=amp,
            side_sign=s_flip,
            u_start=u_start,
            v_base=v_base,
            offset_v=pair_off,
            width_mil=width_mil,
        )
        n_wave = _build_round_wave_local(
            radius_mil=rad,
            units=n_u,
            amplitude_mil=amp,
            side_sign=s_flip,
            u_start=u_start,
            v_base=v_base,
            offset_v=-pair_off,
            width_mil=width_mil,
        )
        p_poly, _ = _transform_wave_to_world(
            origin, t_vec, n_vec, p_wave, span_mil, u_start, v_base, pair_off, s_flip
        )
        n_poly, _ = _transform_wave_to_world(
            origin, t_vec, n_vec, n_wave, span_mil, u_start, v_base, -pair_off, s_flip
        )
        tracks = [
            {"net": pos_net, "layer_id": layer_id, "width_mil": _r4(width_mil), "points_mil": p_poly},
            {"net": str(neg_net), "layer_id": layer_id, "width_mil": _r4(width_mil), "points_mil": n_poly},
        ]
    else:
        tracks = [
            {"net": pos_net, "layer_id": layer_id, "width_mil": _r4(width_mil), "points_mil": spine}
        ]
    return spine, segs, tracks, c_wave["added_mil"]


def plan_bus_tune(config: Mapping[str, Any]) -> dict[str, Any]:
    """Jointly allocate non-colliding round-crest meanders on a straight uniform-axis corridor.

    Includes passive neighbor lanes (`extra_mil=0.0`) as copper obstacles so active meanders
    never encroach on adjacent signals. Returns `{ok, lanes, conflicts}`.
    """
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    origin = _pt2(config.get("origin_mil", (0.0, 0.0)), "config.origin_mil")
    axis = str(config.get("axis", "+X")).strip().upper()
    if axis not in _AXIS_BASIS:
        raise ValueError(f"config.axis must be one of {sorted(_AXIS_BASIS)}, got {config.get('axis')!r}")
    t_vec, n_vec = _AXIS_BASIS[axis]

    default_layer = int(config.get("layer_id", 1))
    span_mil = _pos(config["span_mil"], "config.span_mil")
    clr = _finite(config.get("clearance_mil", 4.0), "config.clearance_mil")
    min_leg_gap = _finite(config.get("min_leg_gap_mil", 12.0), "config.min_leg_gap_mil")
    max_amp = _pos(config.get("max_amplitude_mil", 50.0), "config.max_amplitude_mil")
    max_off = _finite(config.get("max_offset_mil", span_mil), "config.max_offset_mil")
    off_step = _pos(config.get("offset_step_mil", 4.0), "config.offset_step_mil")
    guard = _finite(config.get("guard_mil", 0.0), "config.guard_mil")
    max_units = int(config.get("max_units", 12))
    tol = _finite(config.get("tolerance_mil", 0.5), "config.tolerance_mil")
    if guard < 0.0 or max_off < 0.0 or clr < 0.0 or min_leg_gap < 0.0 or max_units < 1:
        raise ValueError("config numeric bounds invalid")
    if 2.0 * guard >= span_mil:
        raise ValueError("2 * guard_mil must be strictly smaller than span_mil")

    global_pitches = config.get("pitches_mil")
    global_radii = config.get("radii_mil")
    if global_pitches is not None and global_radii is not None:
        if len(global_pitches) != len(global_radii):
            raise ValueError("config pitches_mil and radii_mil length mismatch")
        for i, (pm, rm) in enumerate(zip(global_pitches, global_radii, strict=True)):
            _assert_round_pitch_radius(float(pm), float(rm), f"config.pair[{i}]")

    raw_lanes = config.get("lanes")
    if not isinstance(raw_lanes, Sequence) or isinstance(raw_lanes, (str, bytes)):
        raise ValueError("config.lanes must be a sequence of lane dicts")

    parsed_lanes: list[dict[str, Any]] = []
    for idx, ln in enumerate(raw_lanes):
        if not isinstance(ln, Mapping):
            raise ValueError(f"config.lanes[{idx}] must be a mapping")
        width = _pos(ln.get("width_mil", 5.0), f"lanes[{idx}].width_mil")
        gap = _finite(ln.get("gap_mil", 0.0), f"lanes[{idx}].gap_mil")
        if gap < 0.0:
            raise ValueError(f"lanes[{idx}].gap_mil must be >= 0")
        pos_net = str(ln.get("pos_net") or ln.get("net") or ln.get("name") or f"LANE_{idx}")
        neg_net_raw = ln.get("neg_net")
        neg_net = str(neg_net_raw) if (neg_net_raw and gap > 0.0) else None
        is_diff = neg_net is not None
        extra = _finite(ln.get("extra_mil", 0.0), f"lanes[{idx}].extra_mil")
        if extra < 0.0:
            raise ValueError(f"lanes[{idx}].extra_mil must be >= 0")
        lid = int(ln.get("layer_id", default_layer))
        # Determine lane transverse offset v0 relative to corridor origin.
        if ln.get("lane_offset_mil") is not None:
            v0 = _finite(ln["lane_offset_mil"], f"lanes[{idx}].lane_offset_mil")
        elif ln.get("v_mil") is not None:
            v0 = _finite(ln["v_mil"], f"lanes[{idx}].v_mil")
        elif ln.get("offset_mil") is not None:
            v0 = _finite(ln["offset_mil"], f"lanes[{idx}].offset_mil")
        elif ln.get("start_mil") is not None:
            sp = _pt2(ln["start_mil"], f"lanes[{idx}].start_mil")
            v0 = _dot(sp[0] - origin[0], sp[1] - origin[1], n_vec[0], n_vec[1])
        else:
            v0 = 0.0
        half_w = (width + 0.5 * gap) if is_diff else 0.5 * width
        parsed_lanes.append(
            {
                "idx": idx,
                "name": str(ln.get("name") or pos_net),
                "pos_net": pos_net,
                "neg_net": neg_net,
                "is_diff": is_diff,
                "width_mil": width,
                "gap_mil": gap,
                "half_w": half_w,
                "layer_id": lid,
                "v0": v0,
                "extra_mil": extra,
                "side_pref": ln.get("side", "auto"),
                "radius_mil": ln.get("radius_mil"),
                "pitch_mil": ln.get("pitch_mil"),
                "max_amplitude_mil": _pos(ln.get("max_amplitude_mil", max_amp), f"lanes[{idx}].max_amplitude_mil"),
                "max_units": int(ln.get("max_units", max_units)),
                "tolerance_mil": _finite(ln.get("tolerance_mil", tol), f"lanes[{idx}].tolerance_mil"),
            }
        )

    results_by_idx: dict[int, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    # Committed copper envelopes per copper layer: list[(idx, name, shapely_geom)].
    committed: dict[int, list[tuple[int, str, Any]]] = collections.defaultdict(list)

    def _lane_geom(spine: list[list[float]], half_w: float) -> Any:
        return LineString(spine).buffer(half_w, quad_segs=4)

    # Phase 1: Register all passive neighbor lanes first so active meanders never collide with them.
    passive = [ln for ln in parsed_lanes if ln["extra_mil"] <= _EPS]
    active = [ln for ln in parsed_lanes if ln["extra_mil"] > _EPS]

    for ln in passive:
        spine, segs, tracks, _ = _build_lane_tracks(
            origin=origin,
            t_vec=t_vec,
            n_vec=n_vec,
            span_mil=span_mil,
            layer_id=ln["layer_id"],
            width_mil=ln["width_mil"],
            gap_mil=ln["gap_mil"],
            pos_net=ln["pos_net"],
            neg_net=ln["neg_net"],
            v_base=ln["v0"],
            wave_params=None,
        )
        geom = _lane_geom(spine, ln["half_w"])
        status = "passive"
        for _o_idx, o_name, o_geom in committed[ln["layer_id"]]:
            d = geom.distance(o_geom)
            if d < clr - _RADIUS_GUARD_EPS:
                status = "conflict"
                conflicts.append(
                    {
                        "lane": ln["name"],
                        "other_lane": o_name,
                        "layer_id": ln["layer_id"],
                        "reason": "passive_lane_clearance",
                        "gap_mil": _r4(d),
                        "required_clearance_mil": _r4(clr),
                    }
                )
        committed[ln["layer_id"]].append((ln["idx"], ln["name"], geom))
        results_by_idx[ln["idx"]] = {
            "name": ln["name"],
            "layer_id": ln["layer_id"],
            "lane_offset_mil": _r4(ln["v0"]),
            "tracks": tracks,
            "spine": spine,
            "segments": segs,
            "added_mil": 0.0,
            "residual_mil": 0.0,
            "amplitude_mil": 0.0,
            "offset_mil": 0.0,
            "waves": 0,
            "side": 0,
            "status": status,
        }

    # Phase 2: Deterministically allocate active lanes (largest extra_mil first).
    active_sorted = sorted(active, key=lambda x: (-x["extra_mil"], abs(x["v0"]), x["idx"]))
    usable_span = span_mil - 2.0 * guard

    for ln in active_sorted:
        item_spec: dict[str, Any] = {
            "name": ln["name"],
            "width_mil": ln["width_mil"],
            "gap_mil": ln["gap_mil"],
            "span_mil": usable_span,
            "extra_mil": ln["extra_mil"],
            "max_amplitude_mil": ln["max_amplitude_mil"],
            "max_units": ln["max_units"],
        }
        if ln["radius_mil"] is not None:
            item_spec["radius_mil"] = ln["radius_mil"]
        if ln["pitch_mil"] is not None:
            item_spec["pitch_mil"] = ln["pitch_mil"]

        cands = fit_round_tune(
            [item_spec],
            target_extra_mil=ln["extra_mil"],
            pitches_mil=global_pitches,
            radii_mil=global_radii,
            clearance_mil=clr,
            min_leg_gap_mil=min_leg_gap,
            max_amplitude_mil=ln["max_amplitude_mil"],
            max_units=ln["max_units"],
        )

        sp_pref = ln["side_pref"]
        if isinstance(sp_pref, (int, float)) and not isinstance(sp_pref, bool):
            sides = [1.0 if float(sp_pref) >= 0.0 else -1.0]
        elif str(sp_pref).strip().lower() in {"+", "+1", "left", "up"}:
            sides = [1.0]
        elif str(sp_pref).strip().lower() in {"-", "-1", "right", "down"}:
            sides = [-1.0]
        else:
            sides = [1.0, -1.0]

        best_choice: dict[str, Any] | None = None
        best_key: tuple[float, float, float, float] | None = None
        others = committed[ln["layer_id"]]

        for cand in cands:
            w_span = cand["span_used_mil"]
            max_u_shift = min(max_off, usable_span - w_span)
            if max_u_shift < -_EPS:
                continue
            max_u_shift = max(0.0, max_u_shift)

            # Build deterministic longitudinal offset list (start, centered, stepped grid).
            shifts: list[float] = [0.0]
            mid_shift = 0.5 * (usable_span - w_span)
            if 0.0 < mid_shift <= max_u_shift + _EPS:
                shifts.append(min(mid_shift, max_u_shift))
            k = 1
            while k * off_step <= max_u_shift + _EPS and len(shifts) < 64:
                shifts.append(k * off_step)
                k += 1
            # Deduplicate keeping deterministic order.
            uniq_shifts: list[float] = []
            for sv in shifts:
                if all(abs(sv - prev) > 1e-4 for prev in uniq_shifts):
                    uniq_shifts.append(sv)

            for s_flip in sides:
                for u_shift in uniq_shifts:
                    u_start = guard + u_shift
                    spine, segs, tracks, added = _build_lane_tracks(
                        origin=origin,
                        t_vec=t_vec,
                        n_vec=n_vec,
                        span_mil=span_mil,
                        layer_id=ln["layer_id"],
                        width_mil=ln["width_mil"],
                        gap_mil=ln["gap_mil"],
                        pos_net=ln["pos_net"],
                        neg_net=ln["neg_net"],
                        v_base=ln["v0"],
                        wave_params=(cand["radius_mil"], cand["units"], cand["amplitude_mil"], u_start, s_flip),
                    )
                    geom = _lane_geom(spine, ln["half_w"])
                    min_gap = math.inf
                    ok_clear = True
                    for _o_idx, _o_name, o_geom in others:
                        d = geom.distance(o_geom)
                        if d < min_gap:
                            min_gap = d
                        if d < clr - _RADIUS_GUARD_EPS:
                            ok_clear = False
                            break
                    if not ok_clear:
                        continue

                    err = abs(added - ln["extra_mil"])
                    tol_bucket = 0.0 if err <= ln["tolerance_mil"] + _EPS else 1.0
                    # Prefer meeting tolerance, then small error, small amplitude/span, larger clearance.
                    key = (tol_bucket, round(err, 4), round(cand["compactness"], 4), -round(min(min_gap, 999.0), 3))
                    if best_key is None or key < best_key:
                        best_key = key
                        best_choice = {
                            "geom": geom,
                            "spine": spine,
                            "segments": segs,
                            "tracks": tracks,
                            "added_mil": added,
                            "residual_mil": added - ln["extra_mil"],
                            "amplitude_mil": cand["amplitude_mil"],
                            "offset_mil": u_start,
                            "waves": cand["units"],
                            "side": int(s_flip),
                            "radius_mil": cand["radius_mil"],
                            "pitch_mil": cand["pitch_mil"],
                            "min_clearance_mil": _r4(min_gap) if math.isfinite(min_gap) else None,
                            "status": "ok" if tol_bucket == 0.0 else "partial",
                        }
                # Early exit when an exact-tolerance solution fits with comfortable clearance.
                if best_choice is not None and best_choice["status"] == "ok" and best_key is not None and best_key[1] <= 0.1:
                    break
            if best_choice is not None and best_choice["status"] == "ok" and best_key is not None and best_key[1] <= 0.1:
                break

        if best_choice is None:
            spine, segs, tracks, _ = _build_lane_tracks(
                origin=origin,
                t_vec=t_vec,
                n_vec=n_vec,
                span_mil=span_mil,
                layer_id=ln["layer_id"],
                width_mil=ln["width_mil"],
                gap_mil=ln["gap_mil"],
                pos_net=ln["pos_net"],
                neg_net=ln["neg_net"],
                v_base=ln["v0"],
                wave_params=None,
            )
            geom = _lane_geom(spine, ln["half_w"])
            committed[ln["layer_id"]].append((ln["idx"], ln["name"], geom))
            conflicts.append(
                {
                    "lane": ln["name"],
                    "layer_id": ln["layer_id"],
                    "reason": "no_collision_free_round_meander",
                    "extra_mil": _r4(ln["extra_mil"]),
                    "achieved_mil": 0.0,
                }
            )
            results_by_idx[ln["idx"]] = {
                "name": ln["name"],
                "layer_id": ln["layer_id"],
                "lane_offset_mil": _r4(ln["v0"]),
                "tracks": tracks,
                "spine": spine,
                "segments": segs,
                "added_mil": 0.0,
                "residual_mil": _r4(-ln["extra_mil"]),
                "amplitude_mil": 0.0,
                "offset_mil": 0.0,
                "waves": 0,
                "side": 0,
                "status": "conflict",
            }
        else:
            committed[ln["layer_id"]].append((ln["idx"], ln["name"], best_choice["geom"]))
            if best_choice["status"] != "ok":
                conflicts.append(
                    {
                        "lane": ln["name"],
                        "layer_id": ln["layer_id"],
                        "reason": "extra_length_target_unmet",
                        "extra_mil": _r4(ln["extra_mil"]),
                        "achieved_mil": _r4(best_choice["added_mil"]),
                    }
                )
            results_by_idx[ln["idx"]] = {
                "name": ln["name"],
                "layer_id": ln["layer_id"],
                "lane_offset_mil": _r4(ln["v0"]),
                "tracks": best_choice["tracks"],
                "spine": best_choice["spine"],
                "segments": best_choice["segments"],
                "added_mil": _r4(best_choice["added_mil"]),
                "residual_mil": _r4(best_choice["residual_mil"]),
                "amplitude_mil": _r4(best_choice["amplitude_mil"]),
                "offset_mil": _r4(best_choice["offset_mil"]),
                "waves": best_choice["waves"],
                "side": best_choice["side"],
                "radius_mil": best_choice["radius_mil"],
                "pitch_mil": best_choice["pitch_mil"],
                "min_clearance_mil": best_choice["min_clearance_mil"],
                "status": best_choice["status"],
            }

    lanes_out = [results_by_idx[i] for i in range(len(parsed_lanes))]
    return {
        "ok": len(conflicts) == 0,
        "axis": axis,
        "span_mil": _r4(span_mil),
        "lanes": lanes_out,
        "conflicts": conflicts,
    }


# ---------------------------------------------------------------------------
# Internal Track Chain Builder (Zero BFS / Dijkstra / heapq)
# ---------------------------------------------------------------------------


def _snap_key(x: float, y: float, tol: float = 0.25) -> tuple[int, int]:
    return (int(round(x / tol)), int(round(y / tol)))


def _build_layer_chains(
    tracks: Sequence[PcbTrack],
    *,
    tol: float = 0.25,
) -> list[list[tuple[float, float]]]:
    """Deterministically walk connected track segments on a single `(net, layer)` into polylines."""
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for tr in tracks:
        p1 = (float(tr.x1), float(tr.y1))
        p2 = (float(tr.x2), float(tr.y2))
        if _dist(p1, p2) > 1e-4:
            segs.append((p1, p2))
    if not segs:
        return []

    adj: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
    keys: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for idx, (p1, p2) in enumerate(segs):
        k1 = _snap_key(p1[0], p1[1], tol)
        k2 = _snap_key(p2[0], p2[1], tol)
        if k1 == k2:
            continue
        keys.append((k1, k2))
        adj[k1].append(idx)
        adj[k2].append(idx)

    # Rebuild compact index mapping after dropping self-loop micro-segs.
    valid_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    adj = collections.defaultdict(list)
    keys = []
    for p1, p2 in segs:
        k1 = _snap_key(p1[0], p1[1], tol)
        k2 = _snap_key(p2[0], p2[1], tol)
        if k1 == k2:
            continue
        idx = len(valid_segs)
        valid_segs.append((p1, p2))
        keys.append((k1, k2))
        adj[k1].append(idx)
        adj[k2].append(idx)

    visited = [False] * len(valid_segs)
    chains: list[list[tuple[float, float]]] = []

    def _walk_from(start_key: tuple[int, int], start_edge: int) -> list[tuple[float, float]]:
        p1, p2 = valid_segs[start_edge]
        k1, k2 = keys[start_edge]
        visited[start_edge] = True
        if start_key == k1:
            pts = [p1, p2]
            cur_k = k2
        else:
            pts = [p2, p1]
            cur_k = k1

        while True:
            nxt_edge = None
            for e_idx in adj[cur_k]:
                if not visited[e_idx]:
                    nxt_edge = e_idx
                    break
            if nxt_edge is None:
                break
            visited[nxt_edge] = True
            np1, np2 = valid_segs[nxt_edge]
            nk1, nk2 = keys[nxt_edge]
            if cur_k == nk1:
                pts.append(np2)
                cur_k = nk2
            else:
                pts.append(np1)
                cur_k = nk1
            if len(adj[cur_k]) > 2:
                break
        return pts

    # Start chains at non-degree-2 vertices first (endpoints and branches).
    priority_nodes = sorted(k for k, es in adj.items() if len(es) != 2)
    for k in priority_nodes:
        for e_idx in adj[k]:
            if not visited[e_idx]:
                chains.append(_walk_from(k, e_idx))

    # Remaining pure cycles.
    for e_idx in range(len(valid_segs)):
        if not visited[e_idx]:
            chains.append(_walk_from(keys[e_idx][0], e_idx))

    return chains


def _merge_collinear_chain(
    pts: Sequence[tuple[float, float]],
    *,
    angle_tol_deg: float = 0.5,
) -> list[tuple[float, float]]:
    if len(pts) <= 2:
        return list(pts)
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        u1x, u1y, l1 = _unit(out[-1], pts[i])
        u2x, u2y, l2 = _unit(pts[i], pts[i + 1])
        if l1 <= 1e-5 or l2 <= 1e-5:
            continue
        dp = _clamp(_dot(u1x, u1y, u2x, u2y), -1.0, 1.0)
        ang = math.degrees(math.acos(dp))
        if ang <= angle_tol_deg:
            continue
        out.append(pts[i])
    if _dist(out[-1], pts[-1]) > 1e-5:
        out.append(pts[-1])
    return out


# ---------------------------------------------------------------------------
# 4. Flat-Top Meander Audit (`audit_round_tune`)
# ---------------------------------------------------------------------------


def audit_round_tune(pcb: ParsedPcb, nets: Sequence[str] | None = None) -> dict[str, Any]:
    """Detect flat-top meanders on same-net same-layer connected track chains.

    Flags straight segments sitting between two consecutive same-sign curved turns
    (or 45°-chamfered trapezoid crest turns) that are preceded or followed by an opposite
    turn shoulder. True round-crest tangent-arc waves (`pitch == 2 * radius`) pass clean.
    """
    filter_nets = {str(n) for n in nets} if nets is not None else None
    grouped: dict[tuple[str, int], list[PcbTrack]] = collections.defaultdict(list)
    for tr in pcb.tracks:
        if not tr.net or not is_copper_layer_id(int(tr.layer_id)):
            continue
        if filter_nets is not None and tr.net not in filter_nets:
            continue
        grouped[(tr.net, int(tr.layer_id))].append(tr)

    findings: list[dict[str, Any]] = []
    checked_nets: set[str] = set()

    for (net, lid), trs in sorted(grouped.items()):
        checked_nets.add(net)
        for raw_chain in _build_layer_chains(trs, tol=0.25):
            chain = _merge_collinear_chain(raw_chain, angle_tol_deg=0.5)
            if len(chain) < 5:
                continue

            seg_lens = [_dist(chain[i], chain[i + 1]) for i in range(len(chain) - 1)]
            turns: list[tuple[int, float]] = []  # (vertex_idx, signed_turn_deg)
            for i in range(1, len(chain) - 1):
                u1x, u1y, l1 = _unit(chain[i - 1], chain[i])
                u2x, u2y, l2 = _unit(chain[i], chain[i + 1])
                if l1 <= 1e-4 or l2 <= 1e-4:
                    continue
                cr = _cross(u1x, u1y, u2x, u2y)
                dp = _clamp(_dot(u1x, u1y, u2x, u2y), -1.0, 1.0)
                ang_deg = math.degrees(math.atan2(cr, dp))
                if abs(ang_deg) >= 1.0:
                    turns.append((i, ang_deg))

            if len(turns) < 3:
                continue

            # Cluster consecutive same-sign turns connected by uniform short arc chords.
            clusters: list[dict[str, Any]] = []
            cur_t = [turns[0]]
            cur_chords: list[float] = []

            def _flush_cluster(
                items_t: list[tuple[int, float]],
                chords: list[float],
                target: list[dict[str, Any]] = clusters,
            ) -> None:
                tot = sum(a for _, a in items_t)
                target.append(
                    {
                        "start_v": items_t[0][0],
                        "end_v": items_t[-1][0],
                        "sign": 1 if tot > 0 else -1,
                        "sweep_deg": abs(tot),
                        "count": len(items_t),
                        "max_chord": max(chords) if chords else 0.0,
                        "avg_chord": (sum(chords) / len(chords)) if chords else 0.0,
                    }
                )

            for nxt in turns[1:]:
                prev_v, prev_a = cur_t[-1]
                nxt_v, nxt_a = nxt
                same_sign = (prev_a > 0 and nxt_a > 0) or (prev_a < 0 and nxt_a < 0)
                if nxt_v == prev_v + 1 and same_sign:
                    chord = seg_lens[prev_v]
                    # A true discretized circular arc keeps uniform chord steps.
                    step_similar = (
                        not cur_chords
                        or chord <= 1.75 * max(cur_chords) + 1e-4
                    )
                    # Sharp chamfer/flat-top step >= 35° separated by >= 1.5 mil is NOT an arc chord.
                    is_sharp_flat = (
                        abs(prev_a) >= 35.0
                        and abs(nxt_a) >= 35.0
                        and chord >= 1.5
                    )
                    if step_similar and not is_sharp_flat and chord <= 25.0:
                        cur_t.append(nxt)
                        cur_chords.append(chord)
                        continue
                _flush_cluster(cur_t, cur_chords)
                cur_t = [nxt]
                cur_chords = []
            _flush_cluster(cur_t, cur_chords)

            for ci in range(len(clusters) - 1):
                ca = clusters[ci]
                cb = clusters[ci + 1]
                if ca["sign"] != cb["sign"]:
                    continue
                if cb["start_v"] != ca["end_v"] + 1:
                    continue
                flat_len = seg_lens[ca["end_v"]]
                if flat_len < 1.5:
                    continue
                max_ch = max(ca["max_chord"], cb["max_chord"])
                if max_ch > 0.0 and flat_len <= 1.75 * max_ch:
                    continue
                total_sweep = ca["sweep_deg"] + cb["sweep_deg"]
                if not (ca["sweep_deg"] >= 35.0 and cb["sweep_deg"] >= 35.0 and total_sweep >= 80.0):
                    continue

                has_prev = ci > 0 and clusters[ci - 1]["sign"] == -ca["sign"] and clusters[ci - 1]["sweep_deg"] >= 35.0
                has_next = (
                    ci + 2 < len(clusters)
                    and clusters[ci + 2]["sign"] == -cb["sign"]
                    and clusters[ci + 2]["sweep_deg"] >= 35.0
                )
                if not (has_prev or has_next):
                    continue

                kind = "rounded_flat_top" if total_sweep >= 130.0 else "trapezoid_flat_top"
                findings.append(
                    {
                        "net": net,
                        "layer_id": lid,
                        "flat_start_mil": _r4_pt(chain[ca["end_v"]]),
                        "flat_end_mil": _r4_pt(chain[cb["start_v"]]),
                        "flat_length_mil": _r4(flat_len),
                        "turn_a_deg": _r4(ca["sweep_deg"] * ca["sign"]),
                        "turn_b_deg": _r4(cb["sweep_deg"] * cb["sign"]),
                        "total_sweep_deg": _r4(total_sweep),
                        "has_prev_shoulder": has_prev,
                        "has_next_shoulder": has_next,
                        "kind": kind,
                    }
                )

    return {
        "ok": len(findings) == 0,
        "flat_top_count": len(findings),
        "nets_checked": sorted(checked_nets),
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# 5. Bidirectional Diff-Pair Window Sampling & Via Stagger/Station Delta
# ---------------------------------------------------------------------------


def _resolve_pad(pcb: ParsedPcb, ref_pin: str | None) -> PcbPad | None:
    if not ref_pin:
        return None
    s = str(ref_pin).strip()
    if "." not in s:
        raise ValueError(f"pad reference must be 'REF.PIN', got {ref_pin!r}")
    ref, pin = s.split(".", 1)
    comp = pcb.components.get(ref)
    if comp is None:
        return None
    for pad in comp.pads:
        if str(pad.num) == pin:
            return pad
    return None


def _all_net_vias(pcb: ParsedPcb, net: str) -> list[PcbVia]:
    return [v for v in (*pcb.vias, *pcb.footprint_vias) if v.net == net]


def _transition_vias_for_net(
    pcb: ParsedPcb,
    net: str,
) -> list[tuple[PcbVia, tuple[int, ...]]]:
    """Return `(via, sorted_touched_copper_layers)` for vias connecting >= 2 copper layers."""
    tracks = [t for t in pcb.tracks if t.net == net and is_copper_layer_id(int(t.layer_id))]
    out: list[tuple[PcbVia, tuple[int, ...]]] = []
    seen_xy: set[tuple[int, int]] = set()
    for v in _all_net_vias(pcb, net):
        xy_k = _snap_key(v.x, v.y, tol=0.5)
        if xy_k in seen_xy:
            continue
        touched: set[int] = set()
        for tr in tracks:
            tol = max(2.0, 0.5 * float(v.via_d) + 0.5 * float(tr.width) + 0.5)
            d = LineString([(tr.x1, tr.y1), (tr.x2, tr.y2)]).distance(Point(v.x, v.y))
            if d <= tol:
                touched.add(int(tr.layer_id))
        if len(touched) >= 2:
            seen_xy.add(xy_k)
            out.append((v, tuple(sorted(touched))))
    return out


def _trace_net_stations(
    pcb: ParsedPcb,
    net: str,
    src_xy: tuple[float, float] | None,
    trans_vias: list[tuple[PcbVia, tuple[int, ...]]],
) -> list[tuple[PcbVia, tuple[int, ...], float, tuple[float, float] | None]]:
    """Compute cumulative planar station `s` from `src_xy` to each transition via along `net`.

    Uses deterministic stack/DFS traversal (no BFS, no Dijkstra, no heapq). Returns
    `(via, layers, station_mil, incoming_tangent_xy)`.
    """
    if not trans_vias:
        return []

    tracks = [t for t in pcb.tracks if t.net == net and is_copper_layer_id(int(t.layer_id))]
    if not tracks:
        return []

    # Build endpoint graph per (layer_id, snapped_xy), linking transition vias across layers.
    def _node_id(lid: int, x: float, y: float) -> tuple[int, int, int]:
        kx, ky = _snap_key(x, y, tol=0.5)
        return (lid, kx, ky)

    adj: dict[tuple[int, int, int], list[tuple[tuple[int, int, int], float, tuple[float, float] | None, int | None]]] = collections.defaultdict(list)
    node_xy: dict[tuple[int, int, int], tuple[float, float]] = {}

    for tr in tracks:
        lid = int(tr.layer_id)
        p1 = (float(tr.x1), float(tr.y1))
        p2 = (float(tr.x2), float(tr.y2))
        ln = _dist(p1, p2)
        if ln <= 1e-4:
            continue
        n1 = _node_id(lid, p1[0], p1[1])
        n2 = _node_id(lid, p2[0], p2[1])
        node_xy[n1] = p1
        node_xy[n2] = p2
        ux, uy, _ = _unit(p1, p2)
        adj[n1].append((n2, ln, (ux, uy), None))
        adj[n2].append((n1, ln, (-ux, -uy), None))

    via_node_map: dict[int, list[tuple[int, int, int]]] = {}
    for v_idx, (v, lids) in enumerate(trans_vias):
        vnodes: list[tuple[int, int, int]] = []
        for lid in lids:
            best_n = None
            best_d = max(2.0, 0.5 * float(v.via_d) + 2.0)
            for nid, xy in node_xy.items():
                if nid[0] != lid:
                    continue
                d = _dist(xy, (v.x, v.y))
                if d <= best_d:
                    best_d = d
                    best_n = nid
            if best_n is not None:
                vnodes.append(best_n)
        via_node_map[v_idx] = vnodes
        for a_i in range(len(vnodes)):
            for b_i in range(a_i + 1, len(vnodes)):
                adj[vnodes[a_i]].append((vnodes[b_i], 0.0, None, v_idx))
                adj[vnodes[b_i]].append((vnodes[a_i], 0.0, None, v_idx))

    if not node_xy:
        return []

    # Choose start node closest to src_xy (or deterministic leftmost degree-1 node).
    if src_xy is not None:
        start_node = min(node_xy, key=lambda nid: _dist(node_xy[nid], src_xy))
    else:
        leaves = [nid for nid, es in adj.items() if sum(1 for e in es if e[1] > 0) == 1]
        pool = leaves if leaves else list(node_xy)
        start_node = min(pool, key=lambda nid: (node_xy[nid][0], node_xy[nid][1], nid[0]))

    # Simple DFS recording shortest simple cumulative planar distance seen to each node.
    via_best: dict[int, tuple[float, tuple[float, float] | None]] = {}
    node_to_vias: dict[tuple[int, int, int], list[int]] = collections.defaultdict(list)
    for v_idx, vnodes in via_node_map.items():
        for vn in vnodes:
            node_to_vias[vn].append(v_idx)

    best_node_dist: dict[tuple[int, int, int], float] = {start_node: 0.0}
    stack: list[tuple[tuple[int, int, int], float, tuple[float, float] | None, frozenset[tuple[int, int, int]]]] = [
        (start_node, 0.0, None, frozenset([start_node]))
    ]
    steps = 0
    while stack and steps < 20000:
        steps += 1
        cur, d_acc, last_tan, seen = stack.pop()
        for v_idx in node_to_vias.get(cur, ()):
            prev = via_best.get(v_idx)
            if prev is None or d_acc < prev[0]:
                via_best[v_idx] = (d_acc, last_tan)
        for nxt, elen, etan, _v_edge in adj[cur]:
            if nxt in seen:
                continue
            nd = d_acc + elen
            prev_best = best_node_dist.get(nxt)
            if prev_best is not None and nd >= prev_best - 1e-4:
                continue
            best_node_dist[nxt] = nd
            stack.append((nxt, nd, etan if etan is not None else last_tan, seen | {nxt}))

    out: list[tuple[PcbVia, tuple[int, ...], float, tuple[float, float] | None]] = []
    for v_idx, (v, lids) in enumerate(trans_vias):
        if v_idx in via_best:
            st, tan = via_best[v_idx]
            out.append((v, lids, st, tan))
        else:
            out.append((v, lids, _dist(node_xy[start_node], (v.x, v.y)), None))
    out.sort(key=lambda item: (item[2], item[0].x, item[0].y))
    return out


def _sample_one_direction(
    src_chains: list[tuple[LineString, list[PcbTrack]]],
    mate_chains: list[tuple[LineString, list[PcbTrack]]],
    *,
    direction: str,
    layer_id: int,
    step_mil: float,
    parallel_deg: float,
    edge_band: tuple[float, float] | None,
    max_gap_spread_mil: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Sample `src_chains` against `mate_chains` on one layer and return `(samples, windows)`."""
    if not src_chains or not mate_chains:
        return [], []

    def _width_at(line: LineString, trs: list[PcbTrack], pt: Point) -> float:
        best_w = float(trs[0].width) if trs else 0.0
        best_d = math.inf
        for tr in trs:
            d = LineString([(tr.x1, tr.y1), (tr.x2, tr.y2)]).distance(pt)
            if d < best_d:
                best_d = d
                best_w = float(tr.width)
        return best_w

    def _tangent_at(line: LineString, s: float) -> tuple[float, float]:
        ln = line.length
        h = min(0.5 * step_mil, 0.25, 0.25 * ln)
        p0 = line.interpolate(max(0.0, s - h))
        p1 = line.interpolate(min(ln, s + h))
        ux, uy, _ = _unit((p0.x, p0.y), (p1.x, p1.y))
        return (ux, uy)

    samples: list[dict[str, Any]] = []
    for chain_idx, (s_line, s_trs) in enumerate(src_chains):
        s_len = s_line.length
        if s_len <= 1e-4:
            continue
        n_samp = max(2, int(math.ceil(s_len / step_mil)) + 1)
        for k in range(n_samp):
            s = min(s_len, k * step_mil)
            pt = s_line.interpolate(s)
            t_s = _tangent_at(s_line, s)
            w_s = _width_at(s_line, s_trs, pt)

            best_gap = math.inf
            best_ang = 180.0
            for m_line, m_trs in mate_chains:
                _, q = nearest_points(pt, m_line)
                d_c = pt.distance(q)
                w_m = _width_at(m_line, m_trs, q)
                e_gap = d_c - 0.5 * (w_s + w_m)
                ms = m_line.project(q)
                t_m = _tangent_at(m_line, ms)
                dp = _clamp(abs(_dot(t_s[0], t_s[1], t_m[0], t_m[1])), 0.0, 1.0)
                ang = math.degrees(math.acos(dp))
                if e_gap < best_gap:
                    best_gap = e_gap
                    best_ang = ang

            samples.append(
                {
                    "chain_idx": chain_idx,
                    "station": s,
                    "xy": (pt.x, pt.y),
                    "edge_gap": best_gap,
                    "angle_deg": best_ang,
                    "parallel": best_ang <= parallel_deg + _EPS,
                }
            )

    if not samples:
        return [], []

    # Reference median edge gap for adaptive spread detection when no explicit band is given.
    par_gaps = sorted(sm["edge_gap"] for sm in samples if sm["parallel"])
    all_gaps = sorted(sm["edge_gap"] for sm in samples)
    ref_pool = par_gaps if par_gaps else all_gaps
    mid = len(ref_pool) // 2
    med_gap = ref_pool[mid] if len(ref_pool) % 2 == 1 else 0.5 * (ref_pool[mid - 1] + ref_pool[mid])

    # Classify each sample and group contiguous bad runs per chain.
    windows: list[dict[str, Any]] = []
    by_chain: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
    for sm in samples:
        by_chain[sm["chain_idx"]].append(sm)

    for c_samples in by_chain.values():
        cur_run: list[dict[str, Any]] = []
        cur_reasons: set[str] = set()

        def _flush(run: list[dict[str, Any]], reasons: set[str]) -> None:
            if not run:
                return
            # Suppress single-sample corner-only tangent blips when gap is still tightly coupled.
            if reasons == {"non_parallel"} and len(run) < 2:
                return
            eg = [x["edge_gap"] for x in run]
            windows.append(
                {
                    "direction": direction,
                    "layer_id": layer_id,
                    "start_station_mil": _r4(run[0]["station"]),
                    "end_station_mil": _r4(run[-1]["station"]),
                    "length_mil": _r4(run[-1]["station"] - run[0]["station"]),
                    "sample_count": len(run),
                    "min_edge_gap_mil": _r4(min(eg)),
                    "max_edge_gap_mil": _r4(max(eg)),
                    "median_edge_gap_mil": _r4(med_gap),
                    "reasons": sorted(reasons),
                    "start_xy": _r4_pt(run[0]["xy"]),
                    "end_xy": _r4_pt(run[-1]["xy"]),
                }
            )

        for sm in c_samples:
            reasons_here: set[str] = set()
            if edge_band is not None:
                if sm["edge_gap"] < edge_band[0] - 1e-4 or sm["edge_gap"] > edge_band[1] + 1e-4:
                    reasons_here.add("gap_out_of_band")
            else:
                if abs(sm["edge_gap"] - med_gap) > max_gap_spread_mil + 1e-4:
                    reasons_here.add("gap_spread_exceeded")
            if not sm["parallel"]:
                reasons_here.add("non_parallel")

            if reasons_here:
                cur_run.append(sm)
                cur_reasons |= reasons_here
            else:
                _flush(cur_run, cur_reasons)
                cur_run = []
                cur_reasons = set()
        _flush(cur_run, cur_reasons)

    return samples, windows


def _pair_layer_chains(pcb: ParsedPcb, net: str, layer_id: int) -> list[tuple[LineString, list[PcbTrack]]]:
    trs = [t for t in pcb.tracks if t.net == net and int(t.layer_id) == layer_id]
    raw_chains = _build_layer_chains(trs, tol=0.25)
    out: list[tuple[LineString, list[PcbTrack]]] = []
    for ch in raw_chains:
        if len(ch) >= 2:
            ls = LineString(ch)
            if ls.length > 1e-4:
                out.append((ls, trs))
    return out


def sample_pair_windows(
    pcb: ParsedPcb,
    pairs: Sequence[Mapping[str, Any]],
    step_mil: float = 1.0,
    parallel_deg: float = 5.0,
    max_gap_spread_mil: float = 2.0,
    max_stagger_mil: float = 15.0,
    max_station_delta_mil: float = 15.0,
) -> dict[str, Any]:
    """Sample differential pairs bidirectionally via Shapely and audit decoupling & via sync."""
    step = _pos(step_mil, "step_mil")
    p_deg = _pos(parallel_deg, "parallel_deg")
    max_spread = _finite(max_gap_spread_mil, "max_gap_spread_mil")
    max_stag = _finite(max_stagger_mil, "max_stagger_mil")
    max_sta = _finite(max_station_delta_mil, "max_station_delta_mil")

    details: list[dict[str, Any]] = []
    total_decoupled = 0
    total_stagger_v = 0
    total_station_v = 0

    for p_idx, pair in enumerate(pairs):
        name = str(pair.get("name", f"pair_{p_idx}"))
        pos_net = str(pair["pos_net"])
        neg_net = str(pair["neg_net"])
        src_pad = _resolve_pad(pcb, pair.get("src_pad"))
        src_xy = (float(src_pad.x), float(src_pad.y)) if src_pad is not None else None
        raw_band = pair.get("edge_gap_mil")
        edge_band: tuple[float, float] | None = None
        if raw_band is not None:
            if len(raw_band) != 2:
                raise ValueError(f"pairs[{p_idx}].edge_gap_mil must be [lo, hi]")
            edge_band = (_finite(raw_band[0], "edge_gap_mil[0]"), _finite(raw_band[1], "edge_gap_mil[1]"))

        p_layers = {int(t.layer_id) for t in pcb.tracks if t.net == pos_net and is_copper_layer_id(int(t.layer_id))}
        n_layers = {int(t.layer_id) for t in pcb.tracks if t.net == neg_net and is_copper_layer_id(int(t.layer_id))}
        common_layers = sorted(p_layers & n_layers)

        len_pos = sum(_dist((t.x1, t.y1), (t.x2, t.y2)) for t in pcb.tracks if t.net == pos_net)
        len_neg = sum(_dist((t.x1, t.y1), (t.x2, t.y2)) for t in pcb.tracks if t.net == neg_net)

        layer_stats: dict[str, dict[str, Any]] = {}
        windows: list[dict[str, Any]] = []
        for lid in common_layers:
            p_chains = _pair_layer_chains(pcb, pos_net, lid)
            n_chains = _pair_layer_chains(pcb, neg_net, lid)
            sp_pn, win_pn = _sample_one_direction(
                p_chains,
                n_chains,
                direction="pos_to_neg",
                layer_id=lid,
                step_mil=step,
                parallel_deg=p_deg,
                edge_band=edge_band,
                max_gap_spread_mil=max_spread,
            )
            sp_np, win_np = _sample_one_direction(
                n_chains,
                p_chains,
                direction="neg_to_pos",
                layer_id=lid,
                step_mil=step,
                parallel_deg=p_deg,
                edge_band=edge_band,
                max_gap_spread_mil=max_spread,
            )
            all_s = sp_pn + sp_np
            par_s = [s["edge_gap"] for s in all_s if s["parallel"]]
            use_g = sorted(par_s if par_s else [s["edge_gap"] for s in all_s])
            if use_g:
                mid = len(use_g) // 2
                med = use_g[mid] if len(use_g) % 2 == 1 else 0.5 * (use_g[mid - 1] + use_g[mid])
                spread = use_g[-1] - use_g[0]
                layer_stats[str(lid)] = {
                    "sample_count": len(all_s),
                    "parallel_ratio_pct": _r4(100.0 * len(par_s) / max(1, len(all_s))),
                    "median_edge_gap_mil": _r4(med),
                    "min_edge_gap_mil": _r4(use_g[0]),
                    "max_edge_gap_mil": _r4(use_g[-1]),
                    "spread_mil": _r4(spread),
                }
            windows.extend(win_pn)
            windows.extend(win_np)

        # Transition via stagger (tangential offset) vs cumulative planar station delta.
        p_tvias = _trace_net_stations(pcb, pos_net, src_xy, _transition_vias_for_net(pcb, pos_net))
        n_tvias = _trace_net_stations(pcb, neg_net, src_xy, _transition_vias_for_net(pcb, neg_net))
        via_checks: list[dict[str, Any]] = []
        stag_v = 0
        sta_v = 0
        n_common = min(len(p_tvias), len(n_tvias))
        for k in range(n_common):
            vp, lp, sp_s, tp = p_tvias[k]
            vn, ln, sn_s, tn = n_tvias[k]
            t_ref = tp if tp is not None else tn
            dx, dy = float(vp.x) - float(vn.x), float(vp.y) - float(vn.y)
            if t_ref is not None:
                stagger = abs(_dot(dx, dy, t_ref[0], t_ref[1]))
            else:
                stagger = math.hypot(dx, dy)
            station_delta = abs(sp_s - sn_s)
            is_stag_bad = stagger > max_stag + _EPS
            is_sta_bad = station_delta > max_sta + _EPS
            if is_stag_bad:
                stag_v += 1
            if is_sta_bad:
                sta_v += 1
            via_checks.append(
                {
                    "index": k,
                    "pos_via_xy": _r4_pt((vp.x, vp.y)),
                    "neg_via_xy": _r4_pt((vn.x, vn.y)),
                    "pos_layers": list(lp),
                    "neg_layers": list(ln),
                    "pos_station_mil": _r4(sp_s),
                    "neg_station_mil": _r4(sn_s),
                    "via_stagger_mil": _r4(stagger),
                    "station_delta_mil": _r4(station_delta),
                    "stagger_violation": is_stag_bad,
                    "station_delta_violation": is_sta_bad,
                }
            )
        if len(p_tvias) != len(n_tvias):
            stag_v += abs(len(p_tvias) - len(n_tvias))
            sta_v += abs(len(p_tvias) - len(n_tvias))

        total_decoupled += len(windows)
        total_stagger_v += stag_v
        total_station_v += sta_v

        details.append(
            {
                "name": name,
                "pos_net": pos_net,
                "neg_net": neg_net,
                "len_pos_mil": _r4(len_pos),
                "len_neg_mil": _r4(len_neg),
                "skew_mil": _r4(abs(len_pos - len_neg)),
                "common_layers": common_layers,
                "layer_stats": layer_stats,
                "decoupled_windows": windows,
                "via_checks": via_checks,
                "via_stagger_violations": stag_v,
                "station_delta_violations": sta_v,
            }
        )

    return {
        "ok": total_decoupled == 0 and total_stagger_v == 0 and total_station_v == 0,
        "pairs_checked": len(pairs),
        "decoupled_window_count": total_decoupled,
        "via_stagger_violations": total_stagger_v,
        "station_delta_violations": total_station_v,
        "details": details,
    }


# ---------------------------------------------------------------------------
# 6. Same-Layer Group Sync & USB Type-C Dual-Row A6/B6 & A7/B7 Audit
# ---------------------------------------------------------------------------


def _audit_typec_bridges(
    pcb: ParsedPcb,
    *,
    max_bridge_mil: float,
    max_offlayer_mil: float,
) -> list[dict[str, Any]]:
    """Detect USB Type-C dual-row A6/B6 and A7/B7 bridge length & off-layer stub violations."""
    issues: list[dict[str, Any]] = []
    dual_pairs = (("A6", "B6"), ("A7", "B7"))

    for des, comp in sorted(pcb.components.items()):
        pad_map: dict[str, PcbPad] = {}
        for pad in comp.pads:
            key = str(pad.num).strip().upper()
            if key in {"A6", "B6", "A7", "B7"}:
                pad_map[key] = pad
        for pin_a, pin_b in dual_pairs:
            pa = pad_map.get(pin_a)
            pb = pad_map.get(pin_b)
            if pa is None or pb is None or not pa.net or pa.net != pb.net:
                continue
            net = pa.net
            pad_layer = int(pa.layer_id)
            tracks = [t for t in pcb.tracks if t.net == net and is_copper_layer_id(int(t.layer_id))]
            vias = _all_net_vias(pcb, net)

            # Build small copper graph for this single net (track edges + via zero-length transitions).
            def _nid(lid: int, x: float, y: float) -> tuple[int, int, int]:
                kx, ky = _snap_key(x, y, tol=0.5)
                return (lid, kx, ky)

            adj: dict[tuple[int, int, int], list[tuple[tuple[int, int, int], float, int, int]]] = collections.defaultdict(list)
            node_xy: dict[tuple[int, int, int], tuple[float, float]] = {}
            for ti, tr in enumerate(tracks):
                lid = int(tr.layer_id)
                p1 = (float(tr.x1), float(tr.y1))
                p2 = (float(tr.x2), float(tr.y2))
                ln = _dist(p1, p2)
                if ln <= 1e-4:
                    continue
                n1 = _nid(lid, p1[0], p1[1])
                n2 = _nid(lid, p2[0], p2[1])
                node_xy[n1] = p1
                node_xy[n2] = p2
                adj[n1].append((n2, ln, lid, ti))
                adj[n2].append((n1, ln, lid, ti))

            # Connect nodes that share a via on the same net.
            for v in vias:
                vnodes = [
                    nid
                    for nid, xy in node_xy.items()
                    if _dist(xy, (v.x, v.y)) <= max(2.0, 0.5 * float(v.via_d) + 2.0)
                ]
                for i in range(len(vnodes)):
                    for j in range(i + 1, len(vnodes)):
                        adj[vnodes[i]].append((vnodes[j], 0.0, 0, -1))
                        adj[vnodes[j]].append((vnodes[i], 0.0, 0, -1))

            def _nodes_near_pad(
                pad: PcbPad,
                nodes_map: dict[tuple[int, int, int], tuple[float, float]] = node_xy,
                net_vias: list[PcbVia] = vias,
            ) -> set[tuple[int, int, int]]:
                rad = max(0.5 * max(pad.width, pad.height) + 1.0, 2.0)
                out: set[tuple[int, int, int]] = set()
                # Direct copper nodes on the pad's own layer (or any layer for TH pads).
                for nid, xy in nodes_map.items():
                    if (int(pad.layer_id) == 12 or nid[0] == int(pad.layer_id)) and _dist(xy, (pad.x, pad.y)) <= rad:
                        out.add(nid)
                # Also include nodes reached directly via a plated via-in-pad.
                for v in net_vias:
                    if _dist((v.x, v.y), (pad.x, pad.y)) <= rad:
                        v_rad = max(2.0, 0.5 * float(v.via_d) + 2.0)
                        for nid, xy in nodes_map.items():
                            if _dist(xy, (v.x, v.y)) <= v_rad:
                                out.add(nid)
                return out

            start_nodes = _nodes_near_pad(pa)
            end_nodes = _nodes_near_pad(pb)
            if not start_nodes or not end_nodes:
                issues.append(
                    {
                        "designator": des,
                        "pins": [pin_a, pin_b],
                        "net": net,
                        "kind": "typec_bridge_open",
                        "bridge_length_mil": None,
                        "offlayer_mil": 0.0,
                    }
                )
                continue

            # Deterministic DFS for shortest simple bridge path between A and B.
            best_len = math.inf
            best_offlayer = 0.0
            best_edges: set[int] = set()
            # Track other component pads (excluding pa, pb) to distinguish dangling stubs from routes.
            foreign_pad_nodes: set[tuple[int, int, int]] = set()
            for o_des, o_comp in pcb.components.items():
                for o_pad in o_comp.pads:
                    if o_des == des and o_pad.num.upper() in {pin_a, pin_b}:
                        continue
                    if o_pad.net == net:
                        foreign_pad_nodes |= _nodes_near_pad(o_pad)

            best_node_d: dict[tuple[int, int, int], float] = {}
            stack: list[tuple[tuple[int, int, int], float, float, frozenset[tuple[int, int, int]], frozenset[int]]] = [
                (sn, 0.0, 0.0, frozenset([sn]), frozenset()) for sn in sorted(start_nodes)
            ]
            steps = 0
            while stack and steps < 20000:
                steps += 1
                cur, d_acc, off_acc, seen_n, seen_e = stack.pop()
                if d_acc >= best_len:
                    continue
                if cur in end_nodes:
                    best_len = d_acc
                    best_offlayer = off_acc
                    best_edges = set(seen_e)
                    continue
                for nxt, elen, elid, eidx in adj[cur]:
                    if nxt in seen_n:
                        continue
                    nd = d_acc + elen
                    if nd >= best_len:
                        continue
                    prev_nd = best_node_d.get(nxt)
                    if prev_nd is not None and nd >= prev_nd - 1e-4:
                        continue
                    best_node_d[nxt] = nd
                    n_off = off_acc + (elen if (eidx >= 0 and pad_layer in {1, 2} and elid != pad_layer) else 0.0)
                    ne = seen_e | ({eidx} if eidx >= 0 else set())
                    stack.append((nxt, nd, n_off, seen_n | {nxt}, ne))

            if not math.isfinite(best_len):
                issues.append(
                    {
                        "designator": des,
                        "pins": [pin_a, pin_b],
                        "net": net,
                        "kind": "typec_bridge_open",
                        "bridge_length_mil": None,
                        "offlayer_mil": 0.0,
                    }
                )
                continue

            # Measure dangling off-layer stubs branching off the bridge (never reaching a foreign pad).
            dangling_offlayer = 0.0
            if pad_layer in {1, 2}:
                off_tracks = [
                    (i, tr)
                    for i, tr in enumerate(tracks)
                    if int(tr.layer_id) != pad_layer and i not in best_edges
                ]
                if off_tracks:
                    # Group off-layer unused tracks into connected components via simple DFS.
                    off_adj: dict[tuple[int, int, int], list[tuple[tuple[int, int, int], float, int]]] = collections.defaultdict(list)
                    off_nodes: set[tuple[int, int, int]] = set()
                    for oi, otr in off_tracks:
                        olid = int(otr.layer_id)
                        n1 = _nid(olid, otr.x1, otr.y1)
                        n2 = _nid(olid, otr.x2, otr.y2)
                        ln = _dist((otr.x1, otr.y1), (otr.x2, otr.y2))
                        off_adj[n1].append((n2, ln, oi))
                        off_adj[n2].append((n1, ln, oi))
                        off_nodes.add(n1)
                        off_nodes.add(n2)
                    seen_off: set[tuple[int, int, int]] = set()
                    for seed in sorted(off_nodes):
                        if seed in seen_off:
                            continue
                        comp_nodes: set[tuple[int, int, int]] = set()
                        comp_edges: set[int] = set()
                        comp_len = 0.0
                        stk = [seed]
                        seen_off.add(seed)
                        while stk:
                            cn = stk.pop()
                            comp_nodes.add(cn)
                            for nn, elen, ei in off_adj[cn]:
                                if ei not in comp_edges:
                                    comp_edges.add(ei)
                                    comp_len += elen
                                if nn not in seen_off:
                                    seen_off.add(nn)
                                    stk.append(nn)
                        if not (comp_nodes & foreign_pad_nodes):
                            dangling_offlayer = max(dangling_offlayer, comp_len)

            if best_len > max_bridge_mil + _EPS:
                issues.append(
                    {
                        "designator": des,
                        "pins": [pin_a, pin_b],
                        "net": net,
                        "kind": "typec_bridge_too_long",
                        "bridge_length_mil": _r4(best_len),
                        "limit_mil": _r4(max_bridge_mil),
                        "offlayer_mil": _r4(best_offlayer),
                    }
                )
            eff_off = max(best_offlayer, dangling_offlayer)
            if eff_off > max_offlayer_mil + _EPS:
                issues.append(
                    {
                        "designator": des,
                        "pins": [pin_a, pin_b],
                        "net": net,
                        "kind": "typec_offlayer_stub",
                        "bridge_length_mil": _r4(best_len),
                        "offlayer_mil": _r4(eff_off),
                        "limit_mil": _r4(max_offlayer_mil),
                    }
                )
    return issues


def audit_same_layer_and_typec(
    pcb: ParsedPcb,
    groups: Sequence[Mapping[str, Any]],
    typec_max_bridge_mil: float = 120.0,
    typec_max_offlayer_mil: float = 60.0,
) -> dict[str, Any]:
    """Audit matched-layer routing, synchronized transitions, and Type-C A6/B6 & A7/B7 bridges."""
    max_bridge = _pos(typec_max_bridge_mil, "typec_max_bridge_mil")
    max_off = _finite(typec_max_offlayer_mil, "typec_max_offlayer_mil")

    layer_mismatches = 0
    unsync_transitions = 0
    details: list[dict[str, Any]] = []

    for g_idx, grp in enumerate(groups):
        name = str(grp.get("name", f"group_{g_idx}"))
        expected_layers = {int(x) for x in grp["expected_layers"]} if grp.get("expected_layers") else None

        nets: list[str] = []
        pairs_in_group: list[tuple[str, str]] = []
        if grp.get("pos_net") and grp.get("neg_net"):
            pn, nn = str(grp["pos_net"]), str(grp["neg_net"])
            nets.extend([pn, nn])
            pairs_in_group.append((pn, nn))
        for p_item in grp.get("pairs", ()) or ():
            pn, nn = str(p_item["pos_net"]), str(p_item["neg_net"])
            if pn not in nets:
                nets.append(pn)
            if nn not in nets:
                nets.append(nn)
            pairs_in_group.append((pn, nn))
        for n_item in grp.get("nets", ()) or ():
            ns = str(n_item)
            if ns not in nets:
                nets.append(ns)

        layers_by_net: dict[str, list[int]] = {}
        trans_by_net: dict[str, list[tuple[PcbVia, tuple[int, ...]]]] = {}
        for net in nets:
            lids = sorted({int(t.layer_id) for t in pcb.tracks if t.net == net and is_copper_layer_id(int(t.layer_id))})
            layers_by_net[net] = lids
            trans_by_net[net] = _transition_vias_for_net(pcb, net)

        grp_mismatches: list[str] = []
        grp_unsync: list[str] = []

        if expected_layers is not None:
            for net, lids in layers_by_net.items():
                if set(lids) != expected_layers:
                    layer_mismatches += 1
                    grp_mismatches.append(f"{net} layers {lids} != expected {sorted(expected_layers)}")

        layer_sets = {tuple(lids) for lids in layers_by_net.values()}
        if len(layer_sets) > 1:
            layer_mismatches += 1
            grp_mismatches.append(f"unmatched layers across group: {layers_by_net}")

        # Check transition layer-pair multisets across all nets in group.
        trans_sigs = {
            net: sorted(lids for _v, lids in tv)
            for net, tv in trans_by_net.items()
        }
        if len({tuple(sig) for sig in trans_sigs.values()}) > 1:
            unsync_transitions += 1
            grp_unsync.append(f"unsynchronized layer transitions: {trans_sigs}")

        # Spatial sync check for explicit diff pairs (or 2-net groups).
        check_pairs = list(pairs_in_group)
        if not check_pairs and len(nets) == 2:
            check_pairs.append((nets[0], nets[1]))
        for pn, nn in check_pairs:
            ptv = sorted(trans_by_net.get(pn, ()), key=lambda item: (item[0].x, item[0].y))
            ntv = sorted(trans_by_net.get(nn, ()), key=lambda item: (item[0].x, item[0].y))
            if len(ptv) == len(ntv):
                for (vp, lp), (vn, ln) in zip(ptv, ntv, strict=True):
                    d_v = _dist((vp.x, vp.y), (vn.x, vn.y))
                    if lp != ln or d_v > 50.0 + _EPS:
                        unsync_transitions += 1
                        grp_unsync.append(
                            f"pair ({pn}, {nn}) desynced transition vias: dist={d_v:.2f} mil, layers {lp} vs {ln}"
                        )

        details.append(
            {
                "name": name,
                "nets": nets,
                "layers_by_net": layers_by_net,
                "transition_layers_by_net": {k: [list(x) for x in v] for k, v in trans_sigs.items()},
                "layer_mismatches": grp_mismatches,
                "unsync_transitions": grp_unsync,
            }
        )

    typec_issues = _audit_typec_bridges(
        pcb,
        max_bridge_mil=max_bridge,
        max_offlayer_mil=max_off,
    )
    return {
        "ok": layer_mismatches == 0 and unsync_transitions == 0 and len(typec_issues) == 0,
        "layer_mismatch_count": layer_mismatches,
        "unsync_transition_count": unsync_transitions,
        "typec_issues": typec_issues,
        "details": details,
    }


# ---------------------------------------------------------------------------
# 7. Acute Tangent Acid-Trap Audit (`audit_acute_tangent_angles`)
# ---------------------------------------------------------------------------


def _osculating_tangent(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
) -> tuple[float, float] | None:
    """Compute outgoing unit tangent at `p0` along the circle passing through `(p0, p1, p2)`."""
    x1, y1 = p1[0] - p0[0], p1[1] - p0[1]
    x2, y2 = p2[0] - p0[0], p2[1] - p0[1]
    denom = 2.0 * _cross(x1, y1, x2, y2)
    if abs(denom) <= 1e-8:
        return None
    l1_sq = x1 * x1 + y1 * y1
    l2_sq = x2 * x2 + y2 * y2
    # Center relative to p0.
    cx = (y2 * l1_sq - y1 * l2_sq) / denom
    cy = (x1 * l2_sq - x2 * l1_sq) / denom
    # Vector from center to p0 is (-cx, -cy); tangent is perpendicular aligned toward p1.
    tx, ty = -cy, cx
    t_len = math.hypot(tx, ty)
    if t_len <= 1e-9:
        return None
    tx, ty = tx / t_len, ty / t_len
    if _dot(tx, ty, x1, y1) < 0.0:
        tx, ty = -tx, -ty
    return (tx, ty)


def _point_in_pad(pad: PcbPad, x: float, y: float, margin: float = 0.5) -> bool:
    dx, dy = abs(x - pad.x), abs(y - pad.y)
    return dx <= 0.5 * pad.width + margin and dy <= 0.5 * pad.height + margin


def audit_acute_tangent_angles(
    pcb: ParsedPcb,
    min_angle_deg: float = 90.0,
) -> dict[str, Any]:
    """Flag acute inside tangent angles (`< min_angle_deg`) at vertices, T-junctions, pads, and vias."""
    min_ang = _pos(min_angle_deg, "min_angle_deg")
    grouped: dict[tuple[str, int], list[PcbTrack]] = collections.defaultdict(list)
    for tr in pcb.tracks:
        if tr.net and is_copper_layer_id(int(tr.layer_id)) and _dist((tr.x1, tr.y1), (tr.x2, tr.y2)) > 0.1:
            grouped[(tr.net, int(tr.layer_id))].append(tr)

    findings_map: dict[tuple[str, int, int, int, str], dict[str, Any]] = {}

    def _record(net: str, lid: int, x: float, y: float, ang: float, kind: str, ref: str | None = None) -> None:
        key = (net, lid, int(round(x * 10.0)), int(round(y * 10.0)), kind)
        prev = findings_map.get(key)
        if prev is None or ang < prev["angle_deg"]:
            findings_map[key] = {
                "net": net,
                "layer_id": lid,
                "pos_mil": _r4_pt((x, y)),
                "angle_deg": _r4(ang),
                "kind": kind,
                "ref": ref,
            }

    def _check_vectors(
        net: str,
        lid: int,
        x: float,
        y: float,
        vecs: list[tuple[float, float]],
        kind: str,
        ref: str | None = None,
    ) -> None:
        for i in range(len(vecs)):
            for j in range(i + 1, len(vecs)):
                dp = _clamp(_dot(vecs[i][0], vecs[i][1], vecs[j][0], vecs[j][1]), -1.0, 1.0)
                ang = math.degrees(math.acos(dp))
                # Ignore identical overlapping duplicates (~0°), flag all real acute traps (< min_ang).
                if 0.5 <= ang < min_ang - 1e-3:
                    _record(net, lid, x, y, ang, kind, ref)

    # Index pads and vias by net for fast outlet checks.
    pads_by_net: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for des, comp in pcb.components.items():
        for pad in comp.pads:
            if pad.net:
                pads_by_net[pad.net].append((f"{des}.{pad.num}", pad))
    vias_by_net: dict[str, list[PcbVia]] = collections.defaultdict(list)
    for v in (*pcb.vias, *pcb.footprint_vias):
        if v.net:
            vias_by_net[v.net].append(v)

    for (net, lid), trs in sorted(grouped.items()):
        # Map snapped node -> list of (track_idx, other_pt, base_outgoing_unit_vec, seg_len).
        node_out: dict[tuple[int, int], list[tuple[int, tuple[float, float], tuple[float, float], float]]] = collections.defaultdict(list)
        node_xy: dict[tuple[int, int], tuple[float, float]] = {}

        for ti, tr in enumerate(trs):
            p1 = (float(tr.x1), float(tr.y1))
            p2 = (float(tr.x2), float(tr.y2))
            ux, uy, ln = _unit(p1, p2)
            k1 = _snap_key(p1[0], p1[1], tol=0.25)
            k2 = _snap_key(p2[0], p2[1], tol=0.25)
            node_xy.setdefault(k1, p1)
            node_xy.setdefault(k2, p2)
            node_out[k1].append((ti, p2, (ux, uy), ln))
            node_out[k2].append((ti, p1, (-ux, -uy), ln))

        def _refined_vec(
            origin: tuple[float, float],
            entry: tuple[int, tuple[float, float], tuple[float, float], float],
            node_map: dict[tuple[int, int], list[tuple[int, tuple[float, float], tuple[float, float], float]]] = node_out,
        ) -> tuple[float, float]:
            ti, nxt_pt, base_v, ln = entry
            # Refine tangent via 3-point osculating circle when entering a short discretized arc chord.
            if ln <= 8.0:
                nk = _snap_key(nxt_pt[0], nxt_pt[1], tol=0.25)
                conts = [c for c in node_map.get(nk, ()) if c[0] != ti]
                if len(conts) == 1 and conts[0][3] <= 8.0:
                    _, p2, cont_v, _ = conts[0]
                    dp = _clamp(_dot(base_v[0], base_v[1], cont_v[0], cont_v[1]), -1.0, 1.0)
                    step_ang = math.degrees(math.acos(dp))
                    if 0.5 <= step_ang <= 25.0:
                        osc = _osculating_tangent(origin, nxt_pt, p2)
                        if osc is not None:
                            return osc
            return base_v

        # 1. Shared track-endpoint vertices.
        for k, entries in node_out.items():
            if len(entries) < 2:
                continue
            ox, oy = node_xy[k]
            vecs = [_refined_vec((ox, oy), e) for e in entries]
            _check_vectors(net, lid, ox, oy, vecs, "track_vertex")

        # 2. Mid-segment T-junctions where an endpoint lands strictly inside another track.
        for k, entries in node_out.items():
            ox, oy = node_xy[k]
            ep_ids = {e[0] for e in entries}
            pt = Point(ox, oy)
            for ti, tr in enumerate(trs):
                if ti in ep_ids:
                    continue
                p1, p2 = (float(tr.x1), float(tr.y1)), (float(tr.x2), float(tr.y2))
                if LineString([p1, p2]).distance(pt) <= 0.35:
                    ux, uy, _ = _unit(p1, p2)
                    vecs = [(ux, uy), (-ux, -uy)] + [_refined_vec((ox, oy), e) for e in entries]
                    _check_vectors(net, lid, ox, oy, vecs, "t_junction")

        # 3. Pad outlets (including multiple tracks exiting different spots on the same pad).
        for ref_pin, pad in pads_by_net.get(net, ()):
            if int(pad.layer_id) not in {lid, 12}:
                continue
            vecs: list[tuple[float, float]] = []
            for tr in trs:
                p1 = (float(tr.x1), float(tr.y1))
                p2 = (float(tr.x2), float(tr.y2))
                in1 = _point_in_pad(pad, p1[0], p1[1], margin=0.5)
                in2 = _point_in_pad(pad, p2[0], p2[1], margin=0.5)
                if in1 and not in2:
                    ux, uy, _ = _unit(p1, p2)
                    vecs.append((ux, uy))
                elif in2 and not in1:
                    ux, uy, _ = _unit(p2, p1)
                    vecs.append((ux, uy))
            if len(vecs) >= 2:
                _check_vectors(net, lid, pad.x, pad.y, vecs, "pad_outlet", ref=ref_pin)

        # 4. Via outlets (multiple tracks exiting the same via on the same copper layer).
        for via in vias_by_net.get(net, ()):
            v_rad = max(0.5 * float(via.via_d), 1.0) + 0.5
            vecs = []
            for tr in trs:
                p1 = (float(tr.x1), float(tr.y1))
                p2 = (float(tr.x2), float(tr.y2))
                in1 = _dist(p1, (via.x, via.y)) <= v_rad
                in2 = _dist(p2, (via.x, via.y)) <= v_rad
                if in1 and not in2:
                    ux, uy, _ = _unit(p1, p2)
                    vecs.append((ux, uy))
                elif in2 and not in1:
                    ux, uy, _ = _unit(p2, p1)
                    vecs.append((ux, uy))
            if len(vecs) >= 2:
                _check_vectors(net, lid, via.x, via.y, vecs, "via_outlet", ref=via.via_id)

    findings = sorted(
        findings_map.values(),
        key=lambda f: (f["net"], f["layer_id"], f["angle_deg"], f["pos_mil"][0], f["pos_mil"][1]),
    )
    return {
        "ok": len(findings) == 0,
        "acute_count": len(findings),
        "min_angle_deg": float(min_ang),
        "findings": findings,
    }


__all__ = [
    "MIL_PER_MM",
    "mm_to_mil",
    "mil_to_mm",
    "make_rounded45_spine",
    "make_rounded45_pair",
    "fit_round_tune",
    "plan_bus_tune",
    "audit_round_tune",
    "sample_pair_windows",
    "audit_same_layer_and_typec",
    "audit_acute_tangent_angles",
]
