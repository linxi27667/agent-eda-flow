"""True 2D BGA Ball-Array Fanout Engine (4-Quadrant Dogbone + 6L/8L+ Free VIPPO).

Detects genuine 2D BGA grids (`>= 36` SMD balls, `0.40–1.00 mm` pitch, interior grid balls present —
strictly excluding single-ring QFN/LQFP packages) and synthesizes collision-free fanouts:

  1. **4-Quadrant Dogbone Fanout** (default for `>= 0.65 mm` pitch or `bga_vippo=False`):
     - Outermost 1–2 rings escape straight outward on the mounting outer layer when inter-ball channel
       clearance permits (no unnecessary vias).
     - Inner rings route at 45° toward their owning quadrant (`NE`/`NW`/`SE`/`SW`) midpoint and drop a
       stackup-matched free via (`14/8 mil` on `6L+`, `24.2/12.1 mil` on `2–4L`) down to assigned inner
       signal layers or reference planes.
  2. **6L/8L+ Free VIPPO (Via-in-Pad Plated Over) Fanout** (`6L+` boards when `bga_vippo=True` or
     `bga_vippo=None` with `0.40 <= pitch_mm < 0.65`):
     - Skips NC / DNC / unconnected balls completely.
     - Drops centered vias (`14/8 mil` free standard on `>= 0.50 mm` pitch; flags HDI microvia warning
       below `0.48 mm` pitch rather than shorting adjacent via rings) directly on inner signal/power/GND
       balls while escaping Ring 0 straight outward on the outer layer to keep via density clean.
     - Assigns GND/power balls straight to matching inner reference planes and signal balls round-robin
       across inner signal layers to prevent single-layer escape bottlenecks.

Non-BGA ordinary SMD pads (`0402`/`0603`/`QFP`/`QFN`) are never treated as VIPPO targets.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from .eprj3_parser import ParsedPcb, PcbComponent, PcbPad, active_copper_layers
from .pcb_writer import TrackSpec, ViaSpec

MIL_PER_MM = 1.0 / 0.0254
NC_NET_RE = re.compile(r"^(?:|NC|N/C|DNC\d*|NO_CONNECT)$", re.IGNORECASE)
GND_NET_RE = re.compile(r"^(?:GND|AGND|PGND|DGND|VSS|VSSA|AVSS|DVSS|GND_\w+|VSS_\w+)$", re.IGNORECASE)
PWR_NET_RE = re.compile(
    r"^(?:VDD|VCC|VPP|VBAT|VBUS|VIN|DVDD|AVDD|VDDIO|VDDC|VREF|VCAP|VSYS|V3V3|V1V8|3V3|1V8|1V2|1V1|0V8|5V|\+?\d+[VP]\d*)",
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


def select_bga_fanout_mode(
    bga: BgaArrayInfo,
    layer_count: int,
    *,
    bga_vippo: bool | None = None,
) -> str:
    """Choose `'vippo'` or `'dogbone'` for a detected 2D BGA array on a board with `layer_count` layers."""
    if layer_count >= 6:
        if bga_vippo is True:
            return "vippo"
        if bga_vippo is False:
            return "dogbone"
        if 0.40 <= bga.pitch_mm < 0.65:
            return "vippo"
        return "dogbone"
    # On <6L boards, never auto-enable VIPPO (avoid paid/risky open via-in-pad on 2L/4L)
    return "dogbone"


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


def _resolve_layer_roles(
    pcb: ParsedPcb,
    *,
    routing_layers: tuple[int, ...] = (),
    plane_layers: tuple[int, ...] = (),
) -> tuple[list[int], list[int], list[int]]:
    """Return `(inner_signal_layers, gnd_plane_layers, pwr_plane_layers)` for the active stackup."""
    cu = active_copper_layers(pcb)
    inner_ids = sorted(lid for lid in cu if 15 <= lid <= 46)
    if not inner_ids:
        return ([2 if 2 in cu else 1], [2 if 2 in cu else 1], [1])

    explicit_route = [lid for lid in routing_layers if lid in inner_ids]
    explicit_plane = [lid for lid in plane_layers if lid in inner_ids]

    if explicit_route:
        inner_sig = explicit_route
        planes = [lid for lid in inner_ids if lid not in set(inner_sig)]
    elif explicit_plane:
        planes = explicit_plane
        inner_sig = [lid for lid in inner_ids if lid not in set(planes)]
    elif len(cu) == 6 and inner_ids == [15, 16, 17, 18]:
        # Canonical 6L: L2(15)=GND, L3(16)=SIG, L4(17)=PWR, L5(18)=GND
        planes = [15, 17, 18]
        inner_sig = [16]
    elif len(cu) == 8 and inner_ids == [15, 16, 17, 18, 19, 20]:
        # Canonical 8L: L2(15)=GND, L3(16)=SIG, L4(17)=SIG, L5(18)=PWR/GND, L6(19)=SIG, L7(20)=GND
        planes = [15, 18, 20]
        inner_sig = [16, 17, 19]
    elif len(cu) >= 10:
        # High layer count: protect L2(15), L(N-1), and alternating center plane(s)
        planes = [inner_ids[0], inner_ids[len(inner_ids) // 2], inner_ids[-1]]
        inner_sig = [lid for lid in inner_ids if lid not in set(planes)]
    else:
        planes = [inner_ids[0], inner_ids[-1]] if len(inner_ids) >= 2 else list(inner_ids)
        inner_sig = [lid for lid in inner_ids if lid not in set(planes)]

    if not inner_sig:
        inner_sig = [inner_ids[0]]

    # Distinguish GND vs PWR reference planes by layer name when present
    gnd_planes: list[int] = []
    pwr_planes: list[int] = []
    for lid in planes:
        lname = str((pcb.layers.get(lid) or {}).get("layerName") or "").upper()
        if "PWR" in lname or "POWER" in lname:
            pwr_planes.append(lid)
        else:
            gnd_planes.append(lid)
    if not gnd_planes:
        gnd_planes = list(planes[:1])
    if not pwr_planes:
        pwr_planes = [planes[len(planes) // 2]] if len(planes) >= 2 else list(gnd_planes)
    return (inner_sig, gnd_planes, pwr_planes)


def _quadrant_escape_vec(ball: BgaBall, bga: BgaArrayInfo) -> tuple[float, float]:
    """Return unit diagonal direction `(sx, sy)` (`±1, ±1`) pointing outward into the ball's quadrant."""
    sx = 1.0 if ball.pad.x >= bga.center_x else -1.0
    sy = 1.0 if ball.pad.y >= bga.center_y else -1.0
    return (sx, sy)


