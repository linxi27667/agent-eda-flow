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

import collections
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .eprj3_parser import ParsedPcb, PcbComponent, PcbPad, active_copper_layers
from .master_rules import recommend_bus_layer
from .pcb_writer import TrackSpec, ViaSpec

MIL_PER_MM = 1.0 / 0.0254
NC_NET_RE = re.compile(r"^(?:|NC|N/C|DNC\d*|NO_CONNECT)$", re.IGNORECASE)
XTAL_NET_RE = re.compile(
    r"(?:^|_)(?:CLK24M|CLK32K|XTAL\d*|OSC|HSE|LSE)(?:_?(?:XIN|XOUT|XI|XO|IN|OUT|P|N|\d*))?$",
    re.IGNORECASE,
)
GND_NET_RE = re.compile(r"^(?:GND|AGND|PGND|DGND|VSS|VSSA|AVSS|DVSS|GND_\w+|VSS_\w+)$", re.IGNORECASE)
PWR_NET_RE = re.compile(
    r"^(?:VDD|VCC|VPP|VBAT|VBUS|VIN|DVDD|AVDD|VDDIO|VDDC|VREF|VCAP|VSYS|V3V3|V1V8|3V3|1V8|1V2|1V1|0V8|5V|\+?\d+[VP]\d*)",
    re.IGNORECASE,
)

