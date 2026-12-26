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
import heapq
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
    r"^(?:VDD|VCC|VPP|VBAT|VBUS|VIN|DVDD|AVDD|DVCC|AVCC|VDDIO|VDDC|VREF|VCAP|VSYS|V3V3|V1V8|3V3|1V8|1V2|1V1|0V8|5V|\+?\d+[VP]\d*)",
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


_DDR_B0_RE = re.compile(r"(?:^|_)(?:DQ[A-D]?[0-7](?:_|$)|DQS[A-D]?0[PN]?(?:_|$)|DM[A-D]?0(?:_|$))", re.IGNORECASE)
_DDR_B1_RE = re.compile(r"(?:^|_)(?:DQ[A-D]?(?:[89]|1[0-5])(?:_|$)|DQS[A-D]?1[PN]?(?:_|$)|DM[A-D]?1(?:_|$))", re.IGNORECASE)
_DDR_SUBCH_END_RE = re.compile(r"_([A-D])$", re.IGNORECASE)
_DDR_SUBCH_MID_RE = re.compile(r"(?:^|_)(?:DQ|DQS|DM|CA)([A-D])\d", re.IGNORECASE)


def _ddr_sub_lane_key(bgrp: str, net: str) -> tuple[str, str]:
    """Return `(sub_group_name, tier_tag)` for a wide DDR/LPDDR bus (`B0`, `B1`, or `CA`)."""
    u = (net or "").strip().upper()
    m_end = _DDR_SUBCH_END_RE.search(u)
    m_mid = None if m_end else _DDR_SUBCH_MID_RE.search(u)
    ch_tag = (m_end.group(1) if m_end else (m_mid.group(1) if m_mid else "")).upper()
    body = u[len(bgrp) :] if u.startswith(bgrp) else u
    if _DDR_B0_RE.search(body):
        tier = "B0"
    elif _DDR_B1_RE.search(body):
        tier = "B1"
    else:
        tier = "CA"
    sub_name = f"{bgrp}_{ch_tag}_{tier}" if ch_tag else f"{bgrp}_{tier}"
    return (sub_name, tier)


def _detect_large_ddr_groups(bga_arrays: Sequence[BgaArrayInfo], excluded: set[str], crystal_nets_upper: set[str]) -> set[str]:
    """Identify DDR/LPDDR bus groups with `>= 20` unique signal nets across BGAs that need byte-lane layer splitting."""
    ddr_nets: dict[str, set[str]] = collections.defaultdict(set)
    for bga in bga_arrays:
        for ball in bga.balls:
            if ball.net_role != "sig":
                continue
            net = ball.pad.net
            if not net or net in excluded or _is_crystal_net(net, crystal_nets_upper):
                continue
            bgrp = classify_bga_bus_group(net)
            if bgrp is not None and bgrp.startswith(("LPDDR", "DDR")):
                ddr_nets[bgrp].add(net)
    return {g for g, nset in ddr_nets.items() if len(nset) >= 20}


def _effective_bus_group_key(net: str, large_ddr_groups: set[str]) -> tuple[str | None, str]:
    """Return `(group_key, tier_tag)` using byte-lane sub-groups for wide (`>= 20`-net) DDR buses."""
    bgrp = classify_bga_bus_group(net)
    if bgrp is None:
        return (None, "")
    if bgrp in large_ddr_groups:
        sub_name, tier = _ddr_sub_lane_key(bgrp, net)
        return (sub_name, tier)
    return (bgrp, "")