def _outer_escape_dir(ball: BgaBall, bga: BgaArrayInfo) -> tuple[float, float]:
    """Return straight orthogonal outward unit direction for Ring 0 / Ring 1 outer escapes."""
    d_left = ball.col_idx
    d_right = (bga.cols - 1) - ball.col_idx
    d_bot = ball.row_idx
    d_top = (bga.rows - 1) - ball.row_idx
    best = min(d_left, d_right, d_bot, d_top)
    if best == d_top:
        return (0.0, 1.0)
    if best == d_bot:
        return (0.0, -1.0)
    if best == d_right:
        return (1.0, 0.0)
    return (-1.0, 0.0)


def _seg_pt_dist(x1: float, y1: float, x2: float, y2: float, px: float, py: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _check_fanout_integrity(
    bga: BgaArrayInfo,
    tracks: list[TrackSpec],
    vias: list[ViaSpec],
    *,
    min_track_gap_mil: float = 2.0,
    min_via_gap_mil: float = 2.0,
    min_hole_gap_mil: float = 6.0,
) -> list[str]:
    """Verify zero shorts and zero overlapping vias across a synthesized BGA fanout."""
    issues: list[str] = []
    # Via-to-via overlap / drill clearance check
    for i in range(len(vias)):
        va = vias[i]
        for j in range(i + 1, len(vias)):
            vb = vias[j]
            d = math.hypot(va.x - vb.x, va.y - vb.y)
            ring_gap = d - 0.5 * (va.via_d + vb.via_d)
            hole_gap = d - 0.5 * (va.hole_d + vb.hole_d)
            if ring_gap < min_via_gap_mil or hole_gap < min_hole_gap_mil:
                issues.append(
                    f"via_overlap:{va.net}@({va.x:.1f},{va.y:.1f})<->{vb.net}@({vb.x:.1f},{vb.y:.1f}):ring={ring_gap:.2f}mil,hole={hole_gap:.2f}mil"
                )
                if len(issues) >= 12:
                    return issues

    # Foreign-net track-to-ball-pad check on mounting layer
    for tr in tracks:
        if tr.layer_id != bga.layer_id:
            continue
        hw = tr.width * 0.5
        for b in bga.balls:
            if b.pad.net == tr.net:
                continue
            pr = max(b.pad.width, b.pad.height) * 0.5
            d = _seg_pt_dist(tr.x1, tr.y1, tr.x2, tr.y2, b.pad.x, b.pad.y)
            if d < hw + pr + min_track_gap_mil:
                issues.append(
                    f"track_pad_short:{tr.net}->pad({b.pad.num}:{b.pad.net}):gap={d - hw - pr:.2f}mil"
                )
                if len(issues) >= 12:
                    return issues

    # Foreign-net via-to-ball-pad check (VIPPO via sits cleanly on its own net's ball, never a foreign ball)
    for v in vias:
        vr = v.via_d * 0.5
        for b in bga.balls:
            if b.pad.net == v.net:
                continue
            pr = max(b.pad.width, b.pad.height) * 0.5
            d = math.hypot(v.x - b.pad.x, v.y - b.pad.y)
            if d < vr + pr + min_track_gap_mil:
                issues.append(
                    f"via_pad_short:{v.net}->pad({b.pad.num}:{b.pad.net}):gap={d - vr - pr:.2f}mil"
                )
                if len(issues) >= 12:
                    return issues
    return issues


def synthesize_bga_fanout(
    pcb: ParsedPcb,
    *,
    bga_vippo: bool | None = None,
    mode_override: str | None = None,
    trace_width_mil: float = 4.0,
    clearance_mil: float = 4.0,
    via_od_mil: float | None = None,
    via_drill_mil: float | None = None,
    routing_layers: tuple[int, ...] = (),
    plane_layers: tuple[int, ...] = (),
) -> dict[str, Any]:
    """Synthesize 4-quadrant Dogbone or 6L/8L+ VIPPO fanout for all 2D BGA arrays in `pcb`.

    Returns:
      `{"ok", "arrays", "tracks", "vias", "layer_assignments", "vippo_pad_keys", "warnings", "stats"}`.
    """
    cu_layers = active_copper_layers(pcb)
    layer_count = len(cu_layers)
    is_6plus = layer_count >= 6
    bga_arrays = detect_bga_arrays(pcb)
    if not bga_arrays:
        return {
            "ok": True,
            "arrays": [],
            "tracks": [],
            "vias": [],
            "layer_assignments": {},
            "vippo_pad_keys": set(),
            "warnings": [],
            "stats": {"bga_count": 0, "tracks_added": 0, "vias_added": 0, "nc_skipped": 0},
        }

    inner_sig_layers, gnd_planes, pwr_planes = _resolve_layer_roles(
        pcb, routing_layers=routing_layers, plane_layers=plane_layers
    )
    all_tracks: list[TrackSpec] = []
    all_vias: list[ViaSpec] = []
    layer_assignments: dict[str, int] = {}
    vippo_pad_keys: set[tuple[str, str]] = set()
    warnings: list[str] = []
    array_reports: list[dict[str, Any]] = []
    total_nc = 0
    total_gnd_pwr_vias = 0
    total_sig_vias = 0
    total_outer_escapes = 0
    all_ok = True

    for bga in bga_arrays:
        if mode_override in {"dogbone", "vippo"}:
            mode = mode_override
            if mode == "vippo" and not is_6plus:
                warnings.append(f"{bga.designator}: VIPPO requested on {layer_count}L board (<6L); falling back to dogbone.")
                mode = "dogbone"
        else:
            mode = select_bga_fanout_mode(bga, layer_count, bga_vippo=bga_vippo)

        # Select stackup-appropriate via geometry (JLCPCB 6L+ free 14/8 mil default)
        default_od = 14.0 if is_6plus else 24.2
        default_dr = 8.0 if is_6plus else 12.1
        eff_od = float(via_od_mil) if via_od_mil is not None else default_od
        eff_dr = float(via_drill_mil) if via_drill_mil is not None else default_dr
        requires_hdi_microvia = False

        if mode == "vippo" and (bga.pitch_mil - eff_od) < 3.5:
            # Below ~0.46 mm pitch, 14 mil OD via rings cannot maintain >=3.5 mil ring-to-ring gap.
            # Clamp cleanly and flag HDI microvia requirement honestly rather than emitting shorted rings.
            eff_od = round(max(10.0, bga.pitch_mil - 4.0), 2)
            eff_dr = round(min(eff_dr, max(4.0, eff_od - 4.0)), 2)
            requires_hdi_microvia = True
            warnings.append(
                f"{bga.designator}: pitch {bga.pitch_mm:.2f} mm ({bga.pitch_mil:.1f} mil) requires HDI microvia "
                f"({eff_od:.1f}/{eff_dr:.1f} mil) to keep >=4.0 mil via-to-via gap."
            )

        bga_tracks: list[TrackSpec] = []
        bga_vias: list[ViaSpec] = []
        bga_nc = 0
        bga_outer = 0
        bga_gp_vias = 0
        bga_sig_vias = 0
        used_via_xy: list[tuple[float, float, str]] = []
        outer_stub_len = max(bga.pitch_mil * 0.75, 16.0)
        sig_rr_idx = 0

        # Deterministic sorting: outer rings first, then quadrant, then distance from center
        ordered_balls = sorted(
            bga.balls,
            key=lambda b: (b.ring_depth, b.quadrant, b.row_idx, b.col_idx),
        )
        avg_ball_d = sum(max(b.pad.width, b.pad.height) for b in bga.balls) / len(bga.balls)
        channel_gap = bga.pitch_mil - avg_ball_d
        ring1_outer_ok = (channel_gap >= trace_width_mil + 2.0 * max(3.0, clearance_mil - 0.5))

        for ball in ordered_balls:
            if ball.net_role == "nc":
                bga_nc += 1
                continue
            p = ball.pad
            net = p.net
            lid = bga.layer_id

            # Ring 0 always escapes cleanly outward on mounting layer for signals (zero wasted vias on perimeter!)
            # Ring 1 also escapes straight outward in dogbone mode when inter-ball channel fits a trace cleanly.
            do_outer_escape = (
                ball.net_role == "sig"
                and (
                    ball.ring_depth == 0
                    or (mode == "dogbone" and ball.ring_depth == 1 and ring1_outer_ok)
                )
            )
            if do_outer_escape:
                ux, uy = _outer_escape_dir(ball, bga)
                # Escape straight out past the perimeter ball row (+ stagger for ring 1)
                dist_steps = ball.ring_depth + 1
                ex = round(p.x + ux * (dist_steps * bga.pitch_mil * 0.5 + outer_stub_len * 0.45), 3)
                ey = round(p.y + uy * (dist_steps * bga.pitch_mil * 0.5 + outer_stub_len * 0.45), 3)
                # Confirm outer stub clears neighboring foreign balls cleanly; otherwise drop a via instead.
                stub_ok = all(
                    ob.pad.net == net
                    or _seg_pt_dist(p.x, p.y, ex, ey, ob.pad.x, ob.pad.y)
                    >= (trace_width_mil * 0.5 + max(ob.pad.width, ob.pad.height) * 0.5 + max(2.5, clearance_mil - 1.0))
                    for ob in bga.balls
                )
                if stub_ok:
                    bga_tracks.append(TrackSpec(net, lid, round(p.x, 3), round(p.y, 3), ex, ey, trace_width_mil, True))
                    layer_assignments.setdefault(net, lid)
                    bga_outer += 1
                    continue

            # Assign destination layer for vertical via drop
            if ball.net_role == "gnd":
                target_lid = gnd_planes[0]
            elif ball.net_role == "pwr":
                target_lid = pwr_planes[0]
            else:
                target_lid = inner_sig_layers[sig_rr_idx % len(inner_sig_layers)]
                sig_rr_idx += 1
            layer_assignments[net] = target_lid

            if mode == "vippo":
                vx, vy = round(p.x, 3), round(p.y, 3)
                v = ViaSpec(net, vx, vy, eff_od, eff_dr, True)
                bga_vias.append(v)
                used_via_xy.append((vx, vy, net))
                vippo_pad_keys.add((bga.designator, p.num))
                if ball.net_role in {"gnd", "pwr"}:
                    bga_gp_vias += 1
                else:
                    bga_sig_vias += 1
                continue

            # 4-Quadrant 45-degree Dogbone Fanout
            sx, sy = _quadrant_escape_vec(ball, bga)
            diag_offset = 0.5 * bga.pitch_mil
            cand_offsets = [
                (sx * diag_offset, sy * diag_offset),
                (-sx * diag_offset, sy * diag_offset),
                (sx * diag_offset, -sy * diag_offset),
                (-sx * diag_offset, -sy * diag_offset),
            ]
            placed_db = False
            for ox, oy in cand_offsets:
                vx = round(p.x + ox, 3)
                vy = round(p.y + oy, 3)
                # Ensure zero via-to-via overlap and zero foreign ball collision
                v_ok = all(
                    math.hypot(vx - uvx, vy - uvy) >= eff_od + max(2.0, clearance_mil - 1.5)
                    for uvx, uvy, _un in used_via_xy
                )
                if not v_ok:
                    continue
                p_ok = all(
                    ob.pad.net == net
                    or math.hypot(vx - ob.pad.x, vy - ob.pad.y)
                    >= 0.5 * (eff_od + max(ob.pad.width, ob.pad.height)) + max(2.0, clearance_mil - 1.5)
                    for ob in bga.balls
                )
                if not p_ok:
                    continue
                bga_tracks.append(TrackSpec(net, lid, round(p.x, 3), round(p.y, 3), vx, vy, trace_width_mil, True))
                bga_vias.append(ViaSpec(net, vx, vy, eff_od, eff_dr, True))
                used_via_xy.append((vx, vy, net))
                if ball.net_role in {"gnd", "pwr"}:
                    bga_gp_vias += 1
                else:
                    bga_sig_vias += 1
                placed_db = True
                break

            if not placed_db:
                warnings.append(
                    f"{bga.designator}.{p.num} ({net}): could not fit {eff_od:.1f}/{eff_dr:.1f} mil dogbone via at {bga.pitch_mm:.2f} mm pitch."
                )

        # Self-audit zero shorts / zero overlaps inside this BGA footprint
        integrity_issues = _check_fanout_integrity(
            bga,
            bga_tracks,
            bga_vias,
            min_track_gap_mil=2.0,
            min_via_gap_mil=2.0,
            min_hole_gap_mil=min(6.0, eff_od - eff_dr + 2.0),
        )
        if integrity_issues:
            all_ok = False
            warnings.extend(f"{bga.designator}: {iss}" for iss in integrity_issues)

        all_tracks.extend(bga_tracks)
        all_vias.extend(bga_vias)
        total_nc += bga_nc
        total_outer_escapes += bga_outer
        total_gnd_pwr_vias += bga_gp_vias
        total_sig_vias += bga_sig_vias
        array_reports.append(
            {
                "designator": bga.designator,
                "mode": mode,
                "pitch_mm": bga.pitch_mm,
                "pitch_mil": bga.pitch_mil,
                "rows": bga.rows,
                "cols": bga.cols,
                "ball_count": bga.ball_count,
                "interior_count": bga.interior_count,
                "via_od_mil": eff_od,
                "via_drill_mil": eff_dr,
                "requires_hdi_microvia": requires_hdi_microvia,
                "outer_escapes": bga_outer,
                "plane_vias": bga_gp_vias,
                "signal_vias": bga_sig_vias,
                "nc_skipped": bga_nc,
                "inner_signal_layers": inner_sig_layers,
                "integrity_issues": integrity_issues,
            }
        )

    return {
        "ok": all_ok,
        "arrays": array_reports,
        "tracks": all_tracks,
        "vias": all_vias,
        "layer_assignments": layer_assignments,
        "vippo_pad_keys": vippo_pad_keys,
        "warnings": warnings,
        "stats": {
            "bga_count": len(bga_arrays),
            "tracks_added": len(all_tracks),
            "vias_added": len(all_vias),
            "outer_escapes": total_outer_escapes,
            "plane_vias": total_gnd_pwr_vias,
            "signal_vias": total_sig_vias,
            "nc_skipped": total_nc,
        },
    }