_BGA_BUS_GROUP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("FMC_D", re.compile(r"^(FMC\d*_D(?:Q|ATA)?)\d+$", re.IGNORECASE)),
    ("FMC_A", re.compile(r"^(FMC\d*_A(?:DDR)?)\d+$", re.IGNORECASE)),
    ("FMC", re.compile(r"^(FMC\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("SDRAM", re.compile(r"^(SDRAM\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("LPDDR", re.compile(r"^(LPDDR\d*X?(?:_CH\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("DDR", re.compile(r"^(DDR\d*(?:_CH\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI_CSI", re.compile(r"^(MIPI_CSI\d*|CSI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI_DSI", re.compile(r"^(MIPI_DSI\d*|DSI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI", re.compile(r"^(MIPI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("HDMI", re.compile(r"^(HDMI\d*|TMDS\d*|EDP\d*|DP\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("PCIE", re.compile(r"^(PCIE\d*(?:_X\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RGMII", re.compile(r"^(RGMII\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RMII", re.compile(r"^(RMII\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("ETH", re.compile(r"^(ETH\d*|GMAC\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("SDIO", re.compile(r"^(SDMMC\d*|SDIO\d*|EMMC\d*|MMC\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RGB", re.compile(r"^(RGB\d*|LCD\d*|LTDC\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
)


def classify_bga_bus_group(net: str) -> str | None:
    """Return canonical functional bus group key for BGA bus nets (`LPDDR4`, `MIPI`, `HDMI`, `PCIE`, `RGMII`, `SDIO`, `FMC`, `RGB`)."""
    s = (net or "").strip()
    if not s or NC_NET_RE.match(s) or GND_NET_RE.match(s) or PWR_NET_RE.match(s):
        return None
    for _label, rx in _BGA_BUS_GROUP_PATTERNS:
        m = rx.match(s)
        if m:
            return m.group(1).upper()
    return None


def _stratify_inner_signal_layers(inner_sig_layers: Sequence[int]) -> tuple[list[int], list[int]]:
    """Split inner signal layers into `(upper_inner, lower_inner)` for BGA ring-depth stratification.

    Ring 1-3 -> upper inner layers (`L3/L4` = `[16, 17]`);
    Deep Ring 4+ -> lower inner layers (`L6/L8/L9/L10` = `[19]` on 8L, `[20, 21]` on 10L, `[21, 23]` on 12L).
    """
    lids = list(inner_sig_layers)
    if not lids:
        return ([1], [1])
    if len(lids) == 1:
        return (lids, lids)
    if len(lids) == 2:
        return ([lids[0]], [lids[1]])
    return (lids[:2], lids[2:])


@dataclass(frozen=True)
class BgaBusPortal:
    """Ordered BGA perimeter bus-escape portal feeding `river_router.route_master_bus_rivers()`."""

    bga_designator: str
    bus_group: str
    net: str
    layer_id: int
    portal_xy: tuple[float, float]
    via_xy: tuple[float, float]
    exit_edge: str  # "E" | "W" | "N" | "S"
    lane_order: int
    ring_depth: int
    tracks: tuple[TrackSpec, ...]


def _collect_crystal_nets(pcb: ParsedPcb) -> set[str]:
    """Return uppercase net names belonging to passive crystal clusters (never fan out via dogbone/VIPPO!)."""
    from .pcb_placer import discover_crystal_clusters

    out: set[str] = set()
    for cl in discover_crystal_clusters(pcb):
        for key in ("net_a", "net_b", "ic_net_a", "ic_net_b"):
            val = cl.get(key)
            if val:
                out.add(str(val).strip().upper())
    return out


def _is_crystal_net(net: str, crystal_nets_upper: set[str]) -> bool:
    s = (net or "").strip()
    if not s:
        return False
    u = s.upper()
    return u in crystal_nets_upper or bool(XTAL_NET_RE.search(s))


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


def _seg_seg_dist(
    ax1: float, ay1: float, ax2: float, ay2: float, bx1: float, by1: float, bx2: float, by2: float
) -> float:
    def _o(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    o1 = _o(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _o(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _o(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _o(bx1, by1, bx2, by2, ax2, ay2)
    if (o1 * o2 < 0.0) and (o3 * o4 < 0.0):
        return 0.0
    return min(
        _seg_pt_dist(ax1, ay1, ax2, ay2, bx1, by1),
        _seg_pt_dist(ax1, ay1, ax2, ay2, bx2, by2),
        _seg_pt_dist(bx1, by1, bx2, by2, ax1, ay1),
        _seg_pt_dist(bx1, by1, bx2, by2, ax2, ay2),
    )


def _pt_rect_dist(px: float, py: float, rx1: float, ry1: float, rx2: float, ry2: float) -> float:
    dx = max(0.0, rx1 - px, px - rx2)
    dy = max(0.0, ry1 - py, py - ry2)
    return math.hypot(dx, dy)


def _seg_rect_dist(
    x1: float, y1: float, x2: float, y2: float, rx1: float, ry1: float, rx2: float, ry2: float
) -> float:
    if (rx1 <= x1 <= rx2 and ry1 <= y1 <= ry2) or (rx1 <= x2 <= rx2 and ry1 <= y2 <= ry2):
        return 0.0
    return min(
        _pt_rect_dist(x1, y1, rx1, ry1, rx2, ry2),
        _pt_rect_dist(x2, y2, rx1, ry1, rx2, ry2),
        _seg_seg_dist(x1, y1, x2, y2, rx1, ry1, rx2, ry1),
        _seg_seg_dist(x1, y1, x2, y2, rx2, ry1, rx2, ry2),
        _seg_seg_dist(x1, y1, x2, y2, rx2, ry2, rx1, ry2),
        _seg_seg_dist(x1, y1, x2, y2, rx1, ry2, rx1, ry1),
    )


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
    exclude_nets: set[str] | None = None,
    net_min_widths: dict[str, float] | None = None,
    poured_plane_nets: set[str] | None = None,
    diff_pair_mates: dict[str, str] | None = None,
    obstacle_tracks: list[TrackSpec] | None = None,
    obstacle_vias: list[ViaSpec] | None = None,
    min_hole_gap_mil: float | None = None,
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
            "stats": {
                "bga_count": 0,
                "tracks_added": 0,
                "vias_added": 0,
                "nc_skipped": 0,
                "xtal_skipped": 0,
                "gnd_shared_via_bridges": 0,
            },
        }

    crystal_nets_upper = _collect_crystal_nets(pcb)
    extra_excluded = {n.strip() for n in (exclude_nets or ()) if n}
    net_widths_map = dict(net_min_widths or {})
    poured_upper = {n.strip().upper() for n in (poured_plane_nets or ()) if n}
    dp_mates_map = dict(diff_pair_mates or {})
    obs_tracks_in = list(obstacle_tracks or ())
    obs_vias_in = list(obstacle_vias or ())
    eff_hole_gap = float(min_hole_gap_mil) if min_hole_gap_mil is not None else (8.0 if is_6plus else 10.0)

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
    total_xtal = 0
    total_gnd_pwr_vias = 0
    total_sig_vias = 0
    total_outer_escapes = 0
    total_gnd_bridges = 0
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
        bga_xtal = 0
        bga_outer = 0
        bga_gp_vias = 0
        bga_sig_vias = 0
        bga_gnd_bridges = 0
        used_via_xy: list[tuple[float, float, float, float, str]] = []
        outer_stub_len = max(bga.pitch_mil * 0.75, 16.0)
        upper_inner_sig, lower_inner_sig = _stratify_inner_signal_layers(inner_sig_layers)
        upper_rr_idx = 0
        lower_rr_idx = 0

        # Pre-assign functional bus groups (`LPDDR4/DDR`, `MIPI`, `HDMI`, `PCIE`, `ETH/RGMII`, `SDIO/MMC`, `FMC`, `RGB`)
        # onto a SINGLE dedicated inner signal layer per bus group, stratified by ring depth!
        bus_balls_map: dict[str, list[BgaBall]] = collections.defaultdict(list)
        for bb in bga.balls:
            if bb.net_role != "sig" or bb.ring_depth == 0:
                continue
            if _is_crystal_net(bb.pad.net, crystal_nets_upper) or bb.pad.net in extra_excluded:
                continue
            bgrp = classify_bga_bus_group(bb.pad.net)
            if bgrp is not None:
                bus_balls_map[bgrp].append(bb)
        bus_group_layer_map: dict[str, int] = {}
        bus_layer_occ: dict[int, int] = collections.Counter()
        for bgrp, blist in sorted(bus_balls_map.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            if len(blist) < 2:
                continue
            med_ring = sorted(b.ring_depth for b in blist)[len(blist) // 2]
            pref_pool = lower_inner_sig if med_ring >= 4 else upper_inner_sig
            # If the preferred ring tier is already occupied while another inner tier is empty, balance cleanly
            pool_to_use = pref_pool
            if all(bus_layer_occ.get(l_c, 0) > 0 for l_c in pref_pool) and any(
                bus_layer_occ.get(l_c, 0) == 0 for l_c in inner_sig_layers
            ):
                pool_to_use = inner_sig_layers
            chosen_bus_lid = recommend_bus_layer(
                bgrp,
                layer_count,
                net_names=[b.pad.net for b in blist],
                available_layers=pool_to_use,
                occupied_counts=bus_layer_occ,
            )
            bus_group_layer_map[bgrp] = chosen_bus_lid
            bus_layer_occ[chosen_bus_lid] += 1

        # Nearby non-BGA foreign component pads (including opposite-side decoupling caps!)
        bx0, by0, bx1_b, by1_b = bga.bbox
        nearby_foreign_pads: list[PcbPad] = [
            p
            for des_o, comp_o in pcb.components.items()
            if des_o != bga.designator
            for p in comp_o.pads
            if bx0 - 120.0 <= p.x <= bx1_b + 120.0 and by0 - 120.0 <= p.y <= by1_b + 120.0
        ]
        eff_clr = max(3.5, float(clearance_mil))

        def _seg_ok(
            x1: float,
            y1: float,
            x2: float,
            y2: float,
            lid_s: int,
            w_s: float,
            net_s: str,
            *,
            _bga: BgaArrayInfo = bga,
            _fpads: list[PcbPad] = nearby_foreign_pads,
            _btrks: list[TrackSpec] = bga_tracks,
            _bvias: list[ViaSpec] = bga_vias,
            _clr: float = eff_clr,
        ) -> bool:
            hw = w_s * 0.5
            if lid_s == _bga.layer_id:
                for ob in _bga.balls:
                    if ob.pad.net == net_s:
                        continue
                    pr = max(ob.pad.width, ob.pad.height) * 0.5
                    if _seg_pt_dist(x1, y1, x2, y2, ob.pad.x, ob.pad.y) < hw + pr + _clr:
                        return False
            for op in _fpads:
                if op.net == net_s or op.layer_id not in {lid_s, 12}:
                    continue
                if _seg_rect_dist(
                    x1, y1, x2, y2,
                    op.x - op.width * 0.5, op.y - op.height * 0.5,
                    op.x + op.width * 0.5, op.y + op.height * 0.5,
                ) < hw + _clr:
                    return False
            for ot in (*obs_tracks_in, *_btrks):
                if ot.layer_id != lid_s or ot.net == net_s:
                    continue
                if _seg_seg_dist(x1, y1, x2, y2, ot.x1, ot.y1, ot.x2, ot.y2) < hw + ot.width * 0.5 + _clr:
                    return False
            for ov in (*obs_vias_in, *_bvias):
                if ov.net == net_s:
                    continue
                if _seg_pt_dist(x1, y1, x2, y2, ov.x, ov.y) < hw + ov.via_d * 0.5 + _clr:
                    return False
            return True

        def _via_ok(
            vx: float,
            vy: float,
            od_v: float,
            dr_v: float,
            net_v: str,
            *,
            _bga: BgaArrayInfo = bga,
            _fpads: list[PcbPad] = nearby_foreign_pads,
            _btrks: list[TrackSpec] = bga_tracks,
            _uvias: list[tuple[float, float, float, float, str]] = used_via_xy,
            _clr: float = eff_clr,
        ) -> bool:
            vr = od_v * 0.5
            hr = dr_v * 0.5
            for uvx, uvy, uod, udr, _un in _uvias:
                d = math.hypot(vx - uvx, vy - uvy)
                if d < vr + uod * 0.5 + max(2.0, _clr - 0.5) or d < hr + udr * 0.5 + eff_hole_gap:
                    return False
            for ov in obs_vias_in:
                d = math.hypot(vx - ov.x, vy - ov.y)
                if d < vr + ov.via_d * 0.5 + _clr or d < hr + ov.hole_d * 0.5 + eff_hole_gap:
                    return False
            for ob in _bga.balls:
                if ob.pad.net == net_v:
                    continue
                pr = max(ob.pad.width, ob.pad.height) * 0.5
                if math.hypot(vx - ob.pad.x, vy - ob.pad.y) < vr + pr + max(2.0, _clr - 0.5):
                    return False
            for op in _fpads:
                if op.hole_d > 0.1 and math.hypot(vx - op.x, vy - op.y) < hr + op.hole_d * 0.5 + eff_hole_gap:
                    return False
                if op.net == net_v:
                    continue
                if _pt_rect_dist(
                    vx, vy,
                    op.x - op.width * 0.5, op.y - op.height * 0.5,
                    op.x + op.width * 0.5, op.y + op.height * 0.5,
                ) < vr + _clr:
                    return False
            for ot in (*obs_tracks_in, *_btrks):
                if ot.net == net_v:
                    continue
                if _seg_pt_dist(ot.x1, ot.y1, ot.x2, ot.y2, vx, vy) < vr + ot.width * 0.5 + _clr:
                    return False
            return True

        # Identify wide non-poured internal power balls (e.g. VDD_0V8_CORE, VDD_0V8_KPU, VDD_1V1_DDR) so
        # redundant picket-fence GND vias next to them can share an adjacent GND ball's via on L1,
        # opening 37+ mil wide inner-layer power corridors!
        wide_pwr_rc: list[tuple[int, int]] = []
        if mode == "dogbone" and is_6plus and net_widths_map:
            for wb in bga.balls:
                if wb.net_role == "pwr":
                    w_req = net_widths_map.get(wb.pad.net, 0.0)
                    if w_req >= 10.0 and wb.pad.net.upper() not in poured_upper:
                        wide_pwr_rc.append((wb.row_idx, wb.col_idx))

        gnd_by_rc: dict[tuple[int, int], BgaBall] = {
            (b.row_idx, b.col_idx): b for b in bga.balls if b.net_role == "gnd"
        }
        gnd_deferred_bridge: set[tuple[int, int]] = set()
        if wide_pwr_rc:
            for (gr, gc), _gb in gnd_by_rc.items():
                if (gr + gc) % 2 != 1:
                    continue
                near_wide_pwr = any(
                    max(abs(gr - pr), abs(gc - pc)) <= 1
                    or (gr == pr and abs(gc - pc) <= 2)
                    or (gc == pc and abs(gr - pr) <= 2)
                    for pr, pc in wide_pwr_rc
                )
                if not near_wide_pwr:
                    continue
                has_even_gnd_nbr = any(
                    (gr + dr_g, gc + dc_g) in gnd_by_rc and ((gr + dr_g) + (gc + dc_g)) % 2 == 0
                    for dr_g, dc_g in ((1, 0), (-1, 0), (0, 1), (0, -1))
                )
                if has_even_gnd_nbr:
                    gnd_deferred_bridge.add((gr, gc))

        gnd_via_rc: set[tuple[int, int]] = set()

        # Deterministic sorting: primary balls first, deferred shared-via GND bridges last so their anchor via exists
        ordered_balls = sorted(
            bga.balls,
            key=lambda b: (
                1 if (b.row_idx, b.col_idx) in gnd_deferred_bridge else 0,
                b.ring_depth,
                b.quadrant,
                b.row_idx,
                b.col_idx,
            ),
        )
        avg_ball_d = sum(max(b.pad.width, b.pad.height) for b in bga.balls) / len(bga.balls)
        channel_gap = bga.pitch_mil - avg_ball_d
        ring1_outer_ok = channel_gap >= trace_width_mil + 2.0 * max(3.0, eff_clr - 0.3)
        ring0_balls_by_net: dict[str, BgaBall] = {
            b.pad.net: b for b in bga.balls if b.ring_depth == 0 and b.pad.net
        }
        # Checkerboard Diff-Pair Layer Alternation: on 6L/8L+ BGAs (`>= 2` inner signal layers), adjacent diff pairs
        # (`<= 1.55 * pitch` apart along the same BGA edge) alternate between L1 outer escape and inner-layer dogbone
        # vias so every outer pair AND every inner pair gets `>= 2 * pitch` (51+ mil) lateral breathing room!
        # Also force a Ring-0 diff pair to an inner layer if a nearby foreign L1 component sits straight ahead
        # blocking its L1 coupled launch corridor (within `outer_stub_len + 36 mil`).
        dp_force_inner_nets: set[str] = set()
        if mode == "dogbone" and len(inner_sig_layers) >= 2 and dp_mates_map:
            r0_dp_balls = sorted(
                (b for b in bga.balls if b.ring_depth == 0 and b.pad.net in dp_mates_map),
                key=lambda b: (_outer_escape_dir(b, bga), b.row_idx, b.col_idx),
            )
            used_outer_dp_by_edge: dict[tuple[float, float], list[tuple[float, float]]] = {}
            for rb in r0_dp_balls:
                if rb.pad.net in dp_force_inner_nets:
                    continue
                mate_n = dp_mates_map[rb.pad.net]
                edir = _outer_escape_dir(rb, bga)
                # Check if a foreign L1 component pad sits straight ahead of this BGA diff pair's outer launch corridor
                ex_probe = rb.pad.x + edir[0] * (outer_stub_len + 36.0)
                ey_probe = rb.pad.y + edir[1] * (outer_stub_len + 36.0)
                sx_probe = rb.pad.x + edir[0] * (outer_stub_len * 0.5)
                sy_probe = rb.pad.y + edir[1] * (outer_stub_len * 0.5)
                corridor_blocked = any(
                    op.layer_id in {bga.layer_id, 12}
                    and op.net not in {rb.pad.net, mate_n}
                    and _seg_rect_dist(
                        sx_probe, sy_probe, ex_probe, ey_probe,
                        op.x - op.width * 0.5, op.y - op.height * 0.5,
                        op.x + op.width * 0.5, op.y + op.height * 0.5,
                    ) < 15.0
                    for op in nearby_foreign_pads
                )
                prev_pts = used_outer_dp_by_edge.setdefault(edir, [])
                if corridor_blocked or any(math.hypot(rb.pad.x - px, rb.pad.y - py) <= bga.pitch_mil * 1.55 for px, py in prev_pts):
                    dp_force_inner_nets.add(rb.pad.net)
                    dp_force_inner_nets.add(mate_n)
                else:
                    prev_pts.append((rb.pad.x, rb.pad.y))

        for ball in ordered_balls:
            if ball.net_role == "nc":
                bga_nc += 1
                continue
            p = ball.pad
            net = p.net
            lid = bga.layer_id

            # v4.5 Hard Crystal Whitelist: NEVER drop dogbone/VIPPO vias or stubs on crystal oscillation balls!
            if _is_crystal_net(net, crystal_nets_upper) or net in extra_excluded:
                bga_xtal += 1
                continue

            plan_w_ball = net_widths_map.get(net, 0.0)
            is_dp_ball = net in dp_mates_map
            # Differential-pair balls neck down cleanly inside the BGA envelope (`trace_width_mil`)
            # and expand to full impedance width once outside the BGA ball field.
            w_ball = trace_width_mil if is_dp_ball else max(trace_width_mil, plan_w_ball)

            # GND Picket-Fence Shared-Via Relief: connect redundant odd-parity GND ball straight to adjacent
            # already-fanned-out GND ball on mounting layer (0 redundant via -> opens 37 mil inner power highway!)
            if (ball.row_idx, ball.col_idx) in gnd_deferred_bridge:
                bridged = False
                g_bridge_w = max(trace_width_mil, min(8.0, plan_w_ball or 6.0))
                for dr_g, dc_g in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nrc = (ball.row_idx + dr_g, ball.col_idx + dc_g)
                    if nrc not in gnd_via_rc:
                        continue
                    nbr_b = gnd_by_rc[nrc]
                    if nbr_b.pad.net != net:
                        continue
                    if _seg_ok(p.x, p.y, nbr_b.pad.x, nbr_b.pad.y, lid, g_bridge_w, net):
                        bga_tracks.append(
                            TrackSpec(
                                net,
                                lid,
                                round(p.x, 3),
                                round(p.y, 3),
                                round(nbr_b.pad.x, 3),
                                round(nbr_b.pad.y, 3),
                                g_bridge_w,
                                True,
                            )
                        )
                        layer_assignments.setdefault(net, gnd_planes[0])
                        bga_gnd_bridges += 1
                        bridged = True
                        break
                if bridged:
                    continue

            # Ring 0 escapes straight outward on mounting layer at full ball pitch (25.59 mil -> zero pinching!);
            # On 8L+ stackups (>=3 inner signal layers), send ordinary Ring 1+ straight down via dogbones to inner
            # highways (`L16/L17/L19`), EXCEPT Ring-1 radial differential-pair mates whose Ring-0 partner already
            # escaped on the outer layer: escape the Ring-1 mate right alongside Ring-0 via 45-deg neck-down so
            # both legs emerge side-by-side outside the BGA at 0.5*pitch for zero-stub coupled routing!
            mate_r0_ball: BgaBall | None = None
            if is_dp_ball and ball.ring_depth == 1 and net not in dp_force_inner_nets:
                cand_m = ring0_balls_by_net.get(dp_mates_map[net])
                if cand_m is not None and abs(cand_m.row_idx - ball.row_idx) + abs(cand_m.col_idx - ball.col_idx) <= 2:
                    mate_r0_ball = cand_m
            do_outer_escape = (
                ball.net_role == "sig"
                and net not in dp_force_inner_nets
                and (
                    ball.ring_depth == 0
                    or (
                        mode == "dogbone"
                        and ball.ring_depth == 1
                        and ring1_outer_ok
                        and (len(inner_sig_layers) < 3 or mate_r0_ball is not None)
                    )
                )
            )
            if do_outer_escape:
                ux, uy = _outer_escape_dir(mate_r0_ball if mate_r0_ball is not None else ball, bga)
                if ball.ring_depth == 0:
                    ex = round(p.x + ux * (bga.pitch_mil * 0.5 + outer_stub_len * 0.45), 3)
                    ey = round(p.y + uy * (bga.pitch_mil * 0.5 + outer_stub_len * 0.45), 3)
                    if _seg_ok(p.x, p.y, ex, ey, lid, w_ball, net):
                        bga_tracks.append(TrackSpec(net, lid, round(p.x, 3), round(p.y, 3), ex, ey, w_ball, True))
                        layer_assignments.setdefault(net, lid)
                        bga_outer += 1
                        continue
                else:
                    # Ring 1: 45-deg step into unique midpoint channel between adjacent Ring 0 balls, then straight out!
                    sx_q, sy_q = _quadrant_escape_vec(ball, bga)
                    tx = sx_q if abs(ux) < 0.5 else 0.0
                    ty = sy_q if abs(uy) < 0.5 else 0.0
                    if abs(tx) < 0.5 and abs(ty) < 0.5:
                        tx, ty = (-uy, ux)
                    for sign_t in (1.0, -1.0):
                        mx = round(p.x + (ux + sign_t * tx) * 0.5 * bga.pitch_mil, 3)
                        my = round(p.y + (uy + sign_t * ty) * 0.5 * bga.pitch_mil, 3)
                        # Align escape tip coordinate with Ring-0 partner tip outside the BGA boundary
                        ex = round(mx + ux * (bga.pitch_mil + outer_stub_len * 0.45), 3)
                        ey = round(my + uy * (bga.pitch_mil + outer_stub_len * 0.45), 3)
                        if _seg_ok(p.x, p.y, mx, my, lid, w_ball, net) and _seg_ok(mx, my, ex, ey, lid, w_ball, net):
                            bga_tracks.append(TrackSpec(net, lid, round(p.x, 3), round(p.y, 3), mx, my, w_ball, True))
                            bga_tracks.append(TrackSpec(net, lid, mx, my, ex, ey, w_ball, True))
                            layer_assignments.setdefault(net, lid)
                            bga_outer += 1
                            do_outer_escape = False
                            break
                    if not do_outer_escape:
                        continue

            # Assign destination layer for vertical via drop with BGA ring-depth stratification & bus co-layer grouping:
            #   - Ring 0 -> L1 outer escape (handled above);
            #   - Functional bus groups (`>= 2` balls) -> SAME single dedicated inner signal layer;
            #   - Non-bus Ring 1-3 -> upper inner signal layers (`L3/L4`);
            #   - Non-bus deep Ring 4+ -> lower inner signal layers (`L6/L8/L9/L10`).
            if ball.net_role == "gnd":
                target_lid = gnd_planes[0]
            elif ball.net_role == "pwr":
                target_lid = pwr_planes[0]
            else:
                bgrp_net = classify_bga_bus_group(net)
                if bgrp_net is not None and bgrp_net in bus_group_layer_map:
                    target_lid = bus_group_layer_map[bgrp_net]
                elif ball.ring_depth >= 4:
                    target_lid = lower_inner_sig[lower_rr_idx % len(lower_inner_sig)]
                    lower_rr_idx += 1
                else:
                    target_lid = upper_inner_sig[upper_rr_idx % len(upper_inner_sig)]
                    upper_rr_idx += 1
            layer_assignments[net] = target_lid

            if mode == "vippo":
                vx, vy = round(p.x, 3), round(p.y, 3)
                if not _via_ok(vx, vy, eff_od, eff_dr, net):
                    warnings.append(f"{bga.designator}.{p.num} ({net}): VIPPO via blocked by nearby obstacle.")
                    continue
                v = ViaSpec(net, vx, vy, eff_od, eff_dr, True)
                bga_vias.append(v)
                used_via_xy.append((vx, vy, eff_od, eff_dr, net))
                vippo_pad_keys.add((bga.designator, p.num))
                if ball.net_role == "gnd":
                    gnd_via_rc.add((ball.row_idx, ball.col_idx))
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
            # Try exact required net_min_width first (so BoardPlan power rules pass 100%!), then safe neck-down steps
            w_cands: list[float] = [w_ball]
            for w_step in (10.0, 8.0, trace_width_mil):
                if trace_width_mil - 0.01 <= w_step < w_ball - 0.05:
                    w_cands.append(w_step)
            w_try_seq = tuple(dict.fromkeys(w_cands))
            for w_stub in w_try_seq:
                for ox, oy in cand_offsets:
                    vx = round(p.x + ox, 3)
                    vy = round(p.y + oy, 3)
                    if not _via_ok(vx, vy, eff_od, eff_dr, net):
                        continue
                    if not _seg_ok(p.x, p.y, vx, vy, lid, w_stub, net):
                        continue
                    bga_tracks.append(TrackSpec(net, lid, round(p.x, 3), round(p.y, 3), vx, vy, w_stub, True))
                    bga_vias.append(ViaSpec(net, vx, vy, eff_od, eff_dr, True))
                    used_via_xy.append((vx, vy, eff_od, eff_dr, net))
                    if ball.net_role == "gnd":
                        gnd_via_rc.add((ball.row_idx, ball.col_idx))
                    if ball.net_role in {"gnd", "pwr"}:
                        bga_gp_vias += 1
                    else:
                        bga_sig_vias += 1
                    placed_db = True
                    break
                if placed_db:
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
        total_xtal += bga_xtal
        total_outer_escapes += bga_outer
        total_gnd_pwr_vias += bga_gp_vias
        total_sig_vias += bga_sig_vias
        total_gnd_bridges += bga_gnd_bridges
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
                "xtal_skipped": bga_xtal,
                "gnd_shared_via_bridges": bga_gnd_bridges,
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
            "xtal_skipped": total_xtal,
            "gnd_shared_via_bridges": total_gnd_bridges,
        },
    }


def plan_bga_bus_escape_portals(
    pcb: ParsedPcb,
    *,
    fanout_tracks: Sequence[TrackSpec] = (),
    fanout_vias: Sequence[ViaSpec] = (),
    obstacle_tracks: Sequence[TrackSpec] = (),
    obstacle_vias: Sequence[ViaSpec] = (),
    layer_assignments: dict[str, int] | None = None,
    bga_vippo: bool | None = None,
    trace_width_mil: float = 3.5,
    clearance_mil: float = 3.5,
    routing_layers: tuple[int, ...] = (),
    plane_layers: tuple[int, ...] = (),
    exclude_nets: set[str] | None = None,
    min_bus_nets: int = 2,
    moat_offset_mil: float | None = None,
) -> dict[str, Any]:
    """Fan BGA functional bus nets out on a single inner layer through `0.5 * pitch` midpoint channels to ordered perimeter portals.

    Each functional bus group (`LPDDR4`/`DDR*`, `MIPI*`, `HDMI*`, `PCIE*`, `ETH*`/`RGMII*`,
    `SDIO*`/`MMC*`/`EMMC*`, `FMC*`, `RGB*`) is assigned a single inner signal layer stratified by
    ring depth (`Ring 0 -> L1`, `Ring 1-3 -> L3/L4`, `Ring 4+ -> L6/L8/L9/L10`), and every fanned-out
    bus via escapes through an unclaimed `0.5 * pitch_mil` (`12.795 mil` on `0.65 mm` BGA) inter-via
    channel at `3.5-4.0 mil` width to an ordered perimeter portal just outside the BGA moat so
    `river_router.route_master_bus_rivers()` can launch zero-crossover parallel bus ribbons directly!
    """
    cu_layers = active_copper_layers(pcb)
    layer_count = len(cu_layers)
    bga_arrays = detect_bga_arrays(pcb)
    if not bga_arrays or layer_count < 6:
        return {
            "ok": True,
            "portals": [],
            "portals_by_net": {},
            "tracks": [],
            "bus_groups": [],
            "stats": {"portals_created": 0, "tracks_added": 0, "bus_groups_count": 0},
        }

    inner_sig_layers, _gnd_planes, _pwr_planes = _resolve_layer_roles(
        pcb, routing_layers=routing_layers, plane_layers=plane_layers
    )
    upper_inner, lower_inner = _stratify_inner_signal_layers(inner_sig_layers)
    inner_sig_set = set(inner_sig_layers)
    crystal_nets_upper = _collect_crystal_nets(pcb)
    excluded = {n.strip() for n in (exclude_nets or ()) if n}
    assigned_in = dict(layer_assignments or {})
    bx_bd0, by_bd0, bx_bd1, by_bd1 = pcb.board_bbox
    edge_guard = 18.0

    # Index external component pads per net (for dominant exit-edge selection)
    ext_pads_by_net: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for des_c, comp_c in pcb.components.items():
        for p_c in comp_c.pads:
            if p_c.net:
                ext_pads_by_net[p_c.net].append((des_c, p_c))

    all_existing_vias: list[ViaSpec] = list(fanout_vias) + list(obstacle_vias) + [
        ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d)
        for v in (*pcb.vias, *pcb.footprint_vias)
    ]
    vias_by_net: dict[str, list[ViaSpec]] = collections.defaultdict(list)
    for vv in all_existing_vias:
        if vv.net:
            vias_by_net[vv.net].append(vv)

    existing_tracks_by_layer: dict[int, list[TrackSpec]] = collections.defaultdict(list)
    for tr_ex in (*fanout_tracks, *obstacle_tracks):
        existing_tracks_by_layer[tr_ex.layer_id].append(tr_ex)

    emitted_tracks: list[TrackSpec] = []
    portals_out: list[BgaBusPortal] = []
    portals_by_net: dict[str, tuple[int, float, float]] = {}
    bus_group_reports: list[dict[str, Any]] = []
    occupied_layer_counts: dict[int, int] = collections.Counter()

    for bga in bga_arrays:
        bx0, by0, bx1, by1 = bga.bbox
        p_mil = bga.pitch_mil
        hp_mil = 0.5 * p_mil
        moat_d = float(moat_offset_mil) if moat_offset_mil is not None else max(24.0, round(p_mil * 1.05, 2))
        eff_clr = max(3.5, float(clearance_mil))

        # Collect vias inside/near this BGA for exact collision checking
        bga_local_vias = [
            v
            for v in all_existing_vias
            if (bx0 - moat_d - 60.0) <= v.x <= (bx1 + moat_d + 60.0)
            and (by0 - moat_d - 60.0) <= v.y <= (by1 + moat_d + 60.0)
        ]
        # Estimate dominant via OD inside this BGA to bound safe midpoint-channel trace width (3.5-4.0 mil)
        bga_via_ods = [v.via_d for v in bga_local_vias if v.via_d > 0]
        dom_via_od = max(bga_via_ods) if bga_via_ods else 14.0
        max_chan_w = max(3.5, round(p_mil - dom_via_od - 2.0 * eff_clr - 0.1, 2))
        esc_w = min(max(3.5, float(trace_width_mil)), min(4.0, max_chan_w))

        # Collect THT pads & keepouts near BGA perimeter
        near_tht_pads = [
            p
            for des_o, comp_o in pcb.components.items()
            if des_o != bga.designator
            for p in comp_o.pads
            if p.layer_id == 12
            and (bx0 - moat_d - 60.0) <= p.x <= (bx1 + moat_d + 60.0)
            and (by0 - moat_d - 60.0) <= p.y <= (by1 + moat_d + 60.0)
        ]
        near_holes = [
            h
            for h in (*pcb.cutouts, *pcb.footprint_holes)
            if h[2] >= bx0 - moat_d - 60.0
            and h[0] <= bx1 + moat_d + 60.0
            and h[3] >= by0 - moat_d - 60.0
            and h[1] <= by1 + moat_d + 60.0
        ]

        # Group signal balls belonging to functional buses that have a fanout via inside the BGA
        grouped: dict[str, list[tuple[BgaBall, ViaSpec]]] = collections.defaultdict(list)
        for ball in bga.balls:
            if ball.net_role != "sig":
                continue
            net = ball.pad.net
            if not net or net in excluded or _is_crystal_net(net, crystal_nets_upper):
                continue
            bgrp = classify_bga_bus_group(net)
            if bgrp is None:
                continue
            cand_vias = [
                v
                for v in vias_by_net.get(net, ())
                if math.hypot(v.x - ball.pad.x, v.y - ball.pad.y) <= p_mil * 1.15
            ]
            if not cand_vias:
                continue
            via_best = min(cand_vias, key=lambda v: math.hypot(v.x - ball.pad.x, v.y - ball.pad.y))
            grouped[bgrp].append((ball, via_best))

        # Unique ball row/col center coordinates for exact `0.5 * pitch_mil` midpoint-channel alignment
        xs_cols = _cluster_coords([b.pad.x for b in bga.balls], tol=p_mil * 0.35)
        ys_rows = _cluster_coords([b.pad.y for b in bga.balls], tol=p_mil * 0.35)
        x_mids = [round(xs_cols[0] - hp_mil, 3)] + [
            round(0.5 * (xs_cols[i] + xs_cols[i + 1]), 3) for i in range(len(xs_cols) - 1)
        ] + [round(xs_cols[-1] + hp_mil, 3)]
        y_mids = [round(ys_rows[0] - hp_mil, 3)] + [
            round(0.5 * (ys_rows[i] + ys_rows[i + 1]), 3) for i in range(len(ys_rows) - 1)
        ] + [round(ys_rows[-1] + hp_mil, 3)]

        def _inner_seg_clear(
            x1: float,
            y1: float,
            x2: float,
            y2: float,
            lid_s: int,
            w_s: float,
            net_s: str,
            *,
            _lvias: list[ViaSpec] = bga_local_vias,
            _tht: list[PcbPad] = near_tht_pads,
            _holes: list[tuple[float, float, float, float]] = near_holes,
            _clr: float = eff_clr,
        ) -> bool:
            hw = 0.5 * w_s
            if (
                min(x1, x2) < bx_bd0 + edge_guard + hw
                or max(x1, x2) > bx_bd1 - edge_guard - hw
                or min(y1, y2) < by_bd0 + edge_guard + hw
                or max(y1, y2) > by_bd1 - edge_guard - hw
            ):
                return False
            for hx1, hy1, hx2, hy2 in _holes:
                if _seg_rect_dist(x1, y1, x2, y2, hx1, hy1, hx2, hy2) < hw + 12.5:
                    return False
            for reg in pcb.regions:
                if reg.layer_id in {lid_s, 12} and any(
                    pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types
                ):
                    rb = reg.bbox
                    if _seg_rect_dist(x1, y1, x2, y2, rb[0], rb[1], rb[2], rb[3]) < hw + 5.0:
                        return False
            for ov in _lvias:
                if ov.net == net_s:
                    continue
                if _seg_pt_dist(x1, y1, x2, y2, ov.x, ov.y) < hw + 0.5 * ov.via_d + _clr - 0.05:
                    return False
            for tp in _tht:
                if tp.net == net_s:
                    continue
                if _seg_rect_dist(
                    x1, y1, x2, y2,
                    tp.x - 0.5 * tp.width, tp.y - 0.5 * tp.height,
                    tp.x + 0.5 * tp.width, tp.y + 0.5 * tp.height,
                ) < hw + _clr:
                    return False
            for ot in existing_tracks_by_layer.get(lid_s, ()):
                if ot.net == net_s:
                    continue
                if _seg_seg_dist(x1, y1, x2, y2, ot.x1, ot.y1, ot.x2, ot.y2) < hw + 0.5 * ot.width + _clr - 0.05:
                    return False
            return True

        for bgrp, items in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            if len(items) < min_bus_nets:
                continue

            # Resolve single dedicated inner signal layer for this bus group
            assigned_counts = collections.Counter(
                assigned_in[b.pad.net]
                for b, _v in items
                if b.pad.net in assigned_in and assigned_in[b.pad.net] in inner_sig_set
            )
            if assigned_counts:
                target_lid = assigned_counts.most_common(1)[0][0]
            else:
                med_ring = sorted(b.ring_depth for b, _v in items)[len(items) // 2]
                pref_pool = lower_inner if med_ring >= 4 else upper_inner
                target_lid = recommend_bus_layer(
                    bgrp,
                    layer_count,
                    net_names=[b.pad.net for b, _v in items],
                    available_layers=pref_pool,
                    occupied_counts=occupied_layer_counts,
                )

            # Determine dominant exit edge ("E" / "W" / "N" / "S"): toward external destination pads if present,
            # otherwise toward the closest BGA perimeter edge!
            bus_cx = sum(v.x for _b, v in items) / len(items)
            bus_cy = sum(v.y for _b, v in items) / len(items)
            ext_pts: list[tuple[float, float]] = []
            for b_it, _v_it in items:
                for des_e, p_e in ext_pads_by_net.get(b_it.pad.net, ()):
                    if des_e != bga.designator:
                        ext_pts.append((p_e.x, p_e.y))

            edge_meta: dict[str, tuple[float, float, float]] = {
                "E": (1.0, 0.0, round(bx1 + moat_d, 3)),
                "W": (-1.0, 0.0, round(bx0 - moat_d, 3)),
                "N": (0.0, 1.0, round(by1 + moat_d, 3)),
                "S": (0.0, -1.0, round(by0 - moat_d, 3)),
            }
            if ext_pts:
                ext_cx = sum(pt[0] for pt in ext_pts) / len(ext_pts)
                ext_cy = sum(pt[1] for pt in ext_pts) / len(ext_pts)
                dx_ext, dy_ext = ext_cx - bus_cx, ext_cy - bus_cy
                if abs(dx_ext) >= abs(dy_ext):
                    exit_edge = "E" if dx_ext >= 0.0 else "W"
                else:
                    exit_edge = "N" if dy_ext >= 0.0 else "S"
            else:
                d_edges = [
                    (abs(bx1 - bus_cx), "E"),
                    (abs(bus_cx - bx0), "W"),
                    (abs(by1 - bus_cy), "N"),
                    (abs(bus_cy - by0), "S"),
                ]
                exit_edge = min(d_edges, key=lambda pair: pair[0])[1]

            ux, uy, exit_axis = edge_meta[exit_edge]
            tx, ty = -uy, ux
            # Midpoint channel coordinates perpendicular to exit direction `(ux, uy)`
            is_horiz_exit = abs(ux) > 0.5
            mid_axis_coords = y_mids if is_horiz_exit else x_mids

            ordered_items = sorted(
                items,
                key=lambda item, _tx=tx, _ty=ty, _ux=ux, _uy=uy: (
                    round(item[1].x * _tx + item[1].y * _ty, 2),
                    round(-(item[1].x * _ux + item[1].y * _uy), 2),
                    item[0].pad.net,
                ),
            )
            used_portal_lats: list[float] = []
            group_portals: list[BgaBusPortal] = []
            min_portal_sep = esc_w + eff_clr + 0.5

            for lane_i, (ball, via) in enumerate(ordered_items):
                net = ball.pad.net
                v_lat = via.y if is_horiz_exit else via.x
                v_ax = via.x if is_horiz_exit else via.y

                # Rank candidate midpoint channels closest to `v_lat` first (including dogbone straight ray `v_lat`!)
                chan_cands: list[float] = sorted(mid_axis_coords, key=lambda mc: abs(mc - v_lat))[:8]
                if all(abs(mc - v_lat) > 1.0 for mc in chan_cands):
                    chan_cands.insert(0, round(v_lat, 3))

                placed_portal: BgaBusPortal | None = None
                for ch_lat in chan_cands:
                    if any(abs(ch_lat - ul) < min_portal_sep for ul in used_portal_lats):
                        continue
                    lat_delta = ch_lat - v_lat
                    step_ax = abs(lat_delta)
                    # Build exact 45-deg step into midpoint channel, then straight out along `(ux, uy)` to `exit_axis`
                    if is_horiz_exit:
                        mid_pt = (round(v_ax + ux * step_ax, 3), round(ch_lat, 3))
                        portal_pt = (exit_axis, round(ch_lat, 3))
                        # Ensure mid_pt doesn't overshoot exit_axis
                        if (portal_pt[0] - mid_pt[0]) * ux < -0.5:
                            continue
                    else:
                        mid_pt = (round(ch_lat, 3), round(v_ax + uy * step_ax, 3))
                        portal_pt = (round(ch_lat, 3), exit_axis)
                        if (portal_pt[1] - mid_pt[1]) * uy < -0.5:
                            continue

                    raw_pts: list[tuple[float, float]] = [(round(via.x, 3), round(via.y, 3))]
                    if math.hypot(mid_pt[0] - raw_pts[-1][0], mid_pt[1] - raw_pts[-1][1]) >= 0.1:
                        raw_pts.append(mid_pt)
                    if math.hypot(portal_pt[0] - raw_pts[-1][0], portal_pt[1] - raw_pts[-1][1]) >= 0.1:
                        raw_pts.append(portal_pt)
                    if len(raw_pts) < 2:
                        continue

                    if all(
                        _inner_seg_clear(a[0], a[1], b[0], b[1], target_lid, esc_w, net)
                        for a, b in zip(raw_pts, raw_pts[1:], strict=False)
                    ):
                        segs = tuple(
                            TrackSpec(net, target_lid, a[0], a[1], b[0], b[1], esc_w, True)
                            for a, b in zip(raw_pts, raw_pts[1:], strict=False)
                        )
                        for sg in segs:
                            existing_tracks_by_layer[target_lid].append(sg)
                            emitted_tracks.append(sg)
                        used_portal_lats.append(ch_lat)
                        placed_portal = BgaBusPortal(
                            bga_designator=bga.designator,
                            bus_group=bgrp,
                            net=net,
                            layer_id=target_lid,
                            portal_xy=portal_pt,
                            via_xy=(round(via.x, 3), round(via.y, 3)),
                            exit_edge=exit_edge,
                            lane_order=lane_i,
                            ring_depth=ball.ring_depth,
                            tracks=segs,
                        )
                        portals_out.append(placed_portal)
                        portals_by_net[net] = (target_lid, portal_pt[0], portal_pt[1])
                        group_portals.append(placed_portal)
                        break

            if group_portals:
                # Re-index `lane_order` strictly monotonically along `(tx, ty)` across committed portals
                group_portals.sort(key=lambda bp: bp.portal_xy[0] * tx + bp.portal_xy[1] * ty)
                occupied_layer_counts[target_lid] += 1
                bus_group_reports.append(
                    {
                        "bga": bga.designator,
                        "bus_group": bgrp,
                        "layer_id": target_lid,
                        "exit_edge": exit_edge,
                        "escaped_count": len(group_portals),
                        "total_bus_vias": len(items),
                        "trace_width_mil": esc_w,
                        "nets": [bp.net for bp in group_portals],
                        "portals": [list(bp.portal_xy) for bp in group_portals],
                    }
                )

    return {
        "ok": True,
        "portals": portals_out,
        "portals_by_net": portals_by_net,
        "tracks": emitted_tracks,
        "bus_groups": bus_group_reports,
        "stats": {
            "portals_created": len(portals_out),
            "tracks_added": len(emitted_tracks),
            "bus_groups_count": len(bus_group_reports),
        },
    }