def _plan_global_bga_bus_layers(
    bga_arrays: Sequence[BgaArrayInfo],
    *,
    layer_count: int,
    inner_sig_layers: Sequence[int],
    excluded: set[str],
    crystal_nets_upper: set[str],
    poured_upper: set[str],
    large_ddr_groups: set[str],
    min_balls: int = 2,
) -> dict[str, int]:
    """Assign ONE canonical inner signal layer per bus group across ALL BGAs so dual-BGA buses match layers."""
    upper_inner, lower_inner = _stratify_inner_signal_layers(inner_sig_layers)
    inner_list = list(inner_sig_layers)
    if not inner_list:
        return {}

    # Collect balls & BGA participation per effective bus group across all BGAs
    grp_balls: dict[str, list[tuple[str, BgaBall]]] = collections.defaultdict(list)
    grp_tier: dict[str, str] = {}
    grp_parent_ddr: dict[str, str] = {}
    for bga in bga_arrays:
        for ball in bga.balls:
            net = ball.pad.net
            if not net or ball.net_role != "sig" or net.strip().upper() in poured_upper:
                continue
            if net in excluded or _is_crystal_net(net, crystal_nets_upper):
                continue
            gkey, tier = _effective_bus_group_key(net, large_ddr_groups)
            if gkey is None:
                continue
            grp_balls[gkey].append((bga.designator, ball))
            if tier:
                grp_tier[gkey] = tier
                grp_parent_ddr[gkey] = classify_bga_bus_group(net) or gkey

    # Build deterministic layer-slot map:
    #   - Wide DDR channels split into B0 / B1 / CA tiers across distinct inner signal layers
    #     (pairing non-overlapping sub-channels like A_B0 + B_B0 onto the same tier layer so all 65 nets
    #      escape cleanly on BOTH BGAs with exact same layer per net!).
    #   - Shared dual-BGA buses are planned FIRST so both BGAs always share the exact same `target_lid`.
    #   - Track per-(bga, approx_exit_edge, lid) ball load so co-edge non-DDR buses balance across
    #     all inner signal layers instead of piling 40+ nets onto one congested BGA edge!
    bga_by_des = {b.designator: b for b in bga_arrays}

    def _approx_edge(des: str, b_list: list[BgaBall]) -> str:
        arr = bga_by_des.get(des)
        if arr is None or not b_list:
            return "E"
        mx = sum(b.pad.x for b in b_list) / len(b_list) - arr.center_x
        my = sum(b.pad.y for b in b_list) / len(b_list) - arr.center_y
        if abs(mx) >= abs(my):
            return "E" if mx >= 0.0 else "W"
        return "N" if my >= 0.0 else "S"

    group_layer_map: dict[str, int] = {}
    occ: dict[int, int] = collections.Counter()
    edge_load: dict[tuple[str, str, int], int] = collections.Counter()
    ddr_tier_layer: dict[tuple[str, str], int] = {}
    ddr_used_lids: dict[str, set[int]] = collections.defaultdict(set)

    # Sort: shared multi-BGA groups first, then largest groups first
    ordered_grps = sorted(
        grp_balls.items(),
        key=lambda kv: (
            0 if len({d for d, _b in kv[1]}) >= 2 else 1,
            0 if kv[0] in grp_tier else 1,
            -len({b.pad.net for _d, b in kv[1]}),
            kv[0],
        ),
    )

    for gkey, entries in ordered_grps:
        uniq_nets = sorted({b.pad.net for _d, b in entries})
        tier = grp_tier.get(gkey, "")
        if len(uniq_nets) < min_balls and not tier:
            continue

        by_bga_balls: dict[str, list[BgaBall]] = collections.defaultdict(list)
        for d_e, b_e in entries:
            by_bga_balls[d_e].append(b_e)
        bga_edges = {d_e: _approx_edge(d_e, bl_e) for d_e, bl_e in by_bga_balls.items()}

        # Check DDR byte-lane tier slot (B0 / B1 / CA share layer across sub-channels A/B or C/D of same parent channel)
        if tier:
            parent_ch = grp_parent_ddr[gkey]
            slot_key = (parent_ch, tier)
            if slot_key in ddr_tier_layer:
                chosen_ddr = ddr_tier_layer[slot_key]
                group_layer_map[gkey] = chosen_ddr
                for d_e, bl_e in by_bga_balls.items():
                    edge_load[(d_e, bga_edges[d_e], chosen_ddr)] += len(bl_e)
                continue
            used_by_ch = ddr_used_lids[parent_ch]
            free_for_ch = [lid for lid in inner_list if lid not in used_by_ch] or inner_list
            # Prefer upper layers for B0/B1 (front/back byte lanes) and distinct lower layer for CA
            if tier == "CA" and any(lid in lower_inner for lid in free_for_ch):
                tier_pool = [lid for lid in lower_inner if lid in free_for_ch]
            elif tier in {"B0", "B1"} and any(lid in upper_inner for lid in free_for_ch):
                tier_pool = [lid for lid in upper_inner if lid in free_for_ch]
            else:
                tier_pool = free_for_ch
            chosen = recommend_bus_layer(
                gkey,
                layer_count,
                net_names=uniq_nets,
                available_layers=tier_pool,
                occupied_counts=occ,
            )
            ddr_tier_layer[slot_key] = chosen
            ddr_used_lids[parent_ch].add(chosen)
            group_layer_map[gkey] = chosen
            occ[chosen] += 1
            for d_e, bl_e in by_bga_balls.items():
                edge_load[(d_e, bga_edges[d_e], chosen)] += len(bl_e)
            continue

        # Standard bus group (single-BGA or dual-BGA like EMMC): stratify by primary/largest BGA median ring depth
        # while balancing co-edge load across inner layers when upper/lower preferred layers are already saturated!
        primary_bga = max(by_bga_balls.items(), key=lambda kv: (len(kv[1]), kv[0]))[0]
        prim_edge = bga_edges[primary_bga]
        inner_rings = sorted(b.ring_depth for b in by_bga_balls[primary_bga] if b.ring_depth >= 1)
        all_rings = inner_rings or sorted(b.ring_depth for _d, b in entries)
        med_ring = all_rings[len(all_rings) // 2]
        pref_pool = lower_inner if med_ring >= 4 else upper_inner

        min_pref_edge_load = min(edge_load[(primary_bga, prim_edge, l_c)] for l_c in pref_pool)
        min_all_edge_load = min(edge_load[(primary_bga, prim_edge, l_c)] for l_c in inner_list)
        # Only overflow upper-ring buses into lower_inner when ALL preferred layers on this SAME edge are
        # genuinely saturated (>= 15 balls each, e.g. West-edge MIPI_CSI0 + RGMII0), and prefer the
        # highest-numbered lower inner layer first so `lower_inner[0]` (`L21`) stays open for HS diff pairs!
        if min_pref_edge_load >= 15 and min_all_edge_load < min_pref_edge_load:
            low_cands = [l_c for l_c in inner_list if edge_load[(primary_bga, prim_edge, l_c)] == min_all_edge_load]
            pool_to_use = [low_cands[-1]] if len(low_cands) >= 2 else low_cands
        elif all(occ.get(l_c, 0) > 0 for l_c in pref_pool) and any(occ.get(l_c, 0) == 0 for l_c in inner_list):
            free_l = [l_c for l_c in inner_list if occ.get(l_c, 0) == 0]
            pool_to_use = [free_l[-1]] if len(free_l) >= 2 else free_l
        else:
            pool_to_use = [l_c for l_c in pref_pool if edge_load[(primary_bga, prim_edge, l_c)] == min_pref_edge_load] or pref_pool

        chosen = recommend_bus_layer(
            gkey,
            layer_count,
            net_names=uniq_nets,
            available_layers=pool_to_use,
            occupied_counts=occ,
        )
        group_layer_map[gkey] = chosen
        occ[chosen] += 1
        for d_e, bl_e in by_bga_balls.items():
            edge_load[(d_e, bga_edges[d_e], chosen)] += len(bl_e)

    return group_layer_map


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
    large_ddr_groups = _detect_large_ddr_groups(bga_arrays, extra_excluded, crystal_nets_upper)
    global_bus_layer_map = _plan_global_bga_bus_layers(
        bga_arrays,
        layer_count=layer_count,
        inner_sig_layers=inner_sig_layers,
        excluded=extra_excluded,
        crystal_nets_upper=crystal_nets_upper,
        poured_upper=poured_upper,
        large_ddr_groups=large_ddr_groups,
        min_balls=2,
    )
    # Identify functional bus groups that have inner-ring balls (ring_depth >= 1) on at least one BGA so
    # Ring-0 bus balls in VIPPO mode drop matching VIPPO vias instead of stranding half the bus on L1!
    inner_ring_bus_groups: set[str] = set()
    for _bga_scan in bga_arrays:
        for _bb_scan in _bga_scan.balls:
            _n_sc = _bb_scan.pad.net
            if (
                _bb_scan.net_role == "sig"
                and _bb_scan.ring_depth >= 1
                and _n_sc
                and _n_sc.strip().upper() not in poured_upper
                and _n_sc not in extra_excluded
                and not _is_crystal_net(_n_sc, crystal_nets_upper)
            ):
                _gk_sc, _ = _effective_bus_group_key(_n_sc, large_ddr_groups)
                if _gk_sc is not None:
                    inner_ring_bus_groups.add(_gk_sc)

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

        # Use globally synchronized cross-BGA bus-group layer map so dual-BGA buses (e.g. U1 <-> U2/U3/U4)
        # ALWAYS receive the exact same inner signal layer on both BGAs without overwriting each other!
        bus_group_layer_map: dict[str, int] = dict(global_bus_layer_map)

        def _eff_role(b_obj: BgaBall) -> str:
            if b_obj.net_role == "sig" and b_obj.pad.net and b_obj.pad.net.strip().upper() in poured_upper:
                return "pwr"
            return b_obj.net_role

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
                if _eff_role(wb) == "pwr":
                    w_req = net_widths_map.get(wb.pad.net, 0.0)
                    if w_req >= 10.0 and wb.pad.net.upper() not in poured_upper:
                        wide_pwr_rc.append((wb.row_idx, wb.col_idx))

        gnd_by_rc: dict[tuple[int, int], BgaBall] = {
            (b.row_idx, b.col_idx): b for b in bga.balls if _eff_role(b) == "gnd"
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
        elif mode == "vippo" and inner_sig_layers and dp_mates_map:
            # Never split a radial Ring-0 + Ring-1+ differential pair across L1 and inner VIPPO layers!
            bga_inner_nets = {b.pad.net for b in bga.balls if b.ring_depth >= 1 and b.pad.net}
            for rb in bga.balls:
                if rb.ring_depth == 0 and rb.pad.net in dp_mates_map:
                    mate_n = dp_mates_map[rb.pad.net]
                    if mate_n in bga_inner_nets:
                        dp_force_inner_nets.add(rb.pad.net)
                        dp_force_inner_nets.add(mate_n)

        # In VIPPO mode, also drop VIPPO vias on Ring-0 balls belonging to mixed-ring functional bus groups
        # (e.g., LPDDR4/MIPI/eMMC/SDMMC buses whose sibling balls sit on Ring 1+) so the entire bus stays
        # unified on inner layers with zero L1 BGA-edge congestion! Non-bus Ring-0 signals still escape on L1.
        bus_force_inner_nets: set[str] = set()
        if mode == "vippo" and inner_sig_layers:
            for rb in bga.balls:
                if rb.ring_depth == 0 and _eff_role(rb) == "sig" and rb.pad.net:
                    if rb.pad.net in extra_excluded or _is_crystal_net(rb.pad.net, crystal_nets_upper):
                        continue
                    gk_r0, _ = _effective_bus_group_key(rb.pad.net, large_ddr_groups)
                    if gk_r0 is not None and gk_r0 in inner_ring_bus_groups and gk_r0 in bus_group_layer_map:
                        bus_force_inner_nets.add(rb.pad.net)

        for ball in ordered_balls:
            eff_role = _eff_role(ball)
            if eff_role == "nc":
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
                eff_role == "sig"
                and net not in dp_force_inner_nets
                and net not in bus_force_inner_nets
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
            if eff_role == "gnd":
                target_lid = gnd_planes[0]
            elif eff_role == "pwr":
                target_lid = pwr_planes[0]
            else:
                bgrp_net, _ = _effective_bus_group_key(net, large_ddr_groups)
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
                if eff_role == "gnd":
                    gnd_via_rc.add((ball.row_idx, ball.col_idx))
                if eff_role in {"gnd", "pwr"}:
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
                    if eff_role == "gnd":
                        gnd_via_rc.add((ball.row_idx, ball.col_idx))
                    if eff_role in {"gnd", "pwr"}:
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
            "portals_list_by_net": {},
            "tracks": [],
            "bus_groups": [],
            "stats": {
                "portals_created": 0,
                "tracks_added": 0,
                "bus_groups_count": 0,
                "dual_bga_matched_nets": 0,
                "dual_bga_same_layer_nets": 0,
            },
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

    # Global cross-BGA bus-group layer plan (splits wide >= 20-net DDR channels into B0/B1/CA byte-lanes
    # and guarantees dual-BGA partners like U1 <-> U2/U3/U4 always emerge on the EXACT same inner signal layer!)
    large_ddr_groups = _detect_large_ddr_groups(bga_arrays, excluded, crystal_nets_upper)
    global_group_layers = _plan_global_bga_bus_layers(
        bga_arrays,
        layer_count=layer_count,
        inner_sig_layers=inner_sig_layers,
        excluded=excluded,
        crystal_nets_upper=crystal_nets_upper,
        poured_upper=set(),
        large_ddr_groups=large_ddr_groups,
        min_balls=min_bus_nets,
    )
    # Lock canonical layer per bus group across ALL BGAs once resolved
    locked_group_lid: dict[str, int] = dict(global_group_layers)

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
    portals_list_by_net: dict[str, list[tuple[int, float, float]]] = {}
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

        # Group signal balls belonging to functional buses (byte-lane split for wide >=20-net DDR!) that have a fanout via
        grouped: dict[str, list[tuple[BgaBall, ViaSpec]]] = collections.defaultdict(list)
        for ball in bga.balls:
            if ball.net_role != "sig":
                continue
            net = ball.pad.net
            if not net or net in excluded or _is_crystal_net(net, crystal_nets_upper):
                continue
            bgrp, _tier = _effective_bus_group_key(net, large_ddr_groups)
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

        # Unique ball row/col center coordinates for exact `0.5 * pitch_mil` midpoint-channel alignment.
        # Also populate uniform half-pitch lattice channels across multi-pitch depopulated center spines
        # (e.g. 200-ball LPDDR4X empty columns 4-5 / rows 4-5 and eMMC empty cores!) so balls flanking
        # empty center channels have exact 45° `±0.5 * pitch` entries into wide-open internal highways!
        def _build_full_half_pitch_mids(
            centers: list[float],
            _p: float = p_mil,
            _hp: float = hp_mil,
        ) -> list[float]:
            if not centers:
                return []
            mids: list[float] = [round(centers[0] - _hp, 3)]
            for i_c in range(len(centers) - 1):
                c0, c1 = centers[i_c], centers[i_c + 1]
                gap_c = c1 - c0
                if gap_c <= 1.5 * _p:
                    mids.append(round(0.5 * (c0 + c1), 3))
                else:
                    n_steps = max(2, int(round(gap_c / _p)))
                    step_c = gap_c / n_steps
                    for s_k in range(n_steps):
                        mids.append(round(c0 + (s_k + 0.5) * step_c, 3))
            mids.append(round(centers[-1] + _hp, 3))
            return mids

        xs_cols = _cluster_coords([b.pad.x for b in bga.balls], tol=p_mil * 0.35)
        ys_rows = _cluster_coords([b.pad.y for b in bga.balls], tol=p_mil * 0.35)
        x_mids = _build_full_half_pitch_mids(xs_cols)
        y_mids = _build_full_half_pitch_mids(ys_rows)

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

        used_portal_lats_by_edge_lid: dict[tuple[str, int], list[float]] = collections.defaultdict(list)
        chamf_alley = round(min(4.5, hp_mil * 0.35), 3) if p_mil >= 23.0 else round(min(2.0, hp_mil * 0.2), 3)

        for bgrp, items in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            if len(items) < min_bus_nets:
                continue

            # Resolve single dedicated inner signal layer synchronized across dual-BGA partners!
            # Prefer `locked_group_lid` (guaranteed identical across BGAs sharing `bgrp`); if caller passed
            # explicit unanimous `layer_assignments` for a single-BGA group, honor it and lock for partners.
            assigned_counts = collections.Counter(
                assigned_in[b.pad.net]
                for b, _v in items
                if b.pad.net in assigned_in and assigned_in[b.pad.net] in inner_sig_set
            )
            if bgrp in locked_group_lid:
                target_lid = locked_group_lid[bgrp]
            elif assigned_counts:
                target_lid = assigned_counts.most_common(1)[0][0]
                locked_group_lid[bgrp] = target_lid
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
                locked_group_lid[bgrp] = target_lid

            # Determine dominant exit edge ("E" / "W" / "N" / "S"): toward external destination pads if present,
            # otherwise toward the closest BGA perimeter edge! Also allow fallback to closest perimeter edge if
            # destination-facing edge escapes < 50% (e.g. 0.50 mm eMMC whose data balls sit on the North edge).
            bus_cx = sum(v.x for _b, v in items) / len(items)
            bus_cy = sum(v.y for _b, v in items) / len(items)
            ext_pts: list[tuple[float, float]] = []
            net_dest_xy: dict[str, tuple[float, float]] = {}
            for b_it, _v_it in items:
                n_it = b_it.pad.net
                # Prefer already-placed partner BGA portal coordinates (exact dual-BGA zero-crossing alignment!)
                if n_it in portals_by_net:
                    _pl, ppx, ppy = portals_by_net[n_it]
                    net_dest_xy[n_it] = (ppx, ppy)
                    ext_pts.append((ppx, ppy))
                    continue
                e_cands = [(p_e.x, p_e.y) for des_e, p_e in ext_pads_by_net.get(n_it, ()) if des_e != bga.designator]
                if e_cands:
                    ex_m = sum(pt[0] for pt in e_cands) / len(e_cands)
                    ey_m = sum(pt[1] for pt in e_cands) / len(e_cands)
                    net_dest_xy[n_it] = (ex_m, ey_m)
                    ext_pts.extend(e_cands)

            edge_meta: dict[str, tuple[float, float, float]] = {
                "E": (1.0, 0.0, round(bx1 + moat_d, 3)),
                "W": (-1.0, 0.0, round(bx0 - moat_d, 3)),
                "N": (0.0, 1.0, round(by1 + moat_d, 3)),
                "S": (0.0, -1.0, round(by0 - moat_d, 3)),
            }
            d_edges = sorted(
                [
                    (abs(bx1 - bus_cx), "E"),
                    (abs(bus_cx - bx0), "W"),
                    (abs(by1 - bus_cy), "N"),
                    (abs(bus_cy - by0), "S"),
                ],
                key=lambda pair: pair[0],
            )
            if ext_pts:
                ext_cx = sum(pt[0] for pt in ext_pts) / len(ext_pts)
                ext_cy = sum(pt[1] for pt in ext_pts) / len(ext_pts)
                dx_ext, dy_ext = ext_cx - bus_cx, ext_cy - bus_cy
                if abs(dx_ext) >= abs(dy_ext):
                    primary_edge = "E" if dx_ext >= 0.0 else "W"
                else:
                    primary_edge = "N" if dy_ext >= 0.0 else "S"
            else:
                primary_edge = d_edges[0][1]

            # On fine-pitch <=0.55 mm BGAs where internal alleys are narrower than a trace, also consider
            # the closest perimeter edge if the destination-facing edge can't escape at least half the balls.
            edge_try_list = [primary_edge]
            if p_mil < 22.0 and d_edges[0][1] != primary_edge:
                edge_try_list.append(d_edges[0][1])

            best_edge_result: tuple[int, str, float, float, list[BgaBusPortal], list[TrackSpec], list[float]] | None = None
            min_portal_sep = esc_w + eff_clr + 0.5

            for cand_edge in edge_try_list:
                ux, uy, exit_axis = edge_meta[cand_edge]
                tx, ty = -uy, ux
                is_horiz_exit = abs(ux) > 0.5
                mid_axis_coords = y_mids if is_horiz_exit else x_mids
                perp_axis_coords = x_mids if is_horiz_exit else y_mids

                # Order items by ball lateral position, breaking ties (e.g. radial P/N pairs on the exact
                # same row/col!) by external destination / partner-BGA portal order to minimize crossovers!
                def _dest_lat_for(
                    net_d: str,
                    _is_h: bool = is_horiz_exit,
                    _nd_xy: dict[str, tuple[float, float]] = net_dest_xy,
                ) -> float | None:
                    xy_d = _nd_xy.get(net_d)
                    if xy_d is None:
                        return None
                    return xy_d[1] if _is_h else xy_d[0]

                # Only apply strong destination-alignment bias on the SECOND BGA (partner already escaped!)
                # so the first BGA (`U1`) keeps maximum clean escape density; for single-BGA / external
                # connectors, use a tiny tie-breaking bias so radial P/N pairs on the same row/col pick
                # the destination-matched side (`+0.5p` vs `-0.5p`) without blocking sibling rows!
                partner_matched = sum(1 for b_it, _v_it in items if b_it.pad.net in portals_by_net)
                use_partner_order = partner_matched >= max(2, len(items) // 2)

                ordered_items = sorted(
                    items,
                    key=lambda item, _tx=tx, _ty=ty, _ux=ux, _uy=uy, _upo=use_partner_order: (
                        round(
                            (
                                (net_dest_xy[item[0].pad.net][0] * _tx + net_dest_xy[item[0].pad.net][1] * _ty)
                                if (_upo and item[0].pad.net in net_dest_xy)
                                else (item[1].x * _tx + item[1].y * _ty)
                            ),
                            2,
                        ),
                        round(-(item[1].x * _ux + item[1].y * _uy), 2),
                        round(
                            (
                                (net_dest_xy[item[0].pad.net][0] * _tx + net_dest_xy[item[0].pad.net][1] * _ty)
                                if item[0].pad.net in net_dest_xy
                                else 0.0
                            ),
                            2,
                        ),
                        item[0].pad.net,
                    ),
                )

                # Compute monotonic target channel rank when partner portals or destination pads exist
                dest_lats_valid = [
                    _dest_lat_for(b_it.pad.net) for b_it, _v_it in ordered_items if _dest_lat_for(b_it.pad.net) is not None
                ]
                local_lats = [v_it.y if is_horiz_exit else v_it.x for _b_it, v_it in ordered_items]
                local_lo = min(local_lats) - 1.5 * p_mil
                local_hi = max(local_lats) + 1.5 * p_mil
                d_lo = min(dest_lats_valid) if dest_lats_valid else local_lo
                d_hi = max(dest_lats_valid) if dest_lats_valid else local_hi

                trial_tracks: list[TrackSpec] = []
                trial_portals: list[BgaBusPortal] = []
                base_used_lats = list(used_portal_lats_by_edge_lid[(cand_edge, target_lid)])
                trial_used_lats: list[float] = list(base_used_lats)
                trial_existing_on_lid = existing_tracks_by_layer[target_lid]
                prev_lid_len = len(trial_existing_on_lid)
                unescaped_for_astar: list[tuple[int, BgaBall, ViaSpec, float]] = []

                # Precompute true radial same-row/col differential P/N mates (e.g. `MIPI_CSI0_CLK0P`/`N`,
                # `MIPI_DSI0_D0P`/`N` sitting on the exact same BGA row!) so each P/N mate escapes to the
                # `+0.5p` vs `-0.5p` midpoint channel matching its external connector polarity with ZERO
                # P/N crossovers — without perturbing non-differential single-ended buses like LPDDR4X DQ!
                def _pn_base(net_pn: str) -> str | None:
                    u_pn = (net_pn or "").strip().upper()
                    if len(u_pn) < 3:
                        return None
                    if u_pn.endswith(("_P", "_N")):
                        return u_pn[:-2]
                    if u_pn[-1] in {"P", "N"} and u_pn[-2].isdigit():
                        return u_pn[:-1]
                    return None

                pn_row_mates: dict[tuple[str, int], list[tuple[str, float]]] = collections.defaultdict(list)
                for _b_sr, v_sr in ordered_items:
                    n_sr = _b_sr.pad.net
                    base_sr = _pn_base(n_sr)
                    d_sr = _dest_lat_for(n_sr)
                    if base_sr is not None and d_sr is not None:
                        row_key_sr = int(round((v_sr.y if is_horiz_exit else v_sr.x) / max(1.0, p_mil * 0.5)))
                        pn_row_mates[(base_sr, row_key_sr)].append((n_sr, d_sr))

                for lane_i, (ball, via) in enumerate(ordered_items):
                    net = ball.pad.net
                    v_lat = via.y if is_horiz_exit else via.x
                    v_ax = via.x if is_horiz_exit else via.y
                    d_lat = _dest_lat_for(net)
                    base_i = _pn_base(net)
                    row_key_i = int(round(v_lat / max(1.0, p_mil * 0.5)))
                    row_peers = pn_row_mates.get((base_i, row_key_i), ()) if base_i is not None else ()
                    has_radial_mate = (not use_partner_order) and d_lat is not None and len(row_peers) == 2
                    if has_radial_mate and d_lat is not None:
                        peer_mean = sum(pv for _pn_n, pv in row_peers) / len(row_peers)
                        if abs(d_lat - peer_mean) > 1.0:
                            pref_lat = v_lat + (0.55 * hp_mil if d_lat > peer_mean else -0.55 * hp_mil)
                        else:
                            pref_lat = v_lat
                    elif d_lat is not None and (d_hi - d_lo) > 1.0:
                        frac_d = (d_lat - d_lo) / (d_hi - d_lo)
                        mapped_lat = local_lo + frac_d * (local_hi - local_lo)
                        w_bias = 0.45 if use_partner_order else 0.06
                        pref_lat = (1.0 - w_bias) * v_lat + w_bias * mapped_lat
                    else:
                        pref_lat = v_lat

                    # Rank candidate midpoint channels closest to `pref_lat` (allow up to 5*pitch alley-hop
                    # so compact 3x4 DRAM byte-lanes can fan into empty adjacent rows on their own layer!)
                    chan_cands: list[float] = sorted(
                        mid_axis_coords,
                        key=lambda mc: (
                            0 if abs(mc - v_lat) <= 4.8 * p_mil else 1,
                            round(abs(mc - pref_lat) + (0.25 if (use_partner_order or has_radial_mate) else 0.75) * abs(mc - v_lat), 3),
                        ),
                    )[:24]
                    if not has_radial_mate and all(abs(mc - v_lat) > 1.0 for mc in chan_cands):
                        chan_cands.insert(1 if (d_lat is not None and not use_partner_order) else 0, round(v_lat, 3))

                    ax_dir = ux if is_horiz_exit else uy
                    # Include immediate adjacent alleys AND forward alleys between `v_ax` and `exit_axis`
                    # so back-column balls on a dedicated layer (e.g. DRAM B1/CA on L17/L21/L23) can pass
                    # straight into empty front columns before hopping vertically to an open exit row!
                    ax_mids_near = sorted(
                        perp_axis_coords,
                        key=lambda am: (0 if (am - v_ax) * ax_dir >= 0.0 else 1, abs(am - (v_ax + ax_dir * hp_mil))),
                    )[:10]

                    placed_portal: BgaBusPortal | None = None
                    for ch_lat in chan_cands:
                        if any(abs(ch_lat - ul) < min_portal_sep for ul in trial_used_lats):
                            continue
                        lat_delta = ch_lat - v_lat
                        step_ax = abs(lat_delta)
                        cand_polys: list[list[tuple[float, float]]] = []

                        # Path A: direct 45-deg step into midpoint channel, then straight out along `(ux, uy)` to `exit_axis`
                        if is_horiz_exit:
                            mid_pt = (round(v_ax + ux * step_ax, 3), round(ch_lat, 3))
                            portal_pt = (exit_axis, round(ch_lat, 3))
                            if (portal_pt[0] - mid_pt[0]) * ux >= -0.5:
                                cand_polys.append([(round(via.x, 3), round(via.y, 3)), mid_pt, portal_pt])
                        else:
                            mid_pt = (round(ch_lat, 3), round(v_ax + uy * step_ax, 3))
                            portal_pt = (round(ch_lat, 3), exit_axis)
                            if (portal_pt[1] - mid_pt[1]) * uy >= -0.5:
                                cand_polys.append([(round(via.x, 3), round(via.y, 3)), mid_pt, portal_pt])

                        # Path B: 45-deg step into adjacent `0.5 * pitch` alley -> (optional straight forward run
                        # along row/col midpoint to a free perpendicular alley `ax_m`) -> straight along `ax_m`
                        # to `ch_lat` with 45-deg chamfer -> straight out to `exit_axis`!
                        if step_ax > 0.65 * p_mil:
                            sgn_l = 1.0 if lat_delta > 0.0 else -1.0
                            ax_step1 = round(v_ax + ax_dir * hp_mil, 3)
                            for ax_m in ax_mids_near:
                                d_ax_step = abs(ax_m - v_ax)
                                if (exit_axis - ax_m) * ax_dir < chamf_alley + 2.0:
                                    continue
                                if d_ax_step <= 0.85 * p_mil:
                                    # Local adjacent perpendicular alley: single 45° entry directly into `ax_m`
                                    lat_enter = round(v_lat + sgn_l * d_ax_step, 3)
                                    rem_lat = abs(ch_lat - lat_enter)
                                    if (ch_lat - lat_enter) * sgn_l < -0.5:
                                        continue
                                    c_use = min(chamf_alley, max(0.0, rem_lat - 0.5))
                                    lat_turn = round(ch_lat - sgn_l * c_use, 3)
                                    ax_turn = round(ax_m + ax_dir * c_use, 3)
                                    if is_horiz_exit:
                                        cand_polys.append([
                                            (round(via.x, 3), round(via.y, 3)),
                                            (round(ax_m, 3), lat_enter),
                                            (round(ax_m, 3), lat_turn),
                                            (ax_turn, round(ch_lat, 3)),
                                            (exit_axis, round(ch_lat, 3)),
                                        ])
                                    else:
                                        cand_polys.append([
                                            (round(via.x, 3), round(via.y, 3)),
                                            (lat_enter, round(ax_m, 3)),
                                            (lat_turn, round(ax_m, 3)),
                                            (round(ch_lat, 3), ax_turn),
                                            (round(ch_lat, 3), exit_axis),
                                        ])
                                elif (ax_m - ax_step1) * ax_dir >= chamf_alley + 2.0:
                                    # Forward alley-hop: try BOTH immediate flanking lateral alleys (`+hp` and `-hp`)
                                    for side_step in (sgn_l, -sgn_l):
                                        lat_step1 = round(v_lat + side_step * hp_mil, 3)
                                        hop_sgn = 1.0 if ch_lat > lat_step1 else -1.0
                                        if abs(ch_lat - lat_step1) < chamf_alley + 1.0:
                                            continue
                                        c1 = min(chamf_alley, max(0.0, abs(ax_m - ax_step1) - 0.5), max(0.0, abs(ch_lat - lat_step1) * 0.45))
                                        ax_pre = round(ax_m - ax_dir * c1, 3)
                                        lat_post = round(lat_step1 + hop_sgn * c1, 3)
                                        c2 = min(chamf_alley, max(0.0, abs(ch_lat - lat_post) - 0.5))
                                        lat_turn = round(ch_lat - hop_sgn * c2, 3)
                                        ax_turn = round(ax_m + ax_dir * c2, 3)
                                        if is_horiz_exit:
                                            cand_polys.append([
                                                (round(via.x, 3), round(via.y, 3)),
                                                (ax_step1, lat_step1),
                                                (ax_pre, lat_step1),
                                                (round(ax_m, 3), lat_post),
                                                (round(ax_m, 3), lat_turn),
                                                (ax_turn, round(ch_lat, 3)),
                                                (exit_axis, round(ch_lat, 3)),
                                            ])
                                        else:
                                            cand_polys.append([
                                                (round(via.x, 3), round(via.y, 3)),
                                                (lat_step1, ax_step1),
                                                (lat_step1, ax_pre),
                                                (lat_post, round(ax_m, 3)),
                                                (lat_turn, round(ax_m, 3)),
                                                (round(ch_lat, 3), ax_turn),
                                                (round(ch_lat, 3), exit_axis),
                                            ])

                        for poly_raw in cand_polys:
                            raw_pts: list[tuple[float, float]] = [poly_raw[0]]
                            for pt_c in poly_raw[1:]:
                                if math.hypot(pt_c[0] - raw_pts[-1][0], pt_c[1] - raw_pts[-1][1]) >= 0.1:
                                    raw_pts.append(pt_c)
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
                                    trial_existing_on_lid.append(sg)
                                    trial_tracks.append(sg)
                                trial_used_lats.append(ch_lat)
                                p_xy_final = raw_pts[-1]
                                placed_portal = BgaBusPortal(
                                    bga_designator=bga.designator,
                                    bus_group=bgrp,
                                    net=net,
                                    layer_id=target_lid,
                                    portal_xy=p_xy_final,
                                    via_xy=(round(via.x, 3), round(via.y, 3)),
                                    exit_edge=cand_edge,
                                    lane_order=lane_i,
                                    ring_depth=ball.ring_depth,
                                    tracks=segs,
                                )
                                trial_portals.append(placed_portal)
                                break
                        if placed_portal is not None:
                            break
                    if placed_portal is None:
                        unescaped_for_astar.append((lane_i, ball, via, pref_lat))

                # Path C: Half-Pitch BGA Channel-Grid A* Escape for any remaining obstructed balls!
                # Routes strictly along the `(x_mids, y_mids)` inter-via channel graph (weaving cleanly
                # through empty DRAM center spines or around sibling escape tracks) while staying inside
                # a bounded lateral band around the bus group so unrelated diff-pair corners stay clear!
                if unescaped_for_astar and len(x_mids) >= 2 and len(y_mids) >= 2:
                    gx_vals = sorted(x_mids)
                    gy_vals = sorted(y_mids)
                    nx_g, ny_g = len(gx_vals), len(gy_vals)
                    goal_xi = (nx_g - 1) if cand_edge == "E" else (0 if cand_edge == "W" else -1)
                    goal_yi = (ny_g - 1) if cand_edge == "N" else (0 if cand_edge == "S" else -1)
                    goal_ax = gx_vals[goal_xi] if is_horiz_exit else gy_vals[goal_yi]
                    band_margin = 5.5 * p_mil if bga.ball_count <= 260 else 3.5 * p_mil
                    band_lo = min(local_lats) - band_margin
                    band_hi = max(local_lats) + band_margin

                    for lane_i, ball, via, pref_lat in unescaped_for_astar:
                        net = ball.pad.net
                        v_pt = (round(via.x, 3), round(via.y, 3))
                        # Identify the up-to-4 surrounding half-pitch channel intersections
                        xi_near = sorted(range(nx_g), key=lambda i_x: abs(gx_vals[i_x] - via.x))[:2]
                        yi_near = sorted(range(ny_g), key=lambda i_y: abs(gy_vals[i_y] - via.y))[:2]
                        pq_c: list[tuple[float, float, int, int, int]] = []
                        g_cost_c: dict[tuple[int, int, int], float] = {}
                        parent_c: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
                        for xi0 in xi_near:
                            for yi0 in yi_near:
                                sx0, sy0 = gx_vals[xi0], gy_vals[yi0]
                                if abs(sx0 - via.x) > p_mil * 0.9 or abs(sy0 - via.y) > p_mil * 0.9:
                                    continue
                                if not _inner_seg_clear(v_pt[0], v_pt[1], sx0, sy0, target_lid, esc_w, net):
                                    continue
                                sc0 = math.hypot(sx0 - v_pt[0], sy0 - v_pt[1])
                                cur_ax0 = sx0 if is_horiz_exit else sy0
                                cur_lat0 = sy0 if is_horiz_exit else sx0
                                h0 = abs(goal_ax - cur_ax0) + 0.15 * abs(cur_lat0 - pref_lat)
                                st0 = (xi0, yi0, -1)
                                g_cost_c[st0] = sc0
                                parent_c[st0] = None
                                heapq.heappush(pq_c, (sc0 + h0, sc0, xi0, yi0, -1))

                        found_goal: tuple[int, int, int] | None = None
                        found_lat: float = 0.0
                        expanded_c = 0
                        edge_clear_cache: dict[tuple[int, int, int, int], bool] = {}

                        while pq_c and expanded_c < 900:
                            _fc, gc, cx_i, cy_i, cdir = heapq.heappop(pq_c)
                            st_c = (cx_i, cy_i, cdir)
                            if gc > g_cost_c.get(st_c, math.inf) + 1e-6:
                                continue
                            expanded_c += 1
                            wx_c, wy_c = gx_vals[cx_i], gy_vals[cy_i]
                            at_goal = (cx_i == goal_xi) if is_horiz_exit else (cy_i == goal_yi)
                            if at_goal:
                                ch_lat_c = wy_c if is_horiz_exit else wx_c
                                if all(abs(ch_lat_c - ul) >= min_portal_sep for ul in trial_used_lats):
                                    ep_c = (exit_axis, ch_lat_c) if is_horiz_exit else (ch_lat_c, exit_axis)
                                    if _inner_seg_clear(wx_c, wy_c, ep_c[0], ep_c[1], target_lid, esc_w, net):
                                        found_goal = st_c
                                        found_lat = ch_lat_c
                                        break
                            for d_idx, (dxi, dyi) in enumerate(((1, 0), (-1, 0), (0, 1), (0, -1))):
                                nxi, nyi = cx_i + dxi, cy_i + dyi
                                if nxi < 0 or nxi >= nx_g or nyi < 0 or nyi >= ny_g:
                                    continue
                                n_lat_chk = gy_vals[nyi] if is_horiz_exit else gx_vals[nxi]
                                if n_lat_chk < band_lo or n_lat_chk > band_hi:
                                    continue
                                ek = (cx_i, cy_i, nxi, nyi) if (cx_i, cy_i) < (nxi, nyi) else (nxi, nyi, cx_i, cy_i)
                                ok_e = edge_clear_cache.get(ek)
                                if ok_e is None:
                                    ok_e = _inner_seg_clear(wx_c, wy_c, gx_vals[nxi], gy_vals[nyi], target_lid, esc_w, net)
                                    edge_clear_cache[ek] = ok_e
                                if not ok_e:
                                    continue
                                step_c = abs(gx_vals[nxi] - wx_c) + abs(gy_vals[nyi] - wy_c)
                                ng_c = gc + step_c + (3.5 if (cdir >= 0 and cdir != d_idx) else 0.0)
                                nst = (nxi, nyi, d_idx)
                                if ng_c < g_cost_c.get(nst, math.inf):
                                    g_cost_c[nst] = ng_c
                                    parent_c[nst] = st_c
                                    n_ax = gx_vals[nxi] if is_horiz_exit else gy_vals[nyi]
                                    n_lat = gy_vals[nyi] if is_horiz_exit else gx_vals[nxi]
                                    hn = abs(goal_ax - n_ax) + 0.15 * abs(n_lat - pref_lat)
                                    heapq.heappush(pq_c, (ng_c + hn, ng_c, nxi, nyi, d_idx))

                        if found_goal is not None:
                            chain_g: list[tuple[float, float]] = []
                            cur_g: tuple[int, int, int] | None = found_goal
                            while cur_g is not None:
                                chain_g.append((gx_vals[cur_g[0]], gy_vals[cur_g[1]]))
                                cur_g = parent_c.get(cur_g)
                            chain_g.reverse()
                            ep_final = (exit_axis, round(found_lat, 3)) if is_horiz_exit else (round(found_lat, 3), exit_axis)
                            raw_g = [v_pt, *chain_g, ep_final]
                            # Merge collinear consecutive segments
                            simp_g: list[tuple[float, float]] = [raw_g[0]]
                            for pt_g in raw_g[1:]:
                                if math.hypot(pt_g[0] - simp_g[-1][0], pt_g[1] - simp_g[-1][1]) < 0.1:
                                    continue
                                if len(simp_g) >= 2:
                                    a_g, b_g = simp_g[-2], simp_g[-1]
                                    cross_g = (b_g[0] - a_g[0]) * (pt_g[1] - b_g[1]) - (b_g[1] - a_g[1]) * (pt_g[0] - b_g[0])
                                    dot_g = (b_g[0] - a_g[0]) * (pt_g[0] - b_g[0]) + (b_g[1] - a_g[1]) * (pt_g[1] - b_g[1])
                                    if abs(cross_g) < 0.05 and dot_g > 0.0:
                                        simp_g[-1] = pt_g
                                        continue
                                simp_g.append(pt_g)
                            # Gently chamfer interior 90° orthogonal corners into 45° corners when clear
                            chamf_pts: list[tuple[float, float]] = [simp_g[0]]
                            for idx_p in range(1, len(simp_g) - 1):
                                pa_p, pb_p, pc_p = chamf_pts[-1], simp_g[idx_p], simp_g[idx_p + 1]
                                d1x, d1y = pb_p[0] - pa_p[0], pb_p[1] - pa_p[1]
                                d2x, d2y = pc_p[0] - pb_p[0], pc_p[1] - pb_p[1]
                                l1, l2 = math.hypot(d1x, d1y), math.hypot(d2x, d2y)
                                # Only chamfer true H<->V 90° corners (skip initial 45° via stub!)
                                is_90_hv = idx_p >= 2 and (
                                    (abs(d1x) < 0.1 and abs(d2y) < 0.1) or (abs(d1y) < 0.1 and abs(d2x) < 0.1)
                                )
                                if is_90_hv and l1 >= 4.0 and l2 >= 4.0:
                                    c_sz = round(min(3.5, 0.30 * l1, 0.30 * l2), 3)
                                    q1 = (round(pb_p[0] - (d1x / l1) * c_sz, 3), round(pb_p[1] - (d1y / l1) * c_sz, 3))
                                    q2 = (round(pb_p[0] + (d2x / l2) * c_sz, 3), round(pb_p[1] + (d2y / l2) * c_sz, 3))
                                    if (
                                        _inner_seg_clear(pa_p[0], pa_p[1], q1[0], q1[1], target_lid, esc_w, net)
                                        and _inner_seg_clear(q1[0], q1[1], q2[0], q2[1], target_lid, esc_w, net)
                                        and _inner_seg_clear(q2[0], q2[1], pc_p[0], pc_p[1], target_lid, esc_w, net)
                                    ):
                                        chamf_pts.append(q1)
                                        chamf_pts.append(q2)
                                        continue
                                chamf_pts.append(pb_p)
                            chamf_pts.append(simp_g[-1])

                            if len(chamf_pts) >= 2 and all(
                                _inner_seg_clear(a[0], a[1], b[0], b[1], target_lid, esc_w, net)
                                for a, b in zip(chamf_pts, chamf_pts[1:], strict=False)
                            ):
                                segs_c = tuple(
                                    TrackSpec(net, target_lid, a[0], a[1], b[0], b[1], esc_w, True)
                                    for a, b in zip(chamf_pts, chamf_pts[1:], strict=False)
                                )
                                for sg in segs_c:
                                    trial_existing_on_lid.append(sg)
                                    trial_tracks.append(sg)
                                trial_used_lats.append(found_lat)
                                trial_portals.append(
                                    BgaBusPortal(
                                        bga_designator=bga.designator,
                                        bus_group=bgrp,
                                        net=net,
                                        layer_id=target_lid,
                                        portal_xy=chamf_pts[-1],
                                        via_xy=v_pt,
                                        exit_edge=cand_edge,
                                        lane_order=lane_i,
                                        ring_depth=ball.ring_depth,
                                        tracks=segs_c,
                                    )
                                )

                # Roll back temporary trial tracks before committing the best edge
                del trial_existing_on_lid[prev_lid_len:]
                if best_edge_result is None or len(trial_portals) > best_edge_result[0]:
                    best_edge_result = (len(trial_portals), cand_edge, tx, ty, trial_portals, trial_tracks, trial_used_lats[len(base_used_lats) :])
                if len(trial_portals) >= max(1, math.ceil(0.75 * len(items))):
                    break

            if best_edge_result is not None and best_edge_result[0] > 0:
                _cnt_b, exit_edge, tx, ty, group_portals, commit_trks, new_lats = best_edge_result
                existing_tracks_by_layer[target_lid].extend(commit_trks)
                emitted_tracks.extend(commit_trks)
                used_portal_lats_by_edge_lid[(exit_edge, target_lid)].extend(new_lats)
                for bp_c in group_portals:
                    portals_out.append(bp_c)
                    p_tuple = (target_lid, bp_c.portal_xy[0], bp_c.portal_xy[1])
                    portals_by_net.setdefault(bp_c.net, p_tuple)
                    portals_list_by_net.setdefault(bp_c.net, []).append(p_tuple)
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

    dual_bga_matched = sum(1 for plist in portals_list_by_net.values() if len(plist) >= 2)
    dual_bga_same_layer = sum(
        1 for plist in portals_list_by_net.values() if len(plist) >= 2 and len({p[0] for p in plist}) == 1
    )

    return {
        "ok": True,
        "portals": portals_out,
        "portals_by_net": portals_by_net,
        "portals_list_by_net": portals_list_by_net,
        "tracks": emitted_tracks,
        "bus_groups": bus_group_reports,
        "stats": {
            "portals_created": len(portals_out),
            "tracks_added": len(emitted_tracks),
            "bus_groups_count": len(bus_group_reports),
            "dual_bga_matched_nets": dual_bga_matched,
            "dual_bga_same_layer_nets": dual_bga_same_layer,
        },
    }
